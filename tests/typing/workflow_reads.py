"""Run with mypy --warn-unused-ignores on Python 3.13. What a read selects of an answer in a form of its own."""

from typing import Any, Literal, assert_type

from limacharlie.workflow.models import ExtensionInput, HttpGetInput
from workflow_reads_types import ProjectFlow


async def read(w: ProjectFlow, call: ExtensionInput, request: HttpGetInput) -> None:
    ticket = await w.read("ask", "ticket", args=call)
    # An answer can lack these. mypy lets a flow read them with [] too.
    assert_type(ticket["data"]["number"], Any)
    assert_type(ticket["data"]["owner"]["name"], Any)
    assert_type(ticket["omitted"], Literal["too_large", "too_deep", "inexact_number"])
    ticket["data"]["subject"]  # type: ignore[typeddict-item]
    ticket["status"]  # type: ignore[typeddict-item]

    verdict = await w.poll("wait", "verdict", args=request, until=lambda answer: answer["status"] == 200, every_s=30, timeout_s=600)
    assert_type(verdict["json"], Any)
    assert_type(verdict["status"], int)
