"""Run with mypy --warn-unused-ignores on Python 3.13.

The expected errors must disappear only if the approval contract changes.
"""

from typing import assert_type

from limacharlie.workflow import FlowControl
from limacharlie.workflow.models import (
    MailDispatch,
    MailQuarantineInput,
    OktaDispatch,
    OktaSuspendInput,
    QuotaRaiseInput,
    QuotaRaiseResult,
    TicketReceipt,
    TicketSync,
)


async def review(
    w: FlowControl,
    quota: QuotaRaiseInput,
    mail: MailQuarantineInput,
    directory: OktaSuspendInput,
    ticket: TicketSync,
) -> None:
    quota_intent = w.intent(
        "plan_quota", "quota.sensor_raise@1", connection="quota", target="sensor_quota",
        args=quota, operation_key=quota["event_id"],
    )
    await w.effect("unapproved_quota", quota_intent)  # type: ignore[call-overload]
    quota_vote = await w.approval("review_quota", quota_intent, timeout_s=60)
    assert_type(await w.effect("send_quota", quota_intent, approval=quota_vote), QuotaRaiseResult)

    mail_intent = w.intent(
        "plan_mail", "mail.quarantine@1", connection="mail", target=mail["msg_uuid"],
        args=mail, operation_key=mail["event_id"],
    )
    await w.effect("unapproved_mail", mail_intent)  # type: ignore[call-overload]
    mail_vote = await w.approval("review_mail", mail_intent, timeout_s=60)
    assert_type(await w.effect("send_mail", mail_intent, approval=mail_vote), MailDispatch)

    directory_intent = w.intent(
        "plan_directory", "okta.suspend@1", connection="directory", target=directory["user_id"],
        args=directory, operation_key=directory["event_id"],
    )
    await w.effect("unapproved_directory", directory_intent)  # type: ignore[call-overload]
    directory_vote = await w.approval("review_directory", directory_intent, timeout_s=60)
    assert_type(await w.effect("send_directory", directory_intent, approval=directory_vote), OktaDispatch)

    ticket_intent = w.intent(
        "plan_ticket", "jira.sync@1", connection="ticket", target=ticket["link"]["issue_id"],
        args=ticket, operation_key=ticket["event_id"],
    )
    await w.effect("unapproved_ticket", ticket_intent)  # type: ignore[call-overload]
    ticket_vote = await w.approval("review_ticket", ticket_intent, timeout_s=60)
    assert_type(await w.effect("send_ticket", ticket_intent, approval=ticket_vote), TicketReceipt)
