"""Which members a read leaves out of a list or object it gives whole. The rules are the platform's."""

from __future__ import annotations

import re
from typing import Any

_PROTECTED = re.compile(
    r"auth|password|passwd|secret|token|cookie|credential|api[_-]?key|private[_-]?key|headers?|body|signature"
    r"|session[_-]?id",
    re.IGNORECASE,
)
# Whole words, and whole names, that only look protected.
_BENIGN_WORDS = {
    "author", "authors", "authored", "authoring", "authorship", "authority", "authorities",
    "nobody", "somebody", "anybody", "everybody",
}
_BENIGN_NAMES = {
    "max_tokens", "tokens_used", "total_tokens", "input_tokens", "output_tokens", "prompt_tokens",
    "completion_tokens", "token_count",
}


def _words(name: str) -> list[str]:
    """Cut a name into lower-case words: ``APIToken`` is ``api`` and ``token``"""
    words, start = [], -1
    for i, c in enumerate(name):
        if not (c.isalpha() or c.isdecimal()):
            if start >= 0:
                words.append(name[start:i].lower())
            start = -1
        elif start < 0:
            start = i
        elif c.isupper() and (
            name[i - 1].islower()
            or name[i - 1].isdecimal()
            or name[i - 1].isupper() and i + 1 < len(name) and name[i + 1].islower()
        ):
            words.append(name[start:i].lower())
            start = i
    if start >= 0:
        words.append(name[start:].lower())
    return words


def is_protected(name: str) -> bool:
    """Whether a member with this name is left out"""
    words = _words(name)
    if "_".join(words) in _BENIGN_NAMES:
        return False
    return _PROTECTED.search("_".join(w for w in words if w not in _BENIGN_WORDS)) is not None


def scrubbed(value: Any) -> Any:
    """The value without its protected members, at any depth"""
    if isinstance(value, dict):
        return {k: scrubbed(v) for k, v in value.items() if not is_protected(k)}
    if isinstance(value, list):
        return [scrubbed(v) for v in value]
    return value
