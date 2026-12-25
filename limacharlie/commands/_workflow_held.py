"""The `workflow held` commands: what waits for a person since a restore, and to send or drop it.

After a restore from a backup nobody knows what the runs did in the time that
the backup does not have. So most writes of a run from before wait for a
decision, because they may have been done already.
"""

from __future__ import annotations

import shlex
import time
import uuid

import click

from ..discovery import register_explain
from ..sdk._workflow_fleet import NOTHING_DONE, NOTHING_DONE_YET
from ..sdk.workflows import WorkflowsError
from ..workflow.contract import validate
from . import _workflow_fleet as fleet
from . import workflow as cli
from ._output_helpers import note

_ORGS = fleet._options(
    click.option("--group", "group_id", help="The members of this organization group."),
    click.option("--oid", "oids", multiple=True, help="This organization. Repeatable. Default: the organization that you use."),
    click.option("--oids", "oids_file", help="A file with one organization ID per line."),
    fleet._ALL_ORGS,
)
# What a decision says of the actions, for people.
_TWICE = "may happen a second time"
_STAY = "Hosts that stay isolated until you reconnect them yourself"


class _Held(fleet._Left):
    """What waits since a restore, read in parts of the organizations and put together"""

    _read = "fleet_held_actions_pages"
    _numbers, _flags = ("actions", "hosts_isolated", "asks_approval"), ("at_least",)

    @staticmethod
    def _isolated(row):
        return row["host_isolated"]


def _which(ctx, service, group_id, oids, oids_file, all_orgs):
    """The organizations of a command: the group, the IDs, and the names where all were listed"""
    named = fleet._selected(oids, oids_file)
    if all_orgs or group_id is not None or named is not None:
        fleet._needed(group_id, named, all_orgs)
    else:
        named = [service.oid]
    everyone = fleet._everyone(service) if all_orgs else {}
    if all_orgs:
        named = list(everyone)
        note(ctx, f"You can access {fleet._orgs(len(everyone))}.")
    return group_id, named, everyone


# ---- texts for people ----


def _row(row):
    hold = row["restore_hold"]
    return {
        "organization": fleet._shown(row),
        "operation": row["operation"],
        "target": cli._target_shown(row),
        "workflow": row["workflow"],
        "step": cli._step(row["at"]),
        "approval": "asks again" if hold.get("asks_approval") else "-",
        "ends (UTC)": cli._utc(hold["ends_ms"]).removesuffix(" UTC"),
        # The one that held send and held drop take.
        "run_id": row["run_id"],
    }


def _line(row):
    where = f"{fleet._shown(row)} ({row['oid']})" if row.get("name") else row["oid"]
    asks = ", asks for its approval again" if row["restore_hold"].get("asks_approval") else ""
    return f"  {row['operation']}: {cli._target_shown(row)}, in {where}, run {row['run_id']}{asks}"


def _split(rows):
    return [row for row in rows if row["host_isolated"]], [row for row in rows if not row["host_isolated"]]


def _blocks(rows):
    """The actions as tables: those that would reconnect a host in one of their own, before all others"""
    hosts, others = _split(rows)
    return [
        (title, [_row(row) for row in some])
        for title, some in (
            ("Hosts that are isolated until somebody decides", hosts),
            ("Other actions that wait" if hosts else "Actions that wait", others),
        )
        if some
    ]


def _restored_lines(orgs):
    """Between which times nobody knows what the runs did. Regions can have been restored at different times"""
    gaps = sorted({cli.restored_gap(org["restored"]) for org in orgs if "restored" in org})
    return [
        f"What the runs did {gap} is not in the backup, so each of these actions may have been done already."
        for gap in gaps[:3]
    ]


def _totals(page):
    if "totals" not in page or page.get("asked") == 0:
        return []
    totals = page["totals"]
    missing = len(fleet._split(page["unknown"])[0]) + fleet._refused(page)[0]
    few = "at least " if totals["at_least"] or missing else ""
    if not (few or totals["actions"] or page["items"]):
        return ["No action waits since a restore."]
    # An approval that somebody else has to decide is asked for again as well, and is not counted.
    asks = f", of which at least {totals['asks_approval']} would ask for an approval again" if totals["asks_approval"] else ""
    few_first = few.capitalize()
    return [
        f"{few_first}{fleet._many(totals['actions'], 'action')} waiting since a restore{asks}. Hosts that stay isolated "
        f"meanwhile: {few}{totals['hosts_isolated']}.{fleet._not_counted(missing)}",
        *_restored_lines(page.get("orgs", ())),
    ]


def _problems(page, failure):
    """Where actions may wait of which the list says nothing"""
    lines = []
    if failure is not None:
        lines.append(f"The list is incomplete ({failure.reason_code or failure.error_code}).")
    if rows := fleet._split(page.get("unknown", ()))[0]:
        lines.append(
            f"Nothing is known of {fleet._orgs(len(rows))}, whose region did not answer or cannot tell. Hosts may be "
            f"isolated there: {fleet._names(rows)}"
        )
    count, names = fleet._refused(page)
    if count:
        lines.append(
            f"You cannot see what waits in {fleet._orgs(count)}, where you lack workflow.run.get. Hosts may be isolated "
            f"there: {names}"
        )
    elif page.get("asked") == 0:
        lines.append("Nothing was asked: there is no organization that you can access.")
    return lines


# ---- list ----


@cli._parent("held").command("list")
@click.option("--workflow", help="Only the runs of this workflow and those that they started.")
@_ORGS
@click.option("--cursor", help="Go on where a list ended, with the same options.")
@click.option("--limit", type=click.IntRange(1, 500), help="Rows per page.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@cli._command
def held_list(ctx, workflow, group_id, oids, oids_file, all_orgs, cursor, limit, all_pages):
    """List the actions that wait since the service was restored from a backup.

    Such an action may have been done already in the time that the backup does
    not have, so a run does not send it by itself. It waits until somebody
    decides with held send or held drop. Without a decision its step ends after
    some days, and nobody knows then whether the action happened. The actions
    that would reconnect an isolated host come first: the host is isolated
    until then.

    An empty list does not say that nothing was done in that time. A run whose
    time was over at the restore ended with nothing in this list, although its
    last action may have gone out. And some writes do not wait: a new case or
    note, a write whose approval was given after the restore, and what a run
    undoes of its own changes.

    Without --group, --oid, --oids or --all-orgs this is about the organization
    that you use. Needs workflow.run.get in each organization, and
    workflow.approve to see the targets. The exit status is 3 when the region of
    an organization did not answer or cannot tell yet, and 4 when you may not
    look somewhere.
    """
    if workflow is not None:
        validate("id", workflow)
    service = cli._get_workflows(ctx)
    group_id, named, _ = _which(ctx, service, group_id, oids, oids_file, all_orgs)
    parts = [{"group_id": group_id, "oids": named}] if cursor is not None else fleet._parts(service, group_id, named)
    # The pages of several parts have no common cursor, so all of them are read.
    everywhere = all_pages or len(parts) > 1
    reading = _Held(parts)
    reading.read(service, max_pages=1000 if everywhere else 1, workflow=workflow, cursor=cursor, limit=limit)
    found, failure = reading.page(), reading.failure
    if not found:
        raise failure
    if failure is not None and failure.error_code == "page_limit_reached" and not everywhere:
        failure = None
    page = cli._Page(found)
    page.failed, page.blocks = False, _blocks(found["items"])
    said = _totals(found)
    if found["items"]:
        said.append(
            "To decide: workflow held send or workflow held drop, with --run-id for one of them, or with --workflow or "
            "--everything for many."
        )
    if "cursor" in found:
        said.append(f"There is more: add --all, or repeat the command with --cursor={shlex.quote(found['cursor'])}")
    said += fleet._closed_lines(fleet._split(found["unknown"])[1])
    problems = _problems(found, failure)
    if failure is not None:
        page.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
    if problems:
        page.failed = True
        page.exit_code = fleet._NOT_SURE if fleet._split(found["unknown"])[0] else fleet._INCOMPLETE
    page.more, page.problem = "\n".join(said), "\n".join(problems)
    return page


# ---- one action ----


def _reconnects(ctx, rows):
    """How to reconnect the hosts of the rows, as the stop says it"""
    return fleet._reconnect_lines(ctx, _as_left(rows), None)


def _as_left(rows):
    """Held actions in the form that the stop uses for hosts that stay isolated"""
    return {"items": [
        {**row, "change": {
            "host_isolated": row["host_isolated"], "state": "applied", "workflow": row["workflow"],
            **{key: row[key] for key in ("target_sensor", "targets_withheld") if key in row},
        }}
        for row in rows
    ]}


def _one(ctx, decision, run_id, step, job_id, effect_id, reason, dry_run, yes):
    """Look at one action, ask, and decide"""
    service = cli._get_workflows(ctx)
    try:
        request, row = service._held_one(run_id, step_id=step, job_id=job_id, effect_id=effect_id)
    except ValueError as exc:
        raise ValueError(f"{exc}. If you decided before, it may have worked: see run events") from None
    said = f"{row['operation']} on {cli._target_shown(row)}, in the step {cli._step(row['at'])}"
    asks = row["restore_hold"].get("asks_approval")
    if decision == "send":
        note(ctx, f"This sends {said}. It {_TWICE}: nobody knows whether it was done before the restore.")
        if asks:
            note(ctx, "Its approval has expired, so the run asks for it again first.")
    else:
        note(ctx, f"This drops {said}. The step ends, and whether the action was done before the restore stays unknown.")
    if row["host_isolated"] and decision == "drop":
        note(ctx, f"{_STAY}: 1")
    if dry_run:
        page = cli._Page({"dry_run": True, "decision": decision, "action": row})
        page.failed, page.rows = False, [_row(row)]
        return page
    fleet._approved(yes, f"This action {_TWICE}. Send it?" if decision == "send" else "Drop it?")
    request.update(decision=decision, idempotency_key=uuid.uuid4().hex, **({"note": reason} if reason else {}))
    maybe = False
    for wait in (*fleet._WAITS, None):
        try:
            result = service.decide_held_action(run_id=run_id, **request)
            break
        except WorkflowsError as exc:
            passing = exc.error_code in fleet._MAYBE
            # What a later try answers says nothing about the ones before it.
            maybe = maybe or passing and exc.reason_code not in NOTHING_DONE_YET
            if passing and wait is not None:
                # The same request with the same key again: nothing is done twice.
                time.sleep(wait)
                continue
            # Only this action: when it was decided, another one of the run may be the only one that waits.
            again = cli_words(
                ctx, "held", decision, "--run-id", run_id, "--job-id", request["job_id"], "--effect-id", request["effect_id"],
                *(("--reason", reason) if reason else ()),
            )
            if maybe:
                exc.exit_code = fleet._NOT_SURE
                exc.hint = (
                    "Nobody knows whether this worked. To send it again, for this action and no other. When it was decided, "
                    f"the command says that it does not wait any more: {again}"
                )
            elif passing:
                exc.hint = f"Nothing was done. Send it again in some minutes: {again}"
            elif exc.reason_code == "DECIDER_NOT_ALLOWED":
                exc.hint = "This action has an approval that you could not decide, so somebody else has to send or drop it."
            raise
    page = cli._Page(result)
    # A dropped step has failed, and that is what was asked for.
    page.failed = False
    more = {
        "sends": "The action goes out now. To see how it ends: ",
        "asks_approval": f"The run waits for the approval {result.get('approval_id')} before the action goes out: ",
        "dropped": "The step ended. To see what the run does next: ",
    }
    page.more = more[result["outcome"]] + cli_words(ctx, "run", "jobs", "--run-id", run_id)
    if decision == "drop" and row["host_isolated"]:
        page.more = "\n".join([page.more, f"{_STAY}: 1", *_reconnects(ctx, [row])])
    return page


def cli_words(ctx, *words):
    return fleet._command_line(ctx, *words)


# ---- many ----


_WHY = {
    "NOT_SUPPORTED": "their region cannot do this yet",
    "KEY_REUSED": "the decision ID belongs to a decision about something else, or to one from before another restore, so use "
    "a new one",
}


def _result_row(row):
    few = "at least " if row.get("at_least") else ""
    return {
        "organization": fleet._shown(row),
        "result": row["result"] + (f" ({row['reason']})" if row.get("reason") else ""),
        **{
            title: f"{few}{row[key]}"
            for title, key in (("actions", "actions"), ("isolated hosts", "hosts_isolated"), ("ask again", "asks_approval"))
            if key in row
        },
        "oid": row["oid"],
    }


def _result_problems(results, again, preview):
    """What a person must know of the results, the worst first. preview says that nothing was sent yet"""
    lines, no = fleet._open_problems(results, again, preview), fleet._not_done(preview)

    def of(result, *reasons):
        return [
            row for row in results if row["result"] == result and (not reasons or row.get("reason") in reasons)
        ]

    if rows := of("unknown", fleet._NOT_SENT):
        lines.append(f"Not done in {fleet._orgs(len(rows))}, because the request was not taken: {fleet._names(rows)}")
        if again:
            lines.append(f"  To send it again: {again}")
    if rows := [row for row in results if row.get("audit_missing")]:
        lines.append(
            f"The audit log of {fleet._orgs(len(rows))} may not have the entry about this decision: {fleet._names(rows)}"
        )
        if again:
            lines.append(f"  To write what is missing, send the same again, nothing is decided twice: {again}")
    for reason, why in _WHY.items():
        if rows := of("unknown", reason):
            lines.append(f"{no} {fleet._orgs(len(rows))}, because {why}: {fleet._names(rows)}")
    if rows := of("unknown", *(reason for reason in NOTHING_DONE if reason not in (*_WHY, fleet._NOT_OPEN))):
        lines.append(f"{no} {fleet._orgs(len(rows))} ({rows[0]['reason']}): {fleet._names(rows)}")
    if rows := of("not_allowed"):
        lines.append(
            f"{no} {fleet._orgs(len(rows))}, where you lack workflow.run.get or workflow.approve: {fleet._names(rows)}"
        )
    if rows := of("unknown", fleet._NOT_OPEN):
        lines.append(
            f"Nothing to do in {fleet._orgs(len(rows))}, because Workflows is not open in their region: {fleet._names(rows)}"
        )
    return lines


def _result_exit(results):
    if any(fleet._unsure(row) for row in results):
        return fleet._NOT_SURE
    failed = any(row["result"] in ("not_allowed", "unknown") and row.get("reason") != fleet._NOT_OPEN for row in results)
    return fleet._INCOMPLETE if failed else 0


def _result_page(results, decision, decision_id, dry_run, again=None, failure=None):
    page = cli._Page({
        "decision_id": decision_id, "decision": decision, **({"dry_run": True} if dry_run else {}),
        "counts": fleet._tally(results), "results": results,
    })
    problems = _result_problems(results, again, dry_run)
    if failure is not None:
        page.update(ok=False, error_code=failure.error_code, reason_code=failure.reason_code)
        problems.insert(0, f"The command ended early ({failure.reason_code or failure.error_code}).")
    code = _result_exit(results)
    page.failed, page.exit_code = failure is not None or bool(code), code or fleet._INCOMPLETE
    page.rows, page.problem = [_result_row(row) for row in results], "\n".join(problems)
    return page


def _plan(decision, planned, short):
    """What a decision is about, in numbers. short says that not every organization was looked at"""
    before = [row for row in planned if row["result"] == "already_decided"]
    made = f"This decision was made before in {fleet._orgs(len(before))}"
    if before and not any(row["result"] == "decided" or fleet._unsure(row) or fleet._later(row) for row in planned):
        return f"{made}. To send it again decides nothing new. It writes what may be missing in the audit logs.", 0
    missing = len(fleet._split([row for row in planned if row["result"] == "unknown"])[0])
    rows = [row for row in planned if row["result"] == "decided"]
    count, hosts, asks = (sum(row.get(key, 0) for row in rows) for key in ("actions", "hosts_isolated", "asks_approval"))
    few = "at least " if short or missing or any(row.get("at_least") for row in rows) else ""
    what = f"{few}{fleet._many(count, 'action')} in {fleet._orgs(len(rows))}"
    if decision == "send":
        lines = [
            f"This sends {what}. Each of them {_TWICE}: nobody knows whether it was done before the restore."
            + fleet._not_counted(missing)
        ]
        if asks:
            lines.append(
                f"At least {asks} of them {'asks' if asks == 1 else 'ask'} for an approval again first, because the old one "
                "has expired."
            )
    else:
        lines = [
            f"This drops {what}. Their steps end, and whether the actions were done before the restore stays unknown."
            + fleet._not_counted(missing)
        ]
        lines.append(f"{_STAY}: {few}{hosts}.")
    lines.append("It also counts for what the same runs would do later.")
    if before:
        lines.append(f"{made}, so there it only writes what may be missing in the audit log.")
    return "\n".join(lines), count


def _nothing_to_decide(planned):
    """Why nothing is sent, for a preview after which there is nothing to decide"""
    if not planned:
        return "Nothing was sent, because there is no organization to ask."
    if all(row["result"] == "not_restored" or row.get("reason") == fleet._NOT_OPEN for row in planned):
        return "Nothing was sent, because no action waits there."
    return "Nothing was sent, because the decision cannot be made in any of these organizations."


def _undecided(results):
    """The organizations whose hosts are not in a file about a drop, each with the reason as text"""
    return [
        (row, f"nobody knows whether it was dropped here ({row.get('reason') or 'no answer'}), hosts may be isolated")
        if fleet._unsure(row) else
        (row, f"not dropped here ({row.get('reason') or row['result']}), hosts may be isolated")
        for row in results
        if row["result"] in ("unknown", "not_allowed") and row.get("reason") != fleet._NOT_OPEN
    ]


def _shown_first(decision, found):
    """The actions themselves, before the question. The hosts come first and in a block of their own"""
    hosts, others = _split(found.get("items", ()))
    lines = []
    if hosts:
        lines.append("Hosts that this reconnects:" if decision == "send" else f"{_STAY}:")
        lines += map(_line, hosts[:fleet._LINES])
        if len(hosts) > fleet._LINES:
            lines.append(f"  and {len(hosts) - fleet._LINES} more")
    if others and (room := fleet._LINES - len(hosts)) > 0:
        lines.append("Other actions:" if hosts else "The actions:")
        lines += map(_line, others[:room])
    return lines


def _many(
    ctx, decision, workflow, everything, reason, decision_id, group_id, oids, oids_file, all_orgs, dry_run, yes, reconnect_file
):
    """Look, ask, decide in every organization, and ask again where nobody knows"""
    if decision_id is not None:
        fleet._uuid(decision_id, "--decision-id is the ID that this command printed, a lowercase UUID")
    if reconnect_file is not None:
        fleet._writable(reconnect_file)
    service = cli._get_workflows(ctx)
    words = fleet._selection_words(group_id, oids, oids_file, all_orgs)
    group_id, named, everyone = _which(ctx, service, group_id, oids, oids_file, all_orgs)
    given, decision_id = decision_id, decision_id or str(uuid.uuid4())
    selections = fleet._requests(group_id, named)
    target = {"everything": True} if everything else {"workflow": workflow}
    aim = ["--everything"] if everything else ["--workflow", workflow]

    def send(**more):
        return service.fleet_decide_held(decision_id, decision, reason, **more)

    seen, failure, _ = fleet._walk_all(send, selections, **target, limit=fleet._PART, dry_run=True)
    planned = [fleet._with_name(seen[oid], everyone) for oid in sorted(seen)]
    # Nothing here is so urgent that it goes out without a whole preview.
    if failure is not None and not (planned and dry_run):
        raise failure
    reading = _Held(fleet._parts(service, group_id, named))
    reading.read(
        service, max_pages=1000 if reconnect_file is not None else max(1, fleet._REPORT_PAGES // len(selections)),
        hosts_only=True, limit=500, workflow=workflow,
    )
    found, wrong = reading.page(), reading.failure
    if wrong is not None and wrong.error_code == "page_limit_reached":
        wrong = None
    plan, count = _plan(decision, planned, failure is not None)
    new = any(row["result"] == "decided" or fleet._unsure(row) or fleet._later(row) for row in planned)
    # Sent again, a decision writes what is missing in an audit log. Only the request itself can tell whether it is.
    before = [row for row in planned if row["result"] == "already_decided"]
    decides = new or bool(before)
    if wrong is not None and decides and not dry_run:
        wrong.hint = "Nothing was sent, because what waits could not be read. To see it: " + cli_words(ctx, "held", "list", *words)
        raise wrong
    more = [plan] if decides else []
    if new:
        more += [*_restored_lines(found.get("orgs", ())), *_shown_first(decision, found)]
    if new and (wrong is not None or len(found.get("items", ())) > fleet._LINES or "cursor" in found or "more" in found):
        scope = ["--workflow", workflow] if workflow is not None else []
        more.append(f"To see all of them: {cli_words(ctx, 'held', 'list', *scope, *words, '--all')}")
    unseen = _problems(found, wrong)
    if dry_run or not decides:
        page = _result_page(planned, decision, decision_id, True, failure=failure)
        if wrong is not None:
            page.failed = True
            page.update(ok=False, error_code=wrong.error_code, reason_code=wrong.reason_code)
        page.more = "\n".join(more or [_nothing_to_decide(planned)])
        page.problem = "\n".join(filter(None, (page.problem, *unseen)))
        return page
    for line in (*more, *unseen, *_result_problems(planned, None, True)):
        note(ctx, line)
    if not new:
        ask = "Send the same again?"
    elif decision == "send":
        ask = f"{'It' if count == 1 else 'Each of them'} {_TWICE}. Send?"
    else:
        ask = "Drop them?"
    fleet._approved(yes, ask)
    again = cli_words(
        ctx, "held", decision, "--decision-id", decision_id, *aim, "--reason", reason, *words, "--yes"
    )
    if given is None:
        click.echo(f"The decision ID is {decision_id}. To send this again: {again}", err=True)
    results, failure = fleet._send_all(ctx, service, send, selections, group_id, named, seen, everyone, **target)
    page = _result_page(results, decision, decision_id, False, again, failure)
    page.more = "To see what still waits, such as an approval: " + cli_words(ctx, "fleet", "attention", *words)
    if decision == "drop":
        # Only what this decision reached: the list was read before it.
        done = {row["oid"] for row in results if row["result"] in ("decided", "already_decided")}
        left = {**found, **_as_left([row for row in found.get("items", ()) if row["oid"] in done])}
        hosts = sum(row["host_isolated"] for row in left["items"])
        lines = [f"{_STAY}: {hosts}", *fleet._reconnect_lines(ctx, left, reconnect_file)] if hosts else []
        if before:
            # What was dropped then does not wait any more, so the list does not have it.
            lines.append(
                f"Not in this list: hosts that the same decision left isolated before, in {fleet._orgs(len(before))}: "
                f"{fleet._names(before)}"
            )
        if lines:
            page.more = "\n".join(lines)
        if reconnect_file is not None:
            missing = [
                *_undecided(results), *((row, "dropped here before, hosts of that time are not in this file") for row in before),
            ]
            fleet._write_reconnect(
                ctx, reconnect_file, left, bool(missing) or not fleet._whole(left, None), None, by="waited for", again="",
                missing=missing,
            )
    return page


def _decide(decision):
    """The options that send and drop have in common"""
    return fleet._options(
        click.option("--run-id", help="One action: the run that would send it, from held list or run list."),
        click.option("--step", help="With --run-id, only this step. Needed when several of its actions wait."),
        click.option("--job-id", help="With --run-id, only this job, for one item of a map."),
        click.option("--effect-id", help="With --run-id, only this action and never one after it, as an earlier try printed it."),
        click.option("--workflow", help="Many: the runs of this workflow and those that they started."),
        click.option("--everything", is_flag=True, help="Many: the runs of every workflow."),
        click.option("--reason", help="Why. Needed for many, and then in the audit log of each organization."),
        click.option("--decision-id", help="A UUID for a decision about many. Default: a new one, printed before it is sent."),
        _ORGS,
        fleet._ACT,
    )


def _run(
    ctx, decision, *, run_id, step, job_id, effect_id, workflow, everything, reason, decision_id, dry_run, yes,
    reconnect_file=None, **which,
):
    if sum((run_id is not None, workflow is not None, everything)) != 1:
        raise ValueError("say which actions: one of --run-id, --workflow or --everything")
    if run_id is not None:
        if any((decision_id, reconnect_file, *which.values())):
            raise ValueError(
                "--run-id is about one action of the organization that you use: leave out --decision-id, --reconnect-file and "
                "the organizations"
            )
        validate("hash", run_id)
        return _one(ctx, decision, run_id, step, job_id, effect_id, reason, dry_run, yes)
    if any(value is not None for value in (step, job_id, effect_id)):
        raise ValueError("--step, --job-id and --effect-id go with --run-id")
    if workflow is not None:
        validate("id", workflow)
    if not reason:
        raise ValueError("say why with --reason: it is in the audit log of each organization")
    if reconnect_file is not None and dry_run:
        raise ValueError("--reconnect-file is for actions that are dropped: leave --dry-run out")
    return _many(
        ctx, decision, workflow, everything, reason, decision_id, dry_run=dry_run, yes=yes, reconnect_file=reconnect_file,
        **which,
    )


@cli._parent("held").command("send")
@_decide("send")
@cli._command
def held_send(ctx, **options):
    """Send actions that wait since a restore. Each may happen a second time.

    Nobody knows whether such an action was done already in the time that the
    backup does not have. The command shows first what it would send, the hosts
    that it would reconnect at the top, and asks. An action whose approval has
    expired asks for it again, and so does one of many whose approval you could
    not decide.

    Name one action with --run-id, or many with --workflow or --everything. Many
    are those of the organization that you use, or of --group, --oid, --oids or
    --all-orgs, and the decision also counts for what the same runs would send
    later. Needs workflow.run.get and workflow.approve in each organization.

    After a partial failure send it again with the same --decision-id: nothing is
    done twice. The exit status is 3 when nobody knows whether it worked
    somewhere, and 4 when it was not done somewhere.
    """
    return _run(ctx, "send", **options)


@cli._parent("held").command("drop")
@_decide("drop")
@fleet._RECONNECT
@cli._command
def held_drop(ctx, **options):
    """Drop actions that wait since a restore, without sending them.

    Their steps end, and no handler in the flow takes over. That does not say that
    the actions never happened: they may have been done before the restore. A
    host that such an action would have reconnected stays isolated until you
    reconnect it yourself. The command prints how, and --reconnect-file writes
    the commands for all hosts to a file.

    Name one action with --run-id, or many with --workflow or --everything. Many
    are those of the organization that you use, or of --group, --oid, --oids or
    --all-orgs, and the decision also counts for what the same runs would send
    later. It also ends actions that held send let go and that did not go out yet.
    The numbers do not have these. Needs workflow.run.get and workflow.approve in
    each organization. The exit status is as for held send.
    """
    return _run(ctx, "drop", **options)


cli._parent("held").help = "Actions that wait since the service was restored from a backup."
register_explain(
    "workflow.held.send",
    "Needs workflow.run.get and workflow.approve. Example: limacharlie workflow held send --workflow contain-host --group "
    "GROUP_ID --reason 'checked with the customer' --dry-run. Each action may happen a second time, so look at held list "
    "first. It asks before it sends: add --yes in a script. For one action: held send --run-id RUN_ID. It prints the "
    "decision ID before it sends anything about many. Give it back with --decision-id to send the same again.",
)
