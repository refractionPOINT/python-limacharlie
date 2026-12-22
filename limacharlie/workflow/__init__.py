"""Author statically lowered Workflows. These interfaces never execute a plan."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Generic, Literal, Protocol, TYPE_CHECKING, TypeVar, overload

from typing_extensions import NotRequired, TypedDict

from .models import (
    AdapterInput,
    CaseInput,
    CaseLinkInput,
    CaseNoteInput,
    CaseUpdateInput,
    MailDispatch,
    MailQuarantineInput,
    NotifyInput,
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
    TicketReceipt,
    TicketSync,
    TriggerEnv,
)

__all__ = [
    "workflow", "Flow", "FlowControl", "ActivityContext", "WorkflowProject", "Toolchain",
    "package_sha256", "profile_sha256", "ReadRetry", "Retry", "TableKey", "TableRecord",
    "RecordOp", "RecordChanges", "TriggerEnv",
]

# ``trigger`` is a reserved name in a flow, next to the input parameter and
# ``config``: ``trigger["kind"]``, ``trigger.get("source_oid")``,
# ``trigger.get("key")`` and ``trigger.get("rule")`` describe how this run
# started. Read it with literal keys only. Project stubs declare it as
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


class ActivityContext(Protocol):
    """Describe the broker context passed to an isolated activity"""

    def read(self, alias: str, args: dict[str, Any], *, key: str) -> Any:
        """Read a declared projection under a stable logical key"""
        ...

    def log(self, level: str, message: str, fields: dict[str, Any]) -> None:
        """Emit a private diagnostic subject to the release capture policy"""
        ...


class Intent:
    """Represent a proposed effect without authorizing it"""


class Approval:
    """Represent a decision bound to a specific intent"""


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

    def branch(self, step: str, condition: bool, /) -> bool: ...
    def value(self, step: str, /, value: T) -> T: ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.create@1"],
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
        operation: Literal["adapter.disable@1", "adapter.enable@1"],
        *,
        connection: str,
        target: str,
        args: AdapterInput,
        operation_key: str,
    ) -> Intent: ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.update@1"],
        *,
        connection: str,
        target: int,
        args: CaseUpdateInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number"""
        ...
    @overload
    def intent(
        self,
        step: str,
        /,
        operation: Literal["cases.note@1"],
        *,
        connection: str,
        target: int,
        args: CaseNoteInput,
        operation_key: str,
    ) -> Intent:
        """Target is args.case_number. A public note needs an approval"""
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
    # The four overloads below are approval-gated. Their target and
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
        operation: Literal["mail.quarantine@1"],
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
        self, step: str, /, intent: Intent | Reviewed[Any], *, timeout_s: int, quorum: int = ...
    ) -> Approval: ...
    @overload
    async def effect(
        self, step: str, /, intent: Reviewed[T], *, approval: Approval, timeout_s: int = 10
    ) -> T: ...
    @overload
    async def effect(
        self, step: str, /, intent: Intent, *, approval: Approval = ..., timeout_s: int = 10
    ) -> Any: ...
    async def signal(self, step: str, /, name: str, *, timeout_s: int) -> Any: ...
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
        """Run an isolated activity.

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
