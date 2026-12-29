"""What stderr says about a release that waits for a review: who changed what, and what its calls can do."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from .. import output

_KINDS = {"ai_agent": "AI agent", "secret": "Secret"}
_SCOPES = {"org": "Every workflow", "workflow": "The workflow", "artifact": "This version", "bindings": "What this release binds"}
_REFUSALS_SHOWN = 10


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


def record_name(record):
    kind = record["kind"]
    child = f" of the child workflow {_line(record['child'])}" if "child" in record else ""
    return f"{_KINDS.get(kind, _line(kind).replace('_', ' '))} {_line(record['name'])}{child}"


def _joined(values):
    values = list(values)
    return " and ".join(filter(None, (", ".join(values[:-1]), values[-1])))


def cause_lines(cause):
    """Which records changed since the last approval, and who may not approve the release for that"""
    lines = []
    for record in cause["records"]:
        fields = ", ".join(_line(change["field"]) for change in record["fields"])
        lines.append(
            f"Changed since the last approval: the {record_name(record)}" + (f" ({fields})" if fields else "")
            + f", {'last written ' if record.get('last_writer') else ''}by {_who(record)}{_at(record.get('at_ms'))}"
        )
        lines += [f"  {_line(text)}" for text in record.get("notes", ())]
    if more := cause.get("records_more"):
        lines.append(f"{more} more records changed")
    editors = cause.get("editors", ())
    if any(editor.get("yours") for editor in editors):
        lines.append("You changed one of these records, so you can't approve the release")
    others = dict.fromkeys(_who(editor) for editor in editors if ("by" in editor or "by_label" in editor) and not editor.get("yours"))
    if others:
        more = f", and {cause['editors_more']} more" if cause.get("editors_more") else ""
        lines.append(f"Can't approve it, because they changed one of these records: {', '.join(others)}{more}")
    return lines


def refused_lines(items):
    """What keeps an activation from going on with a record that changed, in the words of the service"""
    refused = [item for item in items if isinstance(item.get("change_refusal"), dict)]
    lines = [
        f"{item['workflow']} is {item['state'].replace('_', ' ')}"
        + (f" because of the {record_name(item['stale_reference'])}" if "stale_reference" in item else "")
        + f": {_line(item['change_refusal']['message'])}"
        for item in refused[:_REFUSALS_SHOWN]
    ]
    if more := len(refused) - len(lines):
        lines.append(f"{more} more cannot go on with a record that changed: see change_refusal")
    return lines


def save_lines(items):
    """Releases that nobody can approve as they are"""
    stuck = [item for item in items if item.get("needs_save")]
    if len(items) > 1:
        return [f"{len(stuck)} of these cannot be approved until somebody saves the policy again: see needs_save"] if stuck else []
    return [
        "Nobody can approve this release: somebody has to save the policy again, and somebody else can approve after that. "
        "It can be denied all the same"
    ] if stuck else []


def expiry_lines(items):
    """When a policy ends in the next 30 days"""
    now = time.time() * 1000
    ends = [item for item in items if now < item.get("expires_at_ms", 0) < now + 30 * 86400_000]
    if len(items) > 1:
        return [f"The policies of {len(ends)} of these expire within 30 days: see expires_at_ms"] if ends else []
    return [f"The policy expires{_at(item['expires_at_ms'])}, and nothing starts from then on" for item in ends]


def activation_lines(items):
    lines = refused_lines(items) + save_lines(items) + expiry_lines(items)
    if len(items) == 1 and items[0]["state"] == "awaiting_review" and "cause" in items[0]:
        lines = cause_lines(items[0]["cause"]) + lines
    return lines


def _new_lines(target):
    lines = []
    for record in target.get("new_records", ()):
        maker = _who({**record, "yours": False}, "made_by")
        line = f"New in this workflow: the {record_name(record)}, made by {maker}{_at(record.get('made_ms'))}"
        if "by" in record or "by_label" in record:
            line += f", last changed by {_who({**record, 'yours': False})}{_at(record.get('at_ms'))}"
        lines.append(line + (". One of them is you" if record.get("yours") else ""))
    if more := target.get("new_records_more"):
        lines.append(f"{more} more records are new in this workflow")
    return lines


def _history_lines(target):
    lines = []
    if unreviewed := target.get("unreviewed"):
        for editor in unreviewed["editors"]:
            what = f"the {record_name(editor)}" if "kind" in editor and "name" in editor else "a record"
            lines.append(f"Changed while no review was required: {what}, by {_who(editor)}{_at(editor.get('at_ms'))}")
        if more := unreviewed.get("editors_more"):
            lines.append(f"{more} more records changed while no review was required")
        turned = [
            f"{word} by {_who(unreviewed, f'{word}_by')}{_at(unreviewed.get(f'{word}_ms'))}"
            for word in ("off", "on") if f"{word}_by" in unreviewed or f"{word}_by_label" in unreviewed
        ]
        if turned:
            lines.append(f"The review was turned {_joined(turned)}")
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
    for stop in target.get("cleared_stops", ()):
        lines.append(
            f"{_SCOPES.get(stop['scope'], _line(stop['scope']))} was stopped by {_who(stop)}{_at(stop['at_ms'])}: "
            f"{_line(stop['reason'])}. {_who(stop, 'cleared_by').replace('somebody', 'Somebody', 1)} lifted that"
            f"{_at(stop['cleared_ms'])}"
        )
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
        *save_lines([target]),
        *cause_lines(target.get("cause", {"records": []})),
        *_new_lines(target),
        *_history_lines(target),
        *_call_lines(target),
        *expiry_lines([target]),
    ]
