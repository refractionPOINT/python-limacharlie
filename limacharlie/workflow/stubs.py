"""Generate data-only project hints. No project identifiers become Python source."""

from . import models
from .contract import loads, validate
from .generation import newest


_SCALARS = {
    "string": "str", "boolean": "bool", "integer": "int", "number": "float", "null": "None",
}


def _model_hint(schema, defs):
    """The hint of a whole member of an operation's result, from the contract"""
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        return f"m.{name}" if hasattr(models, name) else _model_hint(defs[name], defs)
    if not schema:
        return "Any"
    options = schema.get("enum", [schema["const"]] if "const" in schema else None)
    if options and all(type(v) in (int, str, bool) for v in options):
        return "Literal[" + ", ".join(map(repr, options)) + "]"
    kind = schema.get("type")
    if kind == "object" and "properties" not in schema:
        return "dict[str, Any]"
    if kind == "array":
        return "list[" + _model_hint(schema["items"], defs) + "]"
    if kind in _SCALARS:
        return _SCALARS[kind]
    raise ValueError("unsupported schema type")


class _Hint(str):
    """A type of the models module, made here. Text from a project is never one."""


def _resolved(schema, defs):
    while "$ref" in schema:
        schema = defs[schema["$ref"].split("/")[-1]]
    return schema


def _projection(operation, pointers, defs):
    # The broker returns the selected members, preserving their object paths.
    def obj():
        return {"type": "object", "additionalProperties": False, "properties": {}, "required": []}

    if operation["kind"] != "read" or not isinstance(pointers, list) or not pointers:
        raise ValueError("expected a projected read operation")
    result = obj()
    for pointer in pointers:
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            raise ValueError("invalid projection pointer")
        source, dest = {"$ref": operation["outputs"]}, result
        if any(pointer.startswith(f"{above}/") for above in pointers):
            dest = obj()  # The member that it is in has it, so this one is only checked.
        parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
        for i, field in enumerate(parts):
            shape = _resolved(source, defs)
            # What a service or an extension answers has a form of its own. The contract declares
            # nothing below that member ({}), and the answer can lack it.
            if shape and field not in shape.get("properties", {}):
                raise ValueError(f"unknown read projection {pointer!r}")
            source = shape["properties"][field] if shape else shape
            certain = _resolved(source, defs) or field in shape.get("required", ())
            if certain and field not in dest["required"]:
                dest["required"].append(field)
            if i == len(parts) - 1:
                dest["properties"][field] = _Hint(_model_hint(source, defs))
            else:
                dest = dest["properties"].setdefault(field, obj())
    return result


def generate(doc, files, generation=None):
    """Return a standalone .pyi with exact input, output, config and alias types

    ``generation`` is that of the project's lock. Default: the newest.
    """
    generation = generation or newest()
    out = [
        "from typing import Any, Callable, Literal, Protocol, overload",
        "from typing_extensions import NotRequired, TypedDict",
        "from limacharlie.workflow import FlowControl as BaseFlow",
        "from limacharlie.workflow import models as m",
    ]
    counter = 0

    def hint(schema, name=None, depth=0, opened=False):
        nonlocal counter
        if isinstance(schema, _Hint):
            return str(schema)
        counter += 1
        if counter > 32768 or depth > 32 or not isinstance(schema, dict):
            raise ValueError("invalid or oversized schema")
        kind = schema.get("type")
        if kind == "object" and opened and depth and schema.get("additionalProperties") is True:
            return "dict[str, Any]"  # What it declares may be missing in a type, and never what else it has.
        if kind == "object":
            name = name or f"_Object{counter}"
            props = schema.get("properties")
            if not isinstance(props, dict) or schema.get("additionalProperties") is not False:
                raise ValueError("expected closed object schema")
            fields = []
            for key, sub in props.items():
                value = hint(sub, depth=depth + 1, opened=opened)
                if key not in schema.get("required", ()):
                    value = f"NotRequired[{value}]"
                fields.append(f"{key!r}: {value}")
            out.append(f'{name} = TypedDict("{name}", {{' + ", ".join(fields) + "})")
            return name
        if kind == "array":
            value = "list[" + hint(schema.get("items"), depth=depth + 1, opened=opened) + "]"
        elif kind in _SCALARS:
            value = _SCALARS[kind]
            options = schema.get("enum")
            if options and all(type(v) in (int, str, bool) for v in options):
                value = "Literal[" + ", ".join(map(repr, options)) + "]"
        else:
            raise ValueError("unsupported schema type")
        if name:
            out.append(f"{name} = {value}")
            return name
        return value

    def schema(path):
        if path not in files:
            raise ValueError(f"workflow.toml names the schema {path!r}, which the project does not have")
        return loads(files[path])

    for key in ("inputs", "outputs", "config"):
        hint(schema(doc[key]), key.title())
    out.append("config: Config")
    out.append("trigger: m.TriggerEnv")
    methods, polls = [], []
    for method, section in [("activity", "activities"), ("read", "reads")]:
        aliases = doc.get(section, {})
        for alias, definition in aliases.items():
            validate("id", alias)
            if method == "activity":
                inputs = hint(schema(definition["inputs"]), opened=True)
                returns = hint(schema(definition["outputs"]))
                params = f"inputs: {inputs}, /, *"
            else:
                operation = generation.catalog["operations"][definition["operation"]]
                params = f"/, *, args: m.{operation['inputs']}"
                returns = hint(_projection(operation, definition["projection"], generation.defs))
            if len(aliases) > 1:
                methods.append("    @overload")
            methods.append(
                f"    async def {method}(self, step: str, alias: Literal[{alias!r}], {params}, "
                f"timeout_s: int = ..., retry: m.Retry = ...) -> {returns}: ..."
            )
            if method == "read":
                if len(aliases) > 1:
                    polls.append("    @overload")
                polls.append(
                    f"    async def poll(self, step: str, alias: Literal[{alias!r}], {params}, "
                    f"until: Callable[[{returns}], bool], every_s: int, timeout_s: int) -> {returns}: ..."
                )
    asks = doc.get("asks", {})
    for alias, definition in asks.items():
        validate("id", alias)
        if len(asks) > 1:
            polls.append("    @overload")
        polls.append(
            f"    async def ask(self, step: str, alias: Literal[{alias!r}], /, data: dict[str, Any], *, "
            f"timeout_s: int = ..., retry: m.Retry = ...) -> {hint(schema(definition['answer']))}: ..."
        )
    if methods or polls:
        out.extend(["class ProjectFlow(BaseFlow, Protocol):", *methods, *polls])
    else:
        out.append("ProjectFlow = BaseFlow")
    return "\n".join(out) + "\n"
