"""Offline authoring and explicit Workflows operations."""

from __future__ import annotations

import difflib
import functools
import json
import re
import shlex
import sys
import textwrap
import time
from contextlib import contextmanager, nullcontext, suppress
from datetime import timezone
from pathlib import Path

import click

from .. import __version__, output
from ..client import Client
from ..config import resolve_credentials
from ..discovery import register_explain
from ..errors import LimaCharlieError
from ..sdk.organization import Organization
from ..sdk._workflow_packages import RUN_ENDED, _wait, _wait_run
from ..sdk._workflow_wire import RUN_FILTERS
from ..sdk.workflows import _SIGNED, LIVE_CONTROLS, Workflows, WorkflowsError, _records, webhook_headers
from ..workflow import Toolchain, WorkflowProject, package_sha256, profile_sha256
from ..workflow.check import check_policy, check_profile, check_rules, draft_policy, start_rules
from ..workflow.contract import CATALOG, DEFS, ROUTES, SCHEMA, canonical, loads, sha256, validate
from ..workflow.describe import describe_operation, referenced
from ..workflow.diagnostics import HINTS
from ..workflow.generation import UPDATE, find, newest
from ..workflow.files import collect, toml
from ..workflow.clouds import check_clouds
from ..workflow.flowcheck import check_requests, check_settings
from ..workflow.project import TEMPLATES, built_in
from ..workflow.sandbox import LIMIT, check_sandbox
from ..workflow.schedule import NoTimeZones, next_starts
from ..workflow.toolchain import MAX_REQUEST, read_file, write_file
from ._output_helpers import command_output, note, note_warnings
from ._workflow_publish import publish as publish_content
from ._workflow_review import (
    cannot_text, decides_text, expiry_lines, renewed_lines, renewed_release_lines, repair_lines, target_lines,
    version_lines, version_text,
)
from ._workflow_review import utc as _utc


def _get_workflows(ctx, *, login=True):
    """The SDK for a command. Without login for a request that its own signature protects"""
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    # Without these the ID of an organization would be what is wrong, also of a command that has a right one.
    if login and client._api_key is None and client._oauth_creds is None:
        raise ValueError("not logged in: run limacharlie auth login, or set LC_API_KEY")
    service = Workflows(Organization(client))
    if login and client._oauth_creds is None and client._uid is None:
        service.oid  # noqa: B018 - the API key of an organization works in that one only, so it has to be named
    # A login or a user API key needs no organization for a fleet command. Every other call says that it needs one.
    return service


class _Raw(str):
    """Text printed as is (Mermaid), not formatted as a document"""


class _Page(dict):
    """Items of a list, with what stderr says after them"""

    failed = None  # whether the command failed. None: the document says so
    exit_code = 4  # of a command that failed
    steps = False  # jobs or graph steps: a table has a row for each
    document = False  # one record to read: in place of a table, all of it with nothing cut
    rows = None  # what a table shows in place of the items
    blocks = None  # titles with the rows below each, for several tables in place of one
    csv = None  # the text of --output csv, when the command has one of its own
    more = ""  # left out by --quiet
    problem = ""


def _address(job):
    """The address of a request whose outcome is not known, on one line, or why it is not shown"""
    if job.get("address_withheld"):
        return "not shown: it needs the permission workflow.approve"
    if job.get("address_omitted"):
        return "too large to show here: add --all --limit 1"
    # The service hides what is secret in it.
    return output.format_line_for_reading("".join(part["text"] for part in job.get("address", ())))


def restored_gap(restored):
    """The time of which a backup says nothing"""
    return f"between {_utc(restored['data_until_ms'])} and {_utc(restored['opened_ms'])}"


def _step(at, labels=()):
    """A step as text, with the items of the maps around it. labels are the author's own keys of these, where they were asked for"""
    labels = [*labels, *[""] * (len(at["path"]) - len(labels))]
    path = [
        f"{p['scope']}[{output.format_line_for_reading(label) if label else p['key']}]" if isinstance(p, dict) else p
        for p, label in zip(at["path"], labels)
    ]
    return "/".join([*path, at["step_id"]])


def _operation_shown(item):
    """What an approval, a change or a held action calls. Of an extension the action says it, not the operation"""
    if "extension" in item and "action" in item:
        return output.format_line_for_reading(f"{item['extension']}/{item['action']}")
    return output.format_line_for_reading(item["operation"])


def _to_enter(field):
    """A field of the answer that a person enters, and what happens without it"""
    if field["required"]:
        why = "required"
    elif field.get("some_paths"):
        why = "only some paths read it; without it a run that takes such a path fails there"
    else:
        why = "optional: the flow has a default for it"
    if names := field.get("members"):
        # The flow reads these below the place without a default. They count from the start of the answer, as the pointer does.
        why += f". The answer also needs {output.format_line_for_reading(', '.join(names))}, or the service refuses it"
    return f"{field['pointer'] or 'the whole answer'} ({why})"


def _question(ask):
    """A question to an AI: who answered it, and the tokens that it used"""
    most = "at most " if ask.get("estimated") else ""
    said = [f"{ask['alias']}: agent {ask['agent']}", *([f"model {ask['model']}"] if ask.get("model") else [])]
    said.append(f"{most}{ask['input_tokens']} tokens in and {most}{ask['output_tokens']} out")
    return output.format_line_for_reading(", ".join(said))


def _below(ctx, column, title, values):
    """Print pairs of a step and a text below a table, where nothing is cut"""
    if values and not ctx.obj.quiet and column in (output._fields or [column]):
        click.echo(f"\n{title}:")
        for step, value in values:
            click.echo(f"  {output.escape_control_chars(step)}  {value}")


def _output_steps(ctx, page):
    """Print one row per step. What a narrow table would cut or drop goes below it"""
    rows, children, errors, answers, waits, polls, approvals, addresses = [], [], [], [], [], [], [], []
    questions, held, unclear, sandbox, notes, lookups, again_now, turns = [], [], [], [], [], [], [], []
    for item in page["items"]:
        at = item.get("at") or {"step_id": item["step_id"], "path": item["scope"]}
        step = _step(at, item.get("item_labels", ()))
        ids = item.get("child_run_ids") or [i for i in (item.get("child_run_id"),) if i]
        state = item.get("state") or _counts(item["states"])
        if item.get("branches"):
            state += f" ({_counts(item['branches'])})"
        rows.append({
            "step": step,
            "state": state,
            **{k: item[k] for k in ("reason", "detail", "job_id", "use", "queued", "attempts") if k in item},
            **({"child_run_id": ", ".join(ids)} if ids else {}),
        })
        names = item.get("child_workflows") or {item.get("child_run_id"): item.get("child_workflow")}
        children += [(step, f"{i} ({names[i]})" if names.get(i) else i) for i in ids]
        if (started := item.get("child_runs", 0)) > len(ids):
            # The service names only a few of them here, and lists none of a run whose oldest history is gone.
            children.append((step, f"at least {started} in all" if page.get("incomplete") else (
                f"{started} in all: limacharlie workflow run list --parent-run-id {page['run_id']} --all"
            )))
        if "decision_note" in item:
            by = item.get("decided_by_label") or item.get("decided_by")
            notes.append((step, output.format_line_for_reading(item["decision_note"] + (f" ({by})" if by else ""))))
        if ask := item.get("ask"):
            questions.append((step, _question(ask)))
        if address := _address(item):
            addresses.append((step, address))
        if "approval_expires_at_ms" in item:
            voted = {True: ", you voted", False: ", you have not voted"}.get(item.get("voted"), "")
            approvals.append((step, f"{_utc(item['approval_expires_at_ms'])}{voted}"))
        answers += [(step, _to_enter(field)) for field in item.get("answer_fields", ())]
        if again := item.get("resend"):
            # A try is no request that went out: the service can be too slow to send it at all.
            waits.append((step, f"{_utc(again['again_ms'])} ({again['reason']}, tries so far: {again['sends']})"))
        if hold := item.get("restore_hold"):
            asks = ", send asks for its approval again" if hold.get("asks_approval") else ""
            held.append((step, f"{_utc(hold['ends_ms'])}{asks}"))
        if item.get("reason") == "restored_unclear":
            unclear.append((step, "look at its target"))
        if item.get("can_check_again"):
            lookups.append((step, f"--job-id {item['job_id']}"))
        if item.get("can_recover"):
            again_now.append((step, f"--job-id {item['job_id']}"))
        if "sandbox_wait_since_ms" in item:
            sandbox.append((step, _utc(item["sandbox_wait_since_ms"])))
        if item.get("reason") == "capacity" and "detail_code" in item:
            turns.append((step, item["detail_code"]))
        if item.get("reason") == "not_ready" and "next_check_ms" in item:
            polls.append((step, f"{_utc(item['next_check_ms'])} (check {at['attempt']})"))
        if count := (item.get("branches") or {}).get("error"):
            errors.append((step, count))
    command_output(ctx, rows)
    for column, title, values in (
        ("state", "Failed, then took the error route (times)", errors),
        ("child_run_id", "Child runs (limacharlie workflow run jobs --run-id ID)", children),
        ("state", "Waits for an approval until", approvals),
        ("state", "What a person said with the decision", notes),
        ("state", "Address of the request whose outcome is not known", addresses),
        ("reason", "To enter with run reconcile --outcome applied (--answer or --answer-file)", answers),
        ("reason", "Nothing was done yet. The service tries again at", waits),
        ("reason", "The answer was not ready. The step asks again at", polls),
        ("reason", "Waits for a sandbox, and goes on by itself, since", sandbox),
        ("reason", "Waits for its turn, and goes on by itself, because of the limit", turns),
        ("reason", "May have been done before a restore. Waits for workflow held send or held drop until", held),
        ("reason", "Unclear since a restore: the action may have been done", unclear),
        ("state", "The service can look again whether it was done (run reconcile --outcome lookup --evidence-ref TICKET)", lookups),
        ("state", "The step can be tried once more now, and the run goes on from it (run recover)", again_now),
        ("state", "Last question of the step to an AI (run events has all of them)", questions),
    ):
        _below(ctx, column, title, values)


def _sensor(sensor):
    # A sensor chooses its own name: beside its ID, never in place of it.
    return f"{sensor['sid']} ({output.format_line_for_reading(sensor.get('hostname') or 'host name unknown')})"


def _about_shown(run):
    """The subject of a run, or else its host. Both can come from outside: they are shown as text"""
    about = run.get("about", {})
    sensor = about.get("sensor", {})
    return output.format_line_for_reading(about.get("subject") or sensor.get("hostname") or sensor.get("sid") or "-")


# What a run waits for a person with, in the words of waits_for.
_WAITS_FOR = {
    "approval": "an approval", "signal": "a signal", "outcome": "somebody who says what became of an action",
    "unknown": "an approval or a signal",
}


def _waits_shown(kinds):
    """waits_for in words. A word of a later service is shown as it is"""
    return output.format_line_for_reading(", ".join(_WAITS_FOR.get(kind, kind) for kind in kinds))


def _waits_untold(run):
    """Whether the service could not tell if a run that waits needs a person, which does not mean no.
    Of a run whose content the caller may not see it does not say it at all"""
    return run["state"] in ("waiting", "needs_resolution") and "waits_for" not in run and not run.get("content_withheld")


def _waits_lines(run):
    """Whether a run waits for a person, and with what. One that is active can have a part that does"""
    if _waits_untold(run):
        return ["The service could not tell whether the run waits for a person."]
    if not (kinds := run.get("waits_for")):
        return ["The run waits for no person."] if kinds is not None and run["state"] == "waiting" else []
    since = f", since {_utc(run['waiting_since_ms'])}" if "waiting_since_ms" in run else ""
    return [f"The run waits for {_waits_shown(kinds)}{since}."]


def _about_lines(run):
    """What a run is about, and what an active run without a clear answer does next"""
    about = run.get("about", {})
    said = [about["subject"]] if "subject" in about else []
    if "sensor" in about:
        said.append(f"sensor {_sensor(about['sensor'])}")
    if "case" in about:
        said.append(f"case {about['case']['number']}")
    if "detection" in about:
        said.append(f"detection {about['detection']['id']}")
    if "event" in about:
        event = about["event"]
        at = f" of {_utc(event['time_ms'])}" if "time_ms" in event else ""
        said.append(f"event {event['id']}{at}")
    # The subject can come from outside: it is shown as text.
    lines = [output.format_line_for_reading(f"About: {', '.join(said)}")] if said else []
    if missing := run.get("inputs_missing"):
        lines.append(f"The event had no value for these inputs that the rule names, so the run began without them: {_inputs_shown(missing)}")
    if run["state"] == "active" and run.get("reason") == "unknown":
        lines.append("A step got no clear answer to its last request. The service goes on with that step by itself.")
    lines.extend(_begins_lines(run))
    if "next_try_ms" in run:
        lines.append(f"A step did not work, and the service tries it again at {_utc(run['next_try_ms'])}.")
    if handled := run.get("handled_failures"):
        why = [handled["reason"]]
        if "status" in handled:
            why.append(f"status {handled['status']}")
        if "detail_code" in handled:
            why.append(handled["detail_code"])
        lines.append(output.format_line_for_reading(
            f"Failures that the flow handled: {handled['count']}. The first: step {handled['step_id']} ({', '.join(why)})"
        ))
    return lines


# Why an accepted run has not begun yet.
_BEGINS_LATER = {
    "delayed": " Whoever started it asked for this delay.",
    "start_pace": " It waits because the organization asks for more starts now than its part of the region, "
                  "and begins sooner when there is room.",
}


def _begins_later(run):
    """When a run that was accepted for later begins, or nothing once that time is over"""
    at = run.get("not_before_ms", 0)
    return _utc(at) if run["state"] in ("active", "waiting") and at > time.time() * 1000 else ""


def _begins_lines(run):
    """When and why later, of a run or of the answer to a start"""
    at = _begins_later(run)
    return [f"The run was accepted, and begins at {at}.{_BEGINS_LATER.get(run.get('reason'), '')}"] if at else []


# Why a connection cannot sign in. A later service may have more codes: they are shown as they are.
_CANNOT_SIGN_IN = {
    "credential_incomplete": "its secret is not what the connection needs",
    "token_refused": "its token service refused the client",
}


# What an ok of connection check stands on.
_CHECKED = {
    "signed_in": "The service took the credential.",
    "form_only": "The secret has the right form. Nobody asked the service whether it takes it: only a call can tell.",
}


def _sign_in_shown(problems):
    """connection_problems in words. The code is one of theirs: the first in the order of the alphabet"""
    count, code = problems["count"], problems["code"]
    # token_refused.invalid_client: the cause follows after a dot, and has no words here.
    words = _CANNOT_SIGN_IN.get(code.partition(".")[0])
    why = f"{words} ({code})" if words else code
    return f"1 connection cannot sign in: {why}" if count == 1 else f"{count} connections cannot sign in. One of them: {why}"


# What holds starts by D&R rules, webhooks and schedules, or held or ended those that were lost, and what to do about it.
# A later service may have more of these: they are shown as they are.
_HOURLY = ("of an hourly limit of the policy", "Raise the limit, or make the rule more exact")
_START_LIMITS = {
    "max_starts_per_hour": _HOURLY,
    ("max_starts_per_hour", "workflow"): (
        "of the hourly limit of the workflow", "Raise it in the policy, or make the rule more exact",
    ),
    ("max_starts_per_hour", "organization"): (
        "the workflows without an hourly limit of their own used up the starts that they share",
        "Give the workflow its own max_starts_per_hour, or find the one that used them up",
    ),
    "max_events_per_hour": _HOURLY,
    "max_events_per_source_hour": _HOURLY,
    "start_pace": (
        "the organization asks for more starts than its part of the region",
        "Those that wait start later by themselves. To lose none, raise max_start_delay_seconds of the policy",
    ),
    "max_active": (
        "as many runs as the policy allows at once are or were under way",
        "Raise max_active of the policy, or make the runs shorter",
    ),
    "review": (
        "only an update of the policy allows them, and it waits for its review",
        "Approve or deny the update ({command} review list --state awaiting_review)",
    ),
    "queue_full": (
        "the queue of the workflow, or of one of its keys, was full",
        "Raise max_active of the policy, or max_total or max_per_key of its queue",
    ),
    "stopped": (
        "a person stopped the workflow while they waited",
        "Lift the stop, and start the workflow by hand for those that still matter",
    ),
    "paused": (
        "the policy was paused while they waited",
        "End the pause, and start the workflow by hand for those that still matter",
    ),
    "run_budget": ("the runs of the month were used up", "Raise the budget ({command} budget set)"),
    ("run_budget", "workflow"): (
        "the workflow used up its runs of the month", "Raise its budget ({command} budget set --workflow)",
    ),
    ("run_budget", "organization"): (
        "the organization used up its runs of the month", "Raise the budget of the organization ({command} budget set)",
    ),
    "platform_delay": (
        "of a fault or a delay of the service, not of a limit",
        "There is nothing to change in the workflow. To make up for a lost alert, start the workflow by hand",
    ),
}


def _start_limit(entry):
    """What held the starts of one entry, and what to do, or nothing for a cause that this version does not know"""
    return _START_LIMITS.get((entry["limit"], entry.get("scope"))) or _START_LIMITS.get(entry["limit"])


def _limit_shown(entry):
    """The starts that wait or were lost, and what holds or held them, in words"""
    waiting, lost, sources = entry["waiting"], entry.get("expired_last_hour"), entry.get("sources")
    limit, said = entry["limit"], []
    over = f", {sources}{'+' if sources >= 1000 else ''} source organizations over it" if sources else ""
    if not waiting and not lost:
        return f"0 waiting ({limit}){over}"
    if waiting:
        # The service stops counting there.
        more = "+" if limit == "review" and waiting >= 10_000 else ""
        said.append(f"{waiting}{more} waiting" + (f" since {_utc(entry['since_ms'])}" if "since_ms" in entry else ""))
    if lost:
        # Whether it goes on shows in when the last one was lost.
        said.append(f"{lost} lost" + (f" (the last at {_utc(entry['last_lost_ms'])})" if "last_lost_ms" in entry else ""))
    why = f"{known[0]} ({limit})" if (known := _start_limit(entry)) else f"of {limit}"
    return f"{', '.join(said)}, because {why}{over}"


def _limit_lines(limits, command="limacharlie workflow"):
    """The same with what to do about each, in the organization that command names"""
    return " ".join(
        f"{_limit_shown(entry)}." + (f" {known[1].replace('{command}', command)}." if (known := _start_limit(entry)) else "")
        for entry in limits
    )


# Why a start of a D&R rule did not fit the workflow, with the names of the inputs and without: the service leaves out names
# that may not be shown, and has none for inputs that are too large. A later service may have more reasons: they are shown as they are.
_RULE_FAULTS = {
    "input_missing": ("there was no value for inputs that the workflow requires: {}", "there was no value for an input that the workflow requires"),
    "input_invalid": ("the workflow does not take the value of these inputs: {}", "the inputs were too large, or the workflow does not take them"),
    "key_missing": ("the event had no value for the key",) * 2,
}


def _inputs_shown(names):
    """Inputs by their place, as a rule or a schema names them"""
    return output.format_line_for_reading(", ".join(names))


def _rule_fault_shown(entry):
    """The starts of D&R rules that did not fit the workflow for one reason, in words"""
    reason, names = entry["reason"], entry.get("inputs")
    words = reason + (f": {_inputs_shown(names)}" if names else "")
    if reason in _RULE_FAULTS:
        named, unnamed = _RULE_FAULTS[reason]
        words = f"{named.format(_inputs_shown(names)) if names else unnamed} ({reason})"
    # Without a name, the rule is one of another organization.
    whose = f"rule {entry['rule']}" if "rule" in entry else "a rule of another organization"
    return f"{entry['last_hour']} because {words}, the last at {_utc(entry['last_ms'])} by {whose}"


def _health_lines(result, oid, environment=None):
    """What stderr says about the numbers of one workflow, or of a list of them, of one organization"""
    lines, named = [], ("--env", environment) if environment else ()
    for health in result.get("items", [result]):
        of = f"{health['workflow']}: " if "items" in result else ""
        if unclear := health.get("needs_resolution"):
            # Without --oid it reads every organization of the caller.
            look = shlex.join([
                "limacharlie", *named, "workflow", "fleet", "attention", "--oid", oid,
                "--kind", "unclear", "--workflow", health["workflow"],
            ])
            lines.append(
                f"{of}Runs with an action of which nobody knows whether it was done: {'at least ' if unclear >= 1000 else ''}{unclear}. "
                f"To see them: {look}"
            )
        # A number is not there when it is 0, or when the service does not know it yet.
        held, dropped = (health.get(f"starts_{what}_last_hour", "0") for what in ("held", "dropped"))
        if held != "0" or dropped != "0":
            lines.append(
                f"{of}Starts can wait for the pace of the region or for an hourly limit. In the last hour {held} waited, and "
                f"{dropped} were dropped because they would have waited longer than max_start_delay_seconds of the policy."
            )
        if limits := health.get("starts_waiting_for_limit"):
            lines.append(
                f"{of}Starts by D&R rules, webhooks or schedules wait, or were lost in this clock hour or the one before. "
                f"{_limit_lines(limits, shlex.join(['limacharlie', *named, '--oid', oid, 'workflow']))}"
            )
        if faults := health.get("rule_faults"):
            lines.append(
                f"{of}D&R rules matched, and what they handed over does not fit the workflow, in this clock hour and the one before. "
                f"No run began for these. Change the rule or the input schema. {'; '.join(map(_rule_fault_shown, faults))}"
            )
        if (slow := health.get("slow_handoffs_last_hour", "0")) != "0":
            lines.append(f"{of}Steps that waited in the last hour because the service was slow to send their request: {slow}")
        if (waits := health.get("sandbox_waits")) and (waits["runs"] or waits.get("at_least")):
            few = "at least " if waits.get("at_least") else ""
            since = f", the first since {_utc(waits['since_ms'])}" if "since_ms" in waits else ""
            lines.append(
                f"{of}Runs with a Python step that has waited for a sandbox for more than 5 minutes: {few}{waits['runs']}{since}. "
                "They go on by themselves"
            )
        if problems := health.get("connection_problems"):
            more = f". workflow health get {health['workflow']} says which" if "items" in result else ""
            lines.append(f"{of}{_sign_in_shown(problems)}{more}")
        lines += [f"{of}Warning: {warning['message']}" for warning in health.get("monitor_warnings", ())]
    return [output.format_line_for_reading(line) for line in lines]


def _monitor_lines(result):
    """Why nobody got the message of an alert, each sentence once for a workflow, and whether the list is whole"""
    said = [f"{alert['workflow']}: {alert['detail']}" for alert in result["items"] if "detail" in alert]
    lines = [output.format_line_for_reading(line) for line in dict.fromkeys(said)]
    if result.get("incomplete"):
        lines.append("The list is not complete: the service could not read an alert that belongs here.")
    return lines


# Why a run has no recording.
_NO_RECORDING = {
    "not_recorded": "There is no recording: the policy that the run ran under records nothing (capture).",
    "expired": "There is no recording any more: it is past its retention (capture.retention_seconds).",
}


def _denied(ended):
    """Whether a run or step ended because a person denied it. The approval did its job, so this is no failure"""
    return ended.get("state") == "blocked" and ended.get("reason") == "denied"


def _state_shown(item):
    """The state of a run or step for a person, with its reason. --state takes the word blocked for a denied one"""
    if _denied(item):
        return "denied (blocked)"
    return item["state"] + (f" ({item['reason']})" if item.get("reason") else "")


def _run_row(run):
    """What a person looks for in a list of runs"""
    # A narrow table leaves out the last columns first, and those with an empty cell before them.
    return {
        "created (UTC)": _utc(run["created_ms"]).removesuffix(" UTC"),
        "state": _state_shown(run) + (f", begins {at}" if (at := _begins_later(run)) else "")
        + (f", for {_waits_shown(kinds)}" if (kinds := run.get("waits_for")) else ""),
        "subject": _about_shown(run),
        "workflow": run["workflow"],
        "run_id": run["run_id"],
    }


# Of a stop, a cancel and a revocation.
STAYS_DONE = (
    "What the workflow already did stays done. Hosts it isolated stay isolated until someone reconnects them."
)


# Why the target of an action is not shown.
_TARGET_WITHHELD = {"permission": "needs workflow.approve", "restricted_run": "hidden: an access tag (acl:) restricts the run"}


def _target_shown(change):
    """What a change was made to, as text: a sensor, or the name that the workflow gave"""
    if why := change.get("targets_withheld"):
        return _TARGET_WITHHELD.get(why, f"hidden ({why})")
    if "target_sensor" in change:
        return f"sensor {_sensor(change['target_sensor'])}"
    label = output.format_line_for_reading(change.get("target_label", change.get("connection", "")))
    # The label of a write into a case is its number.
    return f"case {label}" if change["operation"].startswith("cases.") and label.isdigit() else label or "-"


def _change_row(change):
    undo = change.get("undo", {})
    due = f" at {_utc(undo['due_ms'])}" if undo.get("state") == "owed" and "due_ms" in undo else ""
    return {
        "operation": _operation_shown(change),
        "state": change["state"]
        + (f" ({change['reason']})" if change.get("reason") else "")
        + (", says a person" if change.get("by_person") else "")
        + (", maybe not made by this run" if change.get("maker_unknown") else "")
        + (", stays isolated" if change.get("host_isolated") else ""),
        "target": _target_shown(change),
        "undo": undo.get("state", "-") + due,
        "step": change["at"]["step_id"],
        "workflow": change["workflow"],
        "sent": _utc(change["sent_ms"]),
        "ai_asks": ", ".join(change.get("ai_asks", ())) or "-",
        "run_id": change["run_id"],
        # Another run made this change before.
        **({"made_by_run_id": change["made_by_run_id"]} if "made_by_run_id" in change else {}),
    }


def _event_row(event):
    """One line of the history of a run"""
    return {
        # Without the fraction of the second.
        "committed": re.sub(r"\.\d+", "", event["committed_at"]),
        "step": _step(event["at"]),
        # What the step does. An event from before the service recorded it has none.
        **({"use": event["use"]} if "use" in event else {}),
        "state": _state_shown(event),
        **{k: event[k] for k in ("detail", "failure", "decision_note") if k in event},
        **({"by": by} if (by := event.get("decided_by_label") or event.get("decided_by")) else {}),
        "attempt": event["at"]["attempt"],
        "job_id": event["job_id"],
    }


def _change_lines(result):
    counts = result["counts"]
    # Where counting stopped, each number can be higher, a 0 as well.
    early = counts.get("at_least", False)
    few = "at least " if early else ""
    said = ", ".join(
        f"{few}{counts[k]} {k.replace('_', ' ')}" for k in ("applied", "not_applied", "unclear", "in_progress", "already_done")
        if counts[k]
    )
    if said:
        lines = [f"What the whole run changed: {said}."]
    else:
        lines = [] if early else ["No action went out that is in this list."]
    if early:
        lines.append("The service stopped counting early, so there may be more of every kind. To see all: --all")
    if not result["complete"]:
        lines.append("The run began before the service kept this list, so there may be more. See run events.")
    if hosts := counts["hosts_isolated"]:
        said = f"{few}1 host stays" if hosts == 1 else f"{few}{hosts} hosts stay"
        said = said[0].upper() + said[1:]
        lines.append(
            f"{said} isolated until someone reconnects {'it' if hosts == 1 else 'them'}. To list only that: --hosts-isolated"
        )
    elif early:
        lines.append("Hosts may stay isolated that were not counted. To list only them: --hosts-isolated --all")
    if counts["unclear"]:
        lines.append("Nobody knows whether an unclear action happened: look at its target, then use run reconcile.")
    reasons = {change.get("reason") for change in result["items"]}
    if "restored" in reasons:
        lines.append(
            "With the reason restored an action waits, because it may have been done before the service was restored from a "
            "backup. To decide: workflow held send or workflow held drop"
        )
    if "restored_unclear" in reasons:
        lines.append("With the reason restored_unclear nobody knows, since a restore, whether an action was done.")
    return lines


# What went wrong in a run is in a job of the same state.
_WENT_WRONG = ("failed", "timed_out", "blocked", "needs_resolution")
_CAUSES = 3


# How far back the history of an item is read for the step that was refused.
_HISTORY_PAGES = 5


def _refused_step(service, run, job):
    """The ID of the step that a service or an extension refused. A job whose handler raised the failure again stands at the `raise`"""
    at = job["at"]
    if "parent_id" not in job and not at["path"]:
        return run.get("failed_at", at)["step_id"]
    # The run names only the map of an item. The build calls a `raise` after the step whose failure it is.
    step = at["step_id"].removesuffix("_raise")
    if step != at["step_id"]:
        more = {}
        try:
            for _ in range(_HISTORY_PAGES):
                page = service.list_events(run_id=run["run_id"], job_id=job["job_id"], limit=100, **more)
                if any(event["at"]["step_id"] == step and event.get("failure") == job["reason"] for event in page["items"]):
                    return step
                if "cursor" not in page:
                    break
                more = {"cursor": page["cursor"]}
        except WorkflowsError:
            pass  # The run itself was read.
    return at["step_id"]


def _missing_value(job):
    """Which value a step needed that was not there, or nothing when the service does not name it"""
    if (value := job.get("missing_value")) is None:
        return None
    where = f"the value of step {value['step_id']}" if "step_id" in value else "a value from outside the steps, such as the run's input"
    return f"It needs {value['pointer'] or 'all'} of {where}"


def _denied_step(run):
    """The step that the person denied. It can be in a map or in a child run, whose jobs the run does not list"""
    if (step := run.get("denied_step")) is None:
        return ""
    use = f" ({step['use']})" if "use" in step else ""
    child = f" of its child workflow {step['workflow']}" if "workflow" in step else ""
    return output.format_line_for_reading(f", at step {step['step_id']}{use}{child}")


def _cause_lines(service, run):
    """Why a run went wrong or stands still, step by step, and the command to go on with"""
    state, run_id = run["state"], run["run_id"]
    if state not in _WENT_WRONG:
        return []
    look = f"limacharlie workflow run jobs --run-id {run_id}"
    lines = (
        [f"A person denied this run{_denied_step(run)}. That is no failure, so no count of failed runs has it."]
        if _denied(run) else []
    )
    told = len(lines)
    try:
        jobs = service.list_jobs(run_id=run_id, state=state, limit=_CAUSES)
    except WorkflowsError:
        # The run itself was read.
        return [*lines, f"To see why: {look} --state {state}"]
    for job in jobs["items"][:_CAUSES]:
        failure = job.get("failure", {})
        source = failure.get("step") or {}
        where = f" ({source['path']}:{source['line']})" if {"path", "line"} <= source.keys() else ""
        said = [job.get("reason"), failure.get("summary"), job.get("detail"), _missing_value(job)]
        lines.append(output.format_line_for_reading(
            f"Step {_step(job['at'])}{where} {job['state']}: {'. '.join(s.rstrip('.') for s in said if s) or 'no reason given'}"
        ))
        if hint := failure.get("hint"):
            lines.append(f"  {output.format_line_for_reading(hint)}")
        if job.get("reason") in ("http_refused", "extension_refused"):
            step = _refused_step(service, run, job)
            lines.append(
                f"  To see what the {'service' if job['reason'] == 'http_refused' else 'extension'} said (response): limacharlie "
                f"workflow run io --run-id {run_id} --job-id {job['job_id']} --step-id {step}"
            )
    if len(lines) == told:
        return [*lines, f"The cause is in another state or in a child run. To see all steps: {look} --all"]
    if jobs.get("cursor"):
        lines.append(f"There can be more: {look} --state {state} --all")
    recover = f"limacharlie workflow run recover --run-id {run_id} (needs workflow.run.get, workflow.approve and workflow.exec)"
    if again := next((job for job in jobs["items"] if job.get("can_recover")), None):
        lines.append(output.format_line_for_reading(
            f"To try the step {_step(again['at'])} once more, and let the run go on from it: {recover}"
        ))
    elif jobs.get("cursor") and state in ("failed", "blocked"):
        # They come in the order of their job IDs, so the last step of the run can be in a later page.
        lines.append(f"If the step that ended the run can be tried once more, this finds it and does so: {recover}")
    if state == "needs_resolution" and any("effect_id" in job for job in jobs["items"]):
        lines.append(
            "Nobody knows whether this action happened. Look at its destination, then say what you found: limacharlie "
            f"workflow run reconcile --run-id {run_id} --outcome applied (or not_applied) --evidence-ref TICKET"
        )
        if any(job.get("can_check_again") for job in jobs["items"]):
            lines.append("Or let the service look again itself: the same command with --outcome lookup")
        if not any(job.get("can_go_on") for job in jobs["items"]):
            lines.append("The run does not go on after that: what you say is only recorded.")
    return lines


# A run that ended this way did not get to a step that would reconnect a host.
_CUT_SHORT = ("cancelled", "failed", "timed_out", "blocked", "denied", "partial", "needs_resolution")


def _isolated_lines(service, run):
    """Which hosts a run that was cut short left isolated"""
    if run["state"] not in _CUT_SHORT:
        return []
    look = f"workflow run changes --run-id {run['run_id']} --hosts-isolated"
    try:
        found = service.list_run_changes(run_id=run["run_id"], hosts_isolated=True, limit=20)
    except WorkflowsError as exc:
        # The run itself was read. An older region has no such list.
        return [] if exc.reason_code == "NOT_SUPPORTED" else [f"To see which hosts it left isolated: {look}"]
    hosts, early = found["counts"]["hosts_isolated"], found["counts"].get("at_least", False)
    if not hosts and not early:
        return []
    if hosts:
        few = "at least " if early else ""
        lines = [f"Hosts that the run left isolated, until someone reconnects them: {few}{hosts}"]
    else:
        lines = ["The run changed more than the service counts, so it may have left hosts isolated."]
    lines += [
        f"  {_target_shown(change)}" + (" (nobody knows whether it was isolated)" if change["state"] == "unclear" else "")
        for change in found["items"]
    ]
    # A page can be short, or empty, and still not be the last.
    if early or hosts > len(found["items"]):
        lines.append(f"  All of them: {look} --all")
    return lines


# Lists that a table shows as rows with the columns a person needs. Without: the reply's own fields.
def _monitor_row(alert):
    """One alert, with the run to open and the step in it"""
    return {
        "workflow": alert["workflow"],
        "state": alert["state"] + (f" ({alert['reason']})" if alert.get("reason") else "")
        + (f", {alert['outcome']}" if "outcome" in alert else ""),
        "since": _utc(alert["changed_ms"]),
        "message": alert.get("message", "-") + (f" ({alert['detail_code']})" if "detail_code" in alert else ""),
        "step": alert.get("step_id", "-"),
        **({"raised": _utc(alert["raised_ms"])} if "raised_ms" in alert else {}),
        "run_id": alert.get("run_id", "-"),
    }


def _event_rows(events):
    """The history of a run. An answer to a question is no decision, so it says whose answer it was"""
    rows, waited = [], {}
    for event in events:
        row, job = _event_row(event), event["job_id"]
        if "by" in row and event["state"] == "completed" and waited.get(job) == "signal":
            row["by"] = f"answered by {row['by']}"
        waited[job] = event["state"]
        rows.append(row)
    return rows


def _each(row):
    return lambda items: [row(item) for item in items]


_ROWS = {"RunPage": _each(_run_row), "RunChanges": _each(_change_row), "EventPage": _event_rows, "Monitors": _each(_monitor_row)}


def _output_shown(ctx, result):
    """Print the values that a person asked to see below the table, whole: a cell would only count or cut them"""
    command_output(ctx, {k: v for k, v in result.items() if k not in ("fields", "reason", "deciders", "filled_headers", "cannot_send", "cannot_approve")})
    if not ctx.obj.quiet:
        if reason := result.get("reason"):
            click.echo(f"\nreason:\n  {output.format_line_for_reading(reason['text'])}")
        if deciders := result.get("deciders"):
            click.echo(f"\nwho may decide:\n{textwrap.indent(output.format_for_reading(deciders), '  ')}")
        if filled := result.get("filled_headers"):
            click.echo(f"\nheaders whose value the run fills:\n  {output.format_line_for_reading(', '.join(filled))}")
        click.echo("\nfields:")
        click.echo(textwrap.indent(output.format_for_reading(result["fields"]), "  "))


def _approval_lines(result):
    """One line per approval: its operation, on whose sensor, and which run to decide it with"""
    if "approval_id" in result:
        listed = [result]
    else:
        runs = result["items"] if isinstance(result.get("items"), list) else [result]
        listed = [a for run in runs for a in run.get("pending_approvals") or []]
    lines = []
    for approval in listed:
        said = [_operation_shown(approval)]
        if sensor := approval.get("target_sensor"):
            said[0] += f" on sensor {_sensor(sensor)}"
        # get_approval is asked with the run's own ID already.
        if approval is not result and "run_id" in approval:
            said.append(f"of a child run, decide it with --run-id {approval['run_id']}")
        if approval is not result and (may := decides_text(approval)):
            said.append(may)
            if approval.get("may_decide") is False and (deciders := approval.get("deciders")):
                more = f" and {approval['deciders_more']} more" if approval.get("deciders_more") else ""
                said.append(f"now it waits for {output.format_line_for_reading(' or '.join(deciders))}{more}")
        if isinstance(reason := approval.get("reason"), str):
            # In a list. An approval itself shows its reason below the table. The text comes last: it is the workflow's.
            said.append(f"reason: {output.format_line_for_reading(reason)}")
        lines.append(f"Approval {approval['approval_id']}: {', '.join(said)}")
    if any(run.get("more_approvals") for run in ([] if "approval_id" in result else runs)):
        lines.append("More approvals may wait than are listed (more_approvals).")
    return lines


def _outcome_lines(runs):
    """One line for each action of a list of runs of which nobody knows whether it was done, with the command that says it"""
    lines = []
    for run in runs:
        for item in run.get("pending_outcomes") or []:
            target = _target_shown(item)
            lines.append(
                f"Nobody knows whether {_operation_shown(item)}{'' if target == '-' else f' on {target}'} was done. Look there, then "
                f"say it: limacharlie workflow run reconcile --run-id {item.get('run_id', run['run_id'])} --job-id {item['job_id']} "
                "--outcome applied (or not_applied) --evidence-ref TICKET"
            )
    if any(run.get("more_outcomes") for run in runs):
        lines.append("More actions with an unknown outcome may wait than are listed (more_outcomes).")
    return lines


# What is wrong with the value of a request that the service would not send.
_CANNOT_SEND = {
    "empty": "is empty", "slash": "holds a slash or a backslash", "dots": "makes a part of the path . or ..",
}


def _cannot_send_lines(approval):
    """That an approval would send nothing, and why"""
    if (cannot := approval.get("cannot_send")) is None:
        return []
    why = ""
    if "param" in cannot and cannot["why"] in _CANNOT_SEND:
        why = f": the value of {output.format_line_for_reading(cannot['param'])} {_CANNOT_SEND[cannot['why']]}"
    return [f"This request cannot be sent{why}. Once approved, the step ends with invalid_request, and nothing goes out."]


# Why nobody can approve an approval now. A later service may have more reasons: they are shown as they are.
_CANNOT_APPROVE = {
    "connection_changed": "the connection of the action, or its Secret, was changed, replaced, turned off or deleted after the run began, or has expired",
}


def _decide_lines(result, run_id):
    """The next command for an approval that waits: look at it, and then decide it"""
    if why := result.get("cannot_approve"):
        # may_decide is about who may deny it.
        lines = [f"Nobody can approve this as things are now: {_CANNOT_APPROVE.get(why) or output.format_line_for_reading(why)}. It can only be denied."]
        if (may := decides_text(result)) and result.get("may_decide") is not True:
            return [*lines, f"{may[0].upper()}{may[1:]}"]
        return [
            f"{lines[0]} If the action is still needed, start the workflow again.",
            f"To deny it: limacharlie workflow run decide --run-id {run_id} --approval-id {result['approval_id']} --decision deny",
        ]
    if "approval_id" in result:
        may = decides_text(result)
        if may and result.get("may_decide") is not True:
            return [*_cannot_send_lines(result), f"{may[0].upper()}{may[1:]}"]
        return [
            *_cannot_send_lines(result),
            "To decide it: limacharlie workflow run decide "
            f"--run-id {run_id} --approval-id {result['approval_id']} --intent-sha256 {result['intent_sha256']} "
            "--decision approve (or deny)"
        ]
    if "pending_approvals" not in result and "approval" in (result.get("waits_for") or []):
        # Only the list has the approvals themselves, and it has top-level runs alone.
        where = (
            f"jobs --run-id {run_id} --state approval" if "parent_run_id" in result
            else f"list --waits-for approval --workflow {result['workflow']}"
        )
        return [f"To see the ID of what waits for approval (approval_id): limacharlie workflow run {where}"]
    return [
        f"To see what waits for approval: limacharlie workflow run approval --run-id {a.get('run_id', run_id)} "
        f"--approval-id {a['approval_id']}"
        for a in result.get("pending_approvals") or []
    ]


STOPPED = {"everything": "every workflow", "workflow": "a workflow", "package": "one version of a workflow"}


def _stop_lines(items):
    """One line for each stop that holds in a list of activations, with how to lift it"""
    stops = {}
    for item in items:
        # Only the answer about one workflow has the others that hold it too.
        for stop in (item.get("stop"), *item.get("other_stops", ())):
            if isinstance(stop, dict):
                stops.setdefault(stop["stop_id"], (stop, []))[1].append(item)
    lines = []
    for stop_id, (stop, held) in stops.items():
        name = held[0].get("workflow", "a workflow")
        child = stop.get("via_child")
        target = child or stop.get("workflow") or name
        what = {"package": f"One version of {target}", "workflow": target}.get(stop["scope"], "Every workflow")
        if child:
            what += f", a child workflow of {name},"
        orgs = {item["oid"] for item in held if "oid" in item}
        where = f" in {len(orgs)} organizations" if len(orgs) > 1 else ""
        # A stop does not always say who made it, and why.
        by = stop.get("by_label") or stop.get("by")
        by = f" by {output.format_line_for_reading(by)}" if by else ""
        why = f": {output.format_line_for_reading(stop['reason'])}" if "reason" in stop else "."
        lines.append(
            f"{what} is stopped{where} since {_utc(stop['at_ms'])}{by}{why}\n"
            f"  Lift it with limacharlie workflow fleet lift --stop-id {stop_id} --reason WHY, and --oid or --group"
        )
    if more := sum(item.get("other_stops_more", 0) for item in items):
        lines.append(f"{more} more {'stop holds' if more == 1 else 'stops hold'} it. They show once those above are lifted")
    return lines


def _earlier_stop_lines(items):
    """The stops that ended runs of a workflow and hold it no more, and how to see what these runs left behind"""
    lines = []
    for item in items:
        earlier = item.get("earlier_stops", ())
        for entry in earlier[:_CAUSES]:
            stop, lift = entry["stop"], entry.get("lifted")
            by = f" by {lift.get('by_label') or lift.get('by')}" if lift and (lift.get("by_label") or lift.get("by")) else ""
            over = (
                f"was lifted at {_utc(lift['at_ms'])}{by}" if lift
                else "is still in force, for a version or a child workflow that is no longer in use here"
            )
            lines.append(
                output.format_line_for_reading(f"A stop of {_utc(stop['at_ms'])} ended runs of {item.get('workflow', 'a workflow')}, and {over}") + "\n"
                f"  To see what they left behind: limacharlie workflow fleet stop-changes --stop-id {stop['stop_id']}, and --oid or --group"
            )
        if len(earlier) > _CAUSES or item.get("earlier_stops_more"):
            lines.append("There are more of these stops than stderr shows: see earlier_stops" + (
                ", which does not have all of them either" if item.get("earlier_stops_more") else ""
            ))
    return lines


def _standing_lines(items):
    """What goes on while an update is not approved, in a list of activations"""
    held = [item for item in items if isinstance(item.get("standing"), dict)]
    if not held:
        return []
    if len(items) > 1:
        idle = sum(item["standing"]["state"] != "ready" for item in held)
        return [
            f"{len(held)} of these are updates that nobody approved. New starts use the release before the update: see "
            "standing" + (f". For {idle} of them that release cannot start either" if idle else "")
        ]
    item, last = held[0], held[0]["standing"]
    since = f" and waits since {_utc(item['waiting_since_ms'])}" if "waiting_since_ms" in item else ""
    before, update = f"release {last['release_sha256']}", f"The update of {item['workflow']} is not approved{since}"
    lines = [
        f"{update}. New starts use the release before it, {before}"
        if last["state"] == "ready" else
        f"{update}, and the release before it cannot start either "
        f"({last.get('reason', last['state'])}): {before}"
    ]
    if lost := last.get("lost_triggers"):
        lines.append(f"The update took these ways to start it away: {', '.join(lost)}")
    return lines


def _live_lines(items):
    """Since when new starts use the release of a workflow, which can be long after the policy was saved"""
    # A list of workflows has it in its rows. Of a history, one release is live.
    live = [item for item in items if "live_since_ms" in item and item.get("state", "ready") == "ready"]
    if len(live) != 1 or len(items) > 1 and "workflow" in live[0]:
        return []
    return [f"New starts use release {live[0]['release_sha256']} since {_utc(live[0]['live_since_ms'])}"]


# What stderr says about the items of an answer, or about the one item that the answer is.
_SAID_OF_ITEMS = {
    **dict.fromkeys(
        ("get_activation_status", "list_activation_status"),
        (_stop_lines, _earlier_stop_lines, version_lines, repair_lines, _standing_lines, _live_lines, renewed_lines, expiry_lines),
    ),
    "list_releases": (renewed_release_lines,),
    "list_release_history": (_live_lines, renewed_release_lines),
}


# Why a release cannot use a connection any more.
_UNUSABLE = {
    "changed": "changed: the connection changed after the release was made.",
    "recreated": "recreated: the connection was deleted and made again after the release was made.",
    "secret_gone": "secret_gone: the Secret that the connection names is missing, turned off or expired, has an access tag "
    "(acl: or segment:), or was deleted and made again.",
}


def _uses_lines(result, first_page=True):
    """What a connection or a table is used by, what the last check of a connection found, and which releases lost it"""
    few = "at least " if result.get("incomplete") else ""
    lines = [
        f"Workflows that use it: {few}{result['affected_workflows']}. Their releases: {few}{result['affected_releases']}. "
        f"Runs of these that can still go on: {few}{result['active_runs']}."
    ]
    if "records" in result:
        most = "at least " if result.get("records_at_least") else ""
        lines.append(f"Records in the table: {most}{result['records']}." + (" They are lost when it is deleted." if result["records"] else ""))
    elif result["selector"] == "table" and first_page:
        # No number is no 0.
        lines.append(
            "How many records the table has is not known: they could not be counted, or the table is turned off, has expired, is gone "
            "or has an access tag."
        )
    if whys := dict.fromkeys(item["unusable_because"] for item in result["items"] if "unusable_because" in item):
        lines.append(
            "A release with unusable_because cannot use the connection any more: each of its unfinished runs ends blocked at its "
            "next call. " + " ".join(_UNUSABLE[why] for why in whys if why in _UNUSABLE)
        )
    if check := result.get("last_check"):
        found = "no problem found" if check["ok"] else f"it did not work ({check.get('code', 'no reason given')})"
        words = f" {_CHECKED[check['checked']]}" if check["ok"] and check.get("checked") in _CHECKED else ""
        lines.append(f"Last checked at {_utc(check['at_ms'])}: {found}.{words}")
    elif result["selector"] == "connection" and result["affected_releases"]:
        # The service has none for a connection that no release uses.
        lines.append(
            "No check of the connection is known, since it last changed or from the last 30 days: limacharlie workflow connection check"
        )
    return [output.format_line_for_reading(line) for line in lines]


def _list_lines(op, result):
    items = result["items"] if "items" in result else [result]
    return [line for say in _SAID_OF_ITEMS.get(op, ()) for line in say(items)]


def _counts(counts):
    # What went wrong first: a narrow table cuts the end.
    return ", ".join(f"{k}: {counts[k]}" for k in sorted(counts, key=lambda k: k == "completed"))


def _failed(document, model):
    """Whether a document reports a failure. A reply may have fields that this version does not know:
    they are shown, and never decide the exit status"""
    names = {"ok", "state", "blockers"}
    if model is not None:
        names &= DEFS[model]["properties"].keys()
    known = {k: document[k] for k in names if k in document}
    return bool(
        known.get("ok") is False
        or not (model == "Run" and _denied(document))
        and known.get("state")
        in {
            "incomplete",
            "nondeterministic",
            "blocked",
            "failed",
            "timed_out",
            "needs_resolution",
        }
        or known.get("blockers")
    )


def _output(ctx, result, *, discovery=False, model=None):
    if isinstance(result, _Raw):
        if not ctx.obj.quiet:
            click.echo(result, nl=False)
        return
    page = result if isinstance(result, _Page) else _Page()
    if isinstance(result, dict):
        result = {k: v for k, v in result.items() if k != "package" or "diagnostics" not in result}
    # A --filter expects the names of the JSON document.
    shown_as = None if output._filter_expr else ctx.obj.output_format or output.detect_output_format()
    table = shown_as == "table"
    if page.csv is not None and shown_as == "csv" and not output._fields:
        if not ctx.obj.quiet:
            click.echo(page.csv, nl=False)
    elif page.steps and table:
        _output_steps(ctx, result)
    elif page.document and table and not output._fields:
        if not ctx.obj.quiet:
            click.echo(output.format_for_reading(result))
    elif page.blocks is not None and table and not output._fields:
        for at, (title, rows) in enumerate(page.blocks):
            if not ctx.obj.quiet:
                click.echo("\n" * bool(at) + f"{title}:")
            command_output(ctx, rows)
    elif page.rows is not None and table and not output._fields:
        command_output(ctx, page.rows)
    elif model in {"ApprovalDetail", "Sample"} and table and not output._fields and "fields" in result:
        _output_shown(ctx, result)
    elif model in _ROWS and table and not output._fields and "items" in result:
        rows = _ROWS[model](result["items"])
        command_output(ctx, rows)
        if model in {"RunPage", "Monitors"} and output.cuts_column(rows, "run_id"):
            # Every other command about a run takes the whole ID.
            ids = [(next(iter(row.values())), row["run_id"]) for row in rows if row["run_id"] != "-"]
            _below(ctx, "run_id", "Run IDs", ids)
        if model == "EventPage":
            _below(ctx, "state", "Questions to an AI", [
                (_step(item["at"]), _question(item["ask"])) for item in result["items"] if "ask" in item
            ])
    else:
        command_output(ctx, result)
    if isinstance(result, dict) and model in (None, "ActivationStatus"):
        note_warnings(ctx, result)
        note_warnings(ctx, result.get("write"))
    # Below the list: a long one would scroll these away.
    if page.more:
        note(ctx, page.more)
    if page.problem:
        click.echo(page.problem, err=True)
    failed = page.failed
    if failed is None:
        failed = isinstance(result, dict) and _failed(result, model)
    if failed and not discovery:
        ctx.exit(page.exit_code)


_NO_PROJECT = (
    "there is no workflow.toml in this folder. Go to the folder of your project, or name it with --project. To begin a "
    "project: limacharlie workflow init"
)


def _at_a_terminal():
    return sys.stderr.isatty()


def _say_error(ctx, document, message, details=None):
    """Print why a command failed on stderr: text for a person at a terminal, and one JSON line for a program"""
    if not _at_a_terminal() or ctx.obj.output_format not in (None, "table"):
        click.echo(json.dumps(document), err=True)
        return
    details = details or {}
    lines = [f"Error: {message}"]
    code = "/".join(dict.fromkeys(details[k] for k in ("error_code", "reason_code", "detail_code") if details.get(k)))
    if code and code != message:
        lines.append(f"  Code: {code}")
    if field := details.get("field"):
        lines.append(f"  Field: {field}")
    if record := details.get("record") or details.get("stale_reference"):
        lines.append(f"  Record: {record['kind']} {record['name']}")
    if why := version_text(details):
        lines.append(f"  The saved version of the workflow {why}")
    if remedy := details.get("remedy"):
        lines.append(f"  Remedy: {remedy}")
    if unknown := details.get("unknown_fields"):
        lines.append(f"  Unknown fields: {', '.join(unknown)}")
    if details.get("retryable"):
        after = details.get("retry_after_ms")
        lines.append("  You can try again" + (f" in {-(-after // 1000)} seconds." if after else "."))
    if hint := details.get("hint"):
        # It can have a command on each line.
        lines += [f"  {line}" for line in hint.split("\n")]
    for line in lines:
        # A message can quote what a person or the service sent.
        click.echo(output.format_line_for_reading(line), err=True)


def _command(fn, *, discovery=False, model=None):
    """Make a click callback. model names the contract's reply that fn returns as the service sent it"""

    @click.pass_context
    @functools.wraps(fn)
    def command(ctx, *args, **kwargs):
        try:
            _output(ctx, fn(ctx, *args, **kwargs), discovery=discovery, model=model)
        except LimaCharlieError as exc:
            info = {"error": exc.raw_message, "status": exc.status_code}
            if isinstance(exc, WorkflowsError):
                if exc.message is not None:
                    info.update(error=exc.error_code, message=exc.message)
                info.update(
                    error_code=exc.error_code,
                    reason_code=exc.reason_code,
                    field=exc.field,
                    retryable=exc.retryable,
                    retry_after_ms=exc.retry_after_ms,
                )
                if exc.unknown_fields:
                    info["unknown_fields"] = exc.unknown_fields
                if exc.record is not None:
                    info["record"] = exc.record
                causes = (
                    "cannot_decide", "remedy", "stale_reference", "version_because", "version_expired_at_ms", "detail_code",
                )
                info.update({k: v for k in causes if (v := getattr(exc, k)) is not None})
                if exc.hint is not None:
                    info["hint"] = exc.hint
                elif too_old(exc):
                    info["hint"] = f"{TOO_OLD}."
                if exc.build_id is not None:
                    info.update(build_id=exc.build_id, hint=_refused_wait(ctx, exc))
                if exc.release_sha256 is not None:
                    # --back counts from the live release, which this write may have changed.
                    info.update(
                        release_sha256=exc.release_sha256,
                        hint=f"To try again use --to {exc.release_sha256}, not --back.",
                    )
            _say_error(ctx, info, info.get("message") or info["error"], info)
            ctx.exit(exc.exit_code)
        except BrokenPipeError:
            raise  # Whoever read the output has enough, as in `| head`. click ends the command without a word.
        except (ValueError, OSError, KeyError, RecursionError, TypeError) as exc:
            # Never echo input bytes, URLs, credentials or parser excerpts.
            message = str(exc) if type(exc) is ValueError else "invalid or unreadable workflow file"
            if isinstance(exc, OSError) and exc.filename and exc.strerror:
                message = f"cannot use the file {exc.filename}: {exc.strerror}"
            if isinstance(exc, FileNotFoundError) and exc.filename == "workflow.toml":
                message = _NO_PROJECT
            _say_error(ctx, {
                "version": 1, "ok": False, "diagnostics": [{"code": "invalid", "severity": "error", "message": message}],
            }, message)
            ctx.exit(4)

    return command


@click.group("workflow")
def group():
    """Publish projects, render Hive records and inspect activation status.

    Publish a locked project, then sync the rendered workflow and workflow_policy
    records. Writing an enabled policy activates it. With require_review
    a release waits for an approval. Whoever has workflow.approve may give it,
    also for a change that they saved.
    """


register_explain(
    "workflow",
    """Start with init, then lock, validate, build and test, without an account. The
compiler needs a CPython 3.13 on this machine. The first command that needs the
toolchain downloads and verifies it. Without internet access use tool install
with its files. Use schema NAME for exact request
shapes. Use render offline for two v3 records, publish for regional verification,
then sync push --hive-workflow --hive-workflow-policy. Writing the enabled policy
activates it. Inspect status get or status list. If require_review is true, a user or
API key with workflow.approve can use review target, then review approve or review
deny. Retain the same idempotency key on an uncertain submission.""",
)


def _parent(path):
    parent = group
    for name in path.split():
        if name not in parent.commands:
            parent.add_command(click.Group(name))
        parent = parent.commands[name]
    return parent


def _add(path, callback, params, help_text, *, discovery=False, model=None):
    prefix, _, name = path.rpartition(" ")
    _parent(prefix).add_command(
        click.Command(
            name, params=params, help=help_text, callback=_command(callback, discovery=discovery, model=model)
        )
    )


def _file(path, limit=MAX_REQUEST):
    if str(path) == "-":
        data = click.get_binary_stream("stdin").read(limit + 1)
        if len(data) > limit:
            raise ValueError("workflow file too large")
        return data
    return read_file(Path(path), limit)


def _doc(path):
    return loads(_file(path))


def _write(path, data):
    if str(path) == "-":
        raise ValueError("use a private output file")
    write_file(Path(path), data)


@_parent("tool").command("install")
@click.option("--binary", type=Path, help="Install this workflow-tool executable instead of downloading.")
@click.option("--manifest", type=Path, help="Platform manifest of --binary.")
@click.option(
    "--sha256",
    help="SHA-256 of the manifest from a source you trust independently of the files.",
)
@click.option(
    "--python",
    type=Path,
    help="Absolute path of a trusted local CPython 3.13 for the compiler. Required with --binary. "
    "Otherwise the first safe one is used: this Python, then PATH.",
)
@_command
def install(ctx, binary, manifest, sha256, python):
    """Install the toolchain that compiles and tests workflows.

    You seldom need this: the first command that needs the toolchain installs
    it. Run it to prepare an image or to choose the Python. Without options it
    downloads the toolchain of every generation that this version of limacharlie
    has, so any project builds there later. Their SHA-256 are in the package,
    and each is verified before it runs.

    For a machine without internet access, give --binary, --manifest, --sha256
    and --python, once for each generation that the locks of your projects are
    for. That never downloads or searches PATH. The digest pins the
    executable, platform, compiler, catalog and runtime pins. The interpreter
    is pinned in a private receipt.

    LC_NO_TOOLCHAIN_DOWNLOAD=1 turns every download off.
    """
    given = [binary, manifest, sha256]
    if not any(given):
        return {"generations": Toolchain.install_release(python)}
    if not all([*given, python]):
        raise ValueError("installing from files needs --binary, --manifest, --sha256 and --python together")
    return {"generations": [Toolchain.install(binary, manifest, sha256, python)]}


@_parent("tool").command("verify")
@_command
def verify(ctx):
    """Recheck the distributor pins, the local compiler Python and the catalog.

    It checks the toolchain of every generation that is installed. missing has
    the generations of this version of limacharlie that are not: the first
    command that needs one downloads it.
    """
    verified, missing = Toolchain.verify_all()
    return {"generations": verified, "missing": missing}


@group.command("schema")
@click.argument("name")
@_command
def schema(ctx, name):
    """Show a public operation, or the schema of a named type. Offline.

    They are those of the newest generation of the toolchain.

    A type comes with the types that it refers to, and no others.

    For an operation such as cases.create@2 (without a version: the newest) it
    has the input and output types, the permissions of the API key, the
    extension that the policy must grant, the limits, and why it can fail.
    """
    if name in ROUTES:
        name = ROUTES[name]["request"]
    if name in newest().defs:
        return {**SCHEMA, "$ref": "#/$defs/" + name, "$defs": referenced(name)}
    if "@" not in name and "." not in name:
        near = difflib.get_close_matches(name, DEFS, 1, 0.7)
        raise ValueError(f"{name!r} is not a named type" + (f": did you mean {near[0]}?" if near else ""))
    return describe_operation(name)


def _has_account(ctx):
    creds = resolve_credentials(oid=ctx.obj.oid, environment=ctx.obj.environment)
    return bool(creds["oid"] and (creds["api_key"] or creds["oauth"]))


@_parent("template").command("list")
@click.option("--offline", is_flag=True, help="Only the built-in templates. Never contacts the service.")
@_command
def templates(ctx, offline):
    """List the templates that init takes.

    Two are built in and need no account. With an organization and its
    credentials, the list also has the templates of the service (source:
    service), which needs workflow.get. Nothing is uploaded.
    """
    project = WorkflowProject()
    if offline:
        return project.templates()
    if not _has_account(ctx):
        note(ctx, "These are the built-in templates. To see those of the service too, log in and set an organization.")
        return project.templates()
    try:
        starters = _authored(_get_workflows(ctx).get_authoring_catalog, newest().id)["starters"]
    except LimaCharlieError:
        note(ctx, "The templates of the service cannot be read. --offline lists the built-in ones.")
        raise
    return project.templates(starters)


@group.command("init")
@click.option("--template", default="decision@1", show_default=True, help="An id of template list.")
@click.option("--template-sha256", help="Expected hash: the project_sha256 of template list, or of an earlier init.")
@click.argument("directory", type=Path)
@_command
def init(ctx, directory, template, template_sha256):
    """Create a new project from a template, with synthetic cases and editor stubs.

    The workflow gets the name of DIRECTORY, if a record can have that name.
    Else it keeps the template's: change name in workflow.toml.

    Its deployment/grants.json is a start for render --policy-file: set identity
    and monitor.channel in it to hear about failed runs, or delete them.

    The built-in templates need no account. Any other comes from the service,
    which takes an organization, its credentials and workflow.get.
    """
    starter = None
    if not built_in(template):
        if not _has_account(ctx):
            raise ValueError(
                f"{template!r} is not a built-in template ({', '.join(TEMPLATES)}): to get it from the service, "
                "log in and set an organization"
            )
        service = _get_workflows(ctx)
        try:
            starter = _authored(functools.partial(service.get_starter, name=template), newest().id)
        except WorkflowsError as exc:
            # A 404 can also mean that the region doesn't have this call yet: then the list has the template.
            if exc.status_code != 404 or any(
                row["name"] == template for row in _authored(service.get_authoring_catalog, newest().id)["starters"]
            ):
                raise
            raise ValueError(f"the service has no template {template!r}: see limacharlie workflow template list") from None
    made = WorkflowProject(directory).init(template=template, template_sha256=template_sha256, starter=starter)
    page = _Page({"project": str(directory), "project_sha256": made})
    page.more = f"Next: cd {shlex.quote(str(directory))}, then limacharlie workflow lock and limacharlie workflow test"
    return page


_STRICT_HELP = "A warning fails the command, for a job in CI: a setting without effect, a grant that is missing."
_COUNT_HELP = (
    " When the flow could start more activities than a build may, it also runs the test suite to count them, "
    "which runs the project's code."
)
_WRITES = (
    "Tests of this project write cases with write_case, so `limacharlie workflow test` may already bring the suite up to date."
)
_RULES_HELP = (
    "File or folder with D&R rules as YAML. Of those that start this workflow it checks the inputs against the input "
    "schema, the fields that they read, and that a rule on events names them (event or events). The service checks more "
    "when you save a rule, and has the last word. With --profile-file or --policy-file it also reads "
    "workflow_connection records, for what the service refuses in the connections and in the calls that use them. "
    "Repeatable. The project folder is always read."
)


def _findings(root, profile, policy, rules):
    """Compare a project with its profile, its policy and the rules that start it, offline"""
    doc, files = collect(Path(root), locked=False, check_suite=False)
    found = [] if profile is None else check_profile(doc, files, profile)
    if policy is not None:
        found += check_policy(doc, policy, profile, files) + check_settings(doc, files, policy)
    found += check_sandbox(doc, files) + check_requests(doc, files) + check_clouds(doc, files, [Path(root), *rules], profile, policy)
    return found + check_rules(doc, files, doc.get("name", ""), [Path(root), *rules], policy)


def _strictly(found, strict):
    """With --strict a warning is an error, so that a job in CI stops at it. Not one that code can have a good reason for"""
    return [f if f["code"] == LIMIT else {**f, "severity": "error"} for f in found] if strict else found


def _check_around(root, result, profile_file, policy_file, rules, strict=False):
    """Add what validate finds around the package to its result"""
    # A suite without a case says nothing about the flow, which compiled, or about what is around it.
    if not result["ok"] and [d["code"] for d in result["diagnostics"] if d["severity"] == "error"] != ["no_case"]:
        return
    profile = _doc(profile_file) if profile_file else None
    policy = _doc(policy_file) if policy_file else None
    if profile is not None or policy is not None:
        # The rules of the records themselves, which render has too. They are the same for every package.
        _records(sha256(b""), "check", profile or {}, "default", policy)
    found = _strictly([*result.get("diagnostics", []), *_findings(root, profile, policy, rules)], strict)
    result["diagnostics"] = found
    result["ok"] = not any(f["severity"] == "error" for f in found)


def _note_rules(ctx, project, rules):
    """Say on stderr which rules beside the project, or in --rules, start its workflow"""
    doc = toml((project.root / "workflow.toml").read_bytes())
    found = [where for where, *_ in start_rules(str(doc.get("name", "")), [project.root, *rules])[0]]
    if found:
        more = f", and {len(found) - 5} more" if len(found) > 5 else ""
        note(ctx, output.format_line_for_reading(f"Rules here that start it: {', '.join(found[:5])}{more}"))
    elif rules:
        note(ctx, f"No rule in --rules starts the workflow {doc.get('name')}: its action would be start workflow, with this name.")


def _note_starts(ctx, project):
    """Print the next starts of the project's schedule to stderr"""
    schedule = toml((project.root / "workflow.toml").read_bytes()).get("schedule")
    if not schedule:
        return
    try:
        starts = next_starts(schedule["cron"], schedule["timezone"])
    except NoTimeZones as exc:
        note(ctx, f"The time zone and the next starts of the schedule are not checked: {exc}")
        return
    zone = schedule["timezone"]
    shown = [s.strftime("%a %Y-%m-%d %H:%M") + ("" if zone == "UTC" else f" ({s.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC)") for s in starts]
    note(ctx, f"Next starts, in {zone}: {', '.join(shown)}")


def _say_moved(before, lock):
    """Say on stderr, also with --quiet, that a lock is for another generation than before"""
    if before is None:
        return
    old, new = None, find(lock).epoch
    with suppress(ValueError):
        old = find(loads(before))
    if old is None:
        was = "a generation that this version of limacharlie does not have"
    elif old.epoch != new:
        was = f"generation {old.epoch}"
    else:
        return
    click.echo(f"workflow.lock was for {was}, and is now for generation {new} of the toolchain.", err=True)


def _say_who_writes(result, root):
    """Add to the hint of a suite that is behind the flow that the project's tests write it, when they do"""
    wrong = [d for d in result.get("diagnostics") or () if d["code"] == "invalid_suite"]
    for file in [*root.glob("*.py"), *root.glob("tests/**/*.py")] if wrong else []:
        with suppress(OSError):  # A hint is no reason to stop.
            if re.search(rb"^[^#\n]*\bwrite_case\(", file.read_bytes(), re.M):
                for d in wrong:
                    d["hint"] = f"{d.get('hint') or HINTS['invalid_suite']} {_WRITES}"
                return


def _project_command(name, description):
    def run(
        ctx, project, wheels_dir, locked=True, out=None, profile_file=None, policy_file=None, rules=(), strict=False,
        upgrade=False, generation=None,
    ):
        p = WorkflowProject(project, wheels_dir=wheels_dir)
        if name == "lock":
            before = None
            with suppress(OSError):
                before = (p.root / "workflow.lock").read_bytes()
            lock = p.lock(upgrade=upgrade, generation=generation)
            if canonical(lock) == before:
                note(ctx, f"workflow.lock did not change: it fits the project and limacharlie {__version__}, for generation "
                          f"{find(lock).epoch} of the toolchain. If the service refuses it as made for another version, "
                          f"first {UPDATE}, then lock again with --upgrade.")
            _say_moved(before, lock)
            _note_starts(ctx, p)
            return lock
        if name in ("validate", "build"):
            result = p.validate() if name == "validate" else p.build(out)
            if name == "validate":
                _note_starts(ctx, p)
                _check_around(p.root, result, profile_file, policy_file, rules, strict)
                if strict and result["ok"] and (wrong := _count_suite(ctx, p.root, wheels_dir)):
                    result["diagnostics"], result["ok"] = [*result["diagnostics"], wrong], False
            _say_who_writes(result, p.root)
            _explain_diagnostics(ctx, result, p.root)
            if name == "build":
                return result
            if result["ok"]:
                _note_rules(ctx, p, rules)
            # The plan is for `workflow graph`: nobody reads it here.
            return {key: result[key] for key in ("version", "ok", "diagnostics") if key in result}
        if name == "vendor":
            return {"wheels": p.vendor(out)}
        p.stubs(out)
        return {"stubs": str(out)}

    params = [
        click.Option(["--project"], type=Path, default="."),
        click.Option(["--wheels-dir"], type=Path),
    ]
    if name != "lock":
        params.append(
            click.Option(
                ["--locked"], is_flag=True, default=True, help="Always require an exact lock."
            )
        )
    if name == "validate":
        params += [
            click.Option(["--profile-file"], help="Also check this profile, as JSON, against the project."),
            click.Option(["--policy-file"], help="Also check these grants, as JSON: they must cover what the package uses."),
            click.Option(["--rules"], type=Path, multiple=True, help=_RULES_HELP),
            click.Option(["--strict"], is_flag=True, help=_STRICT_HELP + _COUNT_HELP),
        ]
    if name == "lock":
        params += [
            click.Option(["--upgrade"], is_flag=True, help="Move the project to the newest generation of the toolchain."),
            click.Option(["--generation"], type=int, hidden=True, help="Move the project to this generation."),
        ]
    if name in {"build", "vendor", "stubs"}:
        params.append(click.Option(["--out"], type=Path, required=True))
    _add(name, run, params, description)


_project_command(
    "lock",
    """Verify the offline pylock and freeze the toolchain.

    A project keeps the generation of the toolchain that its lock is for, so
    this only follows what changed in the project. A new project gets the newest.
    To use what a newer generation adds, run it with --upgrade. When the
    generation changes, stderr says so.
    """,
)
_project_command("validate", "Validate locked source files without importing them, unless --strict has to count.")
_project_command("build", "Write the verified immutable Bundle to a file.")
_project_command("vendor", "Copy locked wheels to a new directory.")
_project_command("stubs", "Generate project input, config, read and activity editor hints.")


@group.command("digest")
@click.option("--package", required=True)
@_command
def digest(ctx, package):
    """Verify a bundle and show its artifact digest."""
    return {"artifact_sha256": WorkflowProject().digest(_doc(package))}


def _explain_diagnostics(ctx, result, root):
    """Print compiler-style diagnostics (file:line:col, source line, caret) to stderr.

    Only for human output: JSON and YAML keep stderr clean, and their
    diagnostics already carry the file and byte span.
    """
    from ..output import detect_output_format
    from ..workflow.diagnostics import render as render_diagnostics

    if (ctx.obj.output_format or detect_output_format()) != "table":
        return
    # Also of a build that passed: it can have warnings.
    if isinstance(result, dict) and result.get("diagnostics"):
        if not ctx.obj.quiet:
            click.echo(render_diagnostics(result["diagnostics"], root), err=True)


@group.command(
    "test", context_settings={"ignore_unknown_options": True, "allow_extra_args": True}
)
@click.option("--project", type=Path, default=".", show_default=True)
@click.option("--package", help="Test only this bundle's embedded JSON suite (no pytest).")
@click.option("--case", help="Select SUITE/CASE of the JSON suite.")
@click.option("--junit", type=Path, help="Write a JUnit XML report.")
@click.option("--no-suite", is_flag=True, help="Run only pytest, not the embedded JSON suite cases.")
@click.option(
    "--child",
    "children",
    type=Path,
    multiple=True,
    help="Project directory of a child workflow, to run it for the calls that no fake answers. Repeatable. "
    "It must build the package that the lock pins.",
)
@click.option("--wheels-dir", type=Path, help="Folder with the wheels of pylock.toml, of the project and its children. "
              "Without it, wheels in each project.")
@click.option("--no-install", is_flag=True, help="Test with the packages that this Python has, and install none.")
@click.argument("pytest_args", nargs=-1, type=click.UNPROCESSED)
@_command
def test(ctx, project, package, case, junit, no_suite, children, wheels_dir, no_install, pytest_args):
    """Run the project's pytest tests and every JSON suite case, offline.

    Flows run in the installed workflow-tool's simulator (the regional build's)
    on a virtual clock; activities run in this Python, so coverage and fixtures
    work. Reads, effects, tables, signals and events come from in-memory fakes
    (limacharlie.workflow.testing). Nothing is uploaded. Extra arguments go to
    pytest, for example: workflow test -- -k keyed --cov=. An activity can open
    no connection and write no file here, as on the platform. The packages
    of pylock.toml come into a folder of their own, in the versions of the
    lock, unless this Python has them. The packages of limacharlie stay as
    they are. A folder that no test used for 30 days is removed. pytest started
    by hand and an editor do not see it. The result names it as packages_dir:
    give it to pytest as --workflow-packages, and to an editor as one more
    folder to search for modules. It is another one after the lock changed. A
    suite case that calls a child workflow without faking it runs the project given with
    --child. Without one it is reported as "not decided locally" and the
    command does not succeed: the regional build runs the real child. A suite
    that starts more activities than a build may start fails too. When the
    tests change the suite, with write_case, everything runs once more. Local
    reports never confer release authority.
    """
    if package is not None:
        if children:
            raise ValueError("--child needs the project of the parent: use --project, not --package")
        if wheels_dir:
            raise ValueError("--wheels-dir is for --project: a package has its wheels in its lock")
        try:
            result = WorkflowProject().test(_doc(package), case=case, junit_path=junit)
            open_cases = [r for r in result.get("reports", []) if not r["passed"]]
            if open_cases and all(r["state"] == "not_decided" for r in open_cases):
                result["not_decided_locally"] = True
            return result
        except (ValueError, OSError, KeyError, RecursionError, TypeError):
            if junit is not None:
                from ..workflow.project import junit as harness_report

                write_file(junit, harness_report({"ok": False}))
            raise
    return _run_pytest(ctx, project, case, junit, no_suite, list(pytest_args), children, wheels_dir, no_install)


# pytest's exit status after Ctrl-C.
_INTERRUPTED = 2


def _suite(root):
    """The JSON suite of a project as it is now. None without one, which pytest then reports"""
    with suppress(OSError, ValueError, KeyError, TypeError):
        return (root / toml((root / "workflow.toml").read_bytes())["suite"]).read_bytes()
    return None


def _run_pytest(ctx, project, case, junit, no_suite, extra, children=(), wheels_dir=None, no_install=False):
    import importlib.util
    import subprocess
    import sys

    if importlib.util.find_spec("pytest") is None:
        raise ValueError("workflow test needs pytest: pip install pytest")
    from ..workflow.testing.plugin import NOT_DECIDED_EXIT

    root = Path(project).resolve()
    if not (root / "workflow.toml").is_file():
        raise ValueError(_NO_PROJECT)
    from ..workflow.dependencies import KEPT, other_versions
    from ..workflow.testpackages import packages

    roots = [root, *(child.resolve() for child in children)]
    if wrong := other_versions(roots, only=None if no_install else KEPT):
        raise ValueError(wrong)
    if not no_suite:
        # Install it here if needed: pytest would hide the line that says so.
        needed = [WorkflowProject(p).generation() or newest() for p in (root, *children)]
        for generation in {g.epoch: g for g in needed}.values():
            Toolchain(generation)
    # The project is the working directory, not an argument: a test path after
    # -- then selects only that path.
    args = [sys.executable, "-m", "pytest", "-p", "limacharlie.workflow.testing.plugin"]
    args.extend(["--workflow-project", str(root)])
    for child in children:
        args.extend(["--workflow-child", str(child.resolve())])
    if wheels_dir:
        args.extend(["--workflow-wheels-dir", str(wheels_dir.resolve())])
    if case:
        args.extend(["--workflow-case", case])
    elif not no_suite:
        args.append("--workflow-suite")
    if junit is not None:
        args.extend(["--junitxml", str(Path(junit).resolve())])
    args.extend(extra)
    with nullcontext() if no_install else packages(
        roots, wheels_dir and wheels_dir.resolve(), lambda text: note(ctx, text)
    ) as folder:
        if folder:
            args[5:5] = ["--workflow-packages", str(folder)]
        before = None if no_suite else _suite(root)
        # pytest's report goes to stderr so stdout carries only this command's result.
        code = subprocess.call(args, cwd=root, stdout=2)
        if code != _INTERRUPTED and not no_suite and _suite(root) != before:
            # The cases that ran are those of before. Once only: a test may write another case each time.
            note(ctx, "The tests changed the JSON suite, so everything runs once more, with the suite as it is now.")
            code = subprocess.call(args, cwd=root, stdout=2)
    result = {"ok": code == 0, "pytest_exit_code": code, "project": str(root)}
    if folder:
        result["packages_dir"] = str(folder)
    if code == NOT_DECIDED_EXIT:
        # Nothing failed, but a case needs the regional build, or a fake, to say anything.
        result["not_decided_locally"] = True
    return result


@group.command("simulate")
@click.option("--package", required=True)
@click.option("--case")
@click.option("--suite")
@_command
def simulate(ctx, package, case, suite):
    """Run offline diagnostics with an optional version 3 suite."""
    return WorkflowProject().simulate(
        _doc(package), suite=_doc(suite) if suite else None, case=case
    )


@group.command("replay")
@click.option("--package", required=True)
@click.option("--evidence", required=True)
@click.option("--candidate")
@_command
def replay(ctx, package, evidence, candidate):
    """Replay a deliberately exported observation bundle offline."""
    return WorkflowProject().replay(
        _doc(package), _doc(evidence), candidate=_doc(candidate) if candidate else None
    )


@group.command("package-sha256")
@click.option("--project", type=Path, default=".")
@click.option("--wheels-dir", type=Path)
@_command
def package_digest(ctx, project, wheels_dir):
    """Hash a locked project and its wheels offline."""
    return {"package_sha256": package_sha256(project, wheels_dir=wheels_dir)}


@group.command("profile-sha256")
@click.option("--file", required=True, help="One non-secret profile as JSON.")
@_command
def profile_digest(ctx, file):
    """Hash a profile offline, including all nested configuration values."""
    return {"profile_sha256": profile_sha256(_doc(file))}


@group.command("save")
@click.argument("name")
@click.option("--package-sha256", required=True)
@click.option("--bindings-file", required=True, help="A JSON map of non-secret profiles.")
@click.option("--etag", required=True, help="Observed candidate etag, or 0 for create only.")
@click.option(
    "--expected-version", required=True, help="Observed write version; empty for creation."
)
@_command
def save(ctx, name, package_sha256, bindings_file, etag, expected_version):
    """Save a workflow candidate with workflow.get and workflow.set. Does not change policy."""
    return _get_workflows(ctx).save_workflow(
        name, package_sha256, _doc(bindings_file), etag=etag, expected_version=expected_version
    )


@_parent("policy").command("draft")
@click.option("--project", type=Path, default=".", show_default=True)
@click.option("--profile-file", help="The profile that the policy will select, for the names of its records.")
@click.option("--rules", type=Path, multiple=True, help="File or folder with the D&R rules that start it, for dr_rules. Repeatable.")
@click.option(
    "--rule-name", "rule_names", multiple=True,
    help="A D&R rule that starts it, such as my-rule or managed.my-rule, for dr_rules. For a file in the form of dr set, "
    "which has no name. Repeatable.",
)
@click.option("--out", type=Path, help="Write the policy to this new file.")
@_command
def draft_command(ctx, project, profile_file, rules, rule_names, out):
    """Write the smallest policy that a project needs, for render --policy-file. Offline.

    It has only grants: what the package declares and nothing else. What only
    you know has a placeholder, or a name taken from the project, and stderr
    lists it.
    """
    doc, files = collect(project, locked=False, check_suite=False)
    profile = _doc(profile_file) if profile_file else None
    started, _ = start_rules(doc.get("name", ""), [project, *rules])
    if rule_names and "dr" not in doc.get("triggers", []):
        raise ValueError("no rule can start this workflow: triggers in workflow.toml does not have dr")
    named = [rule if rule.startswith(("general.", "managed.", "service.")) else f"general.{rule}" for rule in rule_names]
    policy, todo = draft_policy(doc, profile, [*named, *(rule for _, rule, *_ in started if rule)], files)
    if out is not None:
        with open(out, "x", encoding="utf-8") as f:
            f.write(json.dumps(policy, indent=2) + "\n")
    for line in todo:
        note(ctx, f"Set {line}")
    note(ctx, "Nobody can see what the steps of a run take and return. To see that with run io, add inspect_step_values: true and "
              "inspect_seconds (such as 86400, for a day).")
    return policy if out is None else {"policy": str(out)}


@_parent("policy").command("set")
@click.argument("name")
@click.option("--file", required=True, help="Complete v3 policy data as JSON.")
@click.option("--etag", required=True, help="Observed policy etag or 0 for creation.")
@click.option(
    "--expected-version", required=True, help="Observed write version, empty for creation."
)
@_command
def set_policy(ctx, name, file, etag, expected_version):
    """Write policy with workflow_policy.set. An enabled policy activates on write."""
    return _get_workflows(ctx).save_policy(
        name, _doc(file), etag=etag, expected_version=expected_version
    )


def _control_options():
    """An option for each live control of a policy: (flag, control, field of monitor or queue, whether a duration)"""
    policy = DEFS["Policy"]["properties"]

    def kind(field):
        return DEFS[field["$ref"].rsplit("/", 1)[-1]] if "$ref" in field else field

    for key in LIVE_CONTROLS:
        outer = kind(policy[key])
        nested = outer.get("type") == "object"
        for name, field in outer["properties"].items() if nested else [(key, outer)]:
            field = kind(field)
            if field["type"] not in ("boolean", "integer", "string"):
                continue
            timed = name.endswith("_seconds")
            flag = "-".join([key] * nested + [name.removesuffix("_seconds")]).replace("_", "-")
            yield flag, key, name if nested else None, field["type"], timed


_CONTROL_HELP = {
    "paused": "Start no runs. The runs that go on are not touched.",
    "max-start-delay": "How late a run may still begin when the service was away: 2h by default, at most 6h, 0 for never late.",
    "keep-releases": "How many releases rollback can go back to.",
    "owner": "Who answers for the workflow.",
    "queue-ttl": "How long an event for a key may wait.",
    "monitor-channel": "The feedback channel that gets the messages below.",
    "monitor-failures": "Send a message when runs fail, or when a person has to settle an action whose outcome nobody knows.",
    "monitor-approvals": "Send a message when a run starts to wait for an approval.",
    "monitor-approval-channel": "Another feedback channel for the messages about approvals and questions.",
    "monitor-silence": "Send a message when nothing started for this long.",
    "monitor-slow": "Send a message when a run takes longer than this.",
    "monitor-volume-per-hour": "Send a message when more runs than this start in an hour.",
    "monitor-backlog-runs": "Send a message when more runs than this wait for capacity.",
    "monitor-queue-depth": "Send a message when more events than this are queued.",
    "monitor-lag": "Send a message when runs start later than this after they were due.",
}
_CONTROLS = {flag.replace("-", "_"): (flag, *rest) for flag, *rest in _control_options()}


# The controls that --unset takes and that have no option of their own, or one that repeats.
_UNSET_WHOLE = ("monitor", "queue", "source-orgs", "approvers")


def _update_policy(ctx, name, file, unset, approvers=(), **values):
    controls = _doc(file) if file else {}
    if not isinstance(controls, dict):
        raise ValueError("expected an object with live controls")

    def change(key, field, value):
        if field is None:
            if key in controls:
                raise ValueError("control given twice")
            controls[key] = value
            return
        inner = controls.setdefault(key, {})
        if not isinstance(inner, dict) or field in inner:
            raise ValueError("control given twice")
        inner[field] = value

    for option, value in values.items():
        if value is not None:
            _, key, field, _, timed = _CONTROLS[option]
            change(key, field, parse_duration(value, most=None) if timed else value)
    if approvers:
        change("approvers", None, list(dict.fromkeys(approvers)))
    for flag in unset:
        if flag in _UNSET_WHOLE:
            change(flag.replace("-", "_"), None, None)
        else:
            _, key, field, _, _ = _CONTROLS[flag.replace("-", "_")]
            change(key, field, None)
    if not controls:
        raise ValueError("give at least one control to change")
    result = _get_workflows(ctx).update_controls(name, controls)
    if controls.get("approvers"):
        note(ctx, "Nobody checks these approvers: one with a typing error is saved, and that person cannot decide.")
    return result


_add(
    "policy update",
    _update_policy,
    [
        click.Argument(["name"]),
        *(
            click.Option(
                [f"--{flag}/--no-{flag}" if kind == "boolean" else f"--{flag}"],
                default=None,
                type={"integer": int, "string": str}.get(kind) if not timed else str,
                metavar="DURATION" if timed else None,
                help=_CONTROL_HELP.get(flag),
            )
            for flag, _, _, kind, timed in _CONTROLS.values()
        ),
        click.Option(
            ["--approver", "approvers"],
            multiple=True,
            metavar="EMAIL",
            help="Only these people may decide the approvals of the workflow (repeat). key:ID names an API key of the "
            "organization. The whole list: it replaces the one before.",
        ),
        click.Option(
            ["--unset"],
            multiple=True,
            type=click.Choice(sorted([*(flag for flag, *_ in _CONTROLS.values()), *_UNSET_WHOLE])),
            metavar="CONTROL",
            help="Remove this control, which brings its default back (repeat): max-start-delay, monitor, monitor-silence, ...",
        ),
        click.Option(["--file"], help="Controls as JSON, or - for stdin, such as {\"source_orgs\": [...]}. null removes one."),
    ],
    "Change live controls of a policy, and nothing else of it.",
)
register_explain(
    "workflow.policy.update",
    "Needs workflow_policy.get and workflow_policy.set. Changes only what you name of the live controls: paused, the "
    "max_* limits, queue, source_orgs, keep_releases, max_start_delay_seconds, owner, monitor and approvers. The release stays the "
    "same and needs no new review. A duration is 90, 90s, 15m, 2h or 1d. The write is conditional: when somebody changed the policy "
    "in between it is refused with a conflict, and you run the command again. When Git Sync or sync push writes the "
    "policy, change its file too, or the next push takes the change back. Examples: limacharlie workflow policy update triage "
    "--monitor-channel soc --monitor-failures --monitor-approvals; limacharlie workflow policy update triage "
    "--max-start-delay 30m; limacharlie workflow policy update triage --unset max-start-delay. For the messages the "
    "policy also needs an identity and the extension grant ext-feedback/send_notification, which policy set changes.",
)


@_parent("webhook").command("sign")
@click.argument("workflow")
@click.option("--secret-file", required=True, help="Exact secret bytes. Do not append a newline.")
@click.option("--delivery-id", required=True)
@click.option("--file", required=True, help="Exact input object bytes.")
@click.option("--key", help="Batch key: the event joins the run that owns this key, or starts one.")
@click.option("--delay", help="Hold a new keyed run this long: 90, 90s, 15m (max 7 days).")
@click.option("--flush", is_flag=True, help="Start now and wake the key's owner run.")
@_command
def sign(ctx, workflow, secret_file, delivery_id, file, key, delay, flush):
    """Sign a webhook (signature v2) for the explicit --oid without sending it.

    The v2 signature covers the key, delay and flush along with the body, so
    nobody can re-batch a signed event. Pass the output to webhook send --file.
    """
    raw = _file(file, 65536)
    delay_seconds = parse_duration(delay) if delay is not None else None
    headers = webhook_headers(
        _file(secret_file, 65536),
        ctx.obj.oid,
        workflow,
        delivery_id,
        raw,
        key=key,
        delay_seconds=delay_seconds,
        flush=flush,
    )
    request = {
        "workflow": workflow,
        "body": raw.decode(),
        "timestamp": headers["X-Workflow-Timestamp"],
        "id": delivery_id,
        "signature": headers["X-Workflow-Signature"],
    }
    if key is not None:
        request["key"] = key
    if delay_seconds:
        request["delay_seconds"] = delay_seconds
    if flush:
        request["flush"] = True
    return request


def _count_suite(ctx, project, wheels_dir, quiet=False):
    """The diagnostic of a suite that a build would refuse, if any. Unless ``quiet``, a note says when nobody knows"""
    from ..workflow.testing.count import LIMIT, count

    quiet = quiet or ctx.obj.quiet
    counted = count(project, wheels_dir=wheels_dir, quiet=quiet)
    if counted.why and not counted.error and not quiet:
        note(ctx, f"The activities that the test suite starts are not counted for sure: {counted.why}. A build refuses a "
                  f"suite that starts more than {LIMIT}. limacharlie workflow test counts them too.")
    return counted.error


@group.command("publish")
@click.option("--project", type=Path, default=".")
@click.option(
    "--idempotency-key", required=True,
    help="Any text that names this publication. A command that is repeated with it publishes once. After a change of "
    "the project, or a build that the service lost, the same command publishes again.",
)
@click.option("--wheels-dir", type=Path)
@click.option(
    "--target",
    multiple=True,
    help="Repeat for every same-region recipient, including this org if desired. Requires workflow.set.",
)
@click.option(
    "--wait",
    type=click.IntRange(0, 3600),
    default=600,
    show_default=True,
    help="Seconds to wait for verification and grants. Use 0 for the build receipt.",
)
@_command
def publish(ctx, project, idempotency_key, wheels_dir, target, wait):
    """Upload a locked project and report package_sha256. Wait for grants by default.

    Requires workflow.get and workflow.set. Leaves Hive records unchanged.

    A build refuses a test suite that starts more than 64 activities. So when
    the flow could start more, the suite runs here first, as workflow test runs
    it, and nothing is uploaded if there are too many.
    """
    service = _get_workflows(ctx)
    digest = package_sha256(project, wheels_dir=wheels_dir)
    # Without a terminal stderr has only the error of this command, which a script may read as JSON.
    if wrong := _count_suite(ctx, project, wheels_dir, quiet=not _at_a_terminal()):
        raise ValueError(f"{wrong['message']} {wrong['hint']} Nothing was uploaded.")
    with _progress(ctx) as on_poll:
        try:
            build, advice = publish_content(
                service,
                project,
                idempotency_key=idempotency_key,
                package_sha256=digest,
                wheels_dir=wheels_dir,
                targets=target,
                wait=wait,
                on_poll=on_poll,
                on_busy=None if on_poll is None else _say_busy,
            )
        except WorkflowsError as exc:
            if exc.reason_code == "UNSUPPORTED_VERSION" and exc.field in ("runtime_id", "lock_sha256"):
                exc.hint = _other_toolchain(service, project, wheels_dir)
            raise
    page = _waited(ctx, build, wait, project)
    if build.get("state") == "failed":
        page.problem = advice
    return page


def _say_busy():
    click.echo("The service cannot take this build yet. The command goes on by itself when it can.", err=True)


def _authored(call, generation):
    """What the service has for this generation, or else for its own one"""
    try:
        return call(generation=generation)
    except WorkflowsError as exc:
        # A region that does not build with it.
        if exc.reason_code not in ("NOT_SUPPORTED", "UNSUPPORTED_VERSION"):
            raise
    return call()


def _other_toolchain(service, project, wheels_dir):
    """What to do about a lock that the service refuses as made for another version

    The generation of the lock and those of the service say whether to lock again, for which one, or to update.
    """
    wheels = [] if wheels_dir is None else ["--wheels-dir", str(wheels_dir)]
    lock = shlex.join(["limacharlie", "workflow", "lock", "--project", str(project), *wheels])
    update = f"{UPDATE[0].upper()}{UPDATE[1:]}, run {lock} --upgrade, then publish again."
    try:
        mine = WorkflowProject(project, wheels_dir=wheels_dir).generation()
        answer = _authored(service.get_authoring_catalog, "newest")
        # Newest first. An older service has one, and no list.
        theirs = [known for row in answer.get("generations", [answer]) if (known := find(row))]
    except (LimaCharlieError, ValueError, OSError):
        return f"This is limacharlie {__version__}. {update}"
    if not theirs:
        return (
            f"limacharlie {__version__} does not have the toolchain of the service, so locking again with it changes "
            f"nothing. {update} If you have the latest version, the service of this region is not updated yet."
        )
    if mine is not None and any(mine.epoch == known.epoch for known in theirs):
        return f"The lock is for a toolchain of the service. Run {lock}, then publish again."
    best = theirs[0].epoch
    if mine is not None and best == newest().epoch:
        return f"The service of this region has a newer toolchain than the lock. Run {lock} --upgrade, then publish again."
    if mine is not None and mine.epoch > best:
        # While a region gets a new generation, some of its service has it already, and the lock is right.
        return (
            "The lock is for a newer toolchain than this region has, which may be in the middle of an update. Publish again "
            f"in a few minutes. If it is still refused, run {lock} --generation {best}, then publish again."
        )
    return f"The service of this region has generation {best} of the toolchain. Run {lock} --generation {best}, then publish again."


@_parent("package").command("download")
@click.option("--artifact-sha256", required=True)
@click.option("--out", required=True)
@_command
def download(ctx, artifact_sha256, out):
    """Fetch the complete package including exact source and map with workflow.get."""
    bundle = _get_workflows(ctx).download_package(artifact_sha256)
    _write(out, canonical(bundle))
    return {"artifact_sha256": artifact_sha256}


@_parent("evidence").command("download")
@click.option("--export-id", required=True)
@click.option("--out", required=True)
@_command
def download_evidence(ctx, export_id, out):
    """Read expiring export chunks and verify the complete private file."""
    data = _get_workflows(ctx).download_evidence(export_id)
    _write(out, data)
    return {"export_id": export_id, "size": len(data), "sha256": sha256(data)}


def _resource(prefix, hive):
    def listing(ctx, cursor, limit):
        return _get_workflows(ctx).list_records(hive, cursor=cursor, limit=limit)

    def get(ctx, name):
        record = _Page(_get_workflows(ctx).get_record(hive, name))
        record.document = True
        return record

    def set_data(ctx, name, file, etag):
        return _get_workflows(ctx).set_resource(hive, name, _doc(file), etag=etag)

    def delete(ctx, name, etag=None, expected_version=None):
        return _get_workflows(ctx).delete_record(
            hive, name, etag=etag, expected_version=expected_version
        )

    def add(verb, callback, params):
        _add(
            (prefix + " " + verb).strip(), callback, params, f"{verb.capitalize()} {hive} records."
        )

    add(
        "list",
        listing,
        [click.Option(["--cursor"]), click.Option(["--limit"], type=int, default=100)],
    )
    add("get", get, [click.Argument(["name"])])
    delete_params = [click.Argument(["name"])]
    if hive in {"workflow", "workflow_policy"}:
        delete_params.extend(
            [
                click.Option(["--etag"], required=True),
                click.Option(["--expected-version"], required=True),
            ]
        )
    add("delete", delete, delete_params)
    if hive not in {"workflow", "workflow_policy"}:
        add(
            "set",
            set_data,
            [
                click.Argument(["name"]),
                click.Option(["--file"], required=True),
                click.Option(["--etag"], required=True, help="Use 0 for create only."),
            ],
        )


_resource("", "workflow")
for _hive in ("policy", "connection", "library", "table"):
    _resource(_hive, "workflow_" + _hive)


_COMMANDS = {
    "get_authoring_catalog": "authoring catalog",
    "get_starter": "authoring starter",
    "compile_project": "builds compile",
    "get_build_report": "builds report",
    "get_release_details": "release details",
    "catalog": "catalog",
    "change_records": "records change",
    "list_queue": "queue list",
    "get_health": "health get",
    "list_health": "health list",
    "list_release_history": "history",
    "get_plan_view": "package plan",
    "get_run_graph": "run graph",
    "get_step_io": "run io",
    "get_item_labels": "run item-labels",
    "search_records": "records search",
    "list_record_uses": "records uses",
    "check_connection": "connection check",
    "preview_read": "reads preview",
    "create_read_session": "reads open",
    "draft_read": "reads sample",
    "get_read_session": "reads get",
    "close_read_session": "reads close",
    "create_upload": "package upload",
    "get_build": "builds get",
    "cancel_build": "builds cancel",
    "get_package": "package get",
    "find_package": "package find",
    "get_blob": "package blob",
    "test_package": "package test",
    "get_release": "release get",
    "get_current_release": "release current",
    "get_activation_status": "status get",
    "list_activation_status": "status list",
    "get_review_target": "review target",
    "add_review": "review approve",
    "list_releases": "review list",
    "revoke": "policy revoke",
    "clear_revocation": "policy clear",
    "preview_revocation": "policy preview-revocation",
    "list_revocations": "policy revocations",
    "start_run": "run start",
    "get_run": "run get",
    "list_runs": "run list",
    "observe_runs": "run observe",
    "list_jobs": "run jobs",
    "list_events": "run events",
    "list_run_changes": "run changes",
    "inspect_run": "run inspect",
    "get_approval": "run approval",
    "decide": "run decide",
    "cancel_run": "run cancel",
    "signal_run": "run signal",
    "answer": "run answer",
    "recover_run": "run recover",
    "reconcile_run": "run reconcile",
    "list_obligations": "run obligations",
    "callback": "callback",
    "start_webhook_run": "webhook send",
    "get_schedule": "schedule get",
    "list_monitors": "monitors",
    "operations": "operations",
    "run_usage": "usage",
    "set_run_budget": "budget set",
    "get_run_budget": "budget get",
    "create_replay": "run replay",
    "get_replay": "replays get",
    "list_replays": "replays list",
    "search_evidence": "evidence search",
    "get_evidence": "evidence get",
    "export_evidence": "evidence export",
    "get_export": "evidence status",
    "read_export": "evidence read",
    "delete_evidence": "evidence delete",
}


# Generated commands that also take the workflow name as a positional NAME.
_POSITIONAL_WORKFLOW = {
    "start_run",
    "list_queue",
    "get_health",
    "list_release_history",
    "get_activation_status",
    "get_current_release",
}
_FIELD_HELP = {
    "by": "Also break the usage down by the org the events came from. "
    "Without --cursor or --limit, every page is read and all the sources are returned.",
    "key": "Batch key: events with the same key and source org go to the run that owns it, or start one.",
    "start_at_ms": "Hold a new keyed run until this epoch ms (at most 7 days ahead). Not with --delay.",
}
_AUTHORING_HELP = {
    "generation": "newest, or the id of a generation in the answer to newest. Then the answer also lists the generations "
    "that the region builds with. Without it: the one that the region has always listed.",
}
_STARTER_HELP = {
    "name": "Required. A name in the answer of authoring catalog.",
    "generation": "As for authoring catalog: newest, or the id of a generation. Without it: the one of the region.",
}
_JOB_HELP = {
    "state": "Only jobs in this state, looked for in the whole run. What went wrong is in failed, blocked, "
    "timed_out and needs_resolution, one at a time. If none has a job, look in subflow (its child run "
    "may need resolution) and cancelled.",
}
_RUNS_HELP = {
    "from_ms": "Only runs created at this time or later, in Unix milliseconds.",
    "until_ms": "Only runs created before this time, in Unix milliseconds.",
    "state": "Only runs in this state. needs_person: the top-level runs that wait for a person now, for an "
    "approval, a signal or the outcome of an action, also in a child run. failed_any: the top-level runs that "
    "ended failed, timed_out or blocked, which the failure counts of health get count. One that a person denied is not among "
    "them: it is in blocked, with the reason denied. A run with an action whose "
    "outcome nobody knows is in needs_person, and in failed_any only if it fails after somebody settled the action.",
    "failed_from_ms": "Only runs that failed at this time or later, in Unix milliseconds. With --state failed_any.",
    "failed_until_ms": "Only runs that failed before this time, in Unix milliseconds. With --state failed_any.",
    "waits_for": "Only runs that wait for a person with this: an approval, a signal, or the outcome of an action. "
    "Sets --state needs_person.",
    "waits_on": "caller: leave out the approvals that you may not decide now. An approval of which the service cannot tell "
    "stays. others: only runs that wait for an approval, and for none that you may decide. With --waits-for approval and "
    "--waits-for outcome also those with an action to settle. Sets --state needs_person.",
    "order": "wait_oldest: the run that waits longest for a person first. wait_newest: the run that began to wait last "
    "first. Both set --state needs_person. created, the default: the newest run first.",
    "parent_run_id": "Only the runs that this run started itself, in the order of its history. Not with another filter.",
    "find": "Only top-level runs of which this is the whole subject, a word of it, or a whole host name, sensor ID, key, "
    "detection ID, case number, rule or person. Case does not matter. A part of a word does not match.",
    "find_in": "Look for --find in one of them only.",
}
_CHANGES_HELP = {
    "run_id": "Required. The run. The changes of the runs that it started are in the list too.",
}
_HEALTH_HELP = {
    "recent_runs": "Also show this many of the latest runs of each workflow (1-20).",
}
_STEP_HELP = {
    "step_id": "Another step of the same job, instead of the job's current one.",
}
_LABELS_HELP = {
    "run_id": "Required. The run.",
    "job_ids": "Required. The ID of a job of the run, from run jobs. Repeatable, up to 100.",
}
_PREVIEW_HELP = {
    "selector": "Required. What the revocation would name.",
    "value": "Required. The organization ID, workflow name or SHA-256.",
}
_USES_HELP = {
    "selector": "Required. The kind of the record.",
    "value": "Required. The GUID of the workflow_connection or workflow_table record: sys_mtd.guid of hive get.",
}
_REVOCATIONS_HELP = {
    "selector": "Only revocations of this kind of scope.",
    "value": "Only the revocation of this scope. Needs --selector.",
}
_USAGE_HELP = {
    "cursor": "Read one page from this cursor. Needs --by source.",
    "limit": "Read one page of at most this many sources (1-100, default 100). "
    "Needs --by source.",
    "period": "Required. A UTC month (2026-12) or one UTC day (2026-12-25). A day does not go with --by source.",
}
_OBSERVE_HELP = {
    "from_ms": "Only runs created at this time or later, in Unix milliseconds. At most 30 days ago.",
    "until_ms": "Only runs created before this time, in Unix milliseconds. Not in the future.",
    "window_ms": "The newest milliseconds, up to 30 days (2592000000). Instead of --from-ms and --until-ms.",
}
_NEW_KEY = "Default: a new key, printed on stderr before the request is sent."
_SIGNAL_HELP = {
    "at": "The waiting step. Read from the run with --step or --job-id.",
    "expected_revision": "Decimal revision of the job. Read from the run with --step or --job-id.",
    "idempotency_key": _NEW_KEY,
    "job_id": "Only this waiting job, for one item of a map. Default: the run's next wait for the name.",
    "name": "Required. The name that the flow waits for: w.signal(step, NAME).",
    "value": "Required. The answer that the flow gets.",
}
_ANSWER_HELP = {
    "workflow": "Required. The workflow whose run waits.",
    "kind": "Required. The kind that the flow bound: w.reference(step, KIND, value).",
    "reference": "Required. The outside name that the flow bound, such as a ticket number.",
    "idempotency_key": _NEW_KEY,
    "name": _SIGNAL_HELP["name"],
    "value": _SIGNAL_HELP["value"],
}
_RECONCILE_HELP = {
    "answer": "What the action answered, as far as the flow reads it: the fields in the job's answer_fields. Only those with "
    "required have to be there. With --outcome applied only.",
    "at": "The step of the job. Read from the run by default.",
    "effect_id": "The action. Read from the run by default.",
    "evidence_ref": "Required. Where you found out: a ticket or a record. No credentials or contents.",
    "expected_revision": "Decimal revision of the job. Read from the run by default.",
    "idempotency_key": _NEW_KEY,
    "job_id": "Only this job, for one item of a map. Default: the one action of the run that needs an answer.",
    "note": "A note for the run's history (1-512 characters). With --outcome applied or not_applied only.",
    "outcome": "Required. applied: it happened, and the run goes on. not_applied: it did not, and the step fails. "
    "lookup: take the answer that came late. release_reservation: only free what the job holds.",
}
_RECOVER_HELP = {
    "run_id": "Required. The run that ended at the step.",
    "job_id": "The job that failed. Default: the one that run jobs shows with can_recover.",
    "at": "The step of the job. Read from the run by default.",
    "expected_revision": "Decimal revision of the job. Read from the run by default.",
    "idempotency_key": _NEW_KEY,
}
_DECIDE_HELP = {
    "run_id": "Required. The run whose step waits. An approval of a child run names that run.",
    "approval_id": "Required. The approval that you looked at with run approval. run get lists those that wait.",
    "decision": "Required. approve: the action goes out. deny: it does not, and the step ends as denied.",
    "idempotency_key": _NEW_KEY,
    **{
        k: f"{what} Read from the run by default."
        for k, what in (
            ("job_id", "The job that waits."), ("at", "The step of the job."),
            ("expected_revision", "Decimal revision of the job."),
        )
    },
    "intent_sha256": "What the action would do, as run approval shows it. Needed to approve. A decision about another action is refused.",
    "note": "Why, in one line. Only with --decision deny. Whoever can read the run sees it, and no workflow does.",
}
_REVIEW_HELP = {
    "note": "Why, in one line. It is shown beside who decided. No workflow can read it.",
}
_FLAG_HELP = {
    "expired": (
        "Only the workflows whose policy expired, the last one first. No other list has them. A workflow can take up to a "
        "minute to appear after its policy expired. Not with --workflow."
    ),
    "flush": "Start now, and wake the run that owns this key if it is waiting.",
    "release": "Release ownership of the key after this step.",
    "dry_run": "Run every check without changing anything.",
    "hosts_isolated": "Only the isolations of hosts that the run did not reconnect since.",
    "handled_failures": "Only runs that ended without failing after an `except Failed` handler took over.",
    "top_level": "No child runs. With --state failed_any or needs_person only, which set it by themselves.",
    "wait_counts": "Also count the runs that wait for a person, for each kind of wait. Sets --state needs_person. "
    "--waits-for and --limit do not change the counts.",
}


def parse_duration(text, most=604800) -> int:
    """Parse ``90``, ``90s``, ``15m``, ``1h30m`` or ``2d`` into whole seconds, 7 days at most unless most says otherwise"""
    import re

    text = str(text).strip()
    if re.fullmatch(r"[0-9]{1,7}", text):
        seconds = int(text)
    else:
        parts = re.fullmatch(r"(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?", text)
        if not text or parts is None:
            raise ValueError("invalid duration, use 90, 90s, 15m or 1h30m")
        d, h, m, sec = (int(x or 0) for x in parts.groups())
        seconds = ((d * 24 + h) * 60 + m) * 60 + sec
    if most is not None and seconds > most:
        raise ValueError("delay must be between 0 and 7 days")
    return seconds


def _new_key(data):
    """Give the request a key. It is shown before anything is sent, so it is known whatever happens next"""
    import uuid

    if "idempotency_key" not in data:
        data["idempotency_key"] = uuid.uuid4().hex
        click.echo(
            f"To send this again after an uncertain outcome, add --idempotency-key {data['idempotency_key']}", err=True
        )


def _complete(ctx, op, data, step):
    """Read from the run what a signal to one waiting step, a decision, the outcome of an action, or another try needs about its job"""
    import uuid

    signal, decides, recovers = op == "signal_run", op == "decide", op == "recover_run"
    of_job = {"decide": ("intent_sha256",), "reconcile_run": ("effect_id",)}.get(op, ())
    derived = {"job_id", "at", "expected_revision", *of_job}
    if "run_id" not in data:
        raise ValueError("--run-id is required")
    if decides:
        # Never found by itself: a person decides what they looked at, not whatever waits now.
        if "approval_id" not in data:
            raise ValueError(
                "--approval-id is required: run get lists the approvals that wait, and run approval shows what one of "
                "them would do"
            )
        if "decision" not in data:
            raise ValueError("--decision is required: approve or deny")
        if data["decision"] == "approve" and "intent_sha256" not in data:
            # An approval sends something out, and only run approval shows what. A denial sends nothing.
            ids = " ".join(f"--{k.replace('_', '-')} {shlex.quote(str(data[k]))}" for k in ("run_id", "approval_id"))
            raise ValueError(
                "--intent-sha256 is required to approve: it says which action you looked at. This shows the action, and the "
                f"command that approves it: limacharlie workflow run approval {output.format_line_for_reading(ids)}"
            )
    if signal and step is None and not derived & data.keys():
        _new_key(data)
        return
    given = [f"--{k.replace('_', '-')}" for k in ("intent_sha256", "idempotency_key") if k in data]
    if missing := derived - data.keys():
        # A decision names its approval, so there is no job to choose. It may say which action it is about.
        if (derived - {"intent_sha256" if decides else "job_id"}) & data.keys():
            also = "".join(f", --{k.replace('_', '-')}" for k in of_job)
            raise ValueError(f"give --job-id, --at-file{also} and --expected-revision together, or let them be read from the run")
        service = _get_workflows(ctx)
        try:
            if decides:
                found = service.waiting_approval(data["run_id"], data["approval_id"])
            elif recovers:
                found = service.recoverable_job(data["run_id"], job_id=data.get("job_id"))
            else:
                find = service.waiting_signal if signal else service.unsettled_action
                found = find(data["run_id"], step_id=step, job_id=data.get("job_id"))
        except ValueError as exc:
            if "idempotency_key" in data:
                what = "signal" if signal else "decision" if decides else "request" if recovers else "outcome"
                raise ValueError(f"{exc}. If you sent this {what} before, it may have arrived: see run events") from None
            raise
        if decides and data.get("intent_sha256", found["intent_sha256"]) != found["intent_sha256"]:
            raise ValueError("the approval is about another action than --intent-sha256: look at it again with run approval")
        data.update({k: found[k] for k in missing})
    elif step is not None:
        raise ValueError("--step is for finding the job: leave out what names it, such as --job-id and --at-file")
    if missing or "idempotency_key" not in data:
        data.setdefault("idempotency_key", uuid.uuid4().hex)
        # Shown before anything is sent. Only this exact request gets the first receipt again:
        # a new look at the run could find another wait.
        again = {k: data[k] for k in (*derived, "idempotency_key")}
        instead = " and ".join(given) if decides else f"{'' if recovers else '--step, '}--job-id and --idempotency-key"
        click.echo(
            f"Sending to the step {data['at']['step_id']}. To send it again, give this with --file"
            f"{f' in place of {instead}' if instead else ''}:", err=True,
        )
        # ASCII only: the key of an item can hold anything, and this must stay JSON.
        click.echo(json.dumps(again, separators=(",", ":"), sort_keys=True).replace("\x7f", "\\u007f"), err=True)


TOO_OLD = "The list was begun too long ago to go on from there. Read it again from the start, without --cursor"


def too_old(failure):
    """Whether the service refused the cursor: a list shows one moment, and is kept for less than an hour"""
    return failure is not None and (failure.error_code, failure.field) == ("invalid", "cursor")


def _all_pages(pages):
    """Join the items of all pages, with the other fields of the first one, such as its counts

    After a later failure, keep what was read and where to resume.
    """
    items, cursor, first = [], None, None
    try:
        for page in pages:
            if first is None:
                first = {k: v for k, v in page.items() if k not in ("items", "cursor")}
            else:
                # These are about one page each.
                if "not_kept" in page:
                    first["not_kept"] = first.get("not_kept", 0) + page["not_kept"]
                if page.get("incomplete"):
                    first["incomplete"] = True
            items.extend(page["items"])
            cursor = page.get("cursor")
    except WorkflowsError as exc:
        # The items read so far are good: the cursor says where to resume. But without the history that named
        # them, they are not the whole list, and no cursor has the rest.
        if not cursor or exc.reason_code == "HISTORY_GONE":
            raise
        why = exc.reason_code or exc.error_code
        stale = too_old(exc)
        page = _Page({
            **first, "ok": False, "error_code": exc.error_code, "reason_code": exc.reason_code,
            "items": items, **({} if stale else {"cursor": cursor}),
        })
        page.failed = True
        page.problem = (
            f"The list is incomplete. {TOO_OLD}." if stale
            else f"The list is incomplete ({why}): resume with --cursor={shlex.quote(cursor)}"
        )
        return page
    return _Page({**(first or {}), "items": items, **({"cursor": cursor} if cursor else {})})


def _restored_lines(result, op):
    if not (restored := result.get("restored")):
        return []
    what = "The action may have been done already" if op == "get_approval" else (
        "Most of its writes from then on wait for a decision, because they may have been done already: see "
        f"workflow run jobs --run-id {result['run_id']}"
    )
    return [f"The run is from before a restore, and the backup does not say what it did {restored_gap(restored)}. {what}."]


def _values_lines(run):
    """How to see what the steps of a run that ended took and returned"""
    if run["state"] not in RUN_ENDED:
        return []
    return [
        f"To see what a step took and returned: limacharlie workflow run io --run-id {run['run_id']} --job-id JOB (run jobs has "
        "the IDs), or what the service or extension said when it refused the step (response). It needs the permission workflow.evidence.get, and a policy that had inspect_step_values and "
        "inspect_seconds when the run began."
    ]


def _told_of_run(service, run):
    return [
        *_about_lines(run), *_waits_lines(run), *_run_lines(run), *_restored_lines(run, "get_run"), *_cause_lines(service, run),
        *_isolated_lines(service, run), *_decide_lines(run, run["run_id"]), *_values_lines(run),
    ]


# Why the values of a step are not there, where the caller can do something about it.
_NO_VALUES = {
    "inspection_disabled": "The policy did not let anybody see values when the run began. Set inspect_step_values: true and "
    "inspect_seconds (such as 86400, for a day) in the workflow_policy, and start another run.",
    "inspection_no_time": "The policy let people see values when the run began, and kept them for no time: its inspect_seconds was 0. "
    "Set it (such as 86400, for a day) in the workflow_policy, and start another run.",
    "inspection_expired": "The values were there for inspect_seconds of the policy, from the begin of the run, and that is over.",
}


def _run_lines(result, counted=False):
    """What stderr says about a run or a list of runs: the approvals to decide, and how many runs wait for what

    counted says that the request asked for the counts: a service that could not count leaves them out.
    """
    lines = _approval_lines(result)
    if isinstance(result.get("items"), list):
        lines += _outcome_lines(result["items"])
    if counts := result.get("wait_counts"):
        said = {k: ("at least " if v.get("incomplete") else "") + str(v["runs"]) for k, v in counts.items()}
        lines.append(
            f"Runs that wait for a person: {said['approval']} for an approval, {said['signal']} for a signal, "
            f"{said['outcome']} for the outcome of an action. {said['approval_or_outcome']} for an approval or an "
            "outcome: a run with both counts once there."
        )
        if said["approval"] != "0":
            lines.append(
                f"Of those for an approval, {said['on_caller']} wait for one that you may decide or of which the service cannot "
                f"tell, and {said['on_others']} only for others."
            )
        if counts["unknown"]["runs"]:
            lines.append(
                f"{said['unknown']} of them wait for an approval or a signal, and the service does not know which: "
                "they count as both."
            )
    elif counted and not getattr(result, "failed", False):
        lines.append("The service could not count the runs that wait this time. That changes nothing in the list.")
    if untold := sum(map(_waits_untold, result["items"] if isinstance(result.get("items"), list) else ())):
        lines.append(f"Runs of which the service could not tell whether they wait for a person: {untold}")
    if gone := result.get("not_kept"):
        lines.append(f"Child runs that are not in the list, because their record is no longer kept: {gone}")
    if result.get("changes_not_searched"):
        lines.append(
            "This search did not look at what the runs changed: that needs workflow.approve. A run that only changed this "
            "host or case would not be in the list."
        )
    if "items" in result and result.get("incomplete"):
        lines.append(
            "More runs wait than the service sorts, so some of those created first are not in the list. Narrow it with "
            "--workflow, --from-ms or --until-ms."
        )
    return lines


def _go_on(ctx, build_id):
    """Say how to wait on for a build, for the same organization and credentials"""
    env = f"--env {shlex.quote(ctx.obj.environment)} " if ctx.obj.environment else ""
    oid = f"--oid {shlex.quote(ctx.obj.oid)} " if ctx.obj.oid else ""
    return (
        "The build may still be running, so do not publish it again. Go on with: "
        f"limacharlie {env}{oid}workflow builds get --build-id {shlex.quote(build_id)} --wait 600"
    )


def _refused_wait(ctx, exc):
    """Say what to do about a refusal that ended the wait for a build"""
    if exc.error_code == "not_found":
        return "Check the build ID and the organization."
    if exc.error_code in ("unauthorized", "denied"):
        return f"First fix the credentials or their permissions. {_go_on(ctx, exc.build_id)}"
    return _go_on(ctx, exc.build_id)


@contextmanager
def _progress(ctx, what="build"):
    """Show in a terminal, on one line that goes away, that a regional build or a run still goes on

    Yields what to call at each poll, or None: a program that reads stderr gets nothing.
    """
    if ctx.obj.quiet or not _at_a_terminal():
        yield None
        return
    began, width = time.monotonic(), 0

    def show(build):
        nonlocal width
        state = output.format_line_for_reading(build.get("state", "started"))
        line = f"The {what} is {state}, {int(time.monotonic() - began)} s so far."
        click.echo("\r" + line.ljust(width), nl=False, err=True)
        width = max(width, len(line))

    try:
        yield show
    finally:
        if width:
            click.echo("\r" + " " * width + "\r", nl=False, err=True)


def _waited(ctx, build, wait, root=None):
    """A build, with what is wrong in it, and how to go on when the wait ended before the build did"""
    _explain_diagnostics(ctx, build, root)
    page = _Page(build)
    state = build.get("state")
    ended = bool(wait) and state not in ("completed", "failed", "cancelled")
    page.failed = ended or state in ("failed", "cancelled")
    if ended:
        why = {
            "wait_timeout": "The time is up.",
            "limit_reached": "The time is up, and the service refused the last reads of the build because of too many "
            f"requests: {build.get('message')}.",
        }.get(build["reason"], "The service did not answer.")
        accepted = "The service accepted the build. " if state else ""
        page.problem = f"{why} {accepted}{_go_on(ctx, build['build_id'])}"
    return page


def _waited_run(ctx, service, receipt, wait):
    """The run that a start began, once it has ended or the time is up"""
    if "run_id" not in receipt:
        page = _Page(receipt)
        page.failed = True
        page.problem = (
            "The start was accepted, and has no run yet, because max_active of the policy is full. It begins by itself when "
            "another run ends: limacharlie workflow run list"
        )
        return page
    run_id, look = receipt["run_id"], f"limacharlie workflow run get --run-id {receipt['run_id']}"
    begins = _begins_lines(receipt)
    for line in begins:
        note(ctx, line)
    told = False
    with _progress(ctx, "run") as show:

        def on_poll(run):
            nonlocal told
            if show is not None:
                show(run)
            if run.get("waits_for") and not told:
                told = True
                if show is not None:
                    click.echo(err=True)
                for line in (*_waits_lines(run), *_run_lines(run), *_decide_lines(run, run_id)):
                    note(ctx, line)

        try:
            run, late = _wait_run(service, run_id, wait, on_poll=on_poll)
        except WorkflowsError as exc:
            # The run goes on, so its ID must not be lost with the error.
            why = output.format_line_for_reading(exc.message or exc.error_code).rstrip('.')
            run, late = {"run_id": run_id}, {"reason": "refused", "message": why}
    page = _Page({**(run if "state" in run else receipt), "ok": late is None and run["state"] == "completed"})
    page.failed = not page["ok"]
    if late is not None:
        page["wait"] = late["reason"]
        why = {
            "wait_timeout": "The time is up.",
            "limit_reached": f"The time is up, and the service refused the last reads because of too many requests: "
            f"{str(late.get('message')).rstrip('.')}.",
            "refused": f"The run began, and reading it was refused: {late.get('message')}.",
        }.get(late["reason"], "The service did not answer.")
        page.problem = f"{why} The run goes on by itself: {look}"
    if "state" in run:
        page.more = "\n".join(line for line in _told_of_run(service, run) if line not in begins)
    return page


# What to check when an operation is refused, where the service's own sentence leaves it open.
_RECORDED = (
    "Only a recorded run can be replayed: its workflow_policy had capture when it started and still has it, "
    "and the recording has not expired (capture.retention_seconds)."
)
_REFUSED_HELP = {
    ("create_replay", "not_found"): f"Check the run ID. {_RECORDED}",
    ("create_replay", "denied"): f"Possible causes: the run has not ended, its workflow_policy is disabled, or "
    f"--candidate-sha256 is not the package of the live release. {_RECORDED}",
    # Without a reason the service does not say which: the approval may well wait still.
    ("get_approval", "denied"): "Possible causes: the approval no longer waits, or you may not see it. That needs "
    "workflow.run.get and workflow.approve, and a workflow_policy that still allows the run. To see which steps wait: "
    "run jobs --state approval",
}
# The same for a reason, which says more than the code.
_REASON_HELP = {
    ("get_approval", "APPROVAL_DECIDED"): "To see how: run jobs, and run events",
    ("get_approval", "APPROVAL_EXPIRED"): "Nobody can decide it any more. To see what the run did next: run get",
    ("get_approval", "RUN_CANCELLED"): "There is nothing to decide any more. To see the run: run get",
    ("get_approval", "RUN_ENDED"): "There is nothing to decide any more. To see how the run ended: run get",
    ("list_runs", "HISTORY_GONE"): "The list of child runs is no longer available. run graph still says at least how "
    "many runs each step started.",
    ("list_run_changes", "NOT_SUPPORTED"): "This region does not have the list of changes yet. run events shows what the "
    "run did, one run at a time.",
}


def _refused_help(op, exc):
    if exc.cannot_decide:
        return f"You cannot decide it: {cannot_text(exc.cannot_decide)}."
    if help_text := _REASON_HELP.get((op, exc.reason_code)):
        return help_text
    if op == "get_approval" and exc.reason_code is not None:
        return None  # The reason is the cause.
    if exc.reason_code == "CAPACITY_BUSY" and "idempotency_key" in DEFS[ROUTES[op]["request"]]["properties"]:
        return "Nothing happened. Send the same command again after that time, with the same --idempotency-key."
    return _REFUSED_HELP.get((op, exc.error_code))


# The lists with --all, whose pages can be short or empty and still go on.
_FOLLOWED = {"list_jobs", "list_runs", "list_run_changes", "list_obligations"}


def _label_jobs(service, run_id, page):
    """Add the author's own keys of the map items to the jobs of a page, in item_labels"""
    inside = {item["job_id"]: item for item in page["items"] if item["at"]["path"]}
    ids = list(inside)
    for start in range(0, len(ids), 100):
        try:
            answer = service.get_item_labels(run_id=run_id, job_ids=ids[start:start + 100])
        except WorkflowsError as exc:
            # The jobs were read, and are good without the keys.
            page.failed = True
            why = output.format_line_for_reading(exc.message or exc.reason_code or exc.error_code)
            # What was read before stays.
            said = f"{'Some' if start else 'The'} keys of the items could not be read: {why.rstrip('.')}."
            if exc.status_code == 403:
                said += " Reading them needs workflow.evidence.get."
            page.problem = "\n".join(filter(None, (page.problem, said)))
            return ""
        if not answer["available"]:
            why = answer.get("reason", "no reason given")
            return f"The keys of the items are not there ({why}). {_NO_VALUES.get(why, '')}".rstrip()
        for row in answer["items"]:
            inside[row["job_id"]]["item_labels"] = row["labels"]
    return ""


def _remote(op, path):
    route = ROUTES[op]
    schema = DEFS[route["request"]]
    params = [click.Option(["--file"], help=f"Complete {route['request']} JSON, or - for stdin.")]
    json_fields, repeated = set(), set()
    private_slots = op == "create_upload"
    waitable = op in {"test_package", "compile_project", "get_build", "start_run"}
    decision = path.split()[-1] if op == "add_review" else None
    # The field that can also come without its option: the workflow, or else the run.
    positional = "workflow" if op in _POSITIONAL_WORKFLOW else "run_id" if "run_id" in schema["required"] else None
    if positional:
        # signal_run has an option --name of its own.
        params.append(click.Argument(["positional"], required=False, metavar="[NAME]" if positional == "workflow" else "[RUN_ID]"))
    for key, field in schema["properties"].items():
        if decision and key == "decision" or decision == "approve" and key == "note":
            continue
        if "$ref" in field:
            field = DEFS[field["$ref"].split("/")[-1]]
        hint = ("Required. " if key in schema["required"] else "Optional. ") + _FIELD_HELP.get(key, "")
        if op == "run_usage":
            hint = _USAGE_HELP.get(key, hint)
        elif op == "observe_runs":
            hint = _OBSERVE_HELP.get(key, hint)
        elif op == "preview_revocation":
            hint = _PREVIEW_HELP.get(key, hint)
        elif op == "list_record_uses":
            hint = _USES_HELP.get(key, hint)
        elif op == "list_revocations":
            hint = _REVOCATIONS_HELP.get(key, hint)
        elif op == "list_jobs":
            hint = _JOB_HELP.get(key, hint)
        elif op == "get_authoring_catalog":
            hint = _AUTHORING_HELP.get(key, hint)
        elif op == "get_starter":
            hint = _STARTER_HELP.get(key, hint)
        elif op == "signal_run":
            hint = _SIGNAL_HELP.get(key, hint)
        elif op == "answer":
            hint = _ANSWER_HELP.get(key, hint)
        elif op == "reconcile_run":
            hint = _RECONCILE_HELP.get(key, hint)
        elif op == "recover_run":
            hint = _RECOVER_HELP.get(key, hint)
        elif op == "decide":
            hint = _DECIDE_HELP.get(key, hint)
        elif op == "add_review":
            hint = _REVIEW_HELP.get(key, hint)
        elif op == "list_runs":
            hint = _RUNS_HELP.get(key, hint)
        elif op == "list_run_changes":
            hint = _CHANGES_HELP.get(key, hint)
        elif op == "list_health":
            hint = _HEALTH_HELP.get(key, hint)
        elif op == "get_step_io":
            hint = _STEP_HELP.get(key, hint)
        elif op == "get_item_labels":
            hint = _LABELS_HELP.get(key, hint)
        hint = hint.strip()
        option = "--" + key.replace("_", "-")
        if key == "delay_seconds":
            params.append(
                click.Option(
                    ["--delay", "delay_seconds"],
                    help="Hold a new keyed run this long while events coalesce: 90, 90s, 15m, 1h30m (max 168h).",
                )
            )
        elif field.get("type") == "boolean":
            params.append(
                click.Option([option], is_flag=True, default=None, help=_FLAG_HELP.get(key, hint))
            )
        elif field.get("type") == "integer":
            params.append(click.Option([option], type=int, help=hint))
        elif "enum" in field or isinstance(field.get("const"), str) or field.get("type") == "string":
            allowed = field.get("enum") or ([field["const"]] if "const" in field else None)
            kind = click.Choice(allowed) if allowed else str
            params.append(click.Option([option], type=kind, help=hint))
        elif key == "job_ids":
            repeated.add(key)
            params.append(click.Option(["--job-id", key], multiple=True, help=hint))
        elif field.get("type") == "array" and "enum" in field["items"]:
            repeated.add(key)
            params.append(
                click.Option([option], type=click.Choice(field["items"]["enum"]), multiple=True, help=f"{hint} Repeatable.")
            )
        else:
            json_fields.add(key)
            names = [option + "-file", key]
            if key == "inputs":
                names.insert(1, "--input-file")
            params.append(click.Option(names, help=hint + (" JSON file, or - for stdin." if key == "answer" else " JSON file.")))
    if waitable:
        params.append(
            click.Option(["--wait"], type=click.IntRange(1, 3600), help=(
                "Wait until the run has ended, at most this many seconds. Then the answer is the run, and the exit status is "
                "0 only when it completed." if op == "start_run" else "Maximum wait in seconds."
            ))
        )
    if op == "signal_run":
        params.append(click.Option(["--step"], help="Only this step, which must wait now. Default: the run's next wait for the name."))
    if op == "reconcile_run":
        params.append(click.Option(["--step"], help="Only this step. Needed when the outcome of several actions is not known."))
        params.append(click.Option(["--answer", "answer_json"], help="Like --answer-file, with the JSON itself."))
    if op in _FOLLOWED:
        params.append(click.Option(["--all", "all_pages"], is_flag=True, help="Follow every page."))
    if op == "list_jobs":
        params.append(click.Option(["--labels"], is_flag=True, help=(
            "Name the items of maps by their own keys, such as a host name, in place of a hash. These are values of the run: that needs "
            "workflow.evidence.get and a policy that lets people see values, and is in the audit log."
        )))
    if op == "catalog":
        params.append(click.Option(["--offline"], is_flag=True, help="The catalog of this limacharlie. Never contacts the service."))
    params.append(
        click.Option(["--out"], required=private_slots, help="Write a private JSON response file.")
    )

    def remote(ctx, file, out, wait=None, all_pages=False, step=None, answer_json=None, offline=False, labels=False, **values):
        if op == "catalog" and (offline or not _has_account(ctx)):
            if not offline:
                note(ctx, "This is the catalog of this limacharlie. To see that of the service, log in and set an organization.")
            if out:
                _write(out, canonical(CATALOG))
                return {"saved": True}
            return CATALOG
        data = _doc(file) if file else {}
        if not isinstance(data, dict):
            raise ValueError("expected a request object")
        given = values.pop("positional", None)
        if given is not None:
            if values.get(positional) not in (None, given):
                raise ValueError(f"{positional} given twice")
            values[positional] = given
        if values.get("delay_seconds") is not None:
            values["delay_seconds"] = parse_duration(values["delay_seconds"])
        if decision:
            if data.get("decision", decision) != decision:
                raise ValueError("decision conflicts with review command")
            data["decision"] = decision
        for key in repeated:
            # Naming one twice asks for the same. Not given at all is an empty tuple.
            values[key] = list(dict.fromkeys(values[key])) or None
        for key, value in values.items():
            if value is not None:
                if key in data:
                    raise ValueError("duplicate request field")
                data[key] = _doc(value) if key in json_fields else value
        if op == "run_usage" and "by" not in data and {"cursor", "limit"} & data.keys():
            raise ValueError("--cursor and --limit need --by source")
        if answer_json is not None:
            if "answer" in data:
                raise ValueError("give the answer once")
            data["answer"] = loads(answer_json.encode())
        if op == "list_runs" and (
            {"waits_for", "waits_on", "wait_counts"} & data.keys() or data.get("order") in ("wait_oldest", "wait_newest")
        ):
            # The only state that the service takes them with.
            data.setdefault("state", "needs_person")
        if op == "list_runs" and data.get("state") in RUN_FILTERS:
            # They list top-level runs only, and the service wants the request to say so.
            data.setdefault("top_level", True)
        if op == "decide" and "note" in data and data.get("decision") == "approve":
            raise ValueError("--note goes with --decision deny: an approval takes none")
        if op in {"signal_run", "reconcile_run", "recover_run", "decide"}:
            _complete(ctx, op, data, step)
        elif op == "answer":
            _new_key(data)
        validate(route["request"], data)
        service = _get_workflows(ctx, **({"login": False} if op in _SIGNED else {}))
        if op in {"cancel_run", "revoke"}:
            note(ctx, STAYS_DONE)
        if op == "run_usage" and "by" in data and not {"cursor", "limit"} & data.keys():
            result = service.usage_by_source(data["period"], workflow=data.get("workflow"))
        elif all_pages:
            try:
                result = _all_pages(service.pages(op, max_pages=1000, **{"limit": 100, **data}))
            except WorkflowsError as exc:
                exc.hint = _refused_help(op, exc)
                raise
            if op == "list_runs":
                result.more = "\n".join(_run_lines(result, data.get("wait_counts")))
            elif op == "list_run_changes":
                result.more = "\n".join(_change_lines(result))
        elif wait and op == "get_build":
            # The first read is a poll too: a lost answer does not end the wait.
            result = {"build_id": data["build_id"]}
        else:
            try:
                result = getattr(service, op)(**data)
            except WorkflowsError as exc:
                exc.hint = _refused_help(op, exc)
                raise
            if op in {"signal_run", "answer"} and result.get("kept"):
                result = _Page(result)
                result.more = f"Kept: no step waits for {data['name']} yet. The run's next wait for it takes the value."
            if op in {"get_approval", "get_run", "list_runs"}:
                if op == "get_run":
                    lines = _told_of_run(service, result)
                else:
                    lines = _run_lines(result, data.get("wait_counts")) + _restored_lines(result, op)
                    if op == "get_approval":
                        lines += _decide_lines(result, data["run_id"])
                if lines:
                    result = _Page(result)
                    result.more = "\n".join(lines)
            if op in {"get_step_io", "get_item_labels"} and not result["available"] and result.get("reason") in _NO_VALUES:
                result = _Page(result)
                result.more = _NO_VALUES[result["reason"]]
            if op == "reconcile_run" and (missing := result.get("answer_missing")):
                lacks = ", ".join(pointer or "a value" for pointer in missing)
                result = _Page(result)
                result.more = (
                    f"The answer lacks {output.format_line_for_reading(lacks)}. Only some paths of the flow read "
                    "that: a run that takes such a path can fail there (invalid_input)."
                )
            if op == "start_run" and not wait and (lines := _begins_lines(result)):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op == "cancel_run":
                result = _Page(result)
                result.more = f"To see what it leaves behind: workflow run changes --run-id {data['run_id']}"
            if op == "list_run_changes":
                result = _Page(result)
                result.more = "\n".join(_change_lines(result))
            if op == "list_record_uses":
                result = _Page(result)
                result.more = "\n".join(_uses_lines(result, "cursor" not in data))
            if lines := _list_lines(op, result):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op in {"get_release", "get_current_release"} and (lines := repair_lines([result])):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op == "get_review_target" and (lines := target_lines(result)):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op == "check_connection" and result.get("checked") in _CHECKED:
                result = _Page(result)
                result.more = _CHECKED[result["checked"]]
            if op in {"get_health", "list_health"} and (lines := _health_lines(result, service.oid, ctx.obj.environment)):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op == "list_monitors" and (lines := _monitor_lines(result)):
                result = _Page(result)
                result.more = "\n".join(lines)
            if op == "search_evidence" and (why := _NO_RECORDING.get(result.get("reason"))):
                result = _Page(result)
                result.more = why
            if op in _FOLLOWED | {
                "list_events", "list_monitors", "get_run_graph", "preview_revocation", "list_revocations", "list_replays",
                "list_record_uses",
            }:
                result = result if isinstance(result, _Page) else _Page(result)
                if op == "get_run_graph" and result.get("incomplete"):
                    result.more = (
                        "The run began more than 60 days ago, and its oldest events may be gone: every count is at "
                        "least what it says."
                    )
                if result.get("cursor"):
                    # What someone looks for may be on a later page.
                    follow = "add --all, or repeat the command" if op in _FOLLOWED else "repeat the command"
                    # A search reads the runs in parts, and the rest may have none that it looks for.
                    what = "The search has not read all runs yet" if data.get("find") else "There is more"
                    said = f"{what}: {follow} with --cursor={shlex.quote(result['cursor'])}"
                    result.more = "\n".join(filter(None, (result.more, said)))
        if labels:
            result.more = "\n".join(filter(None, (_label_jobs(service, data["run_id"], result), result.more)))
        if wait and op == "start_run":
            result = _waited_run(ctx, service, result, wait)
        elif wait:
            with _progress(ctx) as on_poll:
                result = _wait(service, result, wait, data.get("artifact_sha256"), on_poll=on_poll)
            result = _waited(ctx, result, wait)
        elif op == "get_build":
            _explain_diagnostics(ctx, result, None)
        if out:
            _write(out, canonical(dict(result)))
            if private_slots:
                return {"upload_id": result["upload_id"], "expires_at_ms": result["expires_at_ms"]}
            saved = _Page({
                k: result[k]
                for k in ("state", "ok", "reason", "blockers", "build_id", "release_sha256")
                # The reason of an approval is no code but a text, which belongs in the file.
                if k in result and not (k == "reason" and isinstance(result[k], dict))
            } | {"saved": True})
            if isinstance(result, _Page):
                saved.failed, saved.more, saved.problem = result.failed, result.more, result.problem
            return saved
        if op in {"list_jobs", "get_run_graph"}:
            result.steps = True
        return result

    help_text = getattr(Workflows, op).__doc__.splitlines()[0]
    if decision:
        help_text = f"{decision.capitalize()} a release with workflow.approve as a user or API key."
    _add(
        path,
        remote,
        params,
        help_text
        + (
            " A 202 receipt acknowledges submission only." if route["success_status"] == 202 else ""
        )
        + (f" {STAYS_DONE}" if op in {"cancel_run", "revoke"} else ""),
        discovery=op in {"get_current_release", "get_activation_status"},
        model=route["response"],
    )


for _operation, _path in [
    *_COMMANDS.items(),
    ("add_review", "review deny"),
    ("add_review", "review revoke"),
]:
    _remote(_operation, _path)
    _explain = getattr(Workflows, _operation).__doc__
    if _operation == "add_review":
        _explain = (
            "Use review target first. Check can_review (approve) or can_deny (deny, revoke), author, package and "
            "http_calls and extension_calls, the outside services and the extensions that the release can call. stderr says who changed what since the last "
            "approval. Then supply the exact release_sha256, proof_sha256 and expected_revision. The command sets the "
            "decision. Use a stable idempotency key."
            + ("" if _path == "review approve" else " --note says why, and is shown beside who decided.")
        )
    elif _operation == "create_replay":
        _explain = (
            "Needs workflow.get, workflow.evidence.get and workflow.evidence.replay. Supply --run-id and a "
            f"stable --idempotency-key. {_RECORDED} Without a recording the answer is not_found. "
            "While the state is evaluating, use replays get."
        )
    elif _operation == "signal_run":
        _explain = (
            "Needs workflow.run.get and workflow.exec. Supply --run-id, --name and --value-file. The run's next wait "
            "for the name takes the value. When no step waits for it yet, the run keeps it (kept is true in the "
            "receipt): at most 8 at once, and the ninth is refused with TOO_MANY_WAITING. A name that the run does not wait for any more is refused "
            "with NO_SUCH_WAIT. To choose one of several waiting steps or items use --step or --job-id: the step must "
            "wait now, see run jobs --state signal. After an uncertain outcome send the same request again with the "
            "key, or the JSON, that it printed on stderr: it gets the first receipt."
        )
    elif _operation == "answer":
        _explain = (
            "Needs workflow.run.get and workflow.exec. Answers a waiting run by an outside name, such as a ticket "
            "number, that its flow bound with w.reference. Supply --workflow, --kind, --reference, --name and "
            "--value-file. The next w.signal of that name in the run gets the value. When it does not wait yet, the "
            "run keeps the value (kept is true in the receipt), at most 8 at once. When no live run "
            "holds the reference, or it does not wait for the name any more, the answer is refused with NO_SUCH_WAIT. It never decides an approval: use run decide. "
            "Example: limacharlie workflow run answer --workflow ticket-watch --kind ticket --reference SEC-42 "
            "--name ticket_update --value-file reply.json. A service without a LimaCharlie key sends a signed request "
            "instead: see answer_headers in the Python SDK."
        )
    elif _operation in ("get_activation_status", "list_activation_status"):
        _explain += (
            "\n\n        For a blocked release, lift says what brings it back: approve (somebody with "
            "workflow.approve approves it), save (save the policy again) or release (only a new release helps). With blocking_child it is about "
            "that child workflow, except with the remedy save_policy: that child was changed. remedy says what a person has to do, when the service can tell: restore_record or "
            "correct_record (the record in stale_reference), save_policy, publish_version, remove_access_tag (an acl: or "
            "segment: tag on the workflow record, or on its policy when the reason is NOT_ALLOWED), or fix_child (look at blocking_child first). stderr says it in words. review_note is why a reviewer denied or revoked the release. "
            "A revocation must be cleared first. While an update waits for its review, or after it "
            "was denied, new starts go on with the release before it, which is in standing. Without standing nothing "
            "starts until the approval. renewed names the records whose change made the service prepare the release that "
            "waits: nobody saved the policy for it. expires_at_ms is when the policy expires: nothing starts from then on. "
            "version_because says why the saved version of the workflow cannot be used: turned_off, or expired at "
            "version_expired_at_ms. live_since_ms is since when new starts use the release."
        )
    elif _operation == "find_package":
        _explain = (
            "Needs workflow.get. Finds a package by the package_sha256 that a workflow or its policy names, also when it "
            "was never active. artifact_sha256 in the answer is what package plan, package blob and package download take. "
            "Example: limacharlie workflow package find --package-sha256 HASH"
        )
    elif _operation == "preview_revocation":
        _explain = (
            "Needs workflow.revoke. Changes nothing. Shows the releases that a revocation of --selector and "
            "--value covers, also through a pinned child (via_child), and how many of their runs can still go on, also those "
            "that wait for somebody to say what became of an action. Pass "
            "generation as --expected-generation to policy revoke, or with revocation_id to policy clear. "
            "With incomplete the totals are lower bounds. No revocation names a connection or a table: to stop one, disable "
            "its record. records uses shows what that stops."
        )
    elif _operation == "get_item_labels":
        _explain = (
            "Needs workflow.run.get and workflow.evidence.get. Shows the keys that the author of the workflow gave the items of a map, "
            "such as a host name, for jobs that run jobs and the other commands show with a hash. A key is a value of the run, so "
            "the policy has to let people see values (inspect_step_values and inspect_seconds), as for run io, and the audit log has each "
            "request. labels has one for each item around the job, the outermost first, and is empty where there is no key. To see them in the "
            "list of steps: limacharlie workflow run jobs --run-id ID --labels"
        )
    elif _operation == "list_record_uses":
        _explain = (
            "Needs workflow_policy.get. Changes nothing. Shows the releases that use a connection (--selector connection) or a "
            "table (--selector table), also through a pinned child (via_child), and how many of their runs can still go on, also "
            "those that wait for somebody to say what became of an action. --value is the GUID "
            "of its record: sys_mtd.guid of limacharlie hive get. Look at it before you change, disable or delete the record. "
            "unusable_because marks a release that cannot use the connection any more: changed (the connection changed after the "
            "release was made), recreated (it was deleted and made again) or secret_gone (its Secret cannot be used, or was made again). last_check "
            "is what the last connection check found, whoever ran it, in the last 30 days. For a table, records on the first page is how "
            "many records it has (at least so many with records_at_least), which are lost when it is deleted. Without records the number is not "
            "known, which does not mean that the table is empty. With incomplete the totals are lower bounds."
        )
    elif _operation == "recover_run":
        _explain = (
            "Needs workflow.run.get, workflow.approve and workflow.exec. Tries the last step of a run that failed or was blocked once more, and "
            "the run goes on from it. Only a read or a Python step can be tried again, 4 times in all, more for a step that polls. run jobs "
            "shows with can_recover which step it is, and run get prints the command. The job, its step and its revision are read from the run: "
            "only --run-id is needed. Without can_recover the service refuses it, or had no time to find out. With it the service can still refuse, "
            "when something changed since or the workflow has as many active runs as it may. A run from before a stop of the workflow never goes on."
        )
    register_explain("workflow." + _path.replace(" ", "."), _explain)

register_explain(
    "workflow.publish",
    "Supply --project, --idempotency-key and any locked --wheels-dir. Without --target, only this "
    "organization receives it; with any --target, list this organization too if it needs the package. "
    "Compare the verified package_sha256 "
    "with the rendered policy. The reason wait_timeout, unavailable or limit_reached means that the "
    "wait ended, not the build: do not publish again, go on with builds get --build-id ID --wait SECONDS.",
)
register_explain(
    "workflow.render",
    "Use one non-secret JSON profile with --profile-file. Pass explicit grants and controls "
    "with --policy-file. Both records in --out are enabled. Sync the draft before the policy. "
    "For organizations with values of their own, keep one small file each with what differs, and render all of them "
    "with the shared one: --org-values deploy/orgs --org-out 'orgs/{oid}/workflow-NAME.yaml'. In CI, the same command "
    "with --check fails when a file is not what it would write, or pins another package.",
)
register_explain("workflow.package-sha256", "Include both locks, the suite and every locked wheel.")
register_explain("workflow.profile-sha256", "Supply one JSON profile object with --file.")
_parent("status").help = "Read live activation states and reasons with workflow_policy.get."
_parent("review").help = "Inspect or decide optional release reviews as a user or API key."


# ---- Wave 2: tables as live config, rollback, fleet, graph and the skill ----


def _record_value(pairs, value_file):
    value = _doc(value_file) if value_file else {}
    if not isinstance(value, dict):
        raise ValueError("a record value is a JSON object")
    for pair in pairs:
        column, sep, raw = pair.partition("=")
        if not sep or not column:
            raise ValueError("use --set COLUMN=VALUE")
        try:
            value[column] = json.loads(raw)
        except ValueError:
            value[column] = raw
    return value


def _records_change(ctx, op, idempotency_key):
    import uuid

    key = idempotency_key
    if key is None:
        # Shown before anything is sent, so it is known whatever happens next.
        key = uuid.uuid4().hex
        click.echo(f"Idempotency key: {key}", err=True)
    result = _get_workflows(ctx).change_records(ops=[op], idempotency_key=key)
    return {**result, "idempotency_key": key}


_RECORD_OPTIONS = [
    click.Option(["--table"], required=True, help="The workflow_table record name."),
    click.Option(["--key"], required=True, help="Record key."),
    click.Option(["--if-etag"], help="Write only if the record's current etag is this."),
    click.Option(["--if-absent"], is_flag=True, default=None, help="Write only if no live record exists."),
    click.Option(
        ["--idempotency-key"],
        help="Stable key for this change. Without it one is generated and printed on stderr before the change "
        "is sent. After an uncertain outcome, send the same change again with the same key.",
    ),
]
_VALUE_OPTIONS = [
    click.Option(["--set", "pairs"], multiple=True, help="COLUMN=VALUE; VALUE is JSON when it parses (true, 3, \"x\")."),
    click.Option(["--value-file"], help="The record value as a JSON object."),
    click.Option(["--ttl-seconds"], type=int, help="Shorter TTL for this record (60 up to the table TTL)."),
]


def _record_op(kind, table, key, if_etag, if_absent, **extra):
    op = {"table": table, "key": key, "op": kind}
    if if_etag:
        op["if_etag"] = if_etag
    if if_absent:
        op["if_absent"] = True
    op.update({k: v for k, v in extra.items() if v is not None})
    return op


def _records_put_merge(kind):
    def run(ctx, table, key, if_etag, if_absent, idempotency_key, pairs, value_file, ttl_seconds):
        op = _record_op(
            kind, table, key, if_etag, if_absent,
            value=_record_value(pairs, value_file), ttl_seconds=ttl_seconds,
        )
        return _records_change(ctx, op, idempotency_key)

    return run


def _records_incr(ctx, table, key, if_etag, if_absent, idempotency_key, column, by, ttl_seconds):
    op = _record_op("incr", table, key, if_etag, if_absent, column=column, by=by, ttl_seconds=ttl_seconds)
    return _records_change(ctx, op, idempotency_key)


def _records_delete(ctx, table, key, if_etag, if_absent, idempotency_key):
    return _records_change(ctx, _record_op("delete", table, key, if_etag, if_absent), idempotency_key)


def _records_get(ctx, table, key):
    page = _get_workflows(ctx).search_records(table=table, key=key, limit=1)
    for item in page["items"]:
        if item.get("key") == key:
            return item
    raise WorkflowsError("not_found", 404)


def _records_list(ctx, table, cursor, limit):
    return _get_workflows(ctx).search_records(table=table, cursor=cursor, limit=limit)


_PERMS = "Needs workflow_policy.get, workflow_policy.set and workflow.evidence.get."
_add(
    "records put", _records_put_merge("put"), _RECORD_OPTIONS + _VALUE_OPTIONS,
    "Replace one table record. Not a release: a flag flip is one write. " + _PERMS,
    model="RecordChanges",
)
_add(
    "records merge", _records_put_merge("merge"), _RECORD_OPTIONS + _VALUE_OPTIONS,
    "Upsert columns into one record (shallow merge; creates it if absent). " + _PERMS,
    model="RecordChanges",
)
_add(
    "records incr",
    _records_incr,
    _RECORD_OPTIONS
    + [
        click.Option(["--column"], required=True, help="A number column."),
        click.Option(["--by"], type=float, default=1, show_default=True),
        click.Option(["--ttl-seconds"], type=int),
    ],
    "Add to a number column, creating the record when absent. " + _PERMS,
    model="RecordChanges",
)
_add("records delete", _records_delete, _RECORD_OPTIONS, "Delete one record. " + _PERMS, model="RecordChanges")
_add(
    "records get",
    _records_get,
    [click.Option(["--table"], required=True), click.Option(["--key"], required=True)],
    "Read one live record with its etag. Needs workflow_policy.get and workflow.evidence.get.",
    model="SharedRecord",
)
_add(
    "records list",
    _records_list,
    [
        click.Option(["--table"], required=True),
        click.Option(["--cursor"]),
        click.Option(["--limit"], type=int, default=100),
    ],
    "Page the live records of one table. Needs workflow_policy.get and workflow.evidence.get.",
    model="RecordPage",
)


@group.command("rollback")
@click.argument("name")
@click.option("--to", "to", help="Exact release_sha256 from workflow history NAME.")
@click.option("--back", type=click.IntRange(1, 100), help="Go back this many releases (1 = previous).")
@_command
def rollback(ctx, name, to, back):
    """Roll a policy back to a retained release with one Hive write.

    Writes the old release's package, profile and grants with today's live
    controls (paused, the max_* limits, queue, source_orgs, monitor,
    approvers), conditional on the live record. Nothing is uploaded or rebuilt. Prints the activation
    status after. A release older than the policy's keep_releases is gone:
    re-publish that commit instead. If the write fails, the error names the
    release that was chosen: try again with --to, because --back counts from
    the release that is live by then. Needs workflow_policy.get and
    workflow_policy.set.
    """
    if (to is None) == (back is None):
        raise ValueError("give exactly one of --to or --back")
    result = _get_workflows(ctx).rollback_policy(name, to=to, back=back)
    if result["status"]["state"] == "unknown":
        click.echo(
            f"The policy was written, but its status could not be read. Check it with: workflow status get "
            f"--workflow {name}",
            err=True,
        )
    return {
        "workflow": name,
        "release_sha256": result["release"]["release_sha256"],
        "package_sha256": result["release"]["package_sha256"],
        "write": result["write"],
        "status": result["status"],
    }


@group.command("graph")
@click.option("--project", type=Path, default=".", show_default=True)
@click.option("--package", help="Render this bundle instead of compiling the project.")
@click.option("--wheels-dir", type=Path)
@click.option("--format", "fmt", type=click.Choice(["mermaid", "json"]), default="mermaid", show_default=True)
@_command
def graph_command(ctx, project, package, wheels_dir, fmt):
    """Render the compiled plan offline: Mermaid for PR review, or the canvas JSON model."""
    from ..workflow import graph
    from ..workflow.project import unpack

    if package:
        bundle = _doc(package)
    else:
        p = WorkflowProject(project, wheels_dir=wheels_dir)
        result = p.build()
        if not result["ok"]:
            _explain_diagnostics(ctx, result, p.root)
            return result
        bundle = result["package"]
    data, _, _ = unpack(bundle)
    m = bundle["manifest"]
    files = {s["path"]: data[s["blob"]["sha256"]] for s in m["source"] if s.get("path")}
    model = graph.model(loads(data[m["plan"]["sha256"]]), loads(data[m["source_map"]["sha256"]]), files)
    if fmt == "json":
        return model
    return _Raw(graph.mermaid(model))


@_parent("skill").command("install")
@click.option(
    "--dir", "directory", type=Path, default=Path(".claude/skills"), show_default=True,
    help="Skills directory; the skill goes in DIR/limacharlie-workflows.",
)
@click.option("--force", is_flag=True, help="Replace an existing copy.")
@_command
def skill_install(ctx, directory, force):
    """Install the Claude skill for authoring, testing and shipping Workflows.

    The skill is versioned with this SDK: reinstall after upgrading.
    """
    from ..workflow.skills import install as install_skill

    return install_skill(directory, force=force)


register_explain(
    "workflow.test",
    "Run from the project root. pytest tests use limacharlie.workflow.testing (project, Fakes); "
    "the JSON suite cases run too. Pass pytest options after --, for example -- -k name --cov=.",
)
register_explain(
    "workflow.rollback",
    "Use workflow history NAME to see retained releases, then rollback NAME --back 1 or --to SHA.",
)
_parent("records").help = "Read and change workflow table records (live config and flags, counters)."
_parent("skill").help = "AI agent skill for Workflows."
_parent("queue").help = "Key queues and pending keys of keyed (batched) starts."
_parent("health").help = "Workflow health numbers: backlog, lag, failures and refusals."

# The commands of another file, which use what is defined above.
from . import _workflow_deps, _workflow_fleet, _workflow_render  # noqa: E402, F401
