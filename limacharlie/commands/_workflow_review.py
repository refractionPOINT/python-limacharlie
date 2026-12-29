"""What stderr says about decisions: what a release that waits for a review does, who may decide, and what a blocked one needs."""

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


# Why somebody may not decide an approval, as the service names it.
_CANNOT = {
    "not_listed": "the policy names others as its approvers",
    "not_yet": "the approval is not escalated to you yet",
    "already_voted": "you voted on it already",
    "unnamed": "the service cannot tell who you are",
}


def cannot_text(why):
    """The reason in words, or the word of a later service itself"""
    return _CANNOT.get(why) or _line(why)


def decides_text(approval, from_ms=None):
    """Whether the caller may decide an approval, or None when the service does not know, which does not mean no"""
    may, why = approval.get("may_decide"), approval.get("cannot_decide")
    if may is True:
        return "you can decide it"
    if may is None and why is None:
        return None
    if why == "not_yet" and from_ms is not None:
        return f"you can decide it from {utc(from_ms)} on, when it is escalated to you"
    return "you cannot decide it" + (f": {cannot_text(why)}" if why else "")


_KINDS = {"secret": "Secret", "ai_agent": "AI agent"}
# How many different repairs of a list are said. The rest is in the rows.
_MOST_REPAIRS = 20


def _repair(item):
    """What a person has to do before a workflow runs again, or None for what this version does not know"""
    record = item.get("stale_reference")
    what = f"the {_KINDS.get(record['kind'], _line(record['kind']))} {_line(record['name'])}" if record else None
    child = f"child workflow {_line(item['blocking_child'])}" if "blocking_child" in item else "child workflow"
    return {
        "restore_record": f"{what or 'a record that it uses'} was removed, was disabled or cannot be read. Restore it or enable it",
        "correct_record": f"{what or 'a record that it uses'} cannot be used as it is. Correct it",
        "save_policy": (f"{what} changed. Save" if what else "save") + " its policy again to accept the change, or change "
        "what the policy allows",
        "publish_version": "its policy names another package than the published one. Publish that version again, or save the "
        "policy with the published one",
        "fix_child": f"its {child} cannot be started. Look at the status of that one first, and at allow_subflow of its policy",
    }.get(item["remedy"])


def repair_lines(items):
    """One line for each thing that a person has to repair in a list of activations"""
    found = {}
    for item in items:
        if "remedy" in item and (repair := _repair(item)):
            found.setdefault((item.get("workflow", "a workflow"), repair), set()).add(item.get("oid"))
    lines = [
        f"{workflow}" + (f" in {len(orgs)} organizations" if len(orgs) > 1 else "") + f": {repair}."
        for (workflow, repair), orgs in found.items()
    ]
    if (more := len(lines) - _MOST_REPAIRS) > 0:
        lines[_MOST_REPAIRS:] = [f"{more} more need a repair: see remedy in the output as JSON"]
    return lines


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
