"""Run with mypy --warn-unused-ignores on Python 3.13."""

from typing import Any, assert_type

from limacharlie.workflow import Flow


async def ask(w: Flow, job: str) -> None:
    report = await w.poll(
        "report", "job", args={"id": job}, until=lambda answer: answer["state"] == "done", every_s=30, timeout_s=1800,
    )
    assert_type(report, Any)
    await w.poll("no_limit", "job", until=lambda answer: answer["ready"], every_s=30)  # type: ignore[call-arg]
    await w.poll("no_condition", "job", every_s=30, timeout_s=60)  # type: ignore[call-arg]
