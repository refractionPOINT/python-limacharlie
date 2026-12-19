"""Replay SDK for LimaCharlie v2.

A replay answers HTTP 200 even when it does not cover its whole request. The
response's ``stats.stop_reason`` says why it stopped, and ``stats.results_partial``
is true when the results cover only part of the window.

One stop reason means the replay did not run at all: ``cooldown``. The API
answers that way, without scanning anything, when an identical rule over an
overlapping time range recently stopped on its time limit, because sending it
again would end the same way. The answer carries a ``Retry-After`` header and an
``error`` string with the server's advice. :meth:`Replay.run` copies the parsed
header into the returned dict as ``retry_after`` (whole seconds, or ``None``
when the header was absent or unreadable). Nothing in this module re-sends a
cooldown answer; a caller that does should wait at least ``retry_after``
seconds first, or change the request (fewer sensors, a time range that does not
overlap).

:meth:`Replay.run` never re-sends a request whose answer did not arrive: a
gateway timeout or a broken connection raises instead of starting the same
scan again while the first one may still be running.
"""

from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

from ..client import parse_retry_after

if TYPE_CHECKING:
    from .organization import Organization

#: ``stats.stop_reason`` of a replay the API declined to start. See the module
#: docstring.
STOP_REASON_COOLDOWN = "cooldown"

#: Key :meth:`Replay.run` adds to a cooldown answer: the ``Retry-After`` header
#: in whole seconds, or ``None`` when the server sent none that could be read.
RETRY_AFTER_KEY = "retry_after"


def is_cooldown(data: Any) -> bool:
    """Return whether a replay response is a cooldown answer.

    A cooldown answer means the replay was not started; its results are empty
    and say nothing about the rule.

    Args:
        data: A decoded replay response.

    Returns:
        bool: True when ``stats.stop_reason`` is ``cooldown``.
    """
    if not isinstance(data, dict):
        return False
    stats = data.get("stats")
    return isinstance(stats, dict) and stats.get("stop_reason") == STOP_REASON_COOLDOWN


def _annotate_cooldown(data: Any, headers: dict[str, str]) -> Any:
    """Add the parsed ``Retry-After`` to a cooldown answer, in place.

    A ``retry_after`` the body already carries is kept, so a future server
    field of that name is never overwritten.
    """
    if is_cooldown(data) and RETRY_AFTER_KEY not in data:
        data[RETRY_AFTER_KEY] = parse_retry_after(headers.get("retry-after"))
    return data


class Replay:
    """D&R rule replay against historical data."""

    def __init__(self, org: Organization) -> None:
        self._org = org
        self._replay_url: str | None = None

    def _get_replay_url(self) -> str:
        if self._replay_url is None:
            urls = self._org.get_urls()
            self._replay_url = urls.get("replay", "")
        return self._replay_url

    def run(self, rule_name: str | None = None, detect: dict[str, Any] | None = None,
            respond: list[dict[str, Any]] | None = None, start: int | None = None,
            end: int | None = None, sid: str | None = None, selector: str | None = None,
            stream: str | None = None, trace: bool = False, dry_run: bool = False,
            limit_events: int | None = None, limit_evals: int | None = None) -> dict[str, Any]:
        """Replay a rule against historical data.

        Args:
            rule_name: Existing rule name (OR provide detect/respond).
            detect: Detection component dict.
            respond: Response component list.
            start: Start time (unix seconds).
            end: End time (unix seconds).
            sid: Specific sensor ID.
            selector: Sensor selector expression.
            stream: Stream type.
            trace: Enable trace output.
            dry_run: Simulate without generating detections.
            limit_events: Max events to scan.
            limit_evals: Max evaluations.

        Returns:
            dict: Replay results. ``stats.stop_reason`` says why a replay
            stopped before covering the window. When it is ``cooldown``
            (see :func:`is_cooldown`) the replay was not started, and the
            dict also carries ``retry_after``: the seconds the server asked
            the caller to wait before sending it again, or ``None``.

        Raises:
            ApiError: On a non-200 answer, including a gateway timeout. The
                request is sent once: a gateway timeout is not re-sent,
                because the scan it started may still be running.
        """
        replay_url = self._get_replay_url()

        rule_source: dict[str, Any] = {}
        if rule_name:
            rule_source["rule_name"] = rule_name
        if detect is not None or respond is not None:
            rule_source["rule"] = {}
            if detect is not None:
                rule_source["rule"]["detect"] = detect
            if respond is not None:
                rule_source["rule"]["respond"] = respond

        sensor_events: dict[str, Any] = {}
        if start is not None:
            sensor_events["start_time"] = int(start)
        if end is not None:
            sensor_events["end_time"] = int(end)
        if sid:
            sensor_events["sid"] = str(sid)
        if selector:
            sensor_events["selector"] = selector

        req: dict[str, Any] = {
            "oid": self._org.oid,
            "rule_source": rule_source,
            "event_source": {
                "stream": stream or "event",
                "sensor_events": sensor_events,
            },
            "trace": trace,
            "is_dry_run": dry_run,
            "limit_event": limit_events or 0,
            "limit_eval": limit_evals or 0,
        }

        headers: dict[str, str] = {}
        data = self._org.client.request(
            "POST", "",
            alt_root=f"https://{replay_url}/",
            raw_body=json.dumps(req).encode(),
            content_type="application/json",
            # A replay over sensor data can run for minutes. A gateway timeout
            # does not stop it server side, so re-sending would start a second
            # identical scan of the same data.
            retry_gateway_timeout=False,
            response_headers=headers,
        )
        return _annotate_cooldown(data, headers)

    def scan_events(self, events: list[dict[str, Any]], rule_name: str | None = None,
                    namespace: str | None = None, rule_content: dict[str, Any] | None = None,
                    trace: bool = False, dry_run: bool = False, limit_events: int | None = None,
                    limit_evals: int | None = None, stream: str = "event") -> dict[str, Any]:
        """Test a rule against specific events.

        Args:
            events: List of event dicts to evaluate.
            rule_name: Existing rule name (OR provide rule_content).
            namespace: Rule namespace (if using rule_name).
            rule_content: Dict with 'detect' and 'respond' keys.
            trace: Enable trace output.
            dry_run: Simulate without generating detections.
            limit_events: Max events to scan.
            limit_evals: Max evaluations.
            stream: Data stream type (default 'event').

        Returns:
            dict: Evaluation results.
        """
        replay_url = self._get_replay_url()

        req: dict[str, Any] = {
            "oid": self._org.oid,
            "rule_source": {
                "rule_name": rule_name or "",
                "namespace": namespace or "",
                "rule": rule_content,
            },
            "event_source": {
                "stream": stream,
                "sensor_events": {},
                "events": events,
            },
            "trace": trace,
            "limit_event": limit_events or 0,
            "limit_eval": limit_evals or 0,
            "is_dry_run": dry_run,
        }

        return self._org.client.request(
            "POST", "",
            alt_root=f"https://{replay_url}/",
            raw_body=json.dumps(req).encode(),
            content_type="application/json",
        )

    def validate_rule(self, rule_content: dict[str, Any]) -> dict[str, Any]:
        """Validate that a D&R rule compiles properly.

        Sends a minimal event through the replay engine to check that
        the rule structure is valid without producing real detections.

        Args:
            rule_content: Dict with 'detect' and 'respond' keys.

        Returns:
            dict: Validation results (empty results means valid).
        """
        return self.scan_events(
            events=[{"event": {}, "routing": {}}],
            rule_content=rule_content,
            stream="event",
        )
