"""Monthly Workflows run caps across many organizations (experimental).

Everything here runs on the caller's side, with credentials the caller gives
for each organization:

- :func:`assess` reads one usage row the way the console does: what is left
  under the cap, whether 80% or all of it is used, and a labelled linear
  estimate of the month's total.
- :func:`check_allocations` checks an allocation file: the caps an MSSP
  declares for each organization it names, and optionally the fleet total
  their finite shares must fit. Nothing is ever selected or computed: an
  organization or workflow the file does not name is never read or written.
- :func:`plan_budgets` reads every named cap and lists the writes that would
  make it match the file, each fenced by the version it read.
  :func:`apply_plan` sends exactly those writes, once each: a cap that changed
  since the plan answers ``conflict`` and is reported, never retried or
  overwritten. :func:`verify_budgets` reads the caps again and reports drift.
- :func:`fleet_report` adds up one month's usage over the named organizations.

Each organization is read and written independently, with its own client: one
organization's failure is reported in its row and never stops the others, and
nothing reads or writes an organization the file does not name. No price or
dollar value is computed anywhere: usage is counted in runs.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any, Callable

from ..errors import LimaCharlieError, ValidationError
from .workflows import (
    MAX_RUN_LIMIT,
    UNLIMITED_RUNS,
    USAGE_TRIGGERS,
    Workflows,
    check_budget_version,
    check_name,
    check_run_limit,
    check_usage_month,
    next_month,
)

#: The most organizations one allocation file names.
MAX_FLEET_ORGS = 1000
#: The most workflow caps one organization's entry declares.
MAX_ALLOCATED_WORKFLOWS = 500
#: The share of a cap at which usage is flagged ``alert``.
ALERT_PERCENT = 80
#: What a usage row's status can be.
BUDGET_STATUSES = ("unlimited", "stopped", "reached", "alert", "ok")

_OID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ORG_KEYS = {"oid", "label", "environment", "limit", "workflows"}
_COUNTS = ("started", "credited", "units") + USAGE_TRIGGERS

WorkflowsFor = Callable[[dict[str, Any]], Workflows]


# ---------------------------------------------------------------------------
# One row
# ---------------------------------------------------------------------------

def _month_bounds(month: str) -> tuple[datetime, datetime]:
    year, mon = (int(x) for x in month.split("-"))
    nyear, nmon = (int(x) for x in next_month(month).split("-"))
    return (datetime(year, mon, 1, tzinfo=timezone.utc), datetime(nyear, nmon, 1, tzinfo=timezone.utc))


def current_month(now: float | None = None) -> str:
    """Return the current UTC month by this computer's clock.

    Args:
        now: Unix seconds (default: now).

    Returns:
        str: ``YYYY-MM``.
    """
    return datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc).strftime("%Y-%m")


def assess(row: dict[str, Any], month: str, now: float | None = None) -> dict[str, Any]:
    """Assess one usage row against its cap.

    The cap compared is the one in force now (usage never returns the caps of
    earlier months). The forecast is only made for the current month: the
    units so far divided by the share of the UTC month elapsed. It is an
    estimate, labelled as such, and assumes the pace so far continues.

    Args:
        row: A usage row from :meth:`Workflows.get_run_usage`.
        month: The month the row counts (``YYYY-MM``).
        now: Unix seconds (default: now).

    Returns:
        dict: ``status`` (one of :data:`BUDGET_STATUSES`: ``unlimited``
            (-1), ``stopped`` (cap 0), ``reached`` (units at or over the
            cap), ``alert`` (at least :data:`ALERT_PERCENT` % used) or
            ``ok``), ``available`` (runs left, None when unlimited),
            ``used_percent`` (None when the cap is -1 or 0) and
            ``forecast`` (None outside the current month, else
            ``estimated_units`` and ``basis``, plus ``reaches_limit`` when
            capped).
    """
    check_usage_month(month)
    limit, units = row["limit"], row["units"]
    if limit == UNLIMITED_RUNS:
        status = "unlimited"
    elif limit == 0:
        status = "stopped"
    elif units >= limit:
        status = "reached"
    elif units * 100 >= limit * ALERT_PERCENT:
        status = "alert"
    else:
        status = "ok"
    out: dict[str, Any] = {
        "status": status,
        "available": None if limit == UNLIMITED_RUNS else max(limit - units, 0),
        "used_percent": None if limit <= 0 else round(units * 100 / limit, 1),
        "forecast": None,
    }
    start, end = _month_bounds(month)
    at = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    if start <= at < end:
        elapsed = (at - start).total_seconds() / (end - start).total_seconds()
        estimate = units if elapsed <= 0 else round(units / elapsed)
        forecast: dict[str, Any] = {
            "estimated_units": estimate,
            "basis": "estimate: units so far at the same pace for the rest of the UTC month",
        }
        if limit > 0:
            forecast["reaches_limit"] = estimate >= limit
        out["forecast"] = forecast
    return out


# ---------------------------------------------------------------------------
# Allocation files
# ---------------------------------------------------------------------------

def check_allocations(doc: Any) -> dict[str, Any]:
    """Check an allocation file, locally.

    ``{"total": <runs>, "orgs": [{"oid", "label", "environment", "limit",
    "workflows": {<name>: <cap>}}]}``. Only ``orgs`` and each ``oid`` are
    required. ``limit`` is the organization's cap and ``workflows`` caps
    named workflows; a cap left out is neither read nor changed. ``label``
    names the organization in reports. ``environment`` names the credentials
    (a named environment of the CLI's config) used for that organization;
    without it, the default credentials are used. When ``total`` is given,
    every organization must declare a finite ``limit`` (not -1) and the
    limits must add up to at most ``total``.

    Args:
        doc: The parsed file.

    Returns:
        dict: ``total`` (None when not given), ``allocated`` (the sum of the
            finite organization caps) and ``orgs`` (each with ``oid``,
            ``label``, ``environment``, ``limit`` (None when not managed)
            and ``workflows``).

    Raises:
        ValidationError: If the file is malformed or the shares do not fit.
    """
    if not isinstance(doc, dict) or sorted(set(doc) - {"total", "orgs"}):
        raise ValidationError("the allocations must be an object with \"orgs\" and an optional \"total\"")
    orgs = doc.get("orgs")
    if not isinstance(orgs, list) or not orgs:
        raise ValidationError("the allocations must hold a non-empty \"orgs\" list")
    if len(orgs) > MAX_FLEET_ORGS:
        raise ValidationError(f"the allocations name {len(orgs)} organizations; the limit is {MAX_FLEET_ORGS}")
    total = doc.get("total")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int)
                              or not 0 <= total <= MAX_RUN_LIMIT * MAX_FLEET_ORGS):
        raise ValidationError("total must be a non-negative integer (runs per month)")
    seen: set[str] = set()
    out = []
    for i, org in enumerate(orgs):
        where = f"orgs[{i}]"
        if not isinstance(org, dict) or sorted(set(org) - _ORG_KEYS):
            raise ValidationError(f"{where} must be an object with oid and optional label, environment, "
                                  "limit and workflows")
        oid = org.get("oid")
        if not isinstance(oid, str) or not _OID_RE.fullmatch(oid):
            raise ValidationError(f"{where}.oid must be an organization id (a lowercase UUID)")
        if oid in seen:
            raise ValidationError(f"organization {oid} is listed twice")
        seen.add(oid)
        label = org.get("label")
        if label is not None and (not isinstance(label, str) or not label.strip() or len(label) > 128
                                  or not label.isprintable()):
            raise ValidationError(f"{where}.label must be printable text of at most 128 characters")
        env = org.get("environment")
        if env is not None and (not isinstance(env, str) or not _ENVIRONMENT_RE.fullmatch(env)):
            raise ValidationError(f"{where}.environment must name a configured environment")
        limit = None
        if "limit" in org:
            try:
                if isinstance(org["limit"], str):
                    raise ValidationError("a cap must be a JSON integer")
                limit = check_run_limit(org["limit"])
            except ValidationError as exc:
                raise ValidationError(f"{where}.limit: {exc}") from None
        workflows = org.get("workflows", {})
        if not isinstance(workflows, dict):
            raise ValidationError(f"{where}.workflows must be an object of workflow name to cap")
        if len(workflows) > MAX_ALLOCATED_WORKFLOWS:
            raise ValidationError(f"{where}.workflows names {len(workflows)} workflows; "
                                  f"the limit is {MAX_ALLOCATED_WORKFLOWS}")
        caps: dict[str, int] = {}
        for name, cap in workflows.items():
            try:
                check_name(name)
                if isinstance(cap, str):
                    raise ValidationError("a cap must be a JSON integer")
                caps[name] = check_run_limit(cap)
            except ValidationError as exc:
                raise ValidationError(f"{where}.workflows[{name!r}]: {exc}") from None
        if total is not None and (limit is None or limit == UNLIMITED_RUNS):
            raise ValidationError(f"{where}: with a total, every organization needs a finite limit (0 or more)")
        out.append({"oid": oid, "label": label, "environment": env, "limit": limit,
                    "workflows": dict(sorted(caps.items()))})
    allocated = sum(o["limit"] for o in out if o["limit"] is not None and o["limit"] > 0)
    if total is not None and allocated > total:
        raise ValidationError(f"the organization limits add up to {allocated} runs, more than the total {total}")
    return {"total": total, "allocated": allocated, "orgs": out}


def allocations_sha256(allocations: dict[str, Any]) -> str:
    """Return the digest of checked allocations (independent of the file's formatting).

    Args:
        allocations: From :func:`check_allocations`.

    Returns:
        str: 64 lowercase hex characters.
    """
    canonical = json.dumps(allocations, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Fleet operations
# ---------------------------------------------------------------------------

def _check_concurrency(concurrency: Any) -> None:
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 16:
        raise ValidationError("concurrency must be 1 to 16")


def _failure(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, LimaCharlieError):
        out: dict[str, Any] = {"error": exc.raw_message, "status": exc.status_code}
        code = getattr(exc, "error_code", None)
        if code:
            out["error_code"] = code
        return out
    return {"error": "no answer from the service", "status": None}


def _per_org(orgs: list[dict[str, Any]], concurrency: int,
             fn: Callable[[dict[str, Any]], dict[str, Any]]) -> list[dict[str, Any]]:
    """Run ``fn`` for each organization; a failure stays in that organization's row."""
    def one(org: dict[str, Any]) -> dict[str, Any]:
        head = {"oid": org["oid"], "label": org.get("label")}
        try:
            return {**head, **fn(org)}
        except (LimaCharlieError, OSError, HTTPException) as exc:
            return {**head, **_failure(exc)}

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(one, orgs))


def _read_caps(workflows: Workflows, org: dict[str, Any]) -> dict[str, Any]:
    """Read the organization's cap and the cap of every workflow the entry names."""
    first = workflows.get_run_usage()
    caps = [{"workflow": "", "want": org["limit"], "row": first["organization"]}] if org["limit"] is not None else []
    for name, want in org["workflows"].items():
        row = workflows.get_run_usage(first["month"], workflow=name)["workflows"][0]
        caps.append({"workflow": name, "want": want, "row": row})
    return {"month": first["month"], "caps": caps}


def plan_budgets(workflows_for: WorkflowsFor, allocations: dict[str, Any], *,
                 concurrency: int = 8) -> dict[str, Any]:
    """Read every cap the allocations name and plan the writes that make them match, reading only.

    Args:
        workflows_for: Called with an organization's entry (``oid``,
            ``environment``), returns the :class:`Workflows` client for it.
        allocations: From :func:`check_allocations`.
        concurrency: Organizations read at once (1 to 16).

    Returns:
        dict: ``allocations_sha256``, ``total``, ``allocated``, ``changes``
            (the writes planned), ``errors`` (organizations not read) and
            ``orgs``: each ``oid``, ``label`` and either ``changes`` (each
            ``workflow`` ("" for the organization), ``limit`` (the cap to
            set), ``current_limit``, ``expected_version`` and ``units`` this
            month, plus ``below_usage`` when the new cap is under what is
            already used, so new starts stop at once) and ``unchanged``, or
            ``error``.

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    _check_concurrency(concurrency)

    def one(org: dict[str, Any]) -> dict[str, Any]:
        read = _read_caps(workflows_for(org), org)
        changes, unchanged = [], 0
        for cap in read["caps"]:
            row, want = cap["row"], cap["want"]
            if row["limit"] == want:
                unchanged += 1
                continue
            change = {"workflow": cap["workflow"], "limit": want, "current_limit": row["limit"],
                      "expected_version": row["version"], "units": row["units"]}
            if want != UNLIMITED_RUNS and row["units"] >= want:
                change["below_usage"] = True
            changes.append(change)
        return {"changes": changes, "unchanged": unchanged}

    rows = _per_org(allocations["orgs"], concurrency, one)
    return {
        "allocations_sha256": allocations_sha256(allocations),
        "total": allocations["total"],
        "allocated": allocations["allocated"],
        "changes": sum(len(r.get("changes", [])) for r in rows),
        "errors": sum(1 for r in rows if "error" in r),
        "orgs": rows,
    }


def check_plan(doc: Any, allocations: dict[str, Any]) -> list[dict[str, Any]]:
    """Check a plan was made from these allocations and still asks only for what they declare.

    Args:
        doc: The plan, as :func:`plan_budgets` returned it.
        allocations: From :func:`check_allocations`.

    Returns:
        list: Organizations with changes or fleet limits to recheck, each ``oid``, ``label`` and
            ``changes`` (``workflow``, ``limit``, ``expected_version``).

    Raises:
        ValidationError: If the plan is malformed, was made from other
            allocations, or a change is not what the allocations declare.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("orgs"), list):
        raise ValidationError("the plan must be the document `workflow budget plan` wrote")
    digest = doc.get("allocations_sha256")
    if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
        raise ValidationError("the plan has no allocations_sha256")
    if digest != allocations_sha256(allocations):
        raise ValidationError("the plan was made from other allocations: plan again from this file")
    by_oid = {o["oid"]: o for o in allocations["orgs"]}
    out, seen = [], set()
    for i, org in enumerate(doc["orgs"]):
        where = f"plan orgs[{i}]"
        if (not isinstance(org, dict) or not isinstance(org.get("oid"), str)
                or org["oid"] not in by_oid or org["oid"] in seen):
            raise ValidationError(f"{where} names an organization the allocations do not, or twice")
        if "error" in org or "changes" not in org:
            raise ValidationError("the plan is incomplete: read all organizations before applying it")
        seen.add(org["oid"])
        declared = by_oid[org["oid"]]
        changes = org.get("changes", [])
        if not isinstance(changes, list):
            raise ValidationError(f"{where}.changes must be a list")
        checked, names = [], set()
        for j, change in enumerate(changes):
            at = f"{where}.changes[{j}]"
            if not isinstance(change, dict):
                raise ValidationError(f"{at} must be an object")
            name = change.get("workflow")
            if name == "":
                want = declared["limit"]
            else:
                want = declared["workflows"].get(name) if isinstance(name, str) else None
            if want is None or name in names:
                raise ValidationError(f"{at} changes a cap the allocations do not declare, or twice")
            names.add(name)
            limit = change.get("limit")
            if type(limit) is not int or limit != want:
                raise ValidationError(f"{at}: the limit is not the one the allocations declare")
            checked.append({"workflow": name, "limit": want,
                            "expected_version": check_budget_version(change.get("expected_version"),
                                                                     f"{at}.expected_version")})
        fleet_limit = declared["limit"] if allocations["total"] is not None else None
        if checked or fleet_limit is not None:
            out.append({"fleet_limit": fleet_limit, "oid": declared["oid"], "label": declared["label"],
                        "environment": declared["environment"], "changes": checked})
    if seen != set(by_oid) or doc.get("errors", 0) or doc.get("changes") != sum(len(o["changes"]) for o in out):
        raise ValidationError("the plan is incomplete: plan again from this file")
    return out


def apply_plan(workflows_for: WorkflowsFor, planned: list[dict[str, Any]], *,
               concurrency: int = 8) -> dict[str, Any]:
    """Send the planned writes, each once, fenced by the version the plan read.

    Nothing is retried. A cap that changed since the plan answers
    ``conflict`` and is left as it is: plan again to see the new state. A
    write whose answer was lost is ``unknown``: verify before acting again.
    With a fleet total, reductions must succeed before other writes start.

    Args:
        workflows_for: As for :func:`plan_budgets`.
        planned: From :func:`check_plan`.
        concurrency: Organizations written at once (1 to 16).

    Returns:
        dict: ``applied``, ``conflicts``, ``failed`` and ``unknown`` counts,
            and ``orgs``: each ``oid``, ``label`` and ``results`` (each
            ``workflow``, ``limit`` and ``result``: ``applied`` with the new
            ``version``, ``conflict``, ``unknown`` or ``failed`` with the
            error).

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    _check_concurrency(concurrency)

    def one(org: dict[str, Any]) -> dict[str, Any]:
        try:
            workflows = workflows_for(org)
        except (LimaCharlieError, OSError, HTTPException) as exc:
            return {"results": [{"workflow": c["workflow"], "limit": c["limit"], "result": "failed",
                                 **_failure(exc)} for c in org["changes"]]}
        results = []
        for change in org["changes"]:
            head = {"workflow": change["workflow"], "limit": change["limit"]}
            try:
                answer = workflows.set_run_budget(change["limit"], change["expected_version"],
                                                  workflow=change["workflow"] or None)
                results.append({**head, "result": "applied", "version": answer["version"]})
            except (LimaCharlieError, OSError, HTTPException) as exc:
                failure = _failure(exc)
                if failure.get("error_code") == "conflict":
                    result = "conflict"
                elif failure["status"] is None or failure["status"] in (408,) or failure["status"] >= 500:
                    result = "unknown"
                else:
                    result = "failed"
                results.append({**head, "result": result, **failure})
        return {"results": results}

    # A saved plan can be edited. Only live limits tell us which writes
    # release capacity. Include unchanged organizations to catch a missing
    # reduction or a cap that drifted after planning. Writes still use the
    # original expected_version, never a version from this read.
    def read_limit(org: dict[str, Any]) -> dict[str, Any]:
        return {"limit": workflows_for(org).get_run_usage()["organization"]["limit"]}

    fleet = [org for org in planned if org.get("fleet_limit") is not None]
    reductions = set()
    for org, current in zip(fleet, _per_org(fleet, concurrency, read_limit)):
        if "limit" not in current:
            raise ValidationError("cannot verify all fleet limits before applying the plan")
        limit = current["limit"]
        if not any(c["workflow"] == "" for c in org["changes"]):
            if limit != org["fleet_limit"]:
                raise ValidationError("an organization limit differs without a planned write: plan again")
        elif limit == UNLIMITED_RUNS or limit > org["fleet_limit"]:
            reductions.add(org["oid"])

    def batch(first: bool) -> list[dict[str, Any]]:
        groups = []
        for org in planned:
            changes = [c for c in org["changes"] if (org["oid"] in reductions and c["workflow"] == "") == first]
            if changes:
                groups.append({**org, "changes": changes})
        return groups

    rows = [{"oid": org["oid"], "label": org.get("label"), "results": []} for org in planned if org["changes"]]
    by_oid = {row["oid"]: row["results"] for row in rows}
    stopped = False
    for first in (True, False):
        groups = batch(first)
        if stopped:
            for org in groups:
                for change in org["changes"]:
                    by_oid[org["oid"]].append({"workflow": change["workflow"], "limit": change["limit"],
                                               "result": "failed", "error": "reduction_incomplete"})
            break
        for row in _per_org(groups, concurrency, one):
            by_oid[row["oid"]].extend(row["results"])
            if any(r["result"] != "applied" for r in row["results"]):
                stopped = True
    counts = {k: 0 for k in ("applied", "conflict", "unknown", "failed")}
    for row in rows:
        for result in row.get("results", []):
            counts[result["result"]] += 1
    return {"applied": counts["applied"], "conflicts": counts["conflict"], "unknown": counts["unknown"],
            "failed": counts["failed"], "orgs": rows}


def verify_budgets(workflows_for: WorkflowsFor, allocations: dict[str, Any], *,
                   concurrency: int = 8) -> dict[str, Any]:
    """Read every cap the allocations name and report each one that differs, reading only.

    Args:
        workflows_for: As for :func:`plan_budgets`.
        allocations: From :func:`check_allocations`.
        concurrency: Organizations read at once (1 to 16).

    Returns:
        dict: ``in_sync`` (every cap read and matching), ``drifted`` (caps
            that differ), ``errors`` (organizations not read) and ``orgs``:
            each ``oid``, ``label`` and ``drift`` (each ``workflow``,
            ``expected`` and ``actual``) or ``error``.

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    _check_concurrency(concurrency)

    def one(org: dict[str, Any]) -> dict[str, Any]:
        read = _read_caps(workflows_for(org), org)
        return {"drift": [{"workflow": c["workflow"], "expected": c["want"], "actual": c["row"]["limit"]}
                          for c in read["caps"] if c["row"]["limit"] != c["want"]]}

    rows = _per_org(allocations["orgs"], concurrency, one)
    drifted = sum(len(r.get("drift", [])) for r in rows)
    errors = sum(1 for r in rows if "error" in r)
    return {"in_sync": drifted == 0 and errors == 0, "drifted": drifted, "errors": errors, "orgs": rows}


def fleet_report(workflows_for: WorkflowsFor, allocations: dict[str, Any], *, month: str | None = None,
                 include_workflows: bool = False, concurrency: int = 8,
                 now: float | None = None) -> dict[str, Any]:
    """Add up one month's run usage over the organizations the allocations name, reading only.

    Args:
        workflows_for: As for :func:`plan_budgets`.
        allocations: From :func:`check_allocations` (only ``orgs`` and
            ``total`` are used; caps are read, not taken from the file).
        month: ``YYYY-MM`` (UTC); default the current month by this
            computer's clock, so every organization counts the same month.
        include_workflows: Also list every workflow row of each organization
            (follows every page).
        concurrency: Organizations read at once (1 to 16).
        now: Unix seconds, for the forecast (default: now).

    Returns:
        dict: ``month``, ``resets_at``, ``partial`` (true when an
            organization could not be read: the totals then leave it out),
            ``errors``, ``total`` (the file's), ``totals`` (``started``,
            ``credited``, ``units``, the trigger counts, ``limited_orgs``,
            ``unlimited_orgs``, ``limit`` (the sum of finite organization
            caps read) and the ``status`` counts) and ``orgs``: each ``oid``,
            ``label`` and either ``usage`` (the organization row with its
            :func:`assess` ``assessment``) and, when asked, ``workflows``,
            or ``error``.

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    _check_concurrency(concurrency)
    month = check_usage_month(month) if month is not None else current_month(now)

    def one(org: dict[str, Any]) -> dict[str, Any]:
        workflows = workflows_for(org)
        answer = workflows.list_run_usage(month) if include_workflows else workflows.get_run_usage(month)
        row = answer["organization"]
        out: dict[str, Any] = {"usage": {**row, "assessment": assess(row, month, now)}}
        if include_workflows:
            out["workflows"] = [{**w, "assessment": assess(w, month, now)} for w in answer["workflows"]]
        return out

    rows = _per_org(allocations["orgs"], concurrency, one)
    totals: dict[str, Any] = {k: 0 for k in _COUNTS}
    totals.update({"limit": 0, "limited_orgs": 0, "unlimited_orgs": 0,
                   "status": {s: 0 for s in BUDGET_STATUSES}})
    for row in rows:
        usage = row.get("usage")
        if usage is None:
            continue
        for k in _COUNTS:
            totals[k] += usage[k]
        if usage["limit"] == UNLIMITED_RUNS:
            totals["unlimited_orgs"] += 1
        else:
            totals["limited_orgs"] += 1
            totals["limit"] += usage["limit"]
        totals["status"][usage["assessment"]["status"]] += 1
    errors = sum(1 for r in rows if "error" in r)
    return {"month": month, "resets_at": _month_bounds(month)[1].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "partial": errors > 0, "errors": errors, "total": allocations["total"],
            "totals": totals, "orgs": rows}
