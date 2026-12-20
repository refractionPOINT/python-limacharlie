"""Author statically lowered Workflows. These interfaces never execute a plan."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Generic, Literal, Protocol, TYPE_CHECKING, TypeVar, overload

from .models import (
    AdapterInput,
    CaseInput,
    MailDispatch,
    MailQuarantineInput,
    OktaDispatch,
    OktaSuspendInput,
    QuotaRaiseInput,
    QuotaRaiseResult,
    Retry,
    TicketReceipt,
    TicketSync,
)

__all__ = [
    "workflow", "Flow", "FlowControl", "ActivityContext", "WorkflowProject", "Toolchain",
    "package_sha256", "profile_sha256",
]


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
        retry: Retry | None = None,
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
    ) -> Any: ...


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
