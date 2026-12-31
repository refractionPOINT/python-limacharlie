"""Describe one public operation from the packaged catalog, offline."""

from __future__ import annotations

import json
import re
from typing import Any

from .check import closest_operation, extension_grant
from .contract import CATALOG, LIMITS
from .generation import newest


def operation_name(name: str) -> str | None:
    """The public operation of a name, with or without its version. None for any other"""
    if name in CATALOG["operations"]:
        return name
    versions = [k for k in CATALOG["operations"] if k.partition("@")[0] == name]
    return max(versions, key=lambda k: int(k.partition("@")[2])) if versions else None


def referenced(*models: str) -> dict[str, Any]:
    """The named types, and every type that they use, as the newest generation has them"""
    defs = newest().defs
    found: dict[str, Any] = {}
    pending = list(models)
    while pending:
        model = pending.pop()
        if model not in found:
            found[model] = defs[model]
            pending.extend(re.findall(r'"#/\$defs/(\w+)"', json.dumps(defs[model])))
    return dict(sorted(found.items()))


def describe_operation(name: str) -> dict[str, Any]:
    """Everything the catalog says of an operation, with the types of its input and output.

    ``inputs`` and ``outputs`` refer to ``$defs``, so the document is also a
    JSON schema of them. ``failures`` has the codes with which a step can
    fail, by status, as :class:`limacharlie.workflow.testing.Fault` takes them.
    ``optional_permissions`` says what is missing without a permission that the
    operation can do without.

    Raises:
        ValueError: There is no such operation. The message has the closest one.
    """
    from .testing.fakes import failures

    found = operation_name(name)
    if found is None:
        near = closest_operation(name)
        raise ValueError(f"{name!r} is not a public operation" + (f": did you mean {near}?" if near else ""))
    op = CATALOG["operations"][found]
    grant = extension_grant(found)
    http = found.startswith("http.")
    return {
        "operation": found,
        "description": op["description"],
        "kind": op["kind"],
        "adapter": op["adapter"],
        "approval": op["approval"],
        **({"approval_args": op["approval_args"]} if "approval_args" in op else {}),
        "permissions": op.get("permissions", []),
        "optional_permissions": op.get("optional_permissions", {}),
        "extensions": [grant] if grant else [],
        "refusals": op.get("refusals", []),
        "failures": failures(op["kind"], found),
        "limits": {
            **{k: v for k, v in LIMITS.items() if k == "result_bytes" or http and k.startswith("http_")},
            **op.get("limits", {}),
        },
        "inputs": {"$ref": f"#/$defs/{op['inputs']}"},
        "outputs": {"$ref": f"#/$defs/{op['outputs']}"},
        "$defs": referenced(op["inputs"], op["outputs"]),
    }
