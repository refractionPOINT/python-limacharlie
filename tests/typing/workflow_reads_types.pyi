from typing import Any, Callable, Literal, Protocol, overload
from typing_extensions import NotRequired, TypedDict
from limacharlie.workflow import FlowControl as BaseFlow
from limacharlie.workflow import models as m
Inputs = TypedDict("Inputs", {'flag': bool})
Outputs = TypedDict("Outputs", {'flag': bool})
Config = TypedDict("Config", {})
config: Config
trigger: m.TriggerEnv
_Object8 = TypedDict("_Object8", {'name': NotRequired[Any]})
_Object7 = TypedDict("_Object7", {'number': NotRequired[Any], 'owner': NotRequired[_Object8]})
_Object6 = TypedDict("_Object6", {'data': NotRequired[_Object7], 'omitted': Literal['too_large', 'too_deep', 'inexact_number']})
_Object9 = TypedDict("_Object9", {'json': NotRequired[Any], 'status': int})
class ProjectFlow(BaseFlow, Protocol):
    @overload
    async def read(self, step: str, alias: Literal['ticket'], /, *, args: m.ExtensionInput, timeout_s: int = ..., retry: m.Retry = ...) -> _Object6: ...
    @overload
    async def read(self, step: str, alias: Literal['verdict'], /, *, args: m.HttpGetInput, timeout_s: int = ..., retry: m.Retry = ...) -> _Object9: ...
    @overload
    async def poll(self, step: str, alias: Literal['ticket'], /, *, args: m.ExtensionInput, until: Callable[[_Object6], bool], every_s: int, timeout_s: int) -> _Object6: ...
    @overload
    async def poll(self, step: str, alias: Literal['verdict'], /, *, args: m.HttpGetInput, until: Callable[[_Object9], bool], every_s: int, timeout_s: int) -> _Object9: ...
