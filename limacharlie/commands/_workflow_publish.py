"""What ``limacharlie workflow publish`` adds to ``Workflows.publish``: a count before, and a key that can be used again."""

from __future__ import annotations

from ..sdk._workflow_http import WorkflowsError
from ..workflow.contract import canonical, sha256

# How often one command goes past a build that the service itself lost, or an upload that has expired.
_TRIES = 6
_NOT_YOURS = "The build failed because of the service, and not because of your project."
# A build that was over before this many polls ended is one of an earlier command.
_OLD_POLLS = 1


def request_key(key: str, package_sha256: str, targets: tuple[str, ...], attempt: int = 0) -> str:
    """The idempotency key of the requests of one publication

    It is the same for the same project, recipients and ``--idempotency-key``, so a command that is repeated, or runs
    twice at once, publishes once. After a change of the project it is another one, so the same command works again.
    ``attempt`` counts the builds that the service lost.
    """
    return sha256(canonical(["lc.workflow.publish.v1", key, package_sha256, sorted(targets), attempt]))


def lost_by_the_service(build: dict) -> bool:
    """Whether a build failed for a reason that says nothing about the project"""
    if build.get("state") != "failed":
        return False
    return any(
        d["code"] in ("infrastructure", "queue_expired", "no_sandbox")
        # The tests of the project run in the slots. Before them the compiler ran out of time.
        or d["code"] == "timed_out" and not d.get("step_id", "").startswith("slot-")
        for d in build.get("diagnostics", [])
    )


def publish(service, directory, *, idempotency_key, package_sha256, targets, on_poll, **options):
    """Publish with a key of this content, past the builds of earlier commands that the service lost

    Returns the build, and what to do about one that failed.
    """
    build = {}
    for attempt in range(_TRIES):
        polls = 0

        def polled(receipt):
            nonlocal polls
            polls += 1
            if on_poll is not None:
                on_poll(receipt)

        try:
            build = service.publish(
                directory,
                idempotency_key=request_key(idempotency_key, package_sha256, targets, attempt),
                targets=list(targets) or None,
                on_poll=polled,
                **options,
            )
        except WorkflowsError as exc:
            # An upload is good for 15 minutes, and its key gives no other one.
            old = exc.reason_code == "STATE_CHANGED" and exc.field == "idempotency_key"
            if exc.error_code == "upload_expired":
                raise WorkflowsError(
                    exc.error_code, message="an upload is good for 15 minutes, which were not enough. Run the same command again"
                ) from None
            if not old or attempt == _TRIES - 1:
                if "idempotency key" in (exc.hint or ""):
                    # The SDK speaks of its own key, which this command makes anew when it has to.
                    exc.hint = "Run the same command again later."
                raise
            continue
        if not lost_by_the_service(build):
            return build, "Correct the project, then run the same command again."
        if polls > _OLD_POLLS:
            return build, f"{_NOT_YOURS} Run the same command again."
    return build, f"{_NOT_YOURS} It went that way {_TRIES} times: publish again with a new --idempotency-key."
