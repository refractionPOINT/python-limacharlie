"""Local helpers of the Workflows studio (experimental).

Everything here runs on the caller's side, with the caller's own credentials:

- :func:`samples_from_detections` maps historical detections to typed sample
  inputs for :meth:`Workflows.impact <limacharlie.sdk.workflows.Workflows.impact>`.
  The service never reads detections for an impact: the caller lists them
  through the existing detections API, within its own permissions
  (``insight.det.get``), and maps fields locally.
- :func:`load_fixtures` and :func:`run_fixtures` check a source against typed
  regression fixtures through the side-effect-free simulation.
- :func:`preflight` reads a workflow's two records and reports whether they
  agree (drift, a pending draft, nothing to start it), and which digest a
  policy pins in each stage of a rollout.

None of these write, start or retry anything, and none echoes an input,
mock, output or detection value: reports name fields and states only.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from collections.abc import Iterable, Iterator
from http.client import HTTPException
from typing import TYPE_CHECKING, Any

from ..errors import LimaCharlieError, ValidationError
from .hive import Hive, _lc_error_code, is_permission_denied, is_record_not_found
from .workflows import (
    INPUT_TYPES,
    MAX_IMPACT_SAMPLES,
    POLICY_HIVE,
    SIMULATION_STATES,
    WORKFLOW_HIVE,
    WorkflowsError,
    _check_inputs_size,
    _check_mocks,
    _check_sha,
    _check_source,
    check_name,
    source_revisions,
    source_sha256,
)

if TYPE_CHECKING:
    from .workflows import Workflows

#: The widest detection window an impact reads (30 days).
MAX_DETECTION_WINDOW_SECONDS = 30 * 24 * 3600
#: The most detections read to find samples, whatever the mapping skips.
MAX_DETECTIONS_SCANNED = 1000
#: The most cases a fixtures file holds.
MAX_FIXTURE_CASES = 200

_FIELD_PATH_RE = re.compile(r"^[^/\s]+(/[^/\s]+)*$")
_CASE_KEYS = {"name", "inputs", "mocks", "expect"}
_EXPECT_KEYS = {"state", "steps", "reason", "issues"}


# ---------------------------------------------------------------------------
# Typed inputs
# ---------------------------------------------------------------------------

def declared_inputs(source: str) -> dict[str, str]:
    """Read the inputs a source declares, locally.

    Args:
        source: The exact workflow source text.

    Returns:
        dict: Input name -> type (one of :data:`INPUT_TYPES`).

    Raises:
        ValidationError: If the source is not a JSON object with an
            ``inputs`` object of known types.
    """
    try:
        doc = json.loads(source)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"the workflow source is not JSON: {exc.msg} (line {exc.lineno})") from exc
    inputs = doc.get("inputs") if isinstance(doc, dict) else None
    if not isinstance(inputs, dict):
        raise ValidationError("the workflow source declares no inputs object")
    for name, kind in inputs.items():
        if kind not in INPUT_TYPES:
            raise ValidationError(f"input {name!r} has an unknown type; use one of {', '.join(INPUT_TYPES)}")
    return dict(inputs)


def _kind(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return None


def check_inputs(declared: dict[str, str], inputs: Any, path: str = "inputs") -> list[dict[str, str]]:
    """Check inputs against a source's declared types, as the service does.

    Every declared input must be present with its exact type, and nothing
    else may be. Issues name inputs and types, never values.

    Args:
        declared: From :func:`declared_inputs`.
        inputs: The inputs to check.
        path: The issue path prefix.

    Returns:
        list: Issues (``path``, ``code``, ``message``); empty when they fit.
    """
    if not isinstance(inputs, dict):
        return [{"path": path, "code": "not_object", "message": "inputs must be a JSON object"}]
    issues = []
    for name, kind in sorted(declared.items()):
        if name not in inputs:
            issues.append({"path": f"{path}.{name}", "code": "missing", "message": f"declared {kind} input is missing"})
        elif _kind(inputs[name]) != kind:
            got = _kind(inputs[name]) or "null"
            issues.append({"path": f"{path}.{name}", "code": "type", "message": f"expected {kind}, got {got}"})
    for name in sorted(set(inputs) - set(declared)):
        issues.append({"path": f"{path}.{name}", "code": "undeclared", "message": "the source declares no such input"})
    return issues


# ---------------------------------------------------------------------------
# Historical detections -> samples
# ---------------------------------------------------------------------------

def check_mapping(mapping: Any, declared: dict[str, str] | None = None) -> dict[str, str]:
    """Check a field mapping: input name -> a ``/``-separated detection field path.

    Args:
        mapping: The mapping (for example ``{"sid": "routing/sid",
            "path": "detect/event/FILE_PATH"}``).
        declared: The source's inputs; when given, every mapped name must be
            declared.

    Returns:
        dict: The mapping.

    Raises:
        ValidationError: If the mapping is empty or malformed.
    """
    if not isinstance(mapping, dict) or not mapping:
        raise ValidationError("the mapping must be a non-empty object: input name -> detection field path")
    for name, path in mapping.items():
        if not isinstance(path, str) or not _FIELD_PATH_RE.fullmatch(path):
            raise ValidationError(f"mapping for {name!r} must be a field path like routing/sid or detect/event/FILE_PATH")
        if declared is not None and name not in declared:
            raise ValidationError(f"mapping names {name!r}, which the source does not declare as an input")
    return dict(mapping)


def _bounded_decimal(text: str, maximum: int) -> int | None:
    """Parse unsigned ASCII digits without converting unbounded input to int."""
    if not text.isascii() or not text.isdigit():
        return None
    digits = text.lstrip("0") or "0"
    if len(digits) > len(str(maximum)):
        return None
    value = int(digits)
    return value if value <= maximum else None


def field_value(record: Any, path: str) -> tuple[bool, Any]:
    """Read a ``/``-separated field path from a record (list indices use ASCII digits).

    Args:
        record: A detection (or any JSON value).
        path: The field path.

    Returns:
        tuple: ``(found, value)``.
    """
    current = record
    for part in path.split("/"):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list):
            index = _bounded_decimal(part, len(current) - 1)
            if index is None:
                return False, None
            current = current[index]
        else:
            return False, None
    return True, current


def samples_from_detections(
    detections: Iterable[dict[str, Any]],
    mapping: dict[str, str],
    declared: dict[str, str],
    *,
    base_inputs: dict[str, Any] | None = None,
    limit: int = MAX_IMPACT_SAMPLES,
) -> dict[str, Any]:
    """Map detections to typed sample inputs, locally.

    Each sample is ``base_inputs`` plus, for each mapped input, the value at
    its field path. A detection whose mapped value is missing or of the wrong
    type, or whose sample does not fit the declared inputs, is skipped and
    counted by reason (field names only). Stops after ``limit`` samples.

    Args:
        detections: Detection records, newest first.
        mapping: Input name -> field path (see :func:`check_mapping`).
        declared: The source's inputs (see :func:`declared_inputs`).
        base_inputs: Fixed inputs every sample shares.
        limit: The most samples (1 to :data:`MAX_IMPACT_SAMPLES`).

    Returns:
        dict: ``samples`` (index -> inputs), ``origins`` (index ->
            ``{"detect_id"}`` when the detection has one), ``scanned``
            and ``skipped`` (``"<input>: <missing|type|...>"`` -> count).

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_IMPACT_SAMPLES:
        raise ValidationError(f"limit must be 1 to {MAX_IMPACT_SAMPLES}")
    check_mapping(mapping, declared)
    base = dict(base_inputs or {})
    overlap = sorted(set(base) & set(mapping))
    if overlap:
        raise ValidationError(f"input(s) both fixed and mapped: {', '.join(overlap)}")
    samples: dict[str, dict[str, Any]] = {}
    origins: dict[str, dict[str, str]] = {}
    skipped: dict[str, int] = {}
    scanned = 0
    for detection in detections:
        if len(samples) >= limit:
            break
        scanned += 1
        sample = dict(base)
        reasons = []
        for name, path in mapping.items():
            found, value = field_value(detection, path)
            if not found:
                reasons.append(f"{name}: missing")
            elif _kind(value) != declared[name]:
                reasons.append(f"{name}: type")
            else:
                sample[name] = value
        if not reasons:
            reasons = [f"{i['path'][len('inputs.'):]}: {i['code']}" for i in check_inputs(declared, sample)]
        if reasons:
            for r in reasons:
                skipped[r] = skipped.get(r, 0) + 1
            continue
        try:
            _check_inputs_size(sample)
        except ValidationError:
            skipped["sample: too large"] = skipped.get("sample: too large", 0) + 1
            continue
        key = str(len(samples))
        samples[key] = sample
        detect_id = detection.get("detect_id") if isinstance(detection, dict) else None
        origins[key] = {"detect_id": detect_id} if isinstance(detect_id, str) else {}
    return {"samples": samples, "origins": origins, "scanned": scanned, "skipped": skipped}


def check_detection_window(start: int, end: int, now: float | None = None) -> None:
    """Check a historical detection window: at most 30 days, in the past.

    Args:
        start: Unix seconds.
        end: Unix seconds.
        now: The current time (default: the clock).

    Raises:
        ValidationError: If the window is empty, reversed, in the future or too wide.
    """
    for field, value in (("start", start), ("end", end)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValidationError(f"{field} must be positive unix seconds")
    if end <= start:
        raise ValidationError("end must be after start")
    if end - start > MAX_DETECTION_WINDOW_SECONDS:
        raise ValidationError("the detection window is at most 30 days")
    if start > (time.time() if now is None else now):
        raise ValidationError("the detection window starts in the future")


def detection_impact(
    workflows: Workflows,
    source: str,
    mapping: dict[str, str],
    start: int,
    end: int,
    *,
    category: str | None = None,
    limit: int = MAX_IMPACT_SAMPLES,
    scan_limit: int = 200,
    base_inputs: dict[str, Any] | None = None,
    mocks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Simulate a source against the org's recent detections, mapped locally to inputs.

    Needs ``insight.det.get`` (the caller reads the detections through the
    existing API) and ``workflow.set`` (the impact). At most ``scan_limit``
    detections in a window of at most 30 days are read, newest first, and at
    most ``limit`` samples are sent in one impact call, which is sent once
    (it counts against the run quota). Nothing is written or run, and the
    answer holds no detection or input value.

    Args:
        workflows: The client.
        source: The exact workflow source text.
        mapping: Input name -> detection field path.
        start: Window start (unix seconds).
        end: Window end (unix seconds).
        category: Only detections of this category (rule name).
        limit: The most samples (1 to :data:`MAX_IMPACT_SAMPLES`).
        scan_limit: The most detections read (1 to :data:`MAX_DETECTIONS_SCANNED`).
        base_inputs: Fixed inputs every sample shares.
        mocks: As for :meth:`Workflows.simulate`.

    Returns:
        dict: The impact answer, plus ``origins`` (sample index ->
            ``{"detect_id"}``) and ``sampling`` (``scanned``, ``sampled``,
            ``skipped`` reasons with counts, ``window``).

    Raises:
        ValidationError: If an argument is invalid, or no detection maps to a sample.
        WorkflowsError: On any Workflows API failure.
        LimaCharlieError: If the detections cannot be read.
    """
    _check_source(source)
    declared = declared_inputs(source)
    check_mapping(mapping, declared)
    check_detection_window(start, end)
    if isinstance(scan_limit, bool) or not isinstance(scan_limit, int) or not 1 <= scan_limit <= MAX_DETECTIONS_SCANNED:
        raise ValidationError(f"scan_limit must be 1 to {MAX_DETECTIONS_SCANNED}")
    if mocks is not None:
        _check_mocks(mocks)
    detections = workflows._org.get_detections(start, end, limit=scan_limit, category=category)
    mapped = samples_from_detections(_bounded(detections, scan_limit), mapping, declared,
                                     base_inputs=base_inputs, limit=limit)
    sampling = {
        "window": {"start": start, "end": end},
        "scanned": mapped["scanned"],
        "sampled": len(mapped["samples"]),
        "skipped": mapped["skipped"],
    }
    if not mapped["samples"]:
        raise ValidationError(
            f"no detection in the window maps to the declared inputs ({mapped['scanned']} read; skipped: "
            + (", ".join(f"{k} x{v}" for k, v in sorted(mapped["skipped"].items())) or "none") + ")")
    result = workflows.impact(source, mapped["samples"], mocks=mocks)
    return {**result, "origins": mapped["origins"], "sampling": sampling}


def _bounded(items: Iterable[Any], n: int) -> Iterator[Any]:
    """Yield at most ``n`` items, never pulling one more from ``items``."""
    return itertools.islice(items, n)


# ---------------------------------------------------------------------------
# Typed fixtures
# ---------------------------------------------------------------------------

def load_fixtures(doc: Any, declared: dict[str, str]) -> list[dict[str, Any]]:
    """Check a fixtures document against a source's declared inputs, locally.

    The document is ``{"cases": [{"name", "inputs", "mocks"?, "expect":
    {"state"?, "steps"?, "reason"?, "issues"?}}]}``: ``state`` one of
    :data:`SIMULATION_STATES`, ``steps`` step id -> expected step state,
    ``issues`` the expected issue codes (in any order).

    Args:
        doc: The parsed fixtures document.
        declared: The source's inputs (see :func:`declared_inputs`).

    Returns:
        list: The cases, each with ``input_issues`` (empty when its inputs
            fit the declared types).

    Raises:
        ValidationError: If the document or a case is malformed.
    """
    cases = doc.get("cases") if isinstance(doc, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValidationError("fixtures must be an object with a non-empty \"cases\" list")
    if len(cases) > MAX_FIXTURE_CASES:
        raise ValidationError(f"fixtures hold {len(cases)} cases; the limit is {MAX_FIXTURE_CASES}")
    names: set[str] = set()
    out = []
    for i, case in enumerate(cases):
        where = f"cases[{i}]"
        if not isinstance(case, dict):
            raise ValidationError(f"{where} must be an object")
        unknown = sorted(set(case) - _CASE_KEYS)
        if unknown:
            raise ValidationError(f"{where}: unknown field(s): {', '.join(unknown)}")
        name = case.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise ValidationError(f"{where}.name must be a non-empty string of at most 128 characters")
        if name in names:
            raise ValidationError(f"{where}: the case name {name!r} is used twice")
        names.add(name)
        expect = case.get("expect")
        if not isinstance(expect, dict) or not expect:
            raise ValidationError(f"{where}.expect must be a non-empty object")
        unknown = sorted(set(expect) - _EXPECT_KEYS)
        if unknown:
            raise ValidationError(f"{where}.expect: unknown field(s): {', '.join(unknown)}")
        if "state" in expect and expect["state"] not in SIMULATION_STATES:
            raise ValidationError(f"{where}.expect.state must be one of {', '.join(SIMULATION_STATES)}")
        steps = expect.get("steps")
        if steps is not None and (not isinstance(steps, dict)
                                  or not all(isinstance(v, str) and v for v in steps.values())):
            raise ValidationError(f"{where}.expect.steps must map step ids to states")
        if "reason" in expect and not isinstance(expect["reason"], str):
            raise ValidationError(f"{where}.expect.reason must be a string")
        issues = expect.get("issues")
        if issues is not None and (not isinstance(issues, list) or not all(isinstance(c, str) for c in issues)):
            raise ValidationError(f"{where}.expect.issues must be a list of issue codes")
        mocks = case.get("mocks", {})
        _check_mocks(mocks)
        inputs = case.get("inputs", {})
        out.append({"name": name, "inputs": inputs, "mocks": mocks, "expect": expect,
                    "input_issues": check_inputs(declared, inputs)})
    return out


def compare_simulation(expect: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare a simulation with a case's expectations.

    Args:
        expect: The case's ``expect``.
        result: The simulation answer.

    Returns:
        list: Mismatches (``path``, ``expected``, ``actual``): states,
            reasons and issue codes only, never outputs.
    """
    failures = []
    if "state" in expect and result.get("state") != expect["state"]:
        failures.append({"path": "state", "expected": expect["state"], "actual": result.get("state")})
    if "reason" in expect:
        actual = result.get("reason")
        if actual is None:
            actual = next((s.get("reason") for s in result.get("steps") or []
                           if isinstance(s, dict) and s.get("reason")), None)
        if actual != expect["reason"]:
            failures.append({"path": "reason", "expected": expect["reason"], "actual": actual})
    steps = {s.get("step"): s.get("state") for s in result.get("steps") or [] if isinstance(s, dict)}
    for step, state in sorted((expect.get("steps") or {}).items()):
        if steps.get(step) != state:
            failures.append({"path": f"steps.{step}", "expected": state, "actual": steps.get(step)})
    if "issues" in expect:
        actual_codes = sorted(str(i.get("code")) for i in result.get("issues") or [] if isinstance(i, dict))
        if actual_codes != sorted(expect["issues"]):
            failures.append({"path": "issues", "expected": sorted(expect["issues"]), "actual": actual_codes})
    return failures


def run_fixtures(workflows: Workflows, source: str, doc: Any) -> dict[str, Any]:
    """Run typed regression fixtures against a source through simulation. Needs ``workflow.set``.

    Each case's inputs are checked against the declared types first; a case
    that does not fit fails without a call. The others are simulated one by
    one (side-effect free: nothing runs or is stored). The report holds
    states and issue codes, never inputs, mocks or outputs.

    Args:
        workflows: The client.
        source: The exact workflow source text.
        doc: The parsed fixtures document (see :func:`load_fixtures`).

    Returns:
        dict: ``sha256``, ``passed``, ``failed`` and ``cases`` (each
            ``name``, ``ok``, ``state`` and ``failures``).

    Raises:
        ValidationError: If the source or the fixtures are malformed.
        WorkflowsError: On any API failure.
    """
    _check_source(source)
    cases = load_fixtures(doc, declared_inputs(source))
    report = []
    for case in cases:
        if case["input_issues"]:
            report.append({"name": case["name"], "ok": False, "state": None,
                           "failures": [{"path": i["path"], "expected": "fixture inputs fit the source",
                                         "actual": f"{i['code']}: {i['message']}"} for i in case["input_issues"]]})
            continue
        result = workflows.simulate(source, inputs=case["inputs"], mocks=case["mocks"])
        failures = compare_simulation(case["expect"], result)
        report.append({"name": case["name"], "ok": not failures, "state": result.get("state"), "failures": failures})
    passed = sum(1 for r in report if r["ok"])
    return {"sha256": source_sha256(source), "passed": passed, "failed": len(report) - passed, "cases": report}


# ---------------------------------------------------------------------------
# Preflight and stages
# ---------------------------------------------------------------------------

def _source_triggers(text: str | None) -> tuple[bool, bool]:
    """Whether a source declares a webhook and a schedule trigger."""
    try:
        doc = json.loads(text) if text else None
    except ValueError:
        return False, False
    triggers = doc.get("triggers") if isinstance(doc, dict) else None
    if not isinstance(triggers, dict):
        return False, False
    return bool(triggers.get("webhook")), bool(triggers.get("schedule"))


def preflight(
    workflows: Workflows,
    name: str,
    *,
    expected_sha256: str | None = None,
    expected_policy_sha256: str | None = None,
) -> dict[str, Any]:
    """Report whether a workflow's source and policy agree, reading only.

    Needs ``workflow.get`` and ``workflow_policy.get``; a record the
    credentials may not read is reported (``unauthorized``), and so is a
    region that does not serve Workflows (``unsupported_region``). Nothing is
    written or run, and no source or secret is returned.

    Issue codes: ``source_missing``, ``source_disabled``, ``source_invalid``,
    ``policy_missing``, ``policy_disabled``, ``digest_mismatch`` (neither the
    source nor a kept revision is approved), ``draft_pending`` (the policy
    approves an earlier revision, which runs), ``no_trigger``,
    ``unexpected_source`` / ``unexpected_policy`` (drift from the expected
    digests), ``unauthorized``, ``unsupported_region``.

    Args:
        workflows: The client.
        name: The workflow name.
        expected_sha256: The source digest you mean to have deployed.
        expected_policy_sha256: The digest the policy should pin (the stage
            this org is in).

    Returns:
        dict: ``oid``, ``name``, ``supported``, ``source`` and ``policy``
            (each ``present``, ``enabled``, ``sha256``), ``approved_revision``,
            ``records_ready`` and ``issues`` (each ``path``, ``code``,
            ``message``).

    Raises:
        ValidationError: If an argument has the wrong shape.
        LimaCharlieError: On a failure that is not one of the reported ones.
    """
    check_name(name)
    if expected_sha256 is not None:
        _check_sha(expected_sha256)
    if expected_policy_sha256 is not None:
        _check_sha(expected_policy_sha256)
    org = workflows._org
    src_path, pol_path = f"{WORKFLOW_HIVE}/{name}", f"{POLICY_HIVE}/{name}"
    out: dict[str, Any] = {
        "oid": workflows.oid, "name": name, "supported": True,
        "source": {"present": False, "enabled": False, "sha256": None},
        "policy": {"present": False, "enabled": False, "sha256": None},
        "approved_revision": False, "records_ready": False, "issues": [],
    }

    def issue(path: str, code: str, message: str) -> None:
        out["issues"].append({"path": path, "code": code, "message": message})

    def read(hive: str, path: str) -> Any:
        try:
            return Hive(org, hive).get(name)
        except LimaCharlieError as exc:
            if _lc_error_code(exc) == "UNKNOWN_HIVE":
                out["supported"] = False
            elif is_record_not_found(exc):
                return None
            elif is_permission_denied(exc):
                issue(path, "unauthorized", f"the credentials may not read this record; it needs {hive}.get")
            else:
                raise
            return None

    src = read(WORKFLOW_HIVE, src_path)
    pol = read(POLICY_HIVE, pol_path) if out["supported"] else None
    if not out["supported"]:
        out["issues"] = [{"path": src_path, "code": "unsupported_region",
                          "message": "Workflows are not enabled in this organization's region"}]
        return out

    known = set()
    text = None
    if src is not None:
        out["source"]["present"] = True
        out["source"]["enabled"] = bool(src.enabled)
        data = src.data or {}
        if not isinstance(data.get("source"), str) or not data["source"]:
            issue(src_path, "source_invalid", "the stored record has no source text")
        else:
            text = data["source"]
            out["source"]["sha256"] = source_sha256(text)
            try:
                known = {out["source"]["sha256"]} | {source_sha256(r) for r in source_revisions(data)}
            except WorkflowsError:
                issue(src_path, "source_invalid", "the stored revisions are not a list of source texts")
                known = {out["source"]["sha256"]}
        if not src.enabled:
            issue(src_path, "source_disabled", "the source record is disabled")
    elif not any(i["path"] == src_path for i in out["issues"]):
        issue(src_path, "source_missing", "there is no source record")

    approved = startable = False
    if pol is not None:
        policy = pol.data or {}
        pinned = policy.get("sha256") if isinstance(policy.get("sha256"), str) else None
        out["policy"] = {"present": True, "enabled": bool(pol.enabled), "sha256": pinned}
        if not pol.enabled:
            issue(pol_path, "policy_disabled", "the policy record is disabled")
        if pinned and pinned in known:
            approved = True
            if pinned != out["source"]["sha256"]:
                out["approved_revision"] = True
                issue(src_path, "draft_pending",
                      "the policy approves an earlier revision, which runs; the stored source is a draft awaiting approval")
        elif out["source"]["sha256"]:
            issue(pol_path, "digest_mismatch",
                  "the policy approves another source: neither the stored source nor any revision it keeps")
        webhook, schedule = _source_triggers(text)
        startable = bool(policy.get("allow_manual") is True or policy.get("dr_rules")
                         or policy.get("allow_subflow") is True
                         or (webhook and policy.get("webhook_secret"))
                         or (schedule and policy.get("allow_schedule") is True))
        if not startable:
            issue(pol_path, "no_trigger",
                  "nothing can start the workflow: no manual start, D&R rule, allowed schedule, webhook or subflow")
        if expected_policy_sha256 is not None and pinned != expected_policy_sha256:
            issue(pol_path, "unexpected_policy", "the policy does not pin the expected digest")
    elif not any(i["path"] == pol_path for i in out["issues"]):
        issue(pol_path, "policy_missing", "there is no policy record: the workflow is a draft")
        if expected_policy_sha256 is not None:
            issue(pol_path, "unexpected_policy", "the policy does not pin the expected digest")

    expected_ok = expected_sha256 is None or out["source"]["sha256"] == expected_sha256
    if not expected_ok and out["source"]["sha256"]:
        issue(src_path, "unexpected_source", "the stored source is not the expected one")
    policy_ok = expected_policy_sha256 is None or out["policy"]["sha256"] == expected_policy_sha256
    out["records_ready"] = bool(
        text and out["source"]["enabled"] and out["policy"]["present"] and out["policy"]["enabled"]
        and approved and startable and expected_ok and policy_ok
        and not any(i["code"] == "source_invalid" for i in out["issues"]))
    return out


#: The most organizations one stages check reads.
MAX_STAGE_ORGS = 1000


def check_stages(doc: Any) -> list[dict[str, Any]]:
    """Check a rollout's stages, locally.

    Each stage is ``{"name", "orgs": [oid, ...], "pin": "<sha256>"}``: the
    digest every org of the stage should have its policy pin. An org may be
    in one stage only. Stages are declared, never computed.

    Args:
        doc: ``{"stages": [...]}``.

    Returns:
        list: The stages.

    Raises:
        ValidationError: If the stages are malformed.
    """
    stages = doc.get("stages") if isinstance(doc, dict) else None
    if not isinstance(stages, list) or not stages:
        raise ValidationError("the rollout must hold a non-empty \"stages\" list")
    seen_orgs: dict[str, str] = {}
    names: set[str] = set()
    out = []
    for i, stage in enumerate(stages):
        where = f"stages[{i}]"
        if not isinstance(stage, dict) or sorted(set(stage) - {"name", "orgs", "pin"}):
            raise ValidationError(f"{where} must be an object with name, orgs and pin")
        name = stage.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValidationError(f"{where}.name must be a unique non-empty string")
        names.add(name)
        pin = _check_sha(stage.get("pin"))
        orgs = stage.get("orgs")
        if not isinstance(orgs, list) or not orgs or not all(isinstance(o, str) and o for o in orgs):
            raise ValidationError(f"{where}.orgs must be a non-empty list of organization ids")
        for oid in orgs:
            if oid in seen_orgs:
                raise ValidationError(f"organization {oid} is in stages {seen_orgs[oid]!r} and {name!r}")
            seen_orgs[oid] = name
        out.append({"name": name, "orgs": list(orgs), "pin": pin})
    if len(seen_orgs) > MAX_STAGE_ORGS:
        raise ValidationError(f"the rollout names {len(seen_orgs)} organizations; the limit is {MAX_STAGE_ORGS}")
    return out


def stages_preflight(
    workflows_for: Any,
    name: str,
    stages: list[dict[str, Any]],
    *,
    expected_sha256: str | None = None,
    concurrency: int = 8,
) -> dict[str, Any]:
    """Preflight every org of a rollout against its stage's pinned digest, reading only.

    Args:
        workflows_for: Called with an organization id, returns the
            :class:`Workflows` client for it.
        name: The workflow name.
        stages: From :func:`check_stages`.
        expected_sha256: The source digest every org should store.
        concurrency: Organizations read at once (1 to 16).

    Returns:
        dict: ``stages``: each ``name``, ``pin``, ``ready`` (orgs whose
            records are ready on the pinned digest), ``total`` and ``orgs``
            (each ``oid`` and its ``preflight``, or ``error`` when the org
            could not be read). One org's failure never stops the others.

    Raises:
        ValidationError: If an argument has the wrong shape.
    """
    from concurrent.futures import ThreadPoolExecutor

    check_name(name)
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 16:
        raise ValidationError("concurrency must be 1 to 16")

    def one(oid: str, pin: str) -> dict[str, Any]:
        try:
            return {"oid": oid, "preflight": preflight(
                workflows_for(oid), name, expected_sha256=expected_sha256, expected_policy_sha256=pin)}
        except LimaCharlieError as exc:
            return {"oid": oid, "error": exc.raw_message, "status": exc.status_code}
        except (OSError, HTTPException):
            return {"oid": oid, "error": "no answer from the service", "status": None}

    jobs = [(s, oid) for s in stages for oid in s["orgs"]]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda job: one(job[1], job[0]["pin"]), jobs))
    out = []
    for stage in stages:
        rows = [r for (s, _), r in zip(jobs, results) if s is stage]
        ready = sum(1 for r in rows if r.get("preflight", {}).get("records_ready"))
        out.append({"name": stage["name"], "pin": stage["pin"], "ready": ready, "total": len(rows), "orgs": rows})
    return {"workflow": name, "stages": out}
