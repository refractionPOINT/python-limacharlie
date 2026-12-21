"""Generate data-only project hints. No project identifiers become Python source."""

from .contract import CATALOG, DEFS, loads, validate


def _projection(operation, pointers):
    # The broker returns selected leaves, preserving their object paths.
    def obj():
        return {"type": "object", "additionalProperties": False, "properties": {}, "required": []}

    if operation["kind"] != "read" or not isinstance(pointers, list) or not pointers:
        raise ValueError("expected a projected read operation")
    result = obj()
    for pointer in pointers:
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            raise ValueError("invalid projection pointer")
        source, dest = DEFS[operation["outputs"]], result
        parts = pointer[1:].split("/")
        for i, field in enumerate(parts):
            source = source.get("properties", {}).get(field, {})
            if "$ref" in source:
                source = DEFS[source["$ref"].split("/")[-1]]
            final = i == len(parts) - 1
            if not source or (source.get("type") == "object") == final:
                raise ValueError("unknown or nonscalar read projection")
            if field not in dest["required"]:
                dest["required"].append(field)
            if final:
                if "enum" in source:
                    source = dict(source, type="string")
                elif "const" in source:
                    source = {"type": "integer", "enum": [source["const"]]}
                dest["properties"][field] = source
            else:
                dest = dest["properties"].setdefault(field, obj())
    return result


def generate(doc, files):
    """Return a standalone .pyi with exact input, output, config and alias types"""
    out = [
        "from typing import Any, Literal, Protocol, overload",
        "from typing_extensions import NotRequired, TypedDict",
        "from limacharlie.workflow import FlowControl as BaseFlow",
        "from limacharlie.workflow import models as m",
    ]
    counter = 0

    def hint(schema, name=None, depth=0):
        nonlocal counter
        counter += 1
        if counter > 32768 or depth > 32 or not isinstance(schema, dict):
            raise ValueError("invalid or oversized schema")
        kind = schema.get("type")
        if kind == "object":
            name = name or f"_Object{counter}"
            props = schema.get("properties")
            if not isinstance(props, dict) or schema.get("additionalProperties") is not False:
                raise ValueError("expected closed object schema")
            fields = []
            for key, sub in props.items():
                value = hint(sub, depth=depth + 1)
                if key not in schema.get("required", ()):
                    value = f"NotRequired[{value}]"
                fields.append(f"{key!r}: {value}")
            out.append(f'{name} = TypedDict("{name}", {{' + ", ".join(fields) + "})")
            return name
        if kind == "array":
            value = "list[" + hint(schema.get("items"), depth=depth + 1) + "]"
        elif kind in {"string", "boolean", "integer", "number", "null"}:
            value = {"string": "str", "boolean": "bool", "integer": "int", "number": "float", "null": "None"}[
                kind
            ]
            options = schema.get("enum")
            if options and all(type(v) in (int, str, bool) for v in options):
                value = "Literal[" + ", ".join(map(repr, options)) + "]"
        else:
            raise ValueError("unsupported schema type")
        if name:
            out.append(f"{name} = {value}")
            return name
        return value

    for key in ("inputs", "outputs", "config"):
        hint(loads(files[doc[key]]), key.title())
    out.append("config: Config")
    out.append("trigger: m.TriggerEnv")
    methods = []
    for method, section in [("activity", "activities"), ("read", "reads")]:
        aliases = doc.get(section, {})
        for alias, definition in aliases.items():
            validate("id", alias)
            if method == "activity":
                inputs = hint(loads(files[definition["inputs"]]))
                returns = hint(loads(files[definition["outputs"]]))
                params = f"inputs: {inputs}, /, *"
            else:
                operation = CATALOG["operations"][definition["operation"]]
                params = f"/, *, args: m.{operation['inputs']}"
                returns = hint(_projection(operation, definition["projection"]))
            if len(aliases) > 1:
                methods.append("    @overload")
            methods.append(
                f"    async def {method}(self, step: str, alias: Literal[{alias!r}], {params}, "
                f"timeout_s: int = ..., retry: m.Retry = ...) -> {returns}: ..."
            )
    if methods:
        out.extend(["class ProjectFlow(BaseFlow, Protocol):", *methods])
    else:
        out.append("ProjectFlow = BaseFlow")
    return "\n".join(out) + "\n"
