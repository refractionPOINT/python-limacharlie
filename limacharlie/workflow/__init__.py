"""Author statically lowered Workflows. These interfaces never execute a plan."""

from __future__ import annotations

from random import Random
from typing import Any, Awaitable, Callable, Generic, Literal, Protocol, TYPE_CHECKING, TypeVar, overload

from typing_extensions import NotRequired, TypedDict

from .models import (
    AdapterInput,
    AdapterRestartResult,
    AdapterResult,
    AdapterSwitchInput,
    CaseCreateResult,
    CaseEntityInput,
    CaseEntityResult,
    CaseInput,
    CaseLinkInput,
    CaseLinkResult,
    CaseMergeInput2,
    CaseMergeResult,
    CaseNoteInput,
    CaseNoteResult,
    CaseUpdateInput2,
    CaseUpdateResult,
    ClaimResult,
    ExtensionInput,
    ExtensionResponse,
    HttpResponse,
    HttpSendInput,
    MailCopiesDispatch,
    MailCopiesQuarantineInput,
    MailDispatch,
    MailQuarantineInput,
    NotifyFleetInput,
    NotifyInput,
    NotifyMessageInput,
    NotifyResult,
    OktaDispatch,
    OktaSuspendInput,
    QuotaRaiseInput,
    QuotaRaiseResult,
    RecordChanges,
    RecordOp,
    Retry,
    SensorIsolation,
    SensorRef,
    SensorTagInput,
    SensorTags,
    TicketReceipt,
    TicketSync,
    TriggerEnv,
)

__all__ = [
    "workflow", "Flow", "FlowControl", "ActivityContext", "WorkflowProject", "Toolchain",
    "package_sha256", "profile_sha256", "ReadRetry", "Retry", "TableKey", "TableRecord",
    "RecordOp", "RecordChanges", "TriggerEnv", "Denied", "NoAnswer", "Failed", "ClaimResult", "HttpResponse",
    "ExtensionResponse", "Answer",
]

# ``trigger`` is a reserved name in a flow, next to the input parameter and
# ``config``: ``trigger["kind"]``, ``trigger.get("source_oid")``,
# ``trigger.get("key")`` and ``trigger.get("rule")`` describe how this run
# started, and ``trigger["late_ms"]`` how late: 0 when on time. Read it with literal keys only. Project stubs declare it as
# ``trigger: m.TriggerEnv``.


class ReadRetry(TypedDict):
    """Retry a lost read: ``min(60, backoff_s * 2**(n-1))`` seconds before try n+1.

    Reads have no ``on``: only a step the platform lost is retried.
    """

    max_attempts: int
    backoff_s: int


class TableKey(TypedDict):
    """Name one record of a table alias bound by the policy grant"""

    table: str
    key: str


class TableRecord(TypedDict):
    """One record as read: when no live record exists, value is ``{}`` and etag is absent"""

    table: str
    key: str
    value: dict[str, Any]
    etag: NotRequired[str]
    expires_at_ms: NotRequired[int]


if TYPE_CHECKING:
    from .project import WorkflowProject
    from .source import package_sha256, profile_sha256
    from .toolchain import Toolchain

T = TypeVar("T")
U = TypeVar("U")
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def workflow(fn: F) -> F:
    """Mark an async orchestration entry for static lowering"""
    return fn


class Denied(Exception):
    """A person denied the approval in the ``try:`` of a flow.

    A flow catches it around one awaited ``w.approval``::

        try:
            ok = await w.approval("ask", plan, timeout_s=3600)
        except Denied as denial:
            return {"result": "denied", "by": denial["denied_by"]}
        except NoAnswer:
            return {"result": "nobody answered"}

    The handler is a path of the compiled plan: nothing is raised, and the
    name ``ok`` has no value in it. After the ``try``, ``ok`` has a value only
    when every handler returns. Without a handler a denial ends the run as
    ``blocked``. The action that a person denied cannot be asked for or sent
    again in the same run.
    """

    denied_by: str
    """Who denied: ``user:<user ID>`` or ``apikey:<key ID>``, never an email address"""
    approved_by: list[str]
    """Who had approved before the denial, in the order of their votes. Often nobody"""

    @overload
    def __getitem__(self, field: Literal["denied_by"], /) -> str: ...
    @overload
    def __getitem__(self, field: Literal["approved_by"], /) -> list[str]: ...
    def __getitem__(self, field: str, /) -> Any:
        raise NotImplementedError("a flow is compiled, not run")


class NoAnswer(Exception):
    """Time ran out for the step in the ``try:`` of a flow.

    A flow catches it, as it does :class:`Denied`, around one awaited
    ``w.approval``, ``w.signal``, ``w.collect``, ``w.subflow``, ``w.read``, ``w.ask``
    or a ``w.effect`` with a callback. For a read or a question it also means that
    it was still lost after its retries, but not that the destination refused it.
    Without a handler the run ends as ``timed_out``. Nobody answered, so the handler
    has nothing to read: it takes no ``as``.
    """


class Failed(Exception):
    """The step in the ``try:`` of a flow is over and did not work, after its retries.

    A flow catches it around one awaited ``w.activity``, ``w.read``, ``w.ask``, ``w.effect``,
    ``w.map``, ``w.group``, ``w.join``, ``w.subflow``, ``w.reference``,
    ``w.flags`` or table step::

        try:
            await w.effect("open_ticket", "http.send@1", connection="tickets", target=event["host"], args=ticket)
        except Failed as failure:
            await w.effect("tell_soc", "notify.person@2", connection="feedback", target="soc", args=message)
            raise

    The handler is a path of the compiled plan: nothing is raised. A bare
    ``raise`` as its last statement ends the run as ``failed``, with the step and
    the reason of the failure. Without it the run goes on.

    It never catches an outcome that is not known (a service that times out or
    answers 500 to an ``http.send@1`` may have done what was asked), nor a denial,
    a cancel, the deadline of the run, a permission that was taken away or a
    limit of the policy. Around a read without ``except NoAnswer`` it also catches
    a read that got no answer.
    """

    step: str
    """The ID of the step that failed"""
    reason: str
    """A code, such as ``sensor_not_found`` or ``http_refused``"""
    status: int
    """The HTTP status, or 0 when there was no HTTP answer"""
    detail: str
    """One sentence for people. It has no text of a service or of the data"""
    attempts: int
    """How often the step was tried"""

    @overload
    def get(self, field: Literal["response"], default: dict[str, Any], /) -> dict[str, Any]: ...
    @overload
    def get(self, field: Literal["merged_into"], default: int, /) -> int: ...
    def get(self, field: str, default: Any, /) -> Any:
        """Read a field that not every failure has.

        ``response`` is what the service answered (``http_refused``) or
        ``{"message": ...}``, the extension's own words (``extension_refused``), and
        ``merged_into`` the surviving case (``case_merged`` only).
        """
        raise NotImplementedError("a flow is compiled, not run")


class ActivityContext(Protocol):
    """Describe the broker context passed to an isolated activity.

    The activity's code can read the files of its package. It cannot open a file
    to write, also not in ``/tmp``: that raises ``PermissionError``.
    """

    clock: int
    """When the step became ready, in ms since 1970. Use it instead of ``time``: a replay gets the same"""
    random: Random
    """Random numbers with a seed of the step's own. A retry and a replay draw the same"""

    def utc(self, ms: int | None = None) -> str:
        """The run's clock as ``2026-12-30T05:40:12Z``, or another moment in ms since 1970"""
        ...

    def printable(self, text: str, max_bytes: int | None = None, *, quote: bool = False) -> str:
        """Text of others for people to read: each character that nobody sees or that turns the text around becomes a space.

        It removes characters, nothing more: **Markdown and links in the text still work** where the
        result is shown. The result is one line, or with ``quote`` every line behind ``> ``. A
        result of more than ``max_bytes`` UTF-8 bytes (a whole number, at least 16) is cut to
        that and ends in ``(cut)``.
        """
        ...

    def read(self, alias: str, args: dict[str, Any], *, key: str) -> Any:
        """Read a declared projection under a stable logical key"""
        ...

    def log(self, level: str, message: str, fields: dict[str, Any]) -> None:
        """Emit a private diagnostic subject to the release capture policy"""
        ...


class Intent:
    """Represent a proposed effect without authorizing it"""


class Approval:
    """Represent a decision bound to a specific intent.

    Pass it to ``w.effect(..., approval=ok)`` as it is: the names in it are for the
    flow to read, and nothing that the flow makes itself is an approval.
    """

    approved_by: list[str]
    """All who approved, in the order of their votes: ``user:<user ID>`` or ``apikey:<key ID>``, never an email address"""

    def __getitem__(self, field: Literal["approved_by"], /) -> list[str]:
        raise NotImplementedError("a flow is compiled, not run")


class Answer(TypedDict):
    """What ``w.signal`` gives: the value that was sent, and who sent it"""

    value: Any
    """What was sent. It has no form: whoever answers can send any JSON value"""
    answered_by: str | None
    """``user:<user ID>`` or ``apikey:<key ID>``, never an email address. None when the workflow's webhook sent it"""


Result = TypeVar("Result", covariant=True)


class Reviewed(Generic[Result]):
    """Represent a proposed effect that the compiler only submits with an approval"""


class Handle(Generic[Result]):
    """Represent a child whose result must be joined"""


class FlowControl(Protocol):
    """Describe the static syntax accepted by the pinned orchestration compiler"""

    @property
    def run_id(self) -> str:
        """The ID of this run, to name it in what the flow writes"""
        ...

    @property
    def org(self) -> str:
        """The ID of the organization that this run is in"""
        ...

    def branch(self, step: str, condition: bool, /) -> bool:
        """Choose a side: ``if w.branch("step", condition): ... else: ...``.

        A side may return, which ends the function there. A name that both
        sides assign, or that the only side which goes on assigns, has a value
        after the ``if``.
        """
        ...
    def value(self, step: str, /, value: T) -> T: ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.create@2"],
        *,
        connection: str,
        target: Any,
        args: CaseInput,
        operation_key: str,
        precondition: Any = ...,
        restore: Any = ...,
        callback: Any = ...,
    ) -> Intent: ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["adapter.disable@3", "adapter.enable@3"],
        *,
        connection: str,
        target: str,
        args: AdapterSwitchInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.name. ``expected_version`` is the ``version`` that ``adapter.get@1`` read"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["adapter.restart@1"],
        *,
        connection: str,
        target: str,
        args: AdapterInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.name. A few events may arrive twice. It never enables or disables the adapter"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["extension.request@1"],
        *,
        connection: str,
        target: str,
        args: ExtensionInput,
        operation_key: str,
    ) -> Intent:
        """Call an action of an extension, once. The policy lists it in extensions.

        ``extension`` and ``action`` are literals, and ``data`` has the parameters
        of the action. The extension acts with its own key. Give the step time:
        ``timeout_s=160``.
        """
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["http.send@1"],
        *,
        connection: str,
        target: str,
        args: HttpSendInput,
        operation_key: str,
    ) -> Intent:
        """Call a host that the policy lists in http_hosts.

        ``method``, ``path`` and the names of ``headers`` and ``query`` are
        literals. ``params`` fills the ``{name}`` parts of ``path``. The body is
        ``json`` or ``text``. The step's value is an :class:`HttpResponse`.
        """
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.update@2"],
        *,
        connection: str,
        target: int,
        args: CaseUpdateInput2,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number. Tags and assignees are counted in characters, not in bytes"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.note@2"],
        *,
        connection: str,
        target: int,
        args: CaseNoteInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number. A public note needs an approval. A merged case is refused"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.link@1"],
        *,
        connection: str,
        target: int,
        args: CaseLinkInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["notify.person@1"],
        *,
        connection: str,
        target: str,
        args: NotifyInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.channel"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["notify.person@2"],
        *,
        connection: str,
        target: str,
        args: NotifyMessageInput,
        operation_key: str,
    ) -> Intent:
        """Send args.text, your own words, to a channel that sets allow_workflow_text. Target is args.channel"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["notify.fleet@1"],
        *,
        connection: str,
        target: str,
        args: NotifyFleetInput,
        operation_key: str,
    ) -> Intent:
        """Say that a workflow needs attention in one or more organizations, in fixed words. Target is args.channel"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.add_entity@1"],
        *,
        connection: str,
        target: int,
        args: CaseEntityInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number. An entity that the case has stays as it is: ``changed`` is False"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.merge@2"],
        *,
        connection: str,
        target: int,
        args: CaseMergeInput2,
        operation_key: str,
    ) -> Reviewed[CaseMergeResult]:
        """Merge the cases in sources into args.case_number, which is the target. Needs an approval, and cannot be undone.

        Each ``expected_last_updated_at`` is the ``last_updated_at`` that ``cases.get@1`` read.
        """
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["sensor.rejoin@1"],
        *,
        connection: str,
        target: str,
        args: SensorRef,
        operation_key: str,
    ) -> Intent:
        """Target is args.sid"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["sensor.tag@1"],
        *,
        connection: str,
        target: str,
        args: SensorTagInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.sid. A tag that starts with acl: or lc: needs an approval"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["sensor.isolate@1"],
        *,
        connection: str,
        target: str,
        args: SensorRef,
        operation_key: str,
    ) -> Reviewed[SensorIsolation]:
        """Target is args.sid. Needs an approval"""
        ...
    # The five overloads below are approval-gated. Their target and
    # operation_key must equal the stated args fields, or the adapter refuses.
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["quota.sensor_raise@1"],
        *,
        connection: str,
        target: Literal["sensor_quota"],
        args: QuotaRaiseInput,
        operation_key: str,
    ) -> Reviewed[QuotaRaiseResult]:
        """Raise to args.desired; operation_key equals args.event_id"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["mail.quarantine@2"],
        *,
        connection: str,
        target: str,
        args: MailQuarantineInput,
        operation_key: str,
    ) -> Reviewed[MailDispatch]:
        """Target is args.msg_uuid; operation_key equals args.event_id"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["mail.quarantine_copies@2"],
        *,
        connection: str,
        target: str,
        args: MailCopiesQuarantineInput,
        operation_key: str,
    ) -> Reviewed[MailCopiesDispatch]:
        """Quarantine copies as ``mail.copies@1`` listed them. Target is args.group_id; operation_key equals args.event_id"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["okta.suspend@1"],
        *,
        connection: str,
        target: str,
        args: OktaSuspendInput,
        operation_key: str,
    ) -> Reviewed[OktaDispatch]:
        """Target is args.user_id; operation_key equals args.event_id"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["jira.sync@1"],
        *,
        connection: str,
        target: str,
        args: TicketSync,
        operation_key: str,
    ) -> Reviewed[TicketReceipt]:
        """Target is args.link.issue_id; operation_key equals args.event_id"""
        ...
    async def approval(
        self,
        step: str,
        /,
        intent: Intent | Reviewed[Any],
        *,
        timeout_s: int,
        quorum: int = ...,
        reason: str = ...,
        facts: dict[str, Any] = ...,
    ) -> Approval:
        """Ask a person. Catch :class:`Denied` and :class:`NoAnswer` to go on without a yes.

        ``ok["approved_by"]`` lists who approved.

        ``reason`` tells the person why the run asks. It is fixed text, and each
        ``{name}`` in it is the place of the fact of that name::

            ok = await w.approval("ask", plan, timeout_s=3600,
                                  reason="Isolate {host}: {count} files were renamed in a minute.",
                                  facts={"host": event.host, "count": judged.count})

        A fact is a text, a number or a boolean, cut at 100 bytes and shown as a
        value, so data cannot rewrite the sentence. At most 300 bytes and 8 facts.
        Write ``{{`` and ``}}`` for braces.
        """
        ...
    @overload
    async def effect(
        self, step: str, /, intent: Reviewed[T], *, approval: Approval, timeout_s: int = 10
    ) -> T:
        """Send a plan of ``w.intent`` that a person approved.

        An action that nobody approves needs no plan. One call says it all::

            opened = await w.effect(
                "open_case",
                "cases.create@2",
                connection="cases",
                target=event["host"],
                args={"severity": "high", "summary": event["title"]},
                operation_key=event["alert_id"],
                timeout_s=30,
            )

        Without ``operation_key`` the action is done once per run: a workflow that
        starts twice for the same alert acts twice.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        intent: Intent,
        *,
        approval: Approval = ...,
        projection: list[str] = ...,
        timeout_s: int = 10,
    ) -> Any:
        """Send a plan of ``w.intent`` that a person approved, or that something else uses too.

        ``projection=["/json/id", "/status"]`` is for ``http.send@1``: the flow gets
        only these members of the answer. Read one that may be missing with ``.get``.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.create@2"],
        *,
        connection: str,
        target: Any,
        args: CaseInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> CaseCreateResult:
        """Open a case"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.create@2"],
        *,
        connection: str,
        target: Any,
        args: CaseInput,
        operation_key: str = ...,
        callback: Any,
        timeout_s: int = 10,
    ) -> Any:
        """Open a case and wait for what the callback brings, which is the step's value"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["adapter.disable@3", "adapter.enable@3"],
        *,
        connection: str,
        target: str,
        args: AdapterSwitchInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> AdapterResult:
        """Target is args.name. ``expected_version`` is the ``version`` that ``adapter.get@1`` read"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["adapter.restart@1"],
        *,
        connection: str,
        target: str,
        args: AdapterInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> AdapterRestartResult:
        """Target is args.name. A few events may arrive twice. It never enables or disables the adapter"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["extension.request@1"],
        *,
        connection: str,
        target: str,
        args: ExtensionInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> ExtensionResponse:
        """Call an action of an extension, once. The policy lists it in extensions.

        ``extension`` and ``action`` are literals, and ``data`` has the parameters
        of the action. The extension acts with its own key. Give the step time:
        ``timeout_s=160``. Read ``data`` with ``.get``: its form is the
        extension's own.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["extension.request@1"],
        *,
        connection: str,
        target: str,
        args: ExtensionInput,
        operation_key: str = ...,
        projection: list[str],
        timeout_s: int = 10,
    ) -> Any:
        """Get only these members of the answer, such as ``["/data/number"]``.

        Read one that may be missing with ``.get``.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["http.send@1"],
        *,
        connection: str,
        target: str,
        args: HttpSendInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> HttpResponse:
        """Call a host that the policy lists in http_hosts.

        ``method``, ``path`` and the names of ``headers`` and ``query`` are
        literals. ``params`` fills the ``{name}`` parts of ``path``. The body is
        ``json`` or ``text``. The step's value is an :class:`HttpResponse`.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["http.send@1"],
        *,
        connection: str,
        target: str,
        args: HttpSendInput,
        operation_key: str = ...,
        projection: list[str],
        timeout_s: int = 10,
    ) -> Any:
        """Get only these members of the answer, such as ``["/json/id", "/status"]``.

        Read one that may be missing with ``.get``.
        """
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.update@2"],
        *,
        connection: str,
        target: int,
        args: CaseUpdateInput2,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> CaseUpdateResult:
        """Target is args.case_number. Tags and assignees are counted in characters, not in bytes"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.note@2"],
        *,
        connection: str,
        target: int,
        args: CaseNoteInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> CaseNoteResult:
        """Target is args.case_number. A public note needs an approval. A merged case is refused"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.link@1"],
        *,
        connection: str,
        target: int,
        args: CaseLinkInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> CaseLinkResult:
        """Target is args.case_number"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["notify.person@1"],
        *,
        connection: str,
        target: str,
        args: NotifyInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> NotifyResult:
        """Target is args.channel"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["notify.person@2"],
        *,
        connection: str,
        target: str,
        args: NotifyMessageInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> NotifyResult:
        """Send args.text, your own words, to a channel that sets allow_workflow_text. Target is args.channel"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["notify.fleet@1"],
        *,
        connection: str,
        target: str,
        args: NotifyFleetInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> NotifyResult:
        """Say that a workflow needs attention in one or more organizations, in fixed words. Target is args.channel"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["cases.add_entity@1"],
        *,
        connection: str,
        target: int,
        args: CaseEntityInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> CaseEntityResult:
        """Target is args.case_number. An entity that the case has stays as it is: ``changed`` is False"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["sensor.rejoin@1"],
        *,
        connection: str,
        target: str,
        args: SensorRef,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> SensorIsolation:
        """Target is args.sid"""
        ...
    @overload
    async def effect(
        self,
        step: str,
        /,
        operation: Literal["sensor.tag@1"],
        *,
        connection: str,
        target: str,
        args: SensorTagInput,
        operation_key: str = ...,
        timeout_s: int = 10,
    ) -> SensorTags:
        """Target is args.sid. A tag that starts with acl: or lc: needs an approval"""
        ...
    async def signal(self, step: str, /, name: str, *, timeout_s: int) -> Answer:
        """Wait for a value sent to this run under ``name``.

        ``answer["value"]`` is what was sent, and ``answer["answered_by"]`` who sent it.

        A value that came before the step waited was kept, and the step takes
        the oldest one of its name. Catch :class:`NoAnswer` to go on when none comes.
        """
        ...
    async def reference(self, step: str, kind: str, value: str, /) -> None:
        """Bind an outside name, such as a ticket number, to this run.

        An answer sent to the workflow with the same ``kind`` and ``value`` then
        reaches the next ``w.signal`` of its name here, or in the ``w.map`` item
        that bound it, without knowing the run ID::

            await w.reference("link_ticket", "ticket", ticket["key"])
            reply = await w.signal("wait_for_ticket", "ticket_update", timeout_s=28800)

        ``kind`` is a literal of 1 to 64 lowercase letters, digits, ``_`` and
        ``-``. ``value`` is a text of 1 to 256 bytes with no control character. The
        step fails with ``reference_in_use`` while another live run holds the
        same name. A run holds at most 32, until it ends.
        """
        ...
    async def claim(self, step: str, /, *, key: str) -> ClaimResult:
        """Own ``key``, or hand this run's input to the run that owns it.

        ``joined`` is False when this run now owns the key: inputs of later runs
        that claim it queue up for ``w.collect``. It is True when another live run
        owns it: that run, named by ``run_id``, got this run's input, and this
        one has nothing more to do::

            group = await w.claim("same_user", key=who["user_key"])
            if w.branch("already_handled", group["joined"]):
                return {"result": "joined", "run": group["run_id"]}
            await w.sleep("gather", seconds=120)
            more = await w.collect("take_all", max_items=200, timeout_s=60)

        ``key`` is a text of 1 to 256 bytes with no control character. A run owns
        one key at a time, until a ``w.collect`` that releases it or its end.
        """
        ...
    async def sleep(self, step: str, /, *, seconds: int) -> None:
        """Wait 1 to 2,592,000 seconds (30 days), within the time that the run may take.

        A run ends after 24 hours unless the policy's ``limits.run_seconds`` allows more.
        """
        ...
    async def sleep_until(self, step: str, /, at_ms: int, *, timeout_s: int) -> None: ...
    async def spawn(
        self, step: str, /, *, fn: Callable[[Flow, T], Awaitable[U]], inputs: T, timeout_s: int
    ) -> Handle[U]: ...
    async def group(
        self, step: str, /, *, fn: Callable[[Flow, T], Awaitable[U]], inputs: T, timeout_s: int
    ) -> U: ...
    async def map(
        self,
        step: str,
        /,
        *,
        fn: Callable[[Flow, T], Awaitable[U]],
        items: list[T],
        key_pointer: str,
        concurrency: int,
        mode: Literal["all", "settled", "quorum"],
        timeout_s: int,
        quorum: int = ...,
    ) -> Any: ...
    async def join(self, step: str, /, group: Handle[T], *, timeout_s: int) -> T: ...
    async def subflow(self, step: str, /, child: str, *, inputs: Any, timeout_s: int) -> Any: ...
    def on_cancel(self, step: str, /, intent: Intent) -> None: ...
    async def restore(self, step: str, /, intent: Intent, *, timeout_s: int) -> Any: ...
    async def collect(
        self,
        step: str,
        /,
        *,
        max_items: int,
        timeout_s: int,
        max_bytes: int = ...,
        until_ms: int | None = None,
        release: bool = True,
    ) -> list[Any]:
        """Drain the key queue of a keyed run, in arrival order.

        Without ``until_ms`` it returns what is queued now (the usual call
        after a delayed start). With ``until_ms`` it waits until
        ``max_items`` (at most 256) are queued, ``until_ms`` passes or a
        flush event arrives, bounded by ``timeout_s``. ``max_bytes`` caps the
        batch (at most 512 KiB). With ``release=True`` the run stops owning
        its key when the step completes: later events start a successor run.
        An unkeyed run gets ``[]``.
        """
        ...
    async def table_read(
        self, step: str, /, *, keys: list[TableKey], timeout_s: int = ...
    ) -> list[TableRecord]:
        """Read up to 32 records live, in key order. The values read are recorded for replay."""
        ...
    async def table_get(
        self, step: str, /, table: str, key: str, *, timeout_s: int = ...
    ) -> TableRecord:
        """Read one record live. ``value`` is ``{}`` when the record does not exist."""
        ...
    async def table_write(
        self, step: str, /, *, ops: list[RecordOp], timeout_s: int = ...
    ) -> RecordChanges:
        """Apply up to 32 ops atomically with the step itself (exactly once).

        Ops are ``put``, ``merge`` (upsert), ``incr`` (number column) and
        ``delete``, each with an optional ``if_etag`` or ``if_absent``. A failed
        precondition writes nothing and returns ``ok`` false with
        ``conflicts``; branch on it. Schema errors fail the step.
        """
        ...
    async def flags(
        self, step: str, /, *, table: str, key: str = "flags", timeout_s: int = ...
    ) -> dict[str, Any]:
        """Read one table record as live flags: its value, or ``{}`` when absent.

        A flag flip is a records write, not a release. Each call reads live and
        the value is recorded for replay; read once to pin a run to one value.
        """
        ...


class Flow(FlowControl, Protocol):
    """Type a project before generating project-specific alias hints"""

    async def read(
        self,
        step: str,
        alias: str,
        /,
        *,
        args: dict[str, Any] | None = None,
        timeout_s: int = 10,
        retry: ReadRetry | None = None,
        **fields: Any,
    ) -> Any: ...
    async def poll(
        self,
        step: str,
        alias: str,
        /,
        *,
        args: dict[str, Any] | None = None,
        until: Callable[[Any], bool],
        every_s: int,
        timeout_s: int,
    ) -> Any:
        """Ask a declared read again until an answer is ready, and return that answer.

        ``until=lambda answer: answer["json"]["state"] == "done"`` is a condition
        as in a flow, and never runs as code. ``every_s`` is 5 to 86400 seconds
        from an answer to the next check, and ``timeout_s`` is for all checks
        together, at most 1000. When it passes, ``except NoAnswer`` takes over.
        """
        ...
    async def ask(
        self,
        step: str,
        alias: str,
        /,
        data: dict[str, Any],
        *,
        timeout_s: int = 60,
        retry: ReadRetry | None = None,
    ) -> Any:
        """Ask an AI agent of the organization one question, and get an answer in a fixed form.

        ``[asks.ALIAS]`` in workflow.toml names the agent, the file with the
        instructions, the schema of the answer and its largest size. ``data`` is
        what the AI looks at, at most 64 KiB. Put what changes from run to run
        there, never in the instructions::

            judged = await w.ask("judge", "verdict", data={"command": event.command_line})
            if w.branch("is_bad", judged.verdict == "malicious"):

        Keep in mind that the answer is only an opinion, and that text in ``data``
        can try to steer it: use ``w.approval`` before an action that matters. Catch
        :class:`Failed` and :class:`NoAnswer` to go on without an answer.
        """
        ...
    async def activity(
        self,
        step: str,
        alias: str,
        inputs: Any = ...,
        /,
        *,
        timeout_s: int = ...,
        retry: Retry | None = None,
        **fields: Any,
    ) -> Any:
        """Run an isolated activity. Its code cannot write files, also not in ``/tmp``.

        ``retry={"max_attempts": N, "backoff_s": B, "on": ["lost", "exception"]}``
        also re-runs the activity with the same input when its code raises.
        Without ``on`` only steps the platform lost are retried.
        """
        ...


def __getattr__(name: str) -> Any:
    if name in {"package_sha256", "profile_sha256"}:
        from . import source

        return getattr(source, name)
    if name == "WorkflowProject":
        from .project import WorkflowProject

        return WorkflowProject
    if name == "Toolchain":
        from .toolchain import Toolchain

        return Toolchain
    raise AttributeError(name)
