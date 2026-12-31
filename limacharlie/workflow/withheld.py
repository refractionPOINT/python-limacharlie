"""Which fields of an outside answer look like credentials, and what a step gets instead. The rules are the platform's.

A step gets the answer of an outside service without them, unless its author named the field in the ``projection``.
"""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, quote_plus, unquote_to_bytes

_CREDENTIAL = re.compile(r"(?:password|passwd|passphrase|secret|authorization|token|jwt|apikey|accesskey|privatekey|secretkey)s?\Z")
# Before "token": where a list goes on (nextPageToken), or which version a write changes (LockToken).
_MARK = re.compile(
    r"(?:new)?(?:next|page|pagination|continuation|sync|skip|delta|resume|start|change|forward|backward|lock|update)+"
)
MAX_FIELDS = 32
MAX_PLACE_BYTES = 256
# What one run holds of the credentials that its steps named.
_MAX_HELD = 256
_MAX_HELD_BYTES = 128 << 10
# A shorter text would be found in ordinary words.
_MIN_HELD_BYTES = 6


def words(name: str) -> list[str]:
    """Cut a name into lower-case words: ``APIToken`` is ``api`` and ``token``"""
    found, start = [], -1
    for i, c in enumerate(name):
        if not (c.isalpha() or c.isdecimal()):
            if start >= 0:
                found.append(name[start:i].lower())
            start = -1
        elif start < 0:
            start = i
        elif c.isupper() and (
            name[i - 1].islower()
            or name[i - 1].isdecimal()
            or name[i - 1].isupper() and i + 1 < len(name) and name[i + 1].islower()
        ):
            found.append(name[start:i].lower())
            start = i
    if start >= 0:
        found.append(name[start:].lower())
    return found


def _named(name: str) -> tuple[bool, bool]:
    """Whether a text with this name is a credential, and whether the name is a plural"""
    parts = words(name)
    joined = "".join(parts)
    if not _CREDENTIAL.search(joined):
        return False, False
    plural = joined.endswith("s")
    if not joined.removesuffix("s").endswith("token"):
        return True, plural
    before = parts[-1].removesuffix("s").removesuffix("token")
    if not before and len(parts) > 1:
        before = parts[-2]
    return not _MARK.fullmatch(before), plural


def credential_name(name: str) -> bool:
    """Whether a text with this name is a credential"""
    return _named(name)[0]


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bare(value: Any) -> bool:
    """Whether this is a text that is not empty, a number, or a list with one of them"""
    if isinstance(value, list):
        return any(map(_bare, value))
    return value != "" if isinstance(value, str) else _number(value)


def _is_credential(name: str, value: Any) -> bool:
    named, plural = _named(name)
    # total_tokens is a count of them.
    return named and _bare(value) and not (plural and _number(value))


def redacted(value: Any, place: str = "") -> Any:
    """The value with ``[redacted]`` for everything that looks like a credential

    Args:
        value: What is shown to a person.
        place: The JSON pointer of the value, whose names count too.
    """
    if _bare(value) and any(_is_credential(name, value) for name in _parts(place)):
        return "[redacted]"
    if isinstance(value, dict):
        return {name: "[redacted]" if _is_credential(name, item) else redacted(item) for name, item in value.items()}
    return [redacted(item) for item in value] if isinstance(value, list) else value


def _texts(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name in sorted(value):
            yield from _texts(value[name])
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _joined(held: list[str], value: Any) -> list[str]:
    more = (text for text in _texts(value) if len(text.encode()) >= _MIN_HELD_BYTES and text != "[redacted]")
    return list(dict.fromkeys([*held, *more]))


def _under(at: str, above: str) -> bool:
    return at == above or at.startswith(above + "/")


def _parts(pointer: str) -> list[str]:
    return [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]


def _without(value: Any, at: str, named: Iterable[str], found: set[str], held: list[str]) -> Any:
    if isinstance(value, list):
        # No projection names a place in a list: /json/*/token is a member called "*".
        return [_without(item, at + "/*", (), found, held) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for name in sorted(value):
        item, place = value[name], f"{at}/{name.replace('~', '~0').replace('/', '~1')}"
        if not _is_credential(name, item):
            out[name] = _without(item, place, named, found, held)
            continue
        now = _joined(held, item)
        fits = len(now) <= _MAX_HELD and sum(len(text.encode()) for text in now) <= _MAX_HELD_BYTES
        if place in named and (fits or len(now) == len(held)):
            held[:], out[name] = now, item
        else:
            found.add(place)
    return out


def withhold(answer: dict[str, Any], projection: list[str], held: list[str]) -> tuple[dict[str, Any], list[str]]:
    """What a step with this projection gets of the answer of an outside service or an extension

    A member that the answer lacks is left out, and ``omitted`` is always there
    when the body is not. Of the credentials the step gets those that the
    projection names, and beside the answer the places of the others
    (``withheld_fields``).

    Args:
        answer: An ``HttpResponse`` or an ``ExtensionResponse``, whole.
        projection: The JSON pointers that the step selects.
        held: The credentials that the run has already.

    Returns:
        The answer, and the credentials that the run has with it.
    """
    held, found = list(held), set(answer.get("withheld_fields", ()))
    # The one has its body in json, the other in data.
    whole = {k: _without(v, f"/{k}", projection, found, held) if k in ("json", "data") else v for k, v in answer.items()}
    out: dict[str, Any] = {}
    for pointer in projection:
        if any(above != pointer and _under(pointer, above) for above in projection):
            continue  # the member that it is in has it
        value, target, parts = whole, out, _parts(pointer)
        for part in parts:
            if not isinstance(value, dict) or part not in value:
                break
            value = value[part]
        else:
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            target[parts[-1]] = value
    if "omitted" in whole:
        # Why there is no body, for a step that asked for one too.
        out["omitted"] = whole["omitted"]
    selected = [at for at in sorted(found) if any(_under(at, pointer) for pointer in projection)]
    fields = [at for at in selected if len(at.encode()) <= MAX_PLACE_BYTES][:MAX_FIELDS]
    if fields:
        out["withheld_fields"] = fields
    if len(fields) < len(selected) or answer.get("withheld_more"):
        out["withheld_more"] = True
    return out, held


class Held:
    """Finds the credentials that a run holds in what a step would send, also escaped or in base64"""

    def __init__(self, credentials: Iterable[str]):
        self._forms = {
            form for text in credentials if len(text.encode()) >= _MIN_HELD_BYTES
            for form in _forms(text) if len(form.encode()) >= _MIN_HELD_BYTES
        }

    def in_(self, value: Any) -> bool:
        """Whether a text or a name in the value has one"""
        if isinstance(value, str):
            return bool(self._forms) and self._in_text(value)
        if isinstance(value, dict):
            return any(self._in_text(name) or self.in_(item) for name, item in value.items())
        return isinstance(value, list) and any(map(self.in_, value))

    def _in_text(self, text: str) -> bool:
        if any(form in text for form in self._forms):
            return True
        for _ in range(3):  # escapes around each other
            before = text
            for read in (_from_url, html.unescape, _from_json):
                alone, text = read(before), read(text)
                if any(form in alone or form in text for form in self._forms):
                    return True
            if text == before:
                return False
        return False


def _forms(text: str) -> Iterable[str]:
    yield from (text, quote_plus(text), quote(text, safe="$&+=:@"), html.escape(text), json.dumps(text)[1:-1])
    yield json.dumps(text, ensure_ascii=False)[1:-1]
    # Three bytes make four characters, so a text has three encodings inside a longer one.
    for lead in range(3):
        padded = bytes(lead) + text.encode()
        whole, skip = padded[:len(padded) // 3 * 3], (lead * 8 + 5) // 6
        yield base64.b64encode(whole).decode()[skip:]
        yield base64.urlsafe_b64encode(whole).decode()[skip:]


def _from_url(text: str) -> str:
    return unquote_to_bytes(text).decode(errors="replace") if "%" in text else text


_JSON_ESCAPE = re.compile(r'(?:\\u[0-9a-fA-F]{4})+|\\["\\/bfnrt]')


def _from_json(text: str) -> str:
    return _JSON_ESCAPE.sub(lambda m: json.loads(f'"{m[0]}"'), text) if "\\" in text else text
