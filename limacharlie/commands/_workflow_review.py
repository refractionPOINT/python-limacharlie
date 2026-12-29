"""What stderr says about a release that waits for a review: who changed what, and what its calls can do."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from .. import output


def _line(text):
    return output.format_line_for_reading(text)


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _at(ms):
    return f" at {utc(ms)}" if ms else ""


def _who(value, name="by"):
    """Who did something, as a reader knows them"""
    who = value.get(f"{name}_label") or value.get(name)
    return "you" if value.get("yours") and name == "by" else _line(who) if who else "somebody unknown"


def expiry_lines(items):
    """When a policy ends in the next 30 days"""
    now = time.time() * 1000
    ends = [item for item in items if now < item.get("expires_at_ms", 0) < now + 30 * 86400_000]
    if len(items) > 1:
        return [f"The policies of {len(ends)} of these expire within 30 days: see expires_at_ms"] if ends else []
    return [f"The policy expires{_at(item['expires_at_ms'])}, and nothing starts from then on" for item in ends]


def _history_lines(target):
    lines = []
    for save in target.get("policy_saves", ()):
        what = [_line(field) for field in save.get("fields", ())]
        for word in ("added", "removed"):
            if count := save.get(word):
                what.append(f"{count} grant{'s' if count > 1 else ''} {word}")
        policy = f"The policy of the child workflow {_line(save['child'])}" if "child" in save else "The policy"
        lines.append(f"{policy} was saved by {_who(save)}{_at(save['at_ms'])}" + (f": {', '.join(what)}" if what else ""))
    if more := target.get("policy_saves_more"):
        lines.append(f"{more} more saves of a policy since the last approval")
    if taken := target.get("approval_taken_back"):
        lines.append(f"The approval of release {taken['release_sha256']} was taken back by {_who(taken)}{_at(taken['at_ms'])}")
    return lines


def _call_lines(target):
    lines, fields = [], []
    for call in target.get("http_calls", ()):
        if call.get("declared_read"):
            who = call.get("changed_by_label") or call.get("changed_by")
            path = _line(call["path"])
            lines.append(
                f"{call['host']} {path}: sent as POST, declared as a read"
                + (f" ({_line(call['entry'])})" if call.get("entry") else "") + f" by the connection {_line(call['connection'])}"
                + (f", last changed by {_line(who)}{_at(call.get('changed_ms'))}. " if who else ". Nobody knows who changed it last. ")
                + "It runs without approval and may be sent more than once. If it changes something at the service, that can "
                "happen twice."
                + (" The path doesn't say that this reads. A POST to such a path often creates something."
                   if call.get("path_unclear") else "")
            )
        fields += call.get("credential_fields", ())
    return lines + [f"The workflow reads {_line(field)}, a field that looks like a credential" for field in dict.fromkeys(fields)]


def target_lines(target):
    """What a reviewer has to know before the decision, the most important first"""
    return [
        *_history_lines(target),
        *_call_lines(target),
        *expiry_lines([target]),
    ]
