"""Bound the nesting of JSON decoded by Workflows on every supported Python version."""

import json
from typing import Any


def load_json(text: str | bytes, **options: Any) -> Any:
    """Decode with the caller's duplicate-key and number rules, allowing 64 containers."""
    try:
        value = json.loads(text, **options)
    except RecursionError:
        raise ValueError("workflow JSON exceeds 64 levels of nesting") from None
    # The standard decoder in Python 3.14 can read deeper structures than
    # earlier versions. Check iteratively before downstream recursive walkers.
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > 64:
            raise ValueError("workflow JSON exceeds 64 levels of nesting")
        children = item.values() if isinstance(item, dict) else item
        pending.extend((v, depth + 1) for v in children if isinstance(v, (dict, list)))
    return value
