"""Detect and report a replay that did not cover its whole request.

Replay answers HTTP 200 when it stops early: at its server-side deadline, when a
batch could not be fetched or was too slow, when an event was too large to
evaluate, or at a limit the caller set. The response still carries matches and
counts, but they cover only part of the window, so "0 matches" from such a run
says nothing about the rule. The flags that say so sit deep in ``stats`` and are
easy to miss; these helpers surface them on stderr.

A cooldown answer (``stats.stop_reason: cooldown``) is different: the replay did
not run at all, because an identical rule over an overlapping time range recently
stopped on its time limit. The CLI reports it as an error with the server's
``Retry-After`` and exits with :data:`COOLDOWN_EXIT_CODE`. It never re-sends the
request on its own; ``--wait`` opts in to sleeping for ``Retry-After`` and
sending it exactly once more.
"""

from __future__ import annotations

import time
from typing import Any, Callable

import click

from ..errors import RateLimitError
from ..sdk.replay import RETRY_AFTER_KEY, is_cooldown

#: Exit status of a replay the API declined to start. It is the rate limit
#: status: both mean "nothing was done, come back later".
COOLDOWN_EXIT_CODE = RateLimitError.exit_code

#: Longest ``Retry-After`` that ``--wait`` sleeps for. The API asks for at most
#: an hour; a longer value is reported instead of slept on, and is never
#: shortened, since re-sending before the server's time would only repeat the
#: cooldown answer.
MAX_COOLDOWN_WAIT_SECONDS = 3600

# stats.stop_reason values that mean the scan ended before the window was
# covered. "none" and an empty value mean it ran to completion.
_COMPLETE_STOP_REASONS = frozenset({"", "none"})


def partial_reasons(data: Any) -> list[str]:
    """Return why a replay response is incomplete, or an empty list.

    Args:
        data: The decoded replay response.

    Returns:
        list[str]: One short reason per signal found, in a stable order.
    """
    if not isinstance(data, dict):
        return []
    reasons: list[str] = []
    stats = data.get("stats")
    if not isinstance(stats, dict):
        stats = {}

    if stats.get("results_partial"):
        reasons.append("stats.results_partial is true")
    stop_reason = stats.get("stop_reason") or ""
    if isinstance(stop_reason, str) and stop_reason not in _COMPLETE_STOP_REASONS:
        reasons.append(f"stopped early (stats.stop_reason: {stop_reason})")
    stopped_early = stats.get("stopped_early_reason")
    if stopped_early:
        reasons.append(f"stopped early (stats.stopped_early_reason: {stopped_early})")
    skipped = stats.get("skipped_events")
    if isinstance(skipped, list) and skipped:
        reasons.append(f"{len(skipped)} event(s) skipped (stats.skipped_events)")
    error = data.get("error")
    if error:
        reasons.append(f"error: {error}")
    return reasons


def warn_if_partial(data: Any) -> None:
    """Print a warning to stderr when a replay response is incomplete.

    The warning is printed even under --quiet: it changes what the result means.

    Args:
        data: The decoded replay response.
    """
    if is_cooldown(data):
        # Not a partial scan: nothing was scanned. report_cooldown says so.
        return
    reasons = partial_reasons(data)
    if not reasons:
        return
    click.echo(
        "Warning: replay results are PARTIAL: " + "; ".join(reasons) + ". "
        "Matches and counts cover only part of the requested window, so zero "
        "matches does not show the rule is clean. Re-run with a narrower scope "
        "(--sid or --selector) or a shorter window until no warning is printed.",
        err=True,
    )


def cooldown_wait_seconds(data: Any) -> int | None:
    """Return how long ``--wait`` should sleep before re-sending, or ``None``.

    Args:
        data: The decoded replay response.

    Returns:
        int | None: The server's ``Retry-After`` in seconds for a cooldown
        answer that has a usable one, else ``None`` (not a cooldown, no
        readable ``Retry-After``, or one above
        :data:`MAX_COOLDOWN_WAIT_SECONDS`).
    """
    if not is_cooldown(data):
        return None
    retry_after = data.get(RETRY_AFTER_KEY)
    if isinstance(retry_after, bool) or not isinstance(retry_after, int):
        return None
    if retry_after < 0 or retry_after > MAX_COOLDOWN_WAIT_SECONDS:
        return None
    return retry_after


def run_replay(send: Callable[[], Any], wait: bool, sleep: Callable[[float], Any] | None = None) -> Any:
    """Send a replay, and with ``wait`` re-send once after a cooldown answer.

    The re-send happens only when the server gave a usable ``Retry-After``,
    and only after sleeping for all of it. A second cooldown answer is
    returned as is: there is never more than one re-send.

    Args:
        send: Sends the replay and returns the decoded response.
        wait: Whether the caller opted in to waiting (``--wait``).
        sleep: Sleep function, ``time.sleep`` when ``None``.

    Returns:
        The decoded response of the last request sent.
    """
    data = send()
    if not wait:
        return data
    delay = cooldown_wait_seconds(data)
    if delay is None:
        return data
    click.echo(
        f"Replay not started (stats.stop_reason: cooldown). Waiting {delay}s, "
        "as the server asked, before sending it once more.",
        err=True,
    )
    (sleep or time.sleep)(delay)
    return send()


def report_cooldown(data: Any, waited: bool = False) -> bool:
    """Print an error to stderr when a replay response is a cooldown answer.

    Printed even under --quiet, like the partial warning.

    Args:
        data: The decoded replay response.
        waited: True when the caller passed --wait. ``run_replay`` then already
            slept and sent once more for any usable Retry-After, so a cooldown
            answer with one is the re-send's answer: the error says so instead
            of suggesting --wait.

    Returns:
        bool: True when ``data`` is a cooldown answer and the error was printed.
    """
    if not is_cooldown(data):
        return False
    retry_after = data.get(RETRY_AFTER_KEY)
    if isinstance(retry_after, int) and not isinstance(retry_after, bool) and retry_after >= 0:
        when = f"Retry after about {retry_after} seconds"
    else:
        when = "The server did not say when to retry; wait a few minutes"
    parts = [
        "Error: replay not started (stats.stop_reason: cooldown): an identical rule "
        "over an overlapping time range recently stopped on its time limit, so this "
        "one would end the same way.",
        f"{when}, or narrow it: fewer sensors (--sid or --selector) or a time range "
        "that does not overlap the earlier one.",
    ]
    error = data.get("error")
    if error:
        parts.append(f"Server: {error}")
    if cooldown_wait_seconds(data) is not None:
        if waited:
            parts.append("This was the answer to the re-send after waiting, so waiting "
                         "again would likely end the same way: narrow it instead.")
        else:
            parts.append("Pass --wait to sleep for that long and send it once more.")
    click.echo(" ".join(parts), err=True)
    return True
