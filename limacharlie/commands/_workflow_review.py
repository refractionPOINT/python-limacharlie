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


def decides_text(approval):
    """Whether the caller may decide an approval, or None when the service does not know, which does not mean no"""
    may, why, from_ms = (approval.get(key) for key in ("may_decide", "cannot_decide", "may_decide_from_ms"))
    if may is True:
        return "you can decide it"
    if may is None and why is None:
        return None
    if why == "not_yet" and from_ms is not None:
        return f"you can decide it from {utc(from_ms)} on, when it is escalated to you"
    return "you cannot decide it" + (f": {cannot_text(why)}" if why else "")


_KINDS = {"secret": "Secret", "ai_agent": "AI agent"}
# How many lines of one kind are said about a list. The rest is in the rows.
_MOST_LINES = 20
# How many changed records one line names.
_MOST_RECORDS = 5


def _record(record):
    return f"the {_KINDS.get(record['kind'], _line(record['kind']))} {_line(record['name'])}"


def version_text(item):
    """Why the saved version of a workflow cannot be used, or None when the service does not say it"""
    why = item.get("version_because")
    if why == "expired":
        return f"expired{_at(item.get('version_expired_at_ms'))}"
    return "is turned off" if why == "turned_off" else f"cannot be used ({_line(why)})" if why else None


def version_lines(items):
    """Workflows that nothing starts because their saved version is turned off or expired"""
    lines = []
    for item in items:
        if why := version_text(item):
            where = f" in {_line(item.get('name') or item['oid'])}" if "oid" in item else ""
            what = "Save it again with a later expiry, or with none" if item["version_because"] == "expired" else "Enable the workflow record"
            lines.append(f"{_line(item['workflow'])}{where}: its saved version {why}, so nothing starts. {what}.")
    return _most(lines, "have a saved version that cannot be used: see version_because in the output as JSON")


def _repair(item):
    """What a person has to do before a workflow runs again, or None for what this version does not know"""
    child = f"child workflow {_line(item['blocking_child'])}" if "blocking_child" in item else "child workflow"
    what = _record(item["stale_reference"]) if "stale_reference" in item else None
    if item["remedy"] == "save_policy" and "blocking_child" in item:
        what = f"its {child}"  # Somebody changed that one, and it may be able to start.
    return {
        "restore_record": f"{what or 'a record that it uses'} was removed, was disabled or cannot be read. Restore it or enable it",
        "correct_record": f"{what or 'a record that it uses'} cannot be used as it is. Correct it",
        "save_policy": (f"{what} changed. Save" if what else "save") + f" the policy of {_line(item.get('workflow', 'the workflow'))} "
        "again to accept the change, or change what the policy allows",
        "publish_version": "its policy names another package than the published one. Publish that version again, or save the "
        "policy with the published one",
        "remove_access_tag": f"an access tag (acl: or segment:) on the {'policy' if item.get('reason') == 'NOT_ALLOWED' else 'workflow record'} "
        f"{_line(item.get('workflow', ''))} keeps it from running. Remove that tag from the record",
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
    return _most(lines, "need a repair: see remedy in the output as JSON")


def _most(lines, rest):
    more = len(lines) - _MOST_LINES
    return [*lines[:_MOST_LINES], f"{more} more {rest}"] if more > 0 else lines


def _renewed_text(renewed):
    """The changes that made the service prepare a release again, which nobody saved"""
    records = renewed.get("records", ())
    names = [
        _record(record) + (f" of the child workflow {_line(record['child'])}" if "child" in record else "")
        for record in records[:_MOST_RECORDS]
    ]
    # The service may have left out a few more than it counts.
    if more := len(records) - len(names) + renewed.get("more", 0):
        names.append(f"at least {more} {'more' if names else 'record' if more == 1 else 'records'}")
    *first, last = names or ["a record that it uses"]
    return f"made again because {', '.join(first)}{' and ' if first else ''}{last} changed"


def renewed_lines(items):
    """Why releases wait for a review although nobody saved the policy, in a list of activations"""
    found = {}
    for item in items:
        if "renewed" in item:
            found.setdefault((_line(item["workflow"]), _renewed_text(item["renewed"])), set()).add(item.get("oid"))
    lines = [
        f"{workflow} waits for a review" + (f" in {len(orgs)} organizations" if len(orgs) > 1 else "") + f": its release was {why}."
        for (workflow, why), orgs in found.items()
    ]
    return _most(lines, "wait for a review because a record changed: see renewed in the output as JSON")


def renewed_release_lines(items):
    """Which releases of a list nobody saved, and why the service made them"""
    lines = [
        f"Release {item['release_sha256']}" + (f" of {_line(item['workflow'])}" if "workflow" in item else "")
        + f" was {_renewed_text(item['renewed'])}" + (", and waits for a review." if item.get("review") == "awaiting_review" else ".")
        for item in items if "renewed" in item
    ]
    return _most(lines, "were made again because a record changed: see renewed in the output as JSON")


def _history_lines(target):
    lines = []
    if "renewed" in target:
        lines.append(f"Nobody saved the policy for this release. It was {_renewed_text(target['renewed'])}")
    for save in target.get("policy_saves", ()):
        what = [_line(field) for field in save.get("fields", ())]
        for word in ("added", "removed"):
            if count := save.get(word):
                what.append(f"{count} grant{'s' if count > 1 else ''} {word}")
        policy = f"The policy of the child workflow {_line(save['child'])}" if "child" in save else "The policy"
        done = "saved for the first time" if save.get("first") else "saved"
        lines.append(f"{policy} was {done} by {_who(save)}{_at(save['at_ms'])}" + (f": {', '.join(what)}" if what else ""))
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
    for call in target.get("extension_calls", ()):
        said = [f"{call['extension']}/{call['action']}: the extension does this with its own key, not with that of the workflow"]
        if call.get("read"):
            said.append("It says that this only reads")
        elif call.get("approval"):
            said.append("A person approves each call")
        if call.get("code_chooses"):
            activity = f"activity {_line(call['activity'])}" if "activity" in call else "the workflow"
            said.append(f"The code of {activity} decides what it gets")
        elif call.get("run_chooses"):
            said.append("What it gets comes from the run, also the names of the parameters")
        elif names := call.get("parameters"):
            said.append(f"It gets {', '.join(map(_line, names))}")
        if names := call.get("secrets"):
            said.append(f"With the secret{'s' if len(names) > 1 else ''} {', '.join(map(_line, names))}")
        lines.append(". ".join(said))
        fields += call.get("credential_fields", ())
    return lines + [f"The workflow reads {_line(field)}, a field that looks like a credential" for field in dict.fromkeys(fields)]


def target_lines(target):
    """What a reviewer has to know before the decision, the most important first"""
    cannot = target.get("review") == "awaiting_review" and target.get("can_review") is False
    return [
        *([f"You cannot approve this release (can_review is false). Either another release took its place, and then nobody can "
           "approve it any more, or you are not one of those who may approve it. limacharlie workflow status get "
           f"{_line(target['workflow'])} shows the release that waits now"] if cannot else []),
        *_history_lines(target),
        *_call_lines(target),
        *expiry_lines([target]),
    ]
