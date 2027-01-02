"""The `workflow fleet` commands: look at, stop and change many organizations at once.

Each command that changes something reads first what it would do and shows it.
It reports one result for each organization, and can be repeated after a
partial failure.
"""

from __future__ import annotations

import csv
import functools
import io
import os
import shlex
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import click

from .. import output
from ..discovery import register_explain
from ..sdk._workflow_fleet import ATTENTION_DEFAULT, ATTENTION_KINDS, FLEET_ORGS
from ..sdk._workflow_wire import _oid
from ..sdk._workflow_fleet import NOTHING_DONE, NOTHING_DONE_YET, RESULTS
from ..sdk.workflows import WorkflowsError
from ..workflow.contract import canonical, sha256, validate
from ..workflow.toolchain import read_file, write_file
from . import workflow as cli
from ._output_helpers import note
from ._workflow_review import expiry_lines, renewed_lines, repair_lines, version_lines

# Organizations that are read or written at the same time.
_AT_ONCE = 8
# Seconds before each new try of what the service did not take, or did not answer.
_WAITS = (2, 4, 8)
_VALUE_BYTES = 1 << 20
_VALUES_BYTES = 64 << 20
# What a stop leaves behind: how many lines of it people get, and how many pages a stop reads for its report.
_LINES, _REPORT_PAGES = 50, 20
# The most pages of one change to many organizations. Each page has at least one of them, except in a group.
_WALK_PAGES = 10_000
# How many organizations one request is about, so that each region has the time to count.
_PART = 1000
# Seconds that a stop waits for each of the two parts of its preview, before it asks without it.
_PREVIEW_SECONDS = 15
# How many names a line for people has.
_NAMES = 5
_NOT_SURE, _INCOMPLETE = 3, 4
# Errors after which the service may have done what was asked, or takes it later.
_MAYBE = ("outcome_unknown", "unavailable", "request_failed")
# Errors of a preview that say nothing about the stop itself.
_PASSING = (*_MAYBE, "budget_exceeded", "invalid_response")


# ---- which organizations ----


def _options(*options):
    def add(fn):
        for option in reversed(options):
            fn = option(fn)
        return fn

    return add


_ORGS = _options(
    click.option("--group", "group_id", help="The members of this organization group."),
    click.option("--oid", "oids", multiple=True, help="This organization. Repeatable."),
    click.option("--oids", "oids_file", help="A file with one organization ID per line."),
)
_ALL_ORGS = click.option(
    "--all-orgs", is_flag=True,
    help="Every organization that you can access. The command lists them first, and does nothing when it cannot list all.",
)
_RECONNECT = click.option(
    "--reconnect-file", help="Write the command that reconnects each host that stays isolated to this file. Runs none."
)
_ACT = _options(
    click.option("--dry-run", is_flag=True, help="Show what would happen, and change nothing."),
    click.option("--yes", is_flag=True, help="Do not ask before it changes something."),
)
_RESULTS = click.option(
    "--results", help="A CSV file for the result of each organization. The same command with it again leaves out what is done."
)


def _read_oids(path):
    lines = read_file(Path(path), 4 << 20).decode("utf-8-sig").splitlines()
    found = {}
    for number, line in enumerate(lines, 1):
        text = line.partition("#")[0].strip()
        if text:
            try:
                found[_oid(text)] = None
            except ValueError:
                raise ValueError(f"line {number} of {path} is not an organization ID (a lowercase UUID)") from None
    if not found:
        raise ValueError(f"{path} names no organization")
    return list(found)


def _selected(oids, oids_file):
    """The organization IDs that a command names, each once, or None when it names none"""
    named = [*oids, *(_read_oids(oids_file) if oids_file else ())]
    for oid in oids:
        try:
            _oid(oid)
        except ValueError:
            raise ValueError("--oid is an organization ID, a lowercase UUID") from None
    named = list(dict.fromkeys(named))
    if len(named) > FLEET_ORGS:
        raise ValueError(f"at most {FLEET_ORGS} organizations at once: split the list")
    return named or None


def _uuid(value, message):
    try:
        return _oid(value)
    except ValueError:
        raise ValueError(message) from None


def _needed(group_id, oids, all_orgs=None):
    """Refuse a command without its organizations. all_orgs is None where a command has no --all-orgs"""
    if group_id is not None:
        _uuid(group_id, "--group is the ID of an organization group, a lowercase UUID: see limacharlie group list")
    if all_orgs and (group_id is not None or oids is not None):
        raise ValueError("--all-orgs goes without --group, --oid and --oids")
    if not all_orgs and group_id is None and oids is None:
        names = "--group, --oid or --oids" if all_orgs is None else "--group, --oid, --oids or --all-orgs"
        raise ValueError(f"name the organizations: {names}")


def _everyone(service):
    """The names of all organizations that the caller can access, by their IDs, or an error: never a part of them"""
    try:
        found = _patient(service.accessible_orgs)
    except WorkflowsError as exc:
        exc.hint = (
            "Your organizations could not be listed to the end, so nothing was asked or changed in any of them. "
            "Try again, or name them with --group or --oids."
        )
        raise
    if not found:
        raise ValueError("there is no organization that you can access")
    return found


# ---- texts for people ----


def _shown(row):
    """The organization of a row: its name, which somebody else chose, or its ID"""
    return output.format_line_for_reading(row["name"]) if row.get("name") else row["oid"]


def _names(rows, count=None):
    """The first names of rows. count is how many there are when rows does not have all"""
    names = [f"{_shown(row)} ({row['oid']})" if row.get("name") else row["oid"] for row in rows[:_NAMES]]
    more = (len(rows) if count is None else count) - len(names)
    return ", ".join(names) + (f" and {more} more" if more else "")


def _many(count, one, many=None):
    return f"{count} {one if count == 1 else many or one + 's'}"


def _orgs(count):
    return _many(count, "organization")


def _command_line(ctx, *words):
    """A command to copy, for the same environment and organization"""
    start = ["limacharlie"]
    if ctx.obj.environment:
        start += ["--env", ctx.obj.environment]
    if ctx.obj.oid:
        start += ["--oid", ctx.obj.oid]
    return shlex.join([*start, "workflow", *words])


def _selection_words(group_id, oids, oids_file, all_orgs):
    return [
        *(("--all-orgs",) if all_orgs else ()),
        *(("--group", group_id) if group_id else ()),
        *(word for oid in oids for word in ("--oid", oid)),
        *(("--oids", oids_file) if oids_file else ()),
    ]


def _terminal():
    return sys.stdin.isatty()


def _before(ctx, yes, line):
    """Say on stderr what a person must know before the question. --quiet hides it only when nobody is asked"""
    if yes:
        note(ctx, line)
    else:
        click.echo(line, err=True)


def _approved(yes, question):
    """Ask before a change. Without a terminal, --yes is the answer"""
    if yes:
        return
    if not _terminal():
        raise ValueError("nothing was changed: add --yes to do it, or --dry-run to only look")
    if not click.confirm(question, err=True):
        raise ValueError("nothing was changed")


# ---- look ----


def _refused(page):
    """How many organizations a first page left out for lack of the permission, and some of their names"""
    rows = [{"oid": oid} for oid in page.get("not_allowed", ())]
    count = page.get("not_allowed_count", len(rows))
    return count, _names(rows, count)


def _left_out(page, permission, cursor):
    """What people must know of the organizations that nobody asked, so that no list reads as an all-clear for them

    Only a first page can tell: it is the one that no cursor asked for.
    """
    if cursor is not None:
        return ""
    if "asked" not in page:
        return (
            f"This service does not say where you lack {permission}. It leaves those organizations out, so the list "
            "may not be about all of them."
        )
    count, names = _refused(page)
    if page["asked"]:
        return f"The list says nothing about {_orgs(count)}, where you lack {permission}: {names}" if count else ""
    if count:
        return f"Nothing was asked, because you lack {permission} in {_orgs(count)}: {names}"
    return "Nothing was asked: there is no organization that you can access."


# The reason of an organization that has no Workflows: its region was not asked, and nothing is missing.
_NOT_OPEN = "NOT_OPEN"


def _split(rows):
    """The unknown organizations that nobody read, and those that have no Workflows"""
    unread = [row for row in rows if row.get("reason") != _NOT_OPEN]
    return unread, [row for row in rows if row.get("reason") == _NOT_OPEN]


def _closed_lines(rows):
    return [f"Workflows is not open in the region of {_orgs(len(rows))}: {_names(rows)}"] if rows else []


def _fails(page, selected):
    """Whether the list is not about what was asked for: nothing at all, or not every organization that was named"""
    return page.get("asked") == 0 or selected and page.get("not_allowed_count", 0) > 0


# What a run waits for, in the words of waits_for of a row.
_WAITS_FOR = {
    **cli._WAITS_FOR, "approval_on_caller": "an approval that you can decide", "approval_on_others": "an approval of others",
    "answer": "an answer", "approval": "an approval (nobody can tell whether you can decide it)",
}


def _waits_for(row):
    """All that a run waits for, and who decides an approval that the caller cannot"""
    words = dict(_WAITS_FOR)
    # With both kinds, nothing says of which one the deciders are.
    if "approval_on_caller" not in row["waits_for"] and (deciders := row.get("deciders")):
        more = f" and {row['deciders_more']} more" if row.get("deciders_more") else ""
        words["approval_on_others"] = f"an approval of {' or '.join(deciders)}{more}"
    return output.format_line_for_reading(", ".join(words.get(kind, kind) for kind in row["waits_for"]))


def _attention_row(row, ends_first=False):
    if row["kind"] in _OF_WORKFLOWS:
        # It is about a workflow: there is no run.
        why = map(cli._limit_shown, row["limits"]) if row["kind"] == _START_LIMIT else map(cli._rule_fault_shown, row["rule_faults"])
        return {
            "kind": row["kind"], "since (UTC)": cli._utc(row["at_ms"]).removesuffix(" UTC"), "subject": "-",
            "workflow": row["workflow"], "state": "; ".join(why),
            "organization": _shown(row), "run_id": "-",
        }
    until = f" (until {cli._utc(row['expires_at_ms'])})" if "expires_at_ms" in row and not ends_first else ""
    waits = f", for {_waits_for(row)}" if row.get("waits_for") else ""
    # at_ms of a run that waits is not when its wait began, which can be hours later.
    since = row.get("waiting_since_ms") if row["kind"] == "waiting" else row["at_ms"]
    return {
        "kind": row["kind"],
        **({"ends (UTC)": cli._utc(row["expires_at_ms"]).removesuffix(" UTC")} if ends_first else {}),
        **({"failed runs": f"{row['runs']}{'+' if row.get('runs_at_least') else ''}"} if "runs" in row else {}),
        "since (UTC)": "-" if since is None else cli._utc(since).removesuffix(" UTC"),
        "subject": cli._about_shown(row),
        "workflow": row["workflow"],
        "state": _ended(row, "state", "reason", "failed_at") + until + waits,
        "organization": _shown(row),
        "run_id": row["run_id"],
    }


def _waits_line(orgs, missing, kind, field, who):
    """What the runs of a kind wait for, or nothing where the service does not say it"""
    waits = [org[field] for org in orgs if field in org]
    if not waits:
        return None
    # An organization whose region does not say it yet has runs that are in none of these numbers.
    short = missing or any(org.get("at_least") or org.get(kind) and field not in org for org in orgs)
    others = sum(row.get("approval_on_others", 0) for row in waits)
    words = {
        "approval": "for an approval", "answer": "for an answer", "signal": "for a signal",
        "unknown": "for something that nobody can tell, which may need a person",
    }
    sums = {kind: sum(row.get(kind, 0) for row in waits) for kind in words}
    if others:
        words["approval"] += f" ({others} of them only others can decide)"
    said = [f"{count} {words[kind]}" for kind, count in sums.items() if count]
    if not said:
        return None
    return f"{who}{', at least' if short else ''}: {', '.join(said)}. A run can wait for more than one."


def _lost_line(orgs, missing):
    """How many of the workflows with starts that wait or were lost did lose some. The others start them later"""
    counted = [org for org in orgs if org.get(_START_LIMIT)]
    known = [org["start_limit_lost"] for org in counted if "start_limit_lost" in org]
    if not known:
        return None
    few = "at least " if missing or len(known) < len(counted) or any(org.get("at_least") for org in orgs) else ""
    return f"Of the workflows with starts that wait or were lost, {few}{sum(known)} lost some. The others only have some that wait."


def _attention_lines(page, missing):
    """The numbers of the first page. missing is how many organizations are in none of them"""
    lines = []
    # With nobody asked, a 0 would read as an all-clear.
    if (totals := page.get("totals")) and page.get("asked") != 0:
        # Where counting stopped, each number can be higher, a 0 as well.
        few = "at least " if totals["at_least"] or missing else ""
        # A number that is not there was not counted. It is not 0.
        words = {
            "failed": f"failed since {cli._utc(page['since_ms'])}", "waiting": "waiting for a person",
            "unclear": "with an outcome that nobody knows",
            "waiting_for_sandbox": "waiting for a sandbox for more than 5 minutes",
            "start_limit": "with starts that wait or were lost",
            "rule_fault": "that a D&R rule could not start",
        }
        # These count workflows, and the others count runs.
        of = {kind: " workflow" if totals.get(kind) == 1 else " workflows" for kind in _OF_WORKFLOWS}
        if counted := [f"{few}{totals[kind]}{of.get(kind, '')} {said}" for kind, said in words.items() if kind in totals]:
            lines.append(", ".join(counted) + "." + _not_counted(missing))
        orgs = page.get("orgs", ())
        lines += filter(None, (
            _waits_line(orgs, missing, "waiting", "waiting_for", "They wait"),
            # No run is in both, so the two together say how many runs wait for an approval.
            _waits_line(orgs, missing, "unclear", "unclear_waiting_for", "Those with an outcome that nobody knows wait too"),
            _lost_line(orgs, missing),
        ))
        if "workflows" in totals:
            few = "at least " if totals.get("workflows_at_least") or missing else ""
            lines.append(f"The failed runs are of {few}{_many(totals['workflows'], 'workflow')}, counted in each organization.")
    return lines


# An older service refuses an option by its status alone, or names it.
_OPTION_REFUSED = (("invalid", None), ("invalid", "order"), ("invalid", "by_workflow"))
# What a list with one of the two options says where it cannot be complete: the flag and the kind of its runs.
_FIRST = {
    "ends_first": ("--ends-first", "waiting"), "by_workflow": ("--by-workflow", "failed"),
    "longest_wait": ("--longest-wait", "waiting_for_sandbox"),
}
_SANDBOX, _START_LIMIT, _RULE_FAULT = "waiting_for_sandbox", "start_limit", "rule_fault"
# The kinds whose rows are workflows and not runs.
_OF_WORKFLOWS = (_START_LIMIT, _RULE_FAULT)
# What an organization that is not whole has too many of, and what may be missing then, by the kinds that need no option.
_PARTLY = {
    _SANDBOX: ("waiting steps", "a run that waits for a sandbox"),
    _START_LIMIT: ("workflows with starts that wait or were lost", "one of them"),
    _RULE_FAULT: ("workflows that a rule could not start", "one of them"),
}


def _not_whole(rows, flag, kinds):
    """The organizations with more rows than a region reads for such a list"""
    # Without --longest-wait the same waiting steps are read.
    if flag is None or kinds == (_SANDBOX,):
        many, one = (" or ".join(dict.fromkeys(words)) for words in zip(*(_PARTLY[kind] for kind in kinds)))
        return (
            f"{_orgs(len(rows))} {'has' if len(rows) == 1 else 'have'} more {many} than one list reads, and {one} may be "
            f"missing: {_names(rows)}. To see more of them, repeat this for one organization with --oid."
        )
    (kind,) = kinds
    missing = "a wait that ends sooner" if kind == "waiting" else "a workflow that fails"
    return (
        f"{_orgs(len(rows))} {'has' if len(rows) == 1 else 'have'} more runs than one list reads, and {missing} may be "
        f"missing: {_names(rows)}. To see all of them, repeat this for one organization with --oid, or use --kind {kind} "
        f"--all without {flag}."
    )


@cli._parent("fleet").command("attention")
@click.option("--kind", "kinds", multiple=True, type=click.Choice(ATTENTION_KINDS), help="Only these. Repeatable.")
@click.option("--workflow", help="Only this workflow.")
@click.option("--since", help="Runs that failed in this time: 12h, 7d (up to 30d). Default: 24h.")
@click.option("--since-ms", type=int, help="The same as a time in milliseconds, to go on with a list.")
@click.option("--ends-first", is_flag=True, help="Only what waits, and the wait that ends first at the top.")
@click.option("--longest-wait", is_flag=True, help="Only what waits for a sandbox, and the longest wait at the top.")
@click.option("--by-workflow", is_flag=True, help="Only failed runs: one row for each workflow of an organization.")
@_ORGS
@click.option("--cursor", help="Go on where a list ended, with the same filters and its --since-ms.")
@click.option("--limit", type=click.IntRange(1, 500), help="Rows per page.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@cli._command
def attention(
    ctx, kinds, workflow, since, since_ms, ends_first, longest_wait, by_workflow, group_id, oids, oids_file, cursor, limit,
    all_pages,
):
    """List the runs that need attention, in every organization that you can read.

    failed are the runs that failed since --since. waiting are those that wait
    for an approval or an answer, and unclear those with a change of which
    nobody knows whether it happened, however old. waiting_for_sandbox are those
    with a Python step that has waited for a sandbox for more than 5 minutes.
    start_limit are workflows, not runs: starts by D&R rules, webhooks or
    schedules wait, or were lost in this clock hour or the one before, and the
    row says why: for example an hourly limit of the policy. rule_fault are
    workflows too: a D&R rule matched, and what it handed over does not fit
    them, for example because the event has no value for an input that they
    require. No run began. These three are listed and counted only when --kind names them.
    Needs workflow.run.get in each organization. stderr says how many are left out because you lack it.
    The exit status is then 4 if you named organizations or a group, or if
    nothing is left to ask. Members of a group that you cannot access at all
    are not mentioned.

    When the region of an organization does not answer or cannot tell yet
    (NOT_SUPPORTED), stderr names it and the exit status is 3: the list says
    nothing about it. Where Workflows is not open (NOT_OPEN) nothing is missing,
    so that is no failure.

    --ends-first shows which approval or question ends first, and
    --longest-wait which run has waited longest for a sandbox. --by-workflow
    shows one row for each workflow that failed in an organization, its newest
    failed run, with the number of them. Where an organization has more runs
    than such a list reads, stderr names it and the exit status is 4: a row may
    be missing, also one that belongs at the top.
    """
    if since is not None and since_ms is not None:
        raise ValueError("give --since or --since-ms")
    chosen = [name for name, given in zip(_FIRST, (ends_first, by_workflow, longest_wait)) if given]
    if len(chosen) > 1:
        raise ValueError("give one of --ends-first, --longest-wait and --by-workflow")
    option = chosen[0] if chosen else None
    if option is not None:
        flag, only = _FIRST[option]
        if set(kinds) - {only}:
            raise ValueError(f"{flag} is only for --kind {only}")
        kinds = (only,)
    if since_ms is None:
        if cursor is not None:
            raise ValueError("--cursor goes with the --since-ms of its list")
        seconds = 86400 if since is None else cli.parse_duration(since, None)
        if not 0 < seconds <= 30 * 86400:
            raise ValueError("--since is at most 30 days")
        since_ms = int(time.time() * 1000) - seconds * 1000
    named = _selected(oids, oids_file)
    asked_for = [kind for kind in _PARTLY if kind in kinds]
    query: dict[str, Any] = {
        "kinds": list(dict.fromkeys(kinds)) or None, "workflow": workflow, "since_ms": since_ms,
        "group_id": group_id, "oids": named, "cursor": cursor, "limit": limit,
        # The first page counts every kind but these three, unless one is named.
        **({"count_kinds": [*ATTENTION_DEFAULT, *asked_for]} if asked_for else {}),
        **({"order": option} if ends_first or longest_wait else {}), **({"by_workflow": True} if by_workflow else {}),
    }
    whole: dict[str, Any] = {}
    unknown: dict[str, dict[str, Any]] = {}
    partly: dict[str, dict[str, Any]] = {}
    failure = None
    try:
        for page in cli._get_workflows(ctx).fleet_attention_pages(max_pages=1000 if all_pages else 1, **query):
            items = whole.get("items", [])
            if ends_first or longest_wait:
                # A run comes again when its wait ended between two pages: the later row is about its next wait.
                again = {(row["oid"], row["run_id"]) for row in page["items"]}
                items = [row for row in items if (row["oid"], row["run_id"]) not in again]
            items = items + page["items"]
            unknown.update({row["oid"]: row for row in page["unknown"]})
            if option is not None or asked_for:
                partly.update({row["oid"]: row for row in page.get("incomplete", ())})
            whole = {**page, **whole, "items": items}
            whole.pop("cursor", None)
            if "cursor" in page:
                whole["cursor"] = page["cursor"]
    except WorkflowsError as exc:
        if not whole:
            if option is not None and cursor is None and (exc.error_code, exc.field) in _OPTION_REFUSED:
                exc.hint = f"This service may not know {flag} yet. Use --kind {only} without it."
            raise
        if all_pages or exc.error_code != "page_limit_reached":
            failure = exc
    result = cli._Page({**whole, "unknown": [unknown[oid] for oid in sorted(unknown)]})
    if partly:
        result["incomplete"] = [partly[oid] for oid in sorted(partly)]
    result.rows = [_attention_row(row, ends_first) for row in whole["items"]]
    uncounted = _split(whole["unknown"])[0]
    said, problems = _attention_lines(whole, len(uncounted)), list(filter(None, (_left_out(whole, "workflow.run.get", cursor),)))
    result.failed = _fails(whole, bool(group_id or named))
    if "cursor" in whole:
        go_on = f"with --since-ms {since_ms} --cursor={shlex.quote(whole['cursor'])}"
        if failure is None:
            said.append(f"There is more: add --all, or repeat the command {go_on}")
        elif cli.too_old(failure):
            del result["cursor"]
            result.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
            result.failed = True
            problems.append(f"The list is incomplete. {cli.TOO_OLD}.")
        else:
            result.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
            result.failed = True
            problems.append(
                f"The list is incomplete ({failure.reason_code or failure.error_code}): repeat the command {go_on}"
            )
    if partly:
        result.failed = True
        problems.append(_not_whole(result["incomplete"], *((flag, (only,)) if option is not None else (None, asked_for))))
    unread, closed = _split(result["unknown"])
    if unread:
        result.failed = True
        result.exit_code = _NOT_SURE
        problems.append(
            f"Nothing is known of {_orgs(len(unread))}, whose region did not answer or cannot tell: {_names(unread)}"
        )
    said += _closed_lines(closed)
    result.more, result.problem = "\n".join(said), "\n".join(problems)
    return result


def _signs_in_shown(row):
    problems = row.get("connection_problems")
    return f"{problems['count']} ({problems['code']})" if problems else "-"


def _sign_in_lines(items):
    """The workflows with connections that cannot sign in: nothing else in the list says so, as they stay ready"""
    rows = [row for row in items if "connection_problems" in row]
    lines = [
        f"{row['workflow']} in {_names([row])}: {cli._sign_in_shown(row['connection_problems'])}" for row in rows[:_NAMES]
    ]
    if len(rows) > _NAMES:
        more = _many(len(rows) - _NAMES, "more workflow has", "more workflows have")
        lines.append(f"{more} connections that cannot sign in: see connection_problems")
    if rows:
        lines.append("limacharlie --oid OID workflow health get NAME says which connections.")
    return lines


def _ended(row, state, reason, at=None):
    """A state with its reason and the step where the run failed, as far as the row has them"""
    why = f" ({row[reason]})" if row.get(reason) else ""
    step = f" at {row[at]['step_id']}" if at in row else ""
    return f"{row.get(state, '')}{why}{step}"


def _last_day_shown(row):
    """The starts and failures of the last day. A + after a number says that there may be more than the service counted"""
    if "starts_last_day" not in row or "failures_last_day" not in row:
        return "-"
    if row.get("last_day_at_least"):
        return f"{row['starts_last_day']}+ starts, {row['failures_last_day']}+ failed"
    return f"{_many(row['starts_last_day'], 'start')}, {row['failures_last_day']} failed"


def _status_row(row):
    since = row.get("last_run_ms")
    marks = ["not approved"] * ("standing" in row) + ["behind"] * row.get("behind", False)
    return {
        "organization": _shown(row),
        "workflow": row.get("workflow", "-"),
        "state": _ended(row, "state", "reason"),
        **(
            {
                "last run (UTC)":
                f"{cli._utc(since).removesuffix(' UTC')} {_ended(row, 'last_state', 'last_reason', 'last_failed_at')}".rstrip()
                if since else "needs workflow.run.get" if row.get("health_withheld")
                else "not known" if row["state"] == "unknown" else "-",
                "last day": _last_day_shown(row),
                "alerts": row.get("open_alerts", "-"),
            }
            if "health" in row else {}
        ),
        **({"cannot sign in": _signs_in_shown(row)} if row.get("health") == "connections" else {}),
        "package_sha256": row.get("package_sha256", "-")[:12] + (f" ({', '.join(marks)})" if marks else ""),
        "oid": row["oid"],
    }


def _running(row):
    """The package that new starts use. An update that nobody approved is not in use yet"""
    return row.get("standing", row)["package_sha256"]


def _releases(page, workflow, expect, whole, named=None):
    """What the packages of a list say: which organizations are not on the expected one, or that there are several

    An organization that only one release reaches looks healthy everywhere else. named are the organizations
    that the caller listed, when the list is of these only.
    """
    # A policy that is off or expired names its last package, and nothing runs from it.
    rows = [row for row in page["items"] if row.get("package_sha256") and row["state"] != "disabled"]
    if expect is None:
        count = len({_running(row) for row in rows})
        if workflow and count > 1:
            return [f"{workflow} runs from {count} packages here: --expect PACKAGE_SHA256 names who is not on it"], []
        return [], []
    behind = [row for row in rows if _running(row) != expect]
    for row in behind:
        row["behind"] = True
    page["behind_count"] = len(behind)
    late = []
    if other := [row for row in behind if row["package_sha256"] != expect]:
        late.append(f"{_orgs(len(other))} on another package than {expect[:12]}: {_names(other)}")
    if waits := [row for row in behind if row["package_sha256"] == expect]:
        late.append(
            f"{_orgs(len(waits))} still on the package before {expect[:12]}, because nobody approved the update: "
            f"{_names(waits)}"
        )
    # Organizations without the workflow are not in the list. Only the caller can say who should have it, and
    # the service names at most some of those that it left out.
    left_out = page.get("not_allowed", [])
    if whole and named and isinstance(page.get("asked"), int) and page.get("not_allowed_count", 0) == len(left_out):
        missing = sorted({*named} - {row["oid"] for row in page["items"]} - {*left_out})
        page["missing"] = missing
        if missing:
            late.append(f"{_orgs(len(missing))} without {workflow}: {_names([{'oid': oid} for oid in missing])}")
    if late:
        page.failed = True
        return [], late
    has = len({row["oid"] for row in page["items"]})
    if whole and isinstance(page.get("asked"), int) and page["asked"] > has:
        return [f"{workflow} is not in {page['asked'] - has} of the {_orgs(page['asked'])} that were asked"], []
    return [], []


@cli._parent("fleet").command("status")
@click.option("--workflow", help="Only this workflow.")
@click.option("--package", "package_sha256", help="Only policies on this package_sha256.")
@click.option("--tag", help="Only workflows whose record has this tag.")
@click.option(
    "--expect", metavar="PACKAGE_SHA256",
    help="The release that every organization should run. One on another is marked as behind. Needs --workflow.",
)
@_ORGS
@click.option(
    "--health", is_flag=True,
    help="Also the last run, the starts and failures of the last day, the open alerts and connections that cannot sign in. "
    "Needs workflow.run.get too.",
)
@click.option("--cursor")
@click.option("--limit", type=click.IntRange(1, 2048), help="Orgs per page.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@cli._command
def fleet_status(ctx, workflow, package_sha256, tag, expect, group_id, oids, oids_file, health, cursor, limit, all_pages):
    """Show which release each org runs, across every org you can read.

    Filtering happens server side. An org whose region gave no answer that
    could be used is listed as unknown with SITE_UNAVAILABLE. NOT_SUPPORTED means that its region
    cannot answer this yet, so the org may have workflows, and NOT_OPEN that
    Workflows is not open there. Needs workflow_policy.get in each org. stderr
    says how many orgs are left out because you lack it. The exit status is
    then 4 if you named orgs or a group, or if nothing is left to ask.

    The exit status is 3 when an org is unknown for another reason than
    NOT_OPEN: nobody read it, so the list is not complete. stderr names it.

    After a rollout, use --workflow NAME --expect PACKAGE_SHA256: the rows on
    another package get behind: true, behind_count says how many, and the exit
    status is 4 when there is one. An update that nobody has approved yet
    counts as behind too, when standing, which names what runs until then, is
    on another package. An organization
    without the workflow is not in the list. When you name the organizations with --oid or a file, and no
    group, those without it are in missing and on stderr, and the exit status
    is 4. Otherwise stderr says how many there are when the list is whole.

    A result with a cursor is not complete: pass it back with --cursor, or
    use --all. For a blocked release lift says what brings it back: approve,
    save (the policy again) or release (a new one), and remedy what a person
    has to do, when the service can tell. stderr says it in words. If a site stops answering in the middle of an org, --all asks
    again for some seconds, then lists the org as unknown and goes on. If a
    later page fails, it prints what it read with the error and the cursor to
    resume from, and exits 4, or 3 if an org is unknown. With a user API key or a login, every org of
    the user is covered, whatever the global `limacharlie --oid` is. The --oid of this
    command lists only the orgs named.
    """
    if expect is not None:
        try:
            validate("hash", expect)
        except ValueError as exc:
            raise ValueError(f"--expect: {exc}") from None
        if not workflow or package_sha256 or tag:
            raise ValueError("--expect goes with --workflow, and without --package and --tag, which leave the others out")
    named = _selected(oids, oids_file)
    if group_id is not None:
        _needed(group_id, named)
    service = cli._get_workflows(ctx)
    query = dict(
        workflow=workflow, package_sha256=package_sha256, group_id=group_id,
        oids=named, cursor=cursor, limit=limit, **({"health": True} if health else {}), **({"tag": tag} if tag else {}),
    )
    if all_pages:
        page = cli._all_pages(service.fleet_pages(**query))
    else:
        page = cli._Page(service.fleet_activations(**query))
        page.failed = False
    whole = "cursor" not in page and cursor is None
    said, late = _releases(page, workflow, expect, whole, named if group_id is None else None)
    # The column is there when a row has something in it.
    shown = "connections" if any("connection_problems" in row for row in page["items"]) else "runs"
    page.rows = [_status_row({**row, "health": shown} if health else row) for row in page["items"]]
    lines = [
        line for say in (cli._stop_lines, version_lines, repair_lines, cli._standing_lines, renewed_lines, expiry_lines, _sign_in_lines)
        for line in say(page["items"])
    ]
    if not all_pages and "cursor" in page:
        lines.append(f"There is more: add --all, or repeat the command with --cursor={shlex.quote(page['cursor'])}")
    # An organization can be unknown on more than one page.
    unread, closed = _split({row["oid"]: row for row in page["items"] if row["state"] == "unknown"}.values())
    page.more = "\n".join(filter(None, (page.more, *lines, *said, *_closed_lines(closed))))
    problems = [_left_out(page, "workflow_policy.get", cursor), page.problem, *late]
    if _fails(page, bool(group_id or named)):
        page.failed = True
    if unread:
        page.failed = True
        page.exit_code = _NOT_SURE
        # Some of its workflows may be in the list, from the page before.
        problems.append(
            f"The list is not complete for {_orgs(len(unread))}, whose region did not answer or cannot tell: {_names(unread)}"
        )
    page.problem = "\n".join(filter(None, problems))
    return page


# ---- stop and lift ----


def _in_time(work):
    """Run work, a preview, for some seconds, and say whether it ended. One that is late goes on, and nobody waits

    It only reads. What it has by then is in the object that it fills.
    """
    raised: list[BaseException] = []

    def run():
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 - raised again below, in the thread that waits
            raised.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_PREVIEW_SECONDS)
    if thread.is_alive():
        return False
    if raised:
        raise raised[0]
    return True


def _received(page, asked):
    """A page of results of what was asked, by the name in RESULTS. Whatever is no known answer to it is unknown

    That is a result of something else or of a later service, and a reason that only this command gives.
    """
    def known(row):
        if row["result"] in RESULTS[asked]:
            return row
        if row["result"] != "unknown" or row.get("reason") in (_NOT_SENT, _NOT_SEEN):
            return {**{k: v for k, v in row.items() if k in ("oid", "name", "audit_missing")}, "result": "unknown"}
        return row

    return {**page, "results": [known(row) for row in page["results"]]}


def _walk(send, results=None, doubts=None, **query):
    """The results of every page, the error that ended the walk early or None, and whether that page may have worked

    Each request can be sent again: with one stop ID nothing is done twice. results is filled page by page. doubts
    gets the organizations of a page that may have worked before it was answered. Pages go on by organization ID. One
    that goes back ends the walk, and what an earlier page said stays.
    """
    results = {} if results is None else results
    tries, maybe, last, cursors = 0, False, "", set()
    while True:
        try:
            page = send(**query)
        except WorkflowsError as exc:
            # Also an answer that this version cannot read is one of a request that was taken.
            maybe = maybe or exc.error_code in (*_MAYBE, "invalid_response") and exc.reason_code not in NOTHING_DONE_YET
            if exc.error_code not in (*_MAYBE, "budget_exceeded") or tries == len(_WAITS):
                return results, exc, maybe
            time.sleep(_WAITS[tries])
            tries += 1
            continue
        answered, following = [row["oid"] for row in page["results"]], page.get("cursor")
        if answered and answered[0] <= last or following in cursors:
            return results, WorkflowsError("invalid_response"), True
        cursors.add(following)
        last = answered[-1] if answered else last
        if maybe and doubts is not None:
            doubts.update(row["oid"] for row in page["results"])
        tries, maybe = 0, False
        results.update({row["oid"]: row for row in page["results"]})
        if following is None:
            return results, None, False
        if len(cursors) == _WALK_PAGES:
            return results, WorkflowsError("page_limit_reached"), False
        query["cursor"] = following


def _walk_all(send, selections, results=None, **query):
    """Like _walk, for several selections. What the service did not take for one says nothing about the next"""
    results = {} if results is None else results
    failure, maybe = None, False
    for selection in selections:
        _, exc, perhaps = _walk(send, results, **selection, **query)
        if exc is not None:
            failure, maybe = failure or exc, maybe or perhaps
            if exc.error_code not in _PASSING:
                break  # it would refuse the others as well
    return results, failure, maybe


def _requests(group_id, oids):
    """The selections of a stop: one, or several when there are more organizations than one stop takes"""
    if oids is None or len(oids) <= FLEET_ORGS:
        return [{"group_id": group_id, "oids": oids}]
    return [{"group_id": None, "oids": oids[at:at + FLEET_ORGS]} for at in range(0, len(oids), FLEET_ORGS)]


def _unsure(row):
    """Whether nobody knows if the request worked in an organization. A reason that this version does not know is one"""
    return row["result"] == "unknown" and row.get("reason") not in (*NOTHING_DONE, *NOTHING_DONE_YET, _NOT_SENT, _NOT_SEEN)


def _later(row):
    """Whether nothing was done in an organization, and the same request works there later"""
    return row["result"] == "unknown" and row.get("reason") in NOTHING_DONE_YET


def _passing(row):
    """Whether an organization may answer otherwise when the same request is sent again"""
    return _unsure(row) or _later(row)


def _open_problems(results, again, preview):
    """Where nobody knows whether a request worked, and where it was not done yet. again is the command that repeats it"""
    lines = []
    if rows := [row for row in results if _unsure(row)]:
        lines.append(
            f"Nothing is known of {_orgs(len(rows))}, whose region did not answer or cannot tell: {_names(rows)}" if preview
            else f"Nobody knows whether it worked in {_orgs(len(rows))}: {_names(rows)}"
        )
        if again:
            lines.append(f"  Send the same again, nothing is done twice: {again}")
    if rows := [row for row in results if _later(row)]:
        what = "Nobody could look in" if preview else "Not done yet in"
        lines.append(f"{what} {_orgs(len(rows))}, whose region takes no work at the moment: {_names(rows)}")
        if again:
            lines.append(f"  Send the same again in some minutes: {again}")
    return lines


def _not_done(preview):
    return "It cannot be done in" if preview else "Not done in"


def _tally(results):
    counts: dict[str, int] = {}
    for row in results:
        counts[row["result"]] = counts.get(row["result"], 0) + 1
    return counts


def _stop_row(row, stop_id):
    stop = row.get("stop") or {}
    return {
        "organization": _shown(row),
        "result": row["result"] + (f" ({row['reason']})" if row.get("reason") else ""),
        # Where counting stopped before the first run, the number is absent.
        **(
            {"runs": f"{'at least ' if row.get('runs_at_least') else ''}{row.get('runs', 0)}"}
            if "runs" in row or row.get("runs_at_least") else {}
        ),
        **({"holds": stop["stop_id"]} if stop.get("stop_id") not in (None, stop_id) else {}),
        "oid": row["oid"],
    }


# The reason of an organization that no request reached, and of one that got none because nobody could look there first.
_NOT_SENT, _NOT_SEEN = "NOT_SENT", "NOT_SEEN"
_WHY = {
    "NOT_SUPPORTED": "their region cannot do this yet",
    "KEY_REUSED": "the stop ID belongs to a stop of something else, so use a new one",
    "LIMIT_REACHED": "too many stops are in force there, so lift some or stop everything",
}


def _stop_problems(results, action, stop_id, again, preview):
    """What a person must know of the results, the worst first. preview says that nothing was sent yet"""
    of, no = {}, _not_done(preview)
    for row in results:
        of.setdefault("open" if _passing(row) else row["result"], []).append(row)
    lines = _open_problems(results, again, preview)
    if rows := [row for row in of.get("unknown", ()) if row.get("reason") == _NOT_SENT]:
        lines.append(f"Not done in {_orgs(len(rows))}, because the request was not taken: {_names(rows)}")
        if again:
            lines.append(f"  To send it again: {again}")
    for reason, why in _WHY.items():
        if rows := [row for row in of.get("unknown", ()) if row.get("reason") == reason]:
            if reason == "NOT_SUPPORTED" and action == "stop":
                why += ", so what runs there goes on"
            lines.append(f"{no} {_orgs(len(rows))}, because {why}: {_names(rows)}")
    if rows := [row for row in of.get("unknown", ()) if row.get("reason") not in (*_WHY, _NOT_SENT, _NOT_OPEN)]:
        lines.append(f"{no} {_orgs(len(rows))} ({rows[0]['reason']}): {_names(rows)}")
    if rows := of.get("not_allowed"):
        lines.append(f"{no} {_orgs(len(rows))}, where you lack workflow.revoke: {_names(rows)}")
    if action == "stop":
        if rows := of.get("lifted"):
            lines.append(
                f"Not stopped in {_orgs(len(rows))}: this stop was lifted there before. Use a new stop ID: {_names(rows)}"
            )
        if earlier := [row for row in of.get("already_stopped", ()) if row.get("stop", {}).get("stop_id") != stop_id]:
            ids = sorted({row["stop"]["stop_id"] for row in earlier if "stop" in row})
            lines.append(
                f"An earlier stop holds in {_orgs(len(earlier))}. Only its own ID lifts it: "
                f"{', '.join(ids[:_NAMES])}{' ...' if len(ids) > _NAMES else ''}"
            )
    elif rows := of.get("other_stop"):
        lines.append(f"Another stop still holds in {_orgs(len(rows))}: see workflow fleet status. {_names(rows)}")
    if rows := [row for row in of.get("unknown", ()) if row.get("reason") == _NOT_OPEN]:
        lines.append(f"Nothing to do in {_orgs(len(rows))}, because Workflows is not open in their region: {_names(rows)}")
    return lines


def _stop_exit(results, action):
    failed = {"not_allowed", "unknown", *(("lifted",) if action == "stop" else ())}
    if any(_unsure(row) for row in results):
        return _NOT_SURE
    return _INCOMPLETE if any(row["result"] in failed and row.get("reason") != _NOT_OPEN for row in results) else 0


def _stop_page(results, action, stop_id, dry_run, again=None, failure=None):
    page = cli._Page({
        "stop_id": stop_id, "action": action, **({"dry_run": True} if dry_run else {}),
        "counts": _tally(results), "results": results,
    })
    if failure is not None:
        page.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
    page.exit_code = _stop_exit(results, action) or _INCOMPLETE
    page.failed = failure is not None or bool(_stop_exit(results, action))
    page.rows = [_stop_row(row, stop_id) for row in results]
    problems = _stop_problems(results, action, stop_id, again, dry_run)
    if failure is not None:
        problems.insert(0, f"The command ended early ({failure.reason_code or failure.error_code}).")
    page.problem = "\n".join(problems)
    return page


def _parts(service, group_id, oids):
    """The selections to ask about one after the other: one, or several with some of the organizations each"""
    whole = {"group_id": group_id, "oids": oids}
    if group_id is not None:
        try:
            oids = list(dict.fromkeys([*(oids or ()), *service.group_orgs(group_id)]))
        except WorkflowsError:
            return [whole]  # the service still knows the group
    if len(oids) <= _PART:
        return [whole]
    oids = sorted(oids)
    return [{"group_id": None, "oids": oids[at:at + _PART]} for at in range(0, len(oids), _PART)]


# The reason of an organization in a part that was not read.
_NOT_READ = "NOT_READ"


class _Left:
    """What a stop leaves behind, read in parts of the organizations and put together"""

    _read = "fleet_stop_changes_pages"
    # The totals of the parts are added up, and a flag holds when it holds in one of them.
    _numbers, _flags = ("runs", "hosts_isolated", "changes"), ("at_least", "ending")

    @staticmethod
    def _isolated(row):
        return row["change"].get("host_isolated", False)

    def __init__(self, parts):
        self._parts = parts
        self._pages: list[list[dict[str, Any]]] = [[] for _ in parts]
        self.failure: WorkflowsError | None = None

    def read(self, service, *, max_pages, hosts_only=False, **query):
        """Read every part. With hosts_only each one ends with the page that has its last isolated host

        The error page_limit_reached says that there is more, as the cursor does.
        """
        for part, pages in zip(self._parts, self._pages):
            try:
                for page in getattr(service, self._read)(max_pages=max_pages, **query, **part):
                    pages.append(page)
                    if hosts_only and page["items"] and not self._isolated(page["items"][-1]):
                        break
            except WorkflowsError as exc:
                if self.failure is None or self.failure.error_code == "page_limit_reached":
                    self.failure = exc
                if exc.error_code not in (*_MAYBE, "page_limit_reached", "invalid_response", "selection_changed"):
                    return  # the service refuses the other parts as well
        return

    def page(self):
        """What was read so far, as one page, or an empty one"""
        read = [list(pages) for pages in self._pages]
        if not any(read):
            return {}
        first = [pages[0] for pages in read if pages]
        whole = {**first[0], "items": [row for pages in read for page in pages for row in page["items"]]}
        whole.pop("cursor", None)
        unknown = {row["oid"]: row for pages in read for page in pages for row in page["unknown"]}
        if len(read) == 1:
            if "cursor" in read[0][-1] and not cli.too_old(self.failure):
                whole["cursor"] = read[0][-1]["cursor"]
        else:
            totals = [page["totals"] for page in first]
            whole["totals"] = {
                **{key: sum(row[key] for row in totals) for key in self._numbers},
                **{key: any(row[key] for row in totals) for key in self._flags},
            }
            for key in ("orgs", "not_allowed"):
                whole[key] = [row for page in first for row in page[key]]
            for key in ("asked", "not_allowed_count"):
                if key in whole:
                    whole[key] = sum(page.get(key, 0) for page in first)
            # The isolated hosts of all parts come first. Each part has its own in this order already.
            whole["items"].sort(key=lambda row: (not self._isolated(row), row["oid"]))
            for part, pages in zip(self._parts, read):
                if not pages:
                    unknown.update({oid: {"oid": oid, "reason": _NOT_READ} for oid in part["oids"]})
            if any(pages and "cursor" in pages[-1] for pages in read):
                whole["more"] = True
        whole["unknown"] = [unknown[oid] for oid in sorted(unknown)]
        return whole


def _left_line(row):
    change = row["change"]
    where = f"{_shown(row)} ({row['oid']})" if row.get("name") else row["oid"]
    what = cli._target_shown(change)
    if change.get("host_isolated"):
        text = f"isolated: {what}" + (" (nobody knows whether it was)" if change["state"] == "unclear" else "")
    else:
        text = f"{cli._operation_shown(change)} {change['state']}: {what}"
    return f"  {text}, in {where}, run {row['top_run_id']}"


def _not_counted(count):
    """What a person reads after a number that not every organization is in"""
    return f" Not counted: {_orgs(count)}." if count else ""


def _left_totals(left, made):
    """How much a stop leaves behind. made says that the stop is there already"""
    if "totals" not in left:
        return []  # a later page
    totals, lines = left["totals"], []
    missing = len(_split(left["unknown"])[0]) + _refused(left)[0]
    few = "at least " if totals["at_least"] or missing else ""
    count = sum(row["unclear"] for row in left["orgs"])
    unclear = f", {few}{count} of them with an outcome that nobody knows" if count else ""
    if left.get("asked") == 0:
        pass  # no number is about anything
    elif few or totals["changes"] or totals["hosts_isolated"]:
        lines.append(
            f"What stays behind: {few}{_many(totals['changes'], 'change')} by {few}{_many(totals['runs'], 'run')}{unclear}. "
            f"Hosts that stay isolated: {few}{totals['hosts_isolated']}." + _not_counted(missing)
        )
    elif not (totals["ending"] or left["items"]):
        lines.append(f"Nothing stays behind: the runs that it {'ended' if made else 'would end'} changed nothing.")
    if totals["ending"]:
        lines.append("The stop is still ending runs, so more may follow: look again.")
    return lines


def _left_problems(left, failure):
    """Where hosts may be isolated of which the list says nothing"""
    lines = []
    if failure is not None:
        lines.append(f"What stays behind could not be read ({failure.reason_code or failure.error_code}).")
    if rows := _split(left.get("unknown", ()))[0]:
        lines.append(
            f"Nothing is known of what stays behind in {_orgs(len(rows))}, whose region did not answer or cannot tell. "
            f"Hosts may be isolated there: {_names(rows)}"
        )
    count, names = _refused(left)
    if count:
        lines.append(
            f"You cannot see what stays behind in {_orgs(count)}, where you lack workflow.run.get. Hosts may be "
            f"isolated there: {names}"
        )
    elif left.get("asked") == 0:
        lines.append("Nothing was asked: there is no organization that you can access.")
    return lines


def _with_name(row, names):
    """A row with the name of its organization, which the service leaves out where you lack the permission"""
    return {**row, "name": names[row["oid"]]} if names.get(row["oid"]) and not row.get("name") else row


def _writable(path):
    """Fail before anything is done when the folder of an output file is not there"""
    if path == "-" or not Path(path).parent.is_dir():
        raise ValueError(f"--reconnect-file: there is no folder {Path(path).parent}")


def _isolated(left):
    """The hosts that stay isolated, each once, and how many are not named, by organization"""
    hosts, hidden = {}, {}
    for row in left.get("items", ()):
        if row["change"].get("host_isolated"):
            if sid := row["change"].get("target_sensor", {}).get("sid"):
                hosts.setdefault((row["oid"], sid), row)
            else:
                hidden[row["oid"]] = hidden.get(row["oid"], 0) + 1
    return hosts, hidden


def _reconnect_command(ctx, oid, sid):
    environment = ("--env", ctx.obj.environment) if ctx.obj.environment else ()
    return shlex.join(["limacharlie", *environment, "--oid", oid, "endpoint-policy", "rejoin", "--sid", sid])


def _reconnect_lines(ctx, left, path, every=False):
    """How to reconnect the hosts that stay isolated: every one, or the first and where the others are"""
    hosts, hidden = _isolated(left)
    lines = []
    if hosts:
        lines.append(
            "Check each host first, since somebody may have isolated it for another reason too. Then reconnect it with:"
        )
        lines += [f"  {_reconnect_command(ctx, *host)}" for host in list(hosts)[:None if every else _LINES]]
        if path is not None:
            lines.append(f"{path} has the commands of all {_many(len(hosts), 'host')}. Nothing was reconnected.")
        elif len(hosts) > _LINES and not every:
            lines.append(f"  and {len(hosts) - _LINES} more: --reconnect-file FILE writes all of them to a file")
    if hidden:
        lines.append(
            f"{_many(sum(hidden.values()), 'isolated host')} in {_orgs(len(hidden))} cannot be named: you lack "
            "workflow.approve there, or the service does not know which host it is."
        )
    return lines


def _whole(left, failure):
    """Whether a list has every host that a stop left isolated"""
    return failure is None and not (
        "cursor" in left or "more" in left or left.get("totals", {}).get("ending") or _split(left.get("unknown", ()))[0]
        or left.get("not_allowed_count") or not left
    )


def _write_reconnect(
    ctx, path, left, partial, stop_id, *, by="isolated by", again=", or run fleet stop-changes again", missing=(), note="",
    new=False,
):
    """Write a command for each host that stays isolated, and what the file does not know as comments

    missing has the rows of organizations that need a remark, each with the text. new fails when the file is there.
    """
    hosts, hidden = _isolated(left)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    of = f"the stop {stop_id} left isolated" if stop_id else "stay isolated"
    lines = [
        f"# {_many(len(hosts), 'host')} that {of}, as of {at}. Each command below reconnects one.",
        "# Check each host before you run its command: somebody may have isolated it for another reason too.",
        *([f"# {note}"] if note else ()),
    ]
    if partial:
        lines.append(f"# NOT COMPLETE: more hosts may be isolated. See what the command said{again}.")
    for (oid, sid), row in hosts.items():
        change = row["change"]
        unclear = ", nobody knows whether it was isolated" if change["state"] == "unclear" else ""
        host = output.format_line_for_reading(change["target_sensor"].get("hostname") or sid)
        lines += [
            "", f"# {host}, in {_shown(row)}, {by} {change['workflow']}, run {row['top_run_id']}{unclear}",
            _reconnect_command(ctx, oid, sid),
        ]
    lines += ["", *(
        f"# {oid}: {_many(count, 'isolated host')} not named (is workflow.approve missing?)" for oid, count in hidden.items()
    )] if hidden else []
    lines += [f"# {row['oid']}: not read ({output.format_line_for_reading(row['reason'])}), hosts may be isolated" for row in _split(left.get("unknown", ()))[0]]
    lines += [f"# {oid}: not read, because you lack workflow.run.get" for oid in left.get("not_allowed", ())]
    lines += [f"# {row['oid']}: {output.format_line_for_reading(why)}" for row, why in missing]
    write_file(Path(path), ("\n".join(lines) + "\n").encode(), new=new)


# Results of a request that was not carried out. After one that may have worked they say nothing of that one.
_NOT_THIS_TIME = ("unknown", "not_allowed", "not_restored")


def _ask_again(send, done, doubts, **query):
    """Send again where a later answer can be another one, and put it in done

    doubts gets the organizations where one of the requests may have worked.
    """
    doubts.update(oid for oid, row in done.items() if _unsure(row))
    for wait in _WAITS:
        if not (rest := {oid for oid, row in done.items() if _passing(row)}):
            return
        time.sleep(wait)
        more, _, maybe = _walk_all(send, _requests(None, sorted(rest)), doubts=doubts, **query, limit=_PART)
        if maybe:
            doubts.update(rest - more.keys())
        doubts.update(oid for oid, row in more.items() if _unsure(row))
        for oid, row in more.items():
            if done[oid].get("audit_missing") and row["result"] in _NOT_THIS_TIME:
                row = {**row, "audit_missing": True}
            done[oid] = row


def _send_all(ctx, service, send, selections, group_id, named, seen, everyone, *, whole=True, **target):
    """Send to every organization, and again where nobody knows. The result of each, and the error that ended it early

    seen has the organizations of the preview. whole says that these are all of them.
    """
    doubts: set[str] = set()
    done, failure, maybe = _walk_all(send, selections, doubts=doubts, **target, limit=_PART)
    if failure is not None and not done and not maybe:
        raise failure
    if failure is not None and group_id is not None and not whole:
        # No preview named all organizations of the group, and the result has to name those that were not reached.
        try:
            seen.update({oid: {"oid": oid, "name": name} for oid, name in service.group_orgs(group_id).items()})
        except WorkflowsError:
            note(ctx, "The result does not name the organizations of the group that this did not reach.")
    if failure is None:
        _ask_again(send, done, doubts, **target)
    for oid in doubts & done.keys():
        if done[oid]["result"] in _NOT_THIS_TIME and not _unsure(done[oid]):
            done[oid] = {**{k: v for k, v in done[oid].items() if k in ("oid", "name", "audit_missing")}, "result": "unknown"}
    # What the walk did not reach is as unknown as what did not answer, unless the service refused the request.
    missed = {"result": "unknown", **({"reason": _NOT_SENT} if failure is not None and not maybe else {})}
    for oid in {*(named or ()), *seen} - done.keys():
        done[oid] = {k: v for k, v in seen.get(oid, {"oid": oid}).items() if k in ("oid", "name")} | missed
    return [_with_name(done[oid], everyone) for oid in sorted(done)], failure


def _act(ctx, action, stop_id, target, words, reason, group_id, oids, oids_file, all_orgs, dry_run, yes, reconnect_file=None):
    """Stop or lift: look, ask, act, and ask again where nobody knows"""
    if stop_id is not None:
        _uuid(stop_id, "--stop-id is the ID that fleet stop printed, a lowercase UUID")
    if reconnect_file is not None:
        if dry_run:
            raise ValueError("--reconnect-file is for a stop that is made. fleet stop-changes has it for one that is not")
        _writable(reconnect_file)
    named = _selected(oids, oids_file)
    _needed(group_id, named, all_orgs)
    service = cli._get_workflows(ctx)
    everyone = _everyone(service) if all_orgs else {}
    if all_orgs:
        named = list(everyone)
        note(ctx, f"You can access {_orgs(len(everyone))}.")
    given, stop_id = stop_id, stop_id or str(uuid.uuid4())
    call = service.fleet_stop if action == "stop" else service.fleet_lift
    selections = _requests(group_id, named)

    def send(**more):
        return _received(call(stop_id, reason, **more), action)

    seen: dict[str, dict[str, Any]] = {}
    failure: WorkflowsError | None = None
    # An emergency does not wait for a preview: --yes sends the stop at once, and the result says what it did.
    at_once = action == "stop" and yes and not dry_run
    late = False
    if not at_once:
        ended = []
        look = functools.partial(_walk_all, send, selections, seen, **target, limit=_PART, dry_run=True)
        if action == "stop" and not dry_run:
            late = not _in_time(lambda: ended.append(look()))
        else:
            ended.append(look())
        if ended:
            failure = ended[0][1]
    # A preview that is late goes on in the other one.
    seen = {oid: _with_name(row, everyone) for oid, row in dict(seen).items()}
    planned = [seen[oid] for oid in sorted(seen)]
    # Only what the service refuses ends the command here: it would refuse the stop as well.
    if failure is not None and not (planned if dry_run else yes or action == "stop" and failure.error_code in _PASSING):
        raise failure
    counts = _tally(planned)
    change = counts.get("stopped" if action == "stop" else "lifted", 0)
    unsure = sum(map(_passing, planned))
    chosen = _selection_words(group_id, oids, oids_file, all_orgs)
    aim = []
    for key, value in target.items():
        aim += ["--everything"] if key == "everything" else [f"--{key.replace('_', '-')}", value]

    def with_left(page, words, made, in_time=False, **which):
        """Add what stays behind to the page. That it cannot be read says nothing about the stop"""
        reads: list[_Left] = []

        def look():
            parts = _parts(service, group_id, named)
            for wait in (*_WAITS, None):
                reads.append(_Left(parts))
                reads[-1].read(
                    service, max_pages=max(1, _REPORT_PAGES // len(parts)), hosts_only=True, limit=500, **which
                )
                # A stop ends the runs one after the other.
                if not made or wait is None or not reads[-1].page().get("totals", {}).get("ending"):
                    break
                time.sleep(wait)

        slow = in_time and not _in_time(look)
        if not in_time:
            look()
        left, wrong = (reads[-1].page(), reads[-1].failure) if reads else ({}, None)
        if left:
            page["left_behind"] = left
        if wrong is not None and wrong.error_code == "page_limit_reached":
            wrong = None
        problems, rows = _left_problems(left, wrong), left.get("items", [])
        if slow:
            problems.insert(0, f"What stays behind was not read in {_PREVIEW_SECONDS} seconds, so there may be more.")
        # Before a stop that is sent, somebody read this already.
        said = [*(() if made else (cli.STAYS_DONE,)), *_left_totals(left, made), *map(_left_line, rows[:_LINES])]
        if problems or "cursor" in left or "more" in left or len(rows) > _LINES or left["totals"]["ending"]:
            said.append(f"To see all of it: {_command_line(ctx, 'fleet', 'stop-changes', *words, *chosen, '--all')}")
        if made:
            written = reconnect_file
            if reconnect_file is not None:
                try:
                    _write_reconnect(ctx, reconnect_file, left, not _whole(left, wrong), stop_id)
                except (OSError, ValueError):
                    written = None
                    problems.append(f"{reconnect_file} could not be written. The stop is made all the same.")
                    if not page.failed:
                        page.failed, page.exit_code = True, _INCOMPLETE
            said += _reconnect_lines(ctx, left, written, every=written != reconnect_file)
        page.more = "\n".join([*said, *filter(None, (page.more,))])
        page.problem = "\n".join(filter(None, (page.problem, *problems)))
        return page

    # Every number of the preview is a lower bound when somebody was not counted.
    missing = len(_split([row for row in planned if row["result"] == "unknown"])[0])
    short = failure is not None or late
    runs = sum(row.get("runs", 0) for row in planned if row["result"] == "stopped")
    few = "at least " if short or missing or any(row.get("runs_at_least") for row in planned) else ""
    plan = (
        f"This stops {words} in {'at least ' if short or unsure else ''}{_orgs(change)} and ends {few}{_many(runs, 'run')}."
        f"{_not_counted(missing)} New runs are refused until it is lifted."
    )
    if dry_run:
        page = _stop_page(planned, action, stop_id, True, failure=failure)
        if action == "stop" and (change or unsure):
            page.more = plan
            return with_left(page, aim, False, **target)
        return page
    if at_once:
        note(ctx, f"Stopping {words}, without a preview. New runs are refused until it is lifted.")
        note(ctx, cli.STAYS_DONE)
    elif late or failure is not None:
        why = f"not read in {_PREVIEW_SECONDS} seconds" if late else failure.reason_code or failure.error_code
        _before(ctx, yes, f"The preview is not complete ({why}): more may change than it says.")
    if at_once:
        pass
    elif action == "stop":
        if planned or not short:
            _before(ctx, yes, plan)
        else:
            _before(ctx, yes, "Nobody knows how many runs this ends. You can stop all the same.")
        if change or unsure or short:
            seen_left = with_left(cli._Page(), aim, False, in_time=True, **target)
            for line in filter(None, (seen_left.more, seen_left.problem)):
                _before(ctx, yes, line)
    else:
        _before(ctx, yes, f"This lifts the stop in {_orgs(change)}. New runs start at once. Ended runs do not come back.")
    for line in _stop_problems(planned, action, stop_id, None, True):
        _before(ctx, yes, line)
    if not at_once and not short and not change and not unsure:
        page = _stop_page(planned, action, stop_id, True)
        page.more = "Nothing was sent, because it would change nothing."
        return page
    _approved(yes, "Go on?")
    again = _command_line(ctx, "fleet", action, "--stop-id", stop_id, *aim, "--reason", reason, *chosen, "--yes")
    if given is None:
        # Whatever happens next, the ID is what sends it again and lifts it.
        click.echo(f"The stop ID is {stop_id}. To send this again: {again}", err=True)
    results, failure = _send_all(
        ctx, service, send, selections, group_id, named, seen, everyone, whole=not (at_once or short), **target
    )
    page = _stop_page(results, action, stop_id, False, again, failure)
    if action == "stop" and page["counts"].get("stopped"):
        page.more = f"To lift it: limacharlie workflow fleet lift --stop-id {stop_id} --reason WHY, and the same organizations"
    if action == "stop" and any(
        row["result"] == "stopped" or _unsure(row) or (row.get("stop") or {}).get("stop_id") == stop_id
        for row in results
    ):
        return with_left(page, ["--stop-id", stop_id], True, stop_id=stop_id)
    return page


def _aim(package_sha256, workflow, everything):
    """What to stop, as the arguments of the SDK"""
    if sum((package_sha256 is not None, workflow is not None, everything)) != 1:
        raise ValueError("say what to stop: one of --workflow, --package-sha256 or --everything")
    if everything:
        return {"everything": True}
    return {"workflow": workflow} if workflow is not None else {"package_sha256": package_sha256}


@cli._parent("fleet").command("stop")
@click.option("--package-sha256", help="Stop one version: every workflow made from this package.")
@click.option("--workflow", help="Stop all versions of this workflow.")
@click.option("--everything", is_flag=True, help="Stop every workflow.")
@click.option("--reason", required=True, help="Why. Everybody who sees the status of the workflow sees it.")
@click.option("--stop-id", help="A UUID for this stop. Default: a new one, printed before the stop is sent.")
@_ORGS
@_ALL_ORGS
@_ACT
@_RECONNECT
@cli._command
def stop(
    ctx, package_sha256, workflow, everything, reason, stop_id, group_id, oids, oids_file, all_orgs, dry_run, yes,
    reconnect_file,
):
    """Stop workflows in many organizations, until fleet lift.

    A stop ends the runs that are under way and refuses new ones. It takes
    nothing back: what the workflow already did stays done, and hosts that it
    isolated stay isolated until someone reconnects them. The command shows
    first how many runs would end in how many organizations and what they leave
    behind, the isolated hosts first, and asks. When that cannot be read in some
    seconds it says so and asks all the same. With --yes it stops at once, and
    says all of this only with the result. Needs workflow.revoke in each
    organization, and workflow.run.get for the list. See fleet stop-changes for
    an earlier stop.

    For every organization that you can access use --all-orgs. It needs a login
    or a user API key, and sends nothing when the list of them breaks off.
    Organizations that are being deleted are not in that list.

    Nothing reconnects the hosts by itself. The command prints the one that
    reconnects each of them, and --reconnect-file writes all of these to a file.
    Check each host first: somebody may have isolated it for another reason too.

    After a partial failure send it again with the same --stop-id: nothing is
    done twice. The exit status is 3 when nobody knows whether the stop holds
    somewhere, and 4 when it was refused somewhere or a region cannot do it yet
    (NOT_SUPPORTED: what runs there goes on). An organization where Workflows
    is not open (NOT_OPEN) has nothing to stop, so that is no failure. It is
    also 4 when the stop is made and --reconnect-file could not be written:
    results says where the stop holds.
    """
    target = _aim(package_sha256, workflow, everything)
    if everything:
        words = "every workflow"
    else:
        words = f"the workflow {workflow}" if workflow is not None else f"the version {package_sha256[:12]}"
    return _act(
        ctx, "stop", stop_id, target, words, reason, group_id, oids, oids_file, all_orgs, dry_run, yes, reconnect_file
    )


def _left_row(row):
    change = cli._change_row(row["change"])
    return {
        "organization": _shown(row),
        **{key: change[key] for key in ("operation", "state", "target", "workflow")},
        "run_id": row["top_run_id"],
        "oid": row["oid"],
    }


def _who(change):
    """Who made or lifted a stop and why, as text, or nothing where the service does not keep it any more"""
    by = change.get("by_label") or change.get("by")
    said = f" by {output.format_line_for_reading(by)}" if by else ""
    return said + (f": {output.format_line_for_reading(change['reason'])}" if "reason" in change else "")


def _stop_status_row(row):
    stop, lifted = row["stop"], row.get("lifted")
    if stop["scope"] == "package" and "package_sha256" in stop:
        what = f"version {stop['package_sha256'][:12]}"
    else:
        # A stop does not always say what it stops.
        what = stop.get("workflow") or cli.STOPPED.get(stop["scope"], stop["scope"])
    return {
        "organization": _shown(row),
        "state": row["state"] + (" (still ending runs)" if row.get("ending") else ""),
        "what": what,
        "made": cli._utc(stop["at_ms"]) + _who(stop),
        "lifted": cli._utc(lifted["at_ms"]) + _who(lifted) if lifted else "-",
        "stop_id": stop["stop_id"],
        "oid": row["oid"],
    }


def _stop_status_lines(page, stop_id, whole):
    """What the list says as a whole. whole says that it has every page and that nobody is missing"""
    rows, few = page["items"], "" if whole else "at least "
    held = sum(row["state"] == "stopped" for row in rows)
    lines = []
    if rows:
        lines.append(
            f"The stop holds in {few}{_orgs(held)} and was lifted in {few}{len(rows) - held}. "
            f"{_orgs(page['not_stopped'])} that {'was' if page['not_stopped'] == 1 else 'were'} asked "
            f"{'does' if page['not_stopped'] == 1 else 'do'} not have it."
        )
    elif whole and page["not_stopped"]:
        lines.append(
            ("The organization that was asked does not have this stop." if page["not_stopped"] == 1 else
             f"None of the {_orgs(page['not_stopped'])} that were asked has this stop.")
            + " A lift is known for at least 400 days."
        )
    if other := [row for row in rows if row["stop"]["stop_id"] != stop_id]:
        ids = sorted({row["stop"]["stop_id"] for row in other})
        lines.append(
            f"In {_orgs(len(other))} an earlier stop of the same target held already, and only its own ID lifts it: "
            f"{', '.join(ids[:_NAMES])}{' ...' if len(ids) > _NAMES else ''}"
        )
    if ending := [row for row in rows if row.get("ending")]:
        lines.append(f"The stop is still ending runs in {_orgs(len(ending))}: look again.")
    return lines


@cli._parent("fleet").command("stop-status")
@click.option("--stop-id", required=True, help="The stop, from fleet stop or fleet status. Also after its lift.")
@_ORGS
@click.option("--cursor", help="Go on where a list ended, with the same options.")
@click.option("--limit", type=click.IntRange(1, 2048), help="Organizations per page.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@cli._command
def stop_status(ctx, stop_id, group_id, oids, oids_file, cursor, limit, all_pages):
    """Show where a stop holds or was lifted, and who made and lifted it, when and why.

    It covers every organization that you can read, or those that you name.
    Only those that have the stop are listed. not_stopped counts the others that
    were asked. Who and why are known until 30 days after the lift, and what was
    stopped and when for at least 400 days. Needs workflow_policy.get in each
    organization. stderr says how many are left out because you lack it. The
    exit status is then 4 if you named organizations or a group, or if nothing is
    left to ask.

    When the region of an organization did not answer or cannot tell, stderr names
    it and the exit status is 3: the stop may hold there. Where Workflows is not open
    (NOT_OPEN) nothing can be stopped, so that is no failure.
    """
    _uuid(stop_id, "--stop-id is the ID that fleet stop printed, a lowercase UUID")
    named = _selected(oids, oids_file)
    if group_id is not None:
        _needed(group_id, named)
    whole: dict[str, Any] = {}
    unknown: dict[str, dict[str, Any]] = {}
    failure, moved = None, False
    try:
        for page in cli._get_workflows(ctx).fleet_stop_status_pages(
            max_pages=1000 if all_pages else 1, stop_id=stop_id, group_id=group_id, oids=named, cursor=cursor, limit=limit,
        ):
            unknown.update({row["oid"]: row for row in page["unknown"]})
            whole = {
                **page, **whole, "items": whole.get("items", []) + page["items"],
                "not_stopped": whole.get("not_stopped", 0) + page["not_stopped"],
            }
            whole.pop("cursor", None)
            if "cursor" in page:
                whole["cursor"] = page["cursor"]
    except WorkflowsError as exc:
        if not whole:
            raise
        # An organization that nobody asked would look like one without the stop.
        moved = exc.error_code == "selection_changed"
        if not moved and (all_pages or exc.error_code != "page_limit_reached"):
            failure = exc
    result = cli._Page({**whole, "unknown": [unknown[oid] for oid in sorted(unknown)]})
    result.rows = [_stop_status_row(row) for row in result["items"]]
    unread, closed = _split(result["unknown"])
    complete = cursor is None and "cursor" not in whole and not moved and not unread and not whole.get("not_allowed_count")
    said = [*_stop_status_lines(result, stop_id, complete), *_closed_lines(closed)]
    problems = list(filter(None, (_left_out(whole, "workflow_policy.get", cursor),)))
    result.failed = moved or _fails(whole, bool(group_id or named))
    if moved:
        problems.append(
            "The list may miss organizations: the pages are not about all that were to be asked, because some joined or "
            f"left meanwhile. Run the command again{' without --cursor' if cursor is not None else ''}."
        )
    if "cursor" in whole:
        go_on = f"repeat the command with --cursor={shlex.quote(whole['cursor'])}"
        if failure is None:
            said.append(f"There is more: add --all, or {go_on}")
        else:
            result.failed = True
            result.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
            problems.append(f"The list is incomplete ({failure.reason_code or failure.error_code}): {go_on}")
    if unread:
        result.failed = True
        result.exit_code = _NOT_SURE
        problems.append(
            f"Nothing is known of {_orgs(len(unread))}, whose region did not answer or cannot tell. The stop may hold "
            f"there: {_names(unread)}"
        )
    result.more, result.problem = "\n".join(said), "\n".join(problems)
    return result


_LEFT_COLUMNS = [
    "oid", "organization", "host_isolated", "state", "reason", "operation", "target", "sensor_id", "hostname", "workflow",
    "step", "sent", "undo", "change_id", "run_id", "top_run_id",
]


def _left_csv(left):
    """What a stop leaves behind as CSV: one line per change, and one per organization that nobody looked at

    A file outlives what stderr said. Without the lines of the second kind it would read as an all-clear for these
    organizations, and hosts may be isolated there.
    """
    text = io.StringIO(newline="")
    lines = csv.DictWriter(text, _LEFT_COLUMNS, restval="")
    lines.writeheader()

    def add(row, **cells):
        cells = {"oid": row["oid"], "organization": row.get("name"), **cells}
        lines.writerow({key: _cell(value) for key, value in cells.items()})

    for row in left["items"]:
        change = row["change"]
        sensor = change.get("target_sensor", {})
        add(
            row, host_isolated="yes" if change.get("host_isolated") else "no", state=change["state"],
            reason=change.get("reason"), operation=cli._operation_shown(change), target=cli._target_shown(change).removeprefix("-"),
            sensor_id=sensor.get("sid"), hostname=sensor.get("hostname"), workflow=change["workflow"],
            step=change["at"]["step_id"], sent=cli._utc(change["sent_ms"]), undo=change.get("undo", {}).get("state"),
            change_id=change["change_id"], run_id=change["run_id"], top_run_id=row["top_run_id"],
        )
    for row in _split(left["unknown"])[0]:
        add(row, host_isolated="unknown", state="not_read", reason=row["reason"])
    for oid in left.get("not_allowed", ()):
        add({"oid": oid}, host_isolated="unknown", state="not_read", reason="NOT_ALLOWED")
    return text.getvalue()


@cli._parent("fleet").command("stop-changes")
@click.option("--stop-id", help="A stop that was made, from fleet stop or fleet status. Also after its lift.")
@click.option("--package-sha256", help="As if you stopped this version now.")
@click.option("--workflow", help="As if you stopped this workflow now.")
@click.option("--everything", is_flag=True, help="As if you stopped every workflow now.")
@_ORGS
@click.option("--cursor", help="Go on where a list ended, with the same options.")
@click.option("--limit", type=click.IntRange(1, 500), help="Rows per page.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@_ALL_ORGS
@_RECONNECT
@cli._command
def stop_changes(
    ctx, stop_id, package_sha256, workflow, everything, group_id, oids, oids_file, cursor, limit, all_pages, all_orgs,
    reconnect_file,
):
    """List what a stop leaves behind in many organizations.

    A stop takes nothing back. The hosts that stay isolated until someone
    reconnects them come first, over all organizations, then every other change
    of the runs that the stop ended. Every page shows the moment of the first,
    so --cursor works for less than an hour. More than 1000 organizations are
    read in parts and completely, as with --all. Name a stop with --stop-id, or a
    target to see it before you stop. Needs workflow.run.get in each organization, and
    workflow.approve to see the targets.

    --reconnect-file writes the command that reconnects each host that stays
    isolated to a file, and reads every page for it. It runs none of them.

    With `limacharlie --output csv` it prints one line per change, and a line
    with the state not_read for each organization that nobody looked at.

    The exit status is 3 when the region of an organization did not answer or
    cannot tell yet, and 4 when you may not look somewhere: hosts may be
    isolated there too. Where Workflows is not open (NOT_OPEN) there is nothing
    to list, so that is no failure.
    """
    if stop_id is not None:
        _uuid(stop_id, "--stop-id is the ID that fleet stop printed, a lowercase UUID")
    elif package_sha256 is None and workflow is None and not everything:
        raise ValueError(
            "name the stop with --stop-id, or what you would stop with --workflow, --package-sha256 or --everything"
        )
    if reconnect_file is not None:
        if cursor is not None:
            raise ValueError("--reconnect-file reads the list from its start: leave --cursor out")
        _writable(reconnect_file)
    if stop_id is None:
        which = _aim(package_sha256, workflow, everything)
    elif package_sha256 is not None or workflow is not None or everything:
        raise ValueError("give --stop-id for a stop that was made, or what to stop, not both")
    else:
        which = {"stop_id": stop_id}
    named = _selected(oids, oids_file)
    _needed(group_id, named, all_orgs)
    service = cli._get_workflows(ctx)
    if all_orgs:
        named = list(_everyone(service))
    parts = [{"group_id": group_id, "oids": named}] if cursor is not None else _parts(service, group_id, named)
    # The pages of several parts have no common cursor, so all of them are read.
    everywhere = all_pages or len(parts) > 1 or reconnect_file is not None
    reading = _Left(parts)
    reading.read(service, max_pages=1000 if everywhere else 1, **which, cursor=cursor, limit=limit)
    left, failure = reading.page(), reading.failure
    if not left:
        raise failure
    if failure is not None and failure.error_code == "page_limit_reached" and not everywhere:
        failure = None
    page = cli._Page(left)
    page.failed = False
    page.rows, page.csv = [_left_row(row) for row in left["items"]], _left_csv(left)
    said = _left_totals(left, stop_id is not None)
    if "cursor" in left:
        said.append(f"There is more: add --all, or repeat the command with --cursor={shlex.quote(left['cursor'])}")
    said += _closed_lines(_split(left["unknown"])[1])
    problems = _left_problems(left, None)
    if failure is not None:
        page.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
        problems.insert(0, f"The list is incomplete ({failure.reason_code or failure.error_code}).")
        if cli.too_old(failure):
            problems.insert(1, f"{cli.TOO_OLD}.")
    if problems:
        page.failed = True
        page.exit_code = _NOT_SURE if _split(left["unknown"])[0] else _INCOMPLETE
    if stop_id is not None or reconnect_file is not None:
        said += _reconnect_lines(ctx, left, reconnect_file)
    if reconnect_file is not None:
        _write_reconnect(ctx, reconnect_file, left, not _whole(left, failure), stop_id)
    page.more, page.problem = "\n".join(said), "\n".join(problems)
    return page


@cli._parent("fleet").command("lift")
@click.option("--stop-id", required=True, help="The stop, from fleet stop or fleet status.")
@click.option("--reason", required=True, help="Why.")
@_ORGS
@_ALL_ORGS
@_ACT
@cli._command
def lift(ctx, stop_id, reason, group_id, oids, oids_file, all_orgs, dry_run, yes):
    """Lift one stop in many organizations.

    New runs start at once on the same release, without a new review. Runs that
    the stop ended do not come back, and no other stop is lifted. An
    organization without this stop is not an error, so --all-orgs finds all of them. Needs workflow.revoke in
    each. The exit status is as for fleet stop.
    """
    return _act(ctx, "lift", stop_id, {}, "", reason, group_id, oids, oids_file, all_orgs, dry_run, yes)


# ---- one write per organization ----


_COLUMNS = ["oid", "name", "result", "reason", "detail", "at", "run"]


def _cell(text):
    """A text for a CSV cell, which no spreadsheet reads as a formula"""
    text = output.format_line_for_reading(str(text or ""))
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


class _Results:
    """The result of each organization, also in a CSV file that a repeated command goes on with"""

    def __init__(self, path, run):
        self.rows: dict[str, dict[str, str]] = {}
        self.done: set[str] = set()
        self._path, self._run, self._file = path and Path(path), run, None
        if path is None or not Path(path).exists():
            return
        elsewhere = ValueError(f"{path} is not a results file of this command: name a new file")
        try:
            rows = list(csv.reader(io.StringIO(read_file(Path(path), 64 << 20).decode("utf-8"), newline="")))
        except (UnicodeDecodeError, csv.Error):
            raise elsewhere from None
        if not rows or rows[0] != _COLUMNS:
            raise elsewhere
        # An interrupted command can leave half a line at the end.
        kept = [row for row in rows[1:] if len(row) == len(_COLUMNS)]
        if any(row[-1] != run for row in kept):
            raise ValueError(
                f"{path} has the results of another command, or of other values: name a new file"
            )
        self._kept = [row for row in kept if row[2] == "done"]
        self.done = {row[0] for row in self._kept}

    def _open(self):
        """Start the file anew with what is done, so that each organization has one line"""
        text = io.StringIO(newline="")
        csv.writer(text).writerows([_COLUMNS, *(self._kept if self.done else ())])
        write_file(self._path, text.getvalue().encode())
        self._file = open(self._path, "a", encoding="utf-8", newline="")

    def add(self, oid, name, result, reason="", detail=""):
        self.rows[oid] = {
            "oid": oid, **({"name": name} if name else {}), "result": result,
            **({"reason": reason} if reason else {}), **({"detail": detail} if detail else {}),
        }
        if self._path is None:
            return
        if self._file is None:
            self._open()
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        csv.writer(self._file).writerow([oid, _cell(name), result, reason, _cell(detail), at, self._run])
        self._file.flush()

    def check(self):
        """Fail before the first change when the file cannot be written"""
        if self._path is not None and self._file is None:
            self._open()

    def close(self):
        if self._file is not None:
            self._file.close()


def _patient(call, *args, **kwargs):
    """Call the service again after a request that it certainly did not take"""
    for wait in (*_WAITS, None):
        try:
            return call(*args, **kwargs)
        except WorkflowsError as exc:
            if exc.error_code not in ("unavailable", "budget_exceeded") or wait is None:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def _refusal(exc):
    """The result, the reason and a sentence for an organization whose request failed"""
    reason = exc.reason_code or exc.error_code
    if exc.error_code in ("unauthorized", "denied", "forbidden"):
        return "not_allowed", reason, exc.message or ""
    if exc.error_code == "conflict":
        return "conflict", reason, exc.message or "somebody else changed it at the same time"
    if exc.error_code in ("outcome_unknown", "unavailable", "request_failed", "invalid_response"):
        return "unknown", reason, exc.message or ""
    return "failed", reason, exc.message or ""


def _each(orgs, work):
    """work(oid) for each organization, a few at a time, as each ends. Ctrl-C starts no more"""
    pool = ThreadPoolExecutor(_AT_ONCE)
    try:
        # In pieces: a result is kept as soon as it is there, and no more than a piece waits behind a slow one.
        for at in range(0, len(orgs), 4 * _AT_ONCE):
            piece = orgs[at:at + 4 * _AT_ONCE]
            yield from zip(piece, pool.map(work, piece))
    finally:
        pool.shutdown(cancel_futures=True)


def _fleet_write(ctx, orgs, results, look, write, *, dry_run, yes, says):
    """Look at every organization, say what would happen, ask, and write

    look and write get the Workflows of one organization. look returns
    (result, detail, seen): the result is "ready" when there is something to
    write, and write(service, oid, seen) then writes it.
    """
    service = cli._get_workflows(ctx)
    orgs = {oid: name for oid, name in orgs.items() if oid not in results.done}
    if results.done:
        note(ctx, f"{_orgs(len(results.done))} are done already and left out.")
    if not orgs:
        raise ValueError("every organization is done: name a new results file to do it again")
    bound = {oid: service.for_org(oid) for oid in orgs}

    def looked(oid):
        try:
            return look(bound[oid], oid)
        except WorkflowsError as exc:
            result, reason, detail = _refusal(exc)
            # Nothing was written yet, whatever became of the question.
            return "failed" if result == "unknown" else result, (reason, detail), None
        except ValueError:
            return "failed", ("invalid_response", "this limacharlie cannot read what is there"), None

    ready, plan = {}, []
    for oid, (result, detail, seen) in _each(list(orgs), looked):
        reason, detail = detail if isinstance(detail, tuple) else ("", detail)
        if result == "ready":
            ready[oid] = seen
        plan.append({"oid": oid, "name": orgs[oid], "result": result, "reason": reason, "detail": detail})
    others = [row for row in plan if row["result"] != "ready"]
    note(ctx, says(ready))
    for result in dict.fromkeys(row["result"] for row in others):
        rows = [row for row in others if row["result"] == result]
        note(ctx, f"Nothing happens in {_orgs(len(rows))} ({result}): {_names(rows)}")
    if dry_run:
        return _write_page([{k: v for k, v in row.items() if v} for row in plan], True)
    if ready:
        _approved(yes, "Go on?")
    results.check()
    try:
        for row in others:
            results.add(row["oid"], row["name"], row["result"], row["reason"], row["detail"])

        def written(oid):
            try:
                return write(bound[oid], oid, ready[oid])
            except WorkflowsError as exc:
                return _refusal(exc)
            except ValueError:
                return "failed", "invalid_response", "this limacharlie cannot read what is there"

        for oid, (result, reason, detail) in _each(list(ready), written):
            results.add(oid, orgs[oid], result, reason, detail)
    finally:
        results.close()
    return _write_page([results.rows[oid] for oid in orgs], False)


# Results that need nobody.
_FINE = {"done", "ready", "no_policy", "disabled"}


def _write_page(rows, dry_run):
    counts = _tally(rows)
    page = cli._Page({**({"dry_run": True} if dry_run else {}), "counts": counts, "results": rows})
    page.exit_code = _NOT_SURE if "unknown" in counts else _INCOMPLETE
    page.failed = bool(counts.keys() - _FINE)
    page.rows = [
        {
            "organization": _shown(row), "result": row["result"], "reason": row.get("reason", "-"),
            "detail": output.format_line_for_reading(row.get("detail", "-")), "oid": row["oid"],
        }
        for row in rows
    ]
    if bad := [row for row in rows if row["result"] not in _FINE]:
        page.problem = f"Not done in {_orgs(len(bad))}: {_names(bad)}"
        if not dry_run:
            page.problem += "\nSend the same command again: what is done is not harmed by it."
    return page


def _names_of(service, group_id, oids):
    """The organizations to write to, with the names that a group gives them"""
    _needed(group_id, oids)
    members = service.group_orgs(group_id) if group_id is not None else {}
    if group_id is not None and not members and not oids:
        raise ValueError("the group has no organization")
    found = {**dict.fromkeys(oids or (), ""), **members}
    if len(found) > FLEET_ORGS:
        raise ValueError(f"at most {FLEET_ORGS} organizations at once: split the list")
    return dict(sorted(found.items()))


def _csv_values(path):
    """One value per organization from a CSV file. No error quotes a line of it"""
    values: dict[str, str] = {}
    try:
        text = read_file(Path(path), _VALUES_BYTES).decode("utf-8-sig")
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        for row in reader:
            at = f"line {reader.line_num} of {path}"
            if not row or row == [""]:
                continue
            if not values and row[0].strip().lower() == "oid":
                continue
            if len(row) != 2:
                raise ValueError(f"{at} must have two columns, the organization ID and the value")
            try:
                oid = _oid(row[0].strip())
            except ValueError:
                raise ValueError(f"the first column of {at} is not an organization ID (a lowercase UUID)") from None
            if oid in values:
                raise ValueError(f"{at} names an organization a second time")
            values[oid] = _value(row[1], at)
    except (UnicodeDecodeError, csv.Error):
        raise ValueError(f"{path} is not a CSV file in UTF-8") from None
    if not values:
        raise ValueError(f"{path} names no organization")
    if len(values) > FLEET_ORGS:
        raise ValueError(f"at most {FLEET_ORGS} organizations at once: split the file")
    return dict(sorted(values.items()))


def _value(text, where):
    if not text:
        raise ValueError(f"{where} has an empty value")
    if len(text.encode()) > _VALUE_BYTES:
        raise ValueError(f"{where} has a value of more than {_VALUE_BYTES} bytes")
    return text


def _file_value(path):
    """The value in a file or on stdin, without the line break that an editor puts at the end"""
    if path == "-":
        raw = click.get_binary_stream("stdin").read(_VALUE_BYTES + 3)
    else:
        raw = read_file(Path(path), _VALUE_BYTES + 2)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("the value is not a text in UTF-8") from None
    text = text[:-1].removesuffix("\r") if text.endswith("\n") else text
    return _value(text, "stdin" if path == "-" else path)


def _source_id(path):
    """What tells one version of a file with values from another, without a hash of a value"""
    if path == "-":
        return []  # no results file goes with it
    return [str(Path(path).resolve()), str(os.stat(path).st_mtime_ns)]


@cli._parent("fleet").command("set-secret")
@click.option("--name", required=True, help="Name of the Secret.")
@click.option("--values", "values_file", help="A CSV file with an organization ID and its value on each line.")
@click.option("--value-file", help="A file with one value for all organizations, or - for stdin.")
@_ORGS
@click.option("--create", is_flag=True, help="Create the Secret where there is none.")
@_RESULTS
@_ACT
@cli._command
def set_secret(ctx, name, values_file, value_file, group_id, oids, oids_file, create, results, dry_run, yes):
    """Write a new value of one Secret in many organizations, for example a rotated key.

    Workflows use it from their next request on, without a new release. The
    value comes from a file or stdin, never from an option, and is never
    printed. Tags, comment and expiry of the Secret stay. An organization
    without the Secret is not_found, unless you add --create.

    Needs secret.set and secret.get.mtd in each organization, and a user API key
    or a login. The exit status is 3 when nobody knows whether a value was
    written, and 4 when one was not. Send the command again to go on.
    """
    if (values_file is None) == (value_file is None):
        raise ValueError("give --values or --value-file")
    if values_file is not None and (group_id or oids or oids_file):
        raise ValueError("--values names the organizations: leave out --group, --oid and --oids")
    source = values_file if values_file is not None else value_file
    if results is not None and source != "-" and Path(results).resolve() == Path(source).resolve():
        raise ValueError("--results would overwrite the file with the values")
    if results is not None and source == "-":
        raise ValueError(
            "--results needs a file with the values: nothing tells whether stdin has the same value the next time"
        )
    if values_file is not None:
        values = _csv_values(values_file)
        orgs = dict.fromkeys(values, "")
        value = values.__getitem__
    else:
        # The organizations first: stdin is read once.
        orgs = _names_of(cli._get_workflows(ctx), group_id, _selected(oids, oids_file))
        one = _file_value(value_file)
        value = lambda oid: one  # noqa: E731
    kept = _Results(results, sha256(canonical(["set-secret", name, *_source_id(source)]))[:16])

    def look(service, oid):
        etag = _patient(service.secret_etag, name)
        if etag is None and not create:
            return "not_found", "there is no such Secret: add --create to make it", None
        return "ready", "a new Secret" if etag is None else "", (etag,)

    def write(service, oid, seen):
        _patient(service.set_secret, name, value(oid), etag=seen[0])
        return "done", "", ""

    def says(ready):
        new = sum(seen[0] is None for seen in ready.values())
        return f"This writes the Secret {output.format_line_for_reading(name)} in {_orgs(len(ready))}" + (
            f" and creates it in {new} of them." if new else "."
        )

    return _fleet_write(ctx, orgs, kept, look, write, dry_run=dry_run, yes=yes, says=says)


@cli._parent("fleet").command("save-policies")
@click.option("--workflow", required=True, help="The workflow, whose parents are saved after it.")
@_ORGS
@_RESULTS
@_ACT
@cli._command
def save_policies(ctx, workflow, group_id, oids, oids_file, results, dry_run, yes):
    """Save the policy of a workflow again, as it is, in many organizations.

    A changed connection, Secret or AI agent needs no save: the next start makes
    a new release that uses it. Save again when a table was made again or lost a
    column that the workflow uses, when a child workflow got a new policy or new
    code, or when a record changed after a rollback. The workflows that start
    this one are saved after it. An organization without the policy, or where it
    is turned off, is left alone.

    A policy that requires a review waits for one again. Needs workflow.get,
    workflow_policy.get and workflow_policy.set in each organization, and a user
    API key or a login. The exit status is as for fleet set-secret.
    """
    validate("id", workflow)
    orgs = _names_of(cli._get_workflows(ctx), group_id, _selected(oids, oids_file))
    kept = _Results(results, sha256(canonical(["save-policies", workflow]))[:16])

    def look(service, oid):
        policies = _patient(service.policies_above, workflow)
        if not policies:
            return "no_policy", "", None
        if not policies[0]["enabled"]:
            return "disabled", "", None
        on = [policy for policy in policies if policy["enabled"]]
        return "ready", ", ".join(policy["name"] for policy in on), on

    def write(service, oid, seen):
        saved = []
        for policy in seen:
            try:
                receipt = _patient(
                    service.save_policy_again, policy["name"],
                    etag=policy["etag"], expected_version=policy["write_version"],
                )
            except WorkflowsError as exc:
                result, reason, detail = _refusal(exc)
                if reason == "CHILD_NOT_READY":
                    child = (exc.field or "").removeprefix("children.")
                    detail = f"its child workflow {child} is not ready: approve its release, then send this again"
                return result, reason, f"{policy['name']}: {detail or reason}"
            saved.append(" ".join([policy["name"], *(f"(warning: {w['message']})" for w in receipt.get("warnings", ()))]))
        return "done", "", ", ".join(saved)

    def says(ready):
        count = sum(map(len, ready.values()))
        return f"This saves {_many(count, 'policy', 'policies')} again in {_orgs(len(ready))}."

    return _fleet_write(ctx, orgs, kept, look, write, dry_run=dry_run, yes=yes, says=says)


cli._parent("fleet").help = "Look at, stop and change workflows in many organizations."
register_explain(
    "workflow.fleet.stop",
    "Needs workflow.revoke in each organization. Example: limacharlie workflow fleet stop --workflow contain-host "
    "--group GROUP_ID --reason 'isolates the wrong hosts'. It shows what would end and asks: add --yes in a script, or "
    "--dry-run to only look. It prints the stop ID before it sends anything. Give it back with --stop-id to send the "
    "same again after an uncertain outcome, and to fleet lift. already_stopped can be an earlier stop: only the "
    "stop_id in its result lifts that one.",
)
register_explain(
    "workflow.fleet.set-secret",
    "Needs secret.set and secret.get.mtd in each organization. Example: limacharlie workflow fleet set-secret --name "
    "vendor-key --values keys.csv --results done.csv. keys.csv has lines like OID,VALUE. Delete it when you are done.",
)

# These commands use what is defined above.
from . import _workflow_held  # noqa: E402, F401
