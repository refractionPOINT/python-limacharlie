"""Strict Workflows wire documents from the pinned public contract."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

import rfc8785

from .explain import explain

_ROOT = Path(__file__).parent
SCHEMA = json.loads((_ROOT / "schema.json").read_bytes())
DEFS = SCHEMA["$defs"]
ROUTES = {k: v for k, v in json.loads((_ROOT / "routes.json").read_bytes()).items() if v["path"]}
CATALOG = json.loads((_ROOT / "catalog.json").read_bytes())
LIMITS = CATALOG["limits"]
MAX_SAFE = (1 << 53) - 1


def sha256(data: bytes) -> str:
    """Hash exact bytes as lowercase SHA-256"""
    return hashlib.sha256(data).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _check(value, depth=0):
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64")
    kind = type(value)
    if kind is str:
        value.encode()
    elif kind in (float, int):
        if not -MAX_SAFE <= value <= MAX_SAFE:
            raise ValueError("non-interoperable number")
    elif kind is list:
        for item in value:
            _check(item, depth + 1)
    elif kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("non-string JSON key")
            key.encode()
            _check(item, depth + 1)
    elif value is not None and kind is not bool:
        raise ValueError("invalid JSON value")


def _float(token: str) -> float:
    value = float(token)
    if value == 0 and re.search("[1-9]", token.lower().partition("e")[0]):
        raise ValueError("nonzero number underflowed")
    return value


def loads(raw: bytes | str) -> Any:
    """Read one UTF-8 document without duplicate keys, unsafe numbers or surrogate replacement"""
    try:
        value = json.loads(
            raw.decode("utf-8") if isinstance(raw, bytes) else raw,
            object_pairs_hook=_pairs,
            parse_float=_float,
        )
        _check(value)
        return value
    except (ValueError, RecursionError):
        raise ValueError("invalid Workflows JSON") from None


def canonical(value: Any) -> bytes:
    """Encode a generated document in RFC 8785 form"""
    _check(value)
    return rfc8785.dumps(value)


def binary(text: str) -> bytes:
    """Decode standard padded base64 and require zero pad bits"""
    value = base64.b64decode(text, validate=True)
    if base64.b64encode(value).decode() != text:
        raise ValueError("non-canonical base64")
    return value


def validate(name: str, value: Any, at: str = "") -> None:
    """Check a named wire document including byte limits and strict integer tokens

    The ValueError says which field is wrong and what is allowed there, never
    its value. at is the path of value in the document the caller wrote.
    """
    if name not in DEFS:
        raise ValueError("unknown Workflows schema")
    _check(value)
    try:
        _shape(DEFS[name], value, name)
    except ValueError:
        raise ValueError(explain(DEFS, name, value, _accepts, at) or f"invalid {name}") from None


def _accepts(schema, value):
    try:
        _shape(schema, value, "")
    except ValueError:
        return False
    return True


def _shape(s, value, path):
    # Only the pinned schema vocabulary is interpreted here. Never resolve remote
    # references or interpret a project schema. Compilation belongs to workflow-tool.
    if "$ref" in s:
        s = {**DEFS[s["$ref"].split("/")[-1]], **{k: v for k, v in s.items() if k != "$ref"}}
    kind = s.get("type")
    if "oneOf" in s:
        matches = 0
        for variant in s["oneOf"]:
            try:
                _shape(variant, value, path)
            except ValueError:
                continue
            matches += 1
        if matches == 1:
            return
    elif "const" in s:
        if type(value) is type(s["const"]) and value == s["const"]:
            return
    elif "enum" in s:
        if value in s["enum"]:
            return
    elif kind == "object" and isinstance(value, dict):
        if not s.get("minProperties", 0) <= len(value) <= s.get("maxProperties", math.inf):
            raise ValueError(f"invalid property count in {path}")
        for key in s.get("required", ()):
            if key not in value:
                raise ValueError(f"missing {path}/{key}")
        for key, child in value.items():
            if "propertyNames" in s:
                _shape(s["propertyNames"], key, path)
            props = s.get("properties", {})
            sub = props.get(key, s.get("additionalProperties", {}))
            if sub is False:
                raise ValueError(f"unexpected field in {path}")
            _shape(sub, child, path + "/" + (key if key in props else "*"))
        return
    elif kind == "array" and isinstance(value, list):
        if s.get("minItems", 0) <= len(value) <= s.get("maxItems", math.inf):
            for index, item in enumerate(value):
                _shape(s["items"], item, f"{path}/{index}")
            if s.get("uniqueItems") and len({canonical(v) for v in value}) != len(value):
                raise ValueError(f"duplicate item in {path}")
            return
    elif kind == "string" and isinstance(value, str):
        if (
            s.get("minLength", 0) <= len(value) <= s.get("maxLength", math.inf)
            and len(value.encode()) <= s.get("x-maxBytes", math.inf)
            and ("pattern" not in s or re.fullmatch(s["pattern"], value))
        ):
            if s.get("contentEncoding") == "base64":
                binary(value)
            return
    elif kind == "integer" and type(value) is int and s["minimum"] <= value <= s["maximum"]:
        return
    elif kind == "boolean" and type(value) is bool:
        return
    elif kind == "number" and type(value) in (float, int):
        return
    elif not s:
        return
    raise ValueError(f"invalid {path}")
