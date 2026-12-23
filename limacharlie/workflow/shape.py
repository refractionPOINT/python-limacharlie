"""Compare a JSON value with a schema file of a project."""

from __future__ import annotations

from typing import Any

from .contract import canonical


def mismatch(schema: dict[str, Any], value: Any, at: str = "") -> str | None:
    """Say where a JSON value breaks a project schema, or None. The rules are the platform's."""
    kind = schema["type"]
    found = {dict: "object", list: "array", str: "string", bool: "boolean", type(None): "null"}.get(type(value), "number")
    if kind == "integer" and found == "number" and value == int(value):
        found = "integer"
    if found != kind:
        return f"{at or 'the value'} is not of type {kind}"
    if "enum" in schema and not any(canonical(x) == canonical(value) for x in schema["enum"]):
        return f"{at or 'the value'} is not one of the enum values"
    if kind == "object":
        for name in schema.get("required", []):
            if name not in value:
                return f"{at}/{name} is missing"
        declared = schema.get("properties", {})
        for name, item in value.items():
            if name not in declared:
                if schema.get("additionalProperties") is True:  # An open object in the inputs of an activity.
                    continue
                return f"{at}/{name} is not a declared property"
            if wrong := mismatch(declared[name], item, f"{at}/{name}"):
                return wrong
    elif kind == "array":
        if len(value) > schema.get("maxItems", len(value)):
            return f"{at or 'the value'} has more than {schema['maxItems']} items"
        for i, item in enumerate(value):
            if wrong := mismatch(schema["items"], item, f"{at}/{i}"):
                return wrong
    elif kind == "string" and len(value) > schema.get("maxLength", len(value)):
        return f"{at or 'the value'} is longer than {schema['maxLength']} characters"
    return None
