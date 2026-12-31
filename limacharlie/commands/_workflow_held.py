"""The `workflow held` commands: what waits for a person since a restore, and to send or drop it.

After a restore from a backup nobody knows what the runs did in the time that
the backup does not have. So most writes of a run from before wait for a
decision, because they may have been done already.
"""

from __future__ import annotations

import shlex
import time
import uuid
from collections import Counter
from pathlib import Path

import click

from ..discovery import register_explain
from ..sdk._workflow_fleet import NOTHING_DONE, NOTHING_DONE_YET
from ..sdk.workflows import WorkflowsError
from ..workflow.contract import canonical, sha256, validate
from . import _workflow_fleet as fleet
from . import workflow as cli
from ._output_helpers import note
from ._workflow_review import cannot_text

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

    def page(self):
        """As for a stop, with each action once: every page shows what waits at its own moment"""
        found = super().page()
        if found:
            found["items"] = list({
                (row["oid"], row["run_id"], row["job_id"], row["effect_id"]): row for row in found["items"]
            }.values())
        return found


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
        "operation": cli._operation_shown(row),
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
    return f"  {cli._operation_shown(row)}: {cli._target_shown(row)}, in {where}, run {row['run_id']}{asks}"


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
    # An approval that the caller may not decide is asked for again as well, and is not counted.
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
    undoes of its own changes. An http.send whose outcome was being checked
    goes out again as well, on a connection with an idempotency header.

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
    """How to reconnect the hosts of the rows, as the stop says it, or how to find one that has no name"""
    return [*fleet._reconnect_lines(ctx, _as_left(rows), None), *(
        f"To find the host: {cli_words(ctx, 'run', 'changes', '--run-id', row['top_run_id'], '--hosts-isolated')}"
        for row in rows if row["host_isolated"] and not _sid(row)
    )]


def _sid(row):
    return row.get("target_sensor", {}).get("sid")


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
    said = f"{cli._operation_shown(row)} on {cli._target_shown(row)}, in the step {cli._step(row['at'])}"
    lines = []
    if decision == "send":
        lines.append(f"This sends {said}. It {_TWICE}: nobody knows whether it was done before the restore.")
        if row["restore_hold"].get("asks_approval"):
            lines.append("Its approval has expired, so the run asks for it again first.")
    else:
        lines.append(f"This drops {said}. The step ends, and whether the action was done before the restore stays unknown.")
        if row["host_isolated"]:
            # One of these can only be dropped here, so it is not refused: who decides must know it before.
            lines += [f"{_STAY}: 1", *(() if _sid(row) else _reconnects(ctx, [row]))]
    for line in lines:
        fleet._before(ctx, yes or dry_run, line)
    if dry_run:
        page = cli._Page({"dry_run": True, "decision": decision, "action": row})
        page.failed, page.rows = False, [_row(row)]
        return page
    fleet._approved(yes, f"This action {_TWICE}. Send it?" if decision == "send" else "Drop it?")
    request.update(decision=decision, **({"note": reason} if reason else {}))
    # The key says what is asked for, so the same command sends the same request, also when it is run again later. After
    # another restore the action waits anew, and that is another question.
    since = row["restore_hold"]["since_ms"]
    request["idempotency_key"] = sha256(canonical({"run_id": run_id, "since_ms": since, **request}))
    maybe = False
    for wait in (*fleet._WAITS, None):
        try:
            result = service.decide_held_action(run_id=run_id, **request)
            break
        except WorkflowsError as exc:
            busy = exc.reason_code in NOTHING_DONE_YET
            passing = busy or exc.error_code in fleet._MAYBE
            # What a later try answers says nothing about the ones before it.
            maybe = maybe or passing and not busy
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
                if decision == "drop" and row["host_isolated"]:
                    # Once it is dropped, nothing lists this host again.
                    exc.hint = "\n".join([exc.hint, "If it was dropped, its host stays isolated.", *_reconnects(ctx, [row])])
            elif passing:
                exc.hint = f"Nothing was done. Send it again in some minutes: {again}"
            elif exc.reason_code == "DECIDER_NOT_ALLOWED":
                exc.hint = "When the policy names approvers, one of them has to send or drop an action that was approved."
                if exc.cannot_decide:
                    exc.hint = f"You cannot decide it: {cannot_text(exc.cannot_decide)}. {exc.hint}"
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
        # Not in more: nothing lists this host again, so --quiet must not hide it.
        page.problem = "\n".join([f"{_STAY}: 1", *_reconnects(ctx, [row])])
    return page


def cli_words(ctx, *words):
    return fleet._command_line(ctx, *words)


# ---- many ----


_WHY = {
    "NOT_SUPPORTED": "their region cannot do this yet",
    "KEY_REUSED": "the decision ID belongs to a decision about something else or to one from before another restore, or nobody "
    "can read what it was for. That decision may be in force, so look at what still waits before you use a new one",
    "LIMIT_REACHED": "too many decisions are in force there, so decide about the actions one by one with --run-id. Or nobody "
    "can read these decisions, and then only a drop works, of everything or with --run-id",
}


def _stay_dropped(rows, short):
    """What a send leaves out, because it was dropped before

    A number that is missing is not known, and not 0. So nothing is said when no row has it. short says that there can be
    more rows.
    """
    rows = [row for row in rows if row["result"] in ("decided", "already_decided")]
    known = [row["already_dropped"] for row in rows if "already_dropped" in row]
    count = sum(known)
    if not count:
        return []
    few = "At least " if short or len(known) < len(rows) or any(row.get("at_least") for row in rows) else ""
    return [
        f"{few}{fleet._many(count, 'more action')} {'stays' if count == 1 else 'stay'} dropped, because an earlier drop covers "
        f"{'it' if count == 1 else 'them'}. No send brings back what was dropped."
    ]


def _result_row(row):
    few = "at least " if row.get("at_least") else ""
    return {
        "organization": fleet._shown(row),
        "result": row["result"] + (f" ({row['reason']})" if row.get("reason") else ""),
        **{
            title: f"{few}{row[key]}"
            for title, key in (
                ("actions", "actions"), ("isolated hosts", "hosts_isolated"), ("ask again", "asks_approval"),
                ("stay dropped", "already_dropped"),
            )
            if key in row
        },
        "oid": row["oid"],
    }


def _result_problems(results, again, preview):
    """What a person must know of the results, the worst first. preview says that nothing was sent yet"""
    lines, no = fleet._open_problems(results, again, preview), fleet._not_done(preview)
    if rows := [row for row in results if row.get("reason") == fleet._NOT_SEEN]:
        lines.append(
            f"Nobody could read what waits in {fleet._orgs(len(rows))}, so nothing {'would be' if preview else 'was'} sent "
            f"there: {fleet._names(rows)}"
        )
        if again:
            lines.append(f"  Send the same again in some minutes: {again}")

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
    for reason in NOTHING_DONE:
        if reason not in (*_WHY, fleet._NOT_OPEN) and (rows := of("unknown", reason)):
            lines.append(f"{no} {fleet._orgs(len(rows))} ({reason}): {fleet._names(rows)}")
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
    if any(fleet._unsure(row) or row.get("reason") == fleet._NOT_SEEN for row in results):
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
    """What a decision is about, in numbers, and what to ask. short says that not every organization was looked at"""
    before = [row for row in planned if row["result"] == "already_decided"]
    made, again = f"This decision was made before in {fleet._orgs(len(before))}", "Send the same again?"
    rows = [row for row in planned if row["result"] == "decided"]
    if before and not rows:
        return f"{made}. To send it again decides nothing new. It writes what may be missing in the audit logs.", again
    count, hosts, asks = (sum(row.get(key, 0) for row in rows) for key in ("actions", "hosts_isolated", "asks_approval"))
    # A number that is missing is not known, and not 0.
    few = "at least " if short or any(
        row.get("at_least") or "actions" not in row or "hosts_isolated" not in row for row in rows
    ) else ""
    what = f"{few}{fleet._many(count, 'action')} in {fleet._orgs(len(rows))}"
    ask = "Drop them?"
    if decision == "send":
        nothing = not (count or few)
        ask = "Send what they do later?" if nothing else f"{'It' if count == 1 else 'Each of them'} {_TWICE}. Send?"
        lines = [
            f"This sends nothing now in {fleet._orgs(len(rows))}." if nothing else
            f"This sends {what}. Each of them {_TWICE}: nobody knows whether it was done before the restore."
        ]
        if asks:
            lines.append(
                f"At least {asks} of them {'asks' if asks == 1 else 'ask'} for an approval again first, because the old one "
                "has expired."
            )
    else:
        lines = [
            f"This drops {what}. Their steps end, and whether the actions were done before the restore stays unknown."
        ]
        lines.append(f"{_STAY}: {few}{hosts}.")
        lines.append("This is final: a later send does not bring them back.")
    lines.append("It also counts for what the same runs would do later.")
    if decision == "send":
        lines += _stay_dropped(planned, short)
    if before:
        lines.append(f"{made}, so there it only writes what may be missing in the audit log.")
    return "\n".join(lines), ask


def _nothing_to_decide(planned):
    """Why nothing is sent, for a preview after which there is nothing to decide"""
    if not planned:
        return "Nothing was sent, because there is no organization to ask."
    if all(row["result"] == "not_restored" or row.get("reason") == fleet._NOT_OPEN for row in planned):
        return "Nothing was sent, because no action waits there."
    return "Nothing was sent, because the decision cannot be made in any of these organizations, or nobody could look there."


def _unread(found, oids):
    """Of these organizations, those whose actions a list about exactly them does not have"""
    refused = found.get("not_allowed", ())
    if found.get("not_allowed_count", 0) > len(refused):
        # Not all of them are named, so only a row says that somebody looked.
        refused = set(oids) - {row["oid"] for row in found["orgs"]}
    return {row["oid"] for row in found.get("unknown", ())}.union(refused)


def _looked(row, unread):
    """A row of the preview. Where nobody could see what waits, nothing is sent, and the row says so"""
    if fleet._passing(row) or row["result"] == "decided" and row["oid"] in unread:
        return {**{k: v for k, v in row.items() if k in ("oid", "name")}, "result": "unknown", "reason": fleet._NOT_SEEN}
    return row


def _undecided(results, new):
    """The organizations where a drop did not work or may not have, each with the text for the file

    new has those that the preview showed as decided. Whatever else came of them, they had something.
    """
    return [
        (row, f"nobody knows whether it was dropped here ({row.get('reason') or 'no answer'}), its hosts are in this file")
        if fleet._unsure(row) else
        (row, f"not dropped here ({row.get('reason') or row['result']}), hosts may be isolated")
        for row in results
        if row["result"] not in ("decided", "already_decided")
        and (row["oid"] in new or row["result"] != "not_restored" and row.get("reason") != fleet._NOT_OPEN)
    ]


def _shown_first(decision, found, dropped):
    """The actions themselves, before the question. The hosts come first and in a block of their own

    dropped says that some of them stay dropped. The list has an action until its step ends, and does not say which.
    """
    hosts, others = _split(found.get("items", ()))
    lines = []
    if dropped and (hosts or others):
        lines.append("The list below can still have actions that stay dropped, and does not say which they are.")
    if hosts:
        sends = "Hosts that wait to be reconnected:" if dropped else "Hosts that this reconnects:"
        lines.append(sends if decision == "send" else f"{_STAY}:")
        lines += map(_line, hosts[:fleet._LINES])
        if len(hosts) > fleet._LINES:
            lines.append(f"  and {len(hosts) - fleet._LINES} more")
    if others and (room := fleet._LINES - len(hosts)) > 0:
        lines.append("Other actions:" if hosts else "The actions:")
        lines += map(_line, others[:room])
    return lines


_THERE = "--reconnect-file: {} is there already. It may have hosts that nobody can list any more, so name a new file"


def _many(
    ctx, decision, workflow, everything, reason, decision_id, group_id, oids, oids_file, all_orgs, dry_run, yes, reconnect_file
):
    """Look, ask, decide in every organization, and ask again where nobody knows"""
    if decision_id is not None:
        fleet._uuid(decision_id, "--decision-id is the ID that this command printed, a lowercase UUID")
    if reconnect_file is not None:
        fleet._writable(reconnect_file)
        if Path(reconnect_file).exists():
            raise ValueError(_THERE.format(reconnect_file))
    service = cli._get_workflows(ctx)
    words = fleet._selection_words(group_id, oids, oids_file, all_orgs)
    group_id, named, everyone = _which(ctx, service, group_id, oids, oids_file, all_orgs)
    given, decision_id = decision_id, decision_id or str(uuid.uuid4())
    selections = fleet._requests(group_id, named)
    target = {"everything": True} if everything else {"workflow": workflow}
    aim = ["--everything"] if everything else ["--workflow", workflow]

    def send(**more):
        return fleet._received(service.fleet_decide_held(decision_id, decision, reason, **more), "held")

    seen, failure, _ = fleet._walk_all(send, selections, **target, limit=fleet._PART, dry_run=True)
    # Nothing here is so urgent that it goes out without a whole preview.
    if failure is not None and not (seen and dry_run):
        raise failure
    if failure is None:
        fleet._ask_again(send, seen, set(), **target, dry_run=True)
    # The list is about exactly the organizations that would be decided, so it accounts for each: a group can change.
    about = sorted(oid for oid, row in seen.items() if row["result"] == "decided")
    found, wrong = {}, None
    if about:
        # To the end: any page can say that nobody looked in an organization.
        reading = _Held(fleet._parts(service, None, about))
        reading.read(service, max_pages=1000, limit=500, workflow=workflow)
        found, wrong = reading.page(), reading.failure
    unread = _unread(found, about)
    for oid in named or ():
        seen.setdefault(oid, {"oid": oid, "result": "unknown"})
    planned = [_looked(fleet._with_name(seen[oid], everyone), unread) for oid in sorted(seen)]
    plan, ask = _plan(decision, planned, failure is not None)
    # Exactly what was shown is sent, and to no other organization.
    new = {row["oid"] for row in planned if row["result"] == "decided"}
    # Sent again, a decision writes what is missing in an audit log. Only the request itself can tell whether it is.
    before = [row for row in planned if row["result"] == "already_decided"]
    earlier = {row["oid"] for row in before}
    decides = bool(new or before)
    if wrong is not None and decides and not dry_run:
        wrong.hint = "Nothing was sent, because what waits could not be read. To see it: " + cli_words(ctx, "held", "list", *words)
        raise wrong
    more = [plan] if decides else []
    if new:
        shown = {"items": [row for row in found.get("items", ()) if row["oid"] in new]}
        more += [*_restored_lines(found.get("orgs", ())), *_shown_first(
            decision, shown, any(row.get("already_dropped") for row in planned)
        )]
    if new and (wrong is not None or len(found.get("items", ())) > fleet._LINES or "cursor" in found or "more" in found):
        scope = ["--workflow", workflow] if workflow is not None else []
        more.append(f"To see all of them: {cli_words(ctx, 'held', 'list', *scope, *words, '--all')}")
    unseen = _problems(found, wrong) if about else []

    def left_in(oids):
        """What the list had of these organizations, in the form that the stop uses"""
        return {**found, **_as_left([row for row in found.get("items", ()) if row["oid"] in oids])}

    # Only a host with a name can be reconnected later.
    listed = Counter(row["oid"] for row in found.get("items", ()) if row["host_isolated"] and _sid(row))
    # The list counts them as well, at the moment of its first page.
    waits = Counter({row["oid"]: row["hosts_isolated"] for row in found.get("orgs", ())}) | Counter(
        row["oid"] for row in found.get("items", ()) if row["host_isolated"]
    )

    def unlisted(row):
        """How many isolated hosts wait or were counted that the list does not name"""
        return max(0, row.get("hosts_isolated", 0), waits[row["oid"]]) - listed[row["oid"]]

    stay = 0
    if decision == "drop":
        stay = len(fleet._isolated(left_in(new))[0])
        # Nothing lists them after the drop, so it does not begin without their names.
        if nameless := [row for row in planned if row["oid"] in new and unlisted(row)]:
            lacking = (
                f"{fleet._many(sum(map(unlisted, nameless)), 'host')} would stay isolated that the list does not name, in "
                f"{fleet._orgs(len(nameless))}: {fleet._names(nameless)}. Nothing lists them after a drop"
            )
            way = "Look again, or decide about these actions one by one with --run-id"
            if not dry_run:
                raise ValueError(f"{lacking}, so nothing was dropped. {way}")
            unseen.append(f"{lacking}, so the drop would be refused. {way}.")
    if stay > fleet._LINES and reconnect_file is None:
        needed = f"{stay} hosts would stay isolated, and nothing lists them after the drop: add --reconnect-file FILE"
        if not dry_run:
            raise ValueError(f"{needed}. Nothing was dropped")
        more.append(f"{needed}.")
    if dry_run or not decides:
        page = _result_page(planned, decision, decision_id, True, failure=failure)
        page.failed = page.failed or bool(unseen)
        if wrong is not None:
            page.failed = True
            page.update(ok=False, error_code=wrong.error_code, reason_code=wrong.reason_code)
        page.more = "\n".join(more or [_nothing_to_decide(planned)])
        page.problem = "\n".join(filter(None, (page.problem, *unseen)))
        return page
    for line in (*more, *unseen, *_result_problems(planned, None, True)):
        fleet._before(ctx, yes, line)
    fleet._approved(yes, ask)
    # Without --yes: a group or a file can have other organizations by then, and those were not shown.
    again = cli_words(ctx, "held", decision, "--decision-id", decision_id, *aim, "--reason", reason, *words)
    if given is None:
        click.echo(f"The decision ID is {decision_id}. To send this again: {again}", err=True)
    chosen = {row["oid"]: row for row in planned if row["oid"] in new or row["oid"] in earlier}

    def write(hosts, missing, **options):
        fleet._write_reconnect(
            ctx, reconnect_file, hosts, bool(missing) or not fleet._whole(hosts, None), None, by="waited for", again="",
            missing=missing, **options,
        )

    if reconnect_file is not None:
        # Before the drop: whatever happens after it, the hosts are in the file.
        try:
            write(left_in(new), [], note="Written before the drop. Where it did not work, the host waits for a decision.", new=True)
        except FileExistsError:
            raise ValueError(f"{_THERE.format(reconnect_file)}. Nothing was dropped") from None
        except OSError as exc:
            raise ValueError(
                f"--reconnect-file: {reconnect_file} cannot be written ({exc.strerror}). Nothing was dropped"
            ) from None
    try:
        sent, failure = fleet._send_all(
            ctx, service, send, fleet._requests(None, sorted(chosen)), None, None, chosen, everyone, **target
        )
    except WorkflowsError:
        # The service refused all of it.
        if reconnect_file is not None:
            Path(reconnect_file).unlink(missing_ok=True)
        raise
    results = sorted([*sent, *(row for row in planned if row["oid"] not in chosen)], key=lambda row: row["oid"])
    page = _result_page(results, decision, decision_id, False, again, failure)
    page.more = "\n".join([
        *(_stay_dropped(results, failure is not None or any(map(fleet._unsure, results))) if decision == "send" else ()),
        "To see what still waits, such as an approval: " + cli_words(ctx, "fleet", "attention", *words),
    ])
    if decision == "drop":
        # Where this command dropped something or may have. What waits where the same decision was made earlier is
        # something else.
        done = {row["oid"]: row for row in results if row["oid"] in new and (
            row["result"] in ("decided", "already_decided") or fleet._unsure(row)
        )}
        left = left_in(done)
        # Between the list and the decision a run can have come to another host.
        grown = [row for row in done.values() if unlisted(row)]
        problems = [page.problem] if page.problem else []
        if grown:
            page.failed = True
            problems.append(
                f"More hosts stay isolated than the list had, in {fleet._orgs(len(grown))}: {fleet._names(grown)}. To find "
                "them: workflow run changes --run-id ID --hosts-isolated, for the runs of these organizations"
            )
        if reconnect_file is not None:
            try:
                write(left, [
                    *_undecided(results, new), *((row, "more hosts stay isolated here than the list had") for row in grown),
                    *((row, "dropped here before, hosts of that time are not in this file") for row in before),
                ])
            except (OSError, ValueError):
                page.failed = True
                problems.append(
                    f"{reconnect_file} could not be written again after the drop. It has every host from before it, also "
                    "where it was not dropped."
                )
        lines = []
        if hosts := sum(row["host_isolated"] for row in left["items"]):
            lines = [f"{_STAY}: {hosts}", *fleet._reconnect_lines(ctx, left, reconnect_file)]
        if hosts and reconnect_file is None:
            # Nothing lists these hosts again, so --quiet must not hide them.
            problems, lines = [*problems, *lines], []
        if before:
            # What was dropped then does not wait any more, so the list does not have it.
            lines.append(
                f"Not in this list: hosts that the same decision left isolated before, in {fleet._orgs(len(before))}: "
                f"{fleet._names(before)}"
            )
        page.problem = "\n".join(problems)
        if hosts or lines:
            page.more = "\n".join(lines)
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

    A drop is final for every held action that it covered. A later send of
    everything does not bring those back, and the command says how many stay
    dropped when the service tells. After a drop of one workflow, a send of
    everything leaves that workflow out, also what it would send later. Only a
    send with --workflow for it changes that, for what waits from then on.

    Nothing is sent to an organization whose region did not answer when the
    command looked. After a partial failure send it again with the same
    --decision-id: nothing is done twice. The exit status is 3 when nobody knows
    whether it worked somewhere or could look there, and 4 when it was not done
    somewhere. results says what was done.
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
    the commands for all hosts to a new file, before anything is dropped. Keep
    it: nothing lists these hosts again. More than 50 hosts need such a file.

    Name one action with --run-id, or many with --workflow or --everything. Many
    are those of the organization that you use, or of --group, --oid, --oids or
    --all-orgs, and the decision also counts for what the same runs would send
    later. A drop is final for every action that it covers: a later send of
    everything does not bring them back. It also stops what held send let go, or
    somebody approved after the restore, and that did not go out yet. The numbers
    do not have these. Needs workflow.run.get and workflow.approve in
    each organization. The exit status is as for held send. It is also 4 when
    the actions are dropped and the command cannot name every host that stays
    isolated, or cannot write the file again.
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
