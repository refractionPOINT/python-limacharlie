"""Plan cross-organization Workflows without accessing any destination.

Use a top-level action's ``organization`` or a ``for_each_org`` step's
``targets`` to pair each destination OID with an API-key Secret reference.
The controller owns the Secrets, policies, approvals, run IDs and usage.
The service rechecks the policy and key at dispatch. Local checks only
cover organization targeting, not the entire catalog or workflow grammar.
"""

from __future__ import annotations

import re
from typing import Any, Callable, TYPE_CHECKING

from ..errors import LimaCharlieError, ValidationError
from ._workflow_json import load_json
from .hive import is_permission_denied, is_record_not_found
from .workflows import (
    SHA256_RE, TERMINAL_RUN_STATES, WORKFLOW_NAME_RE, Workflows, WorkflowsError,
    _check_id, _check_inputs_size, _check_source, _no_duplicate_keys, _reject_json_constant,
    check_name, source_sha256,
)

if TYPE_CHECKING:
    from .organization import Organization


CAPABILITY = "multi_org"
MAX_ORGANIZATIONS = 2000
RETRYABLE_STATES = ("skipped", "blocked", "failed", "cancelled", "expired")
_SENSOR_ACTIONS = ("sensor.get", "sensor.verify", "sensor.isolate")
_TARGETED_USES = ("lc", "extension", *_SENSOR_ACTIONS)
_PREPARATION = ("transform", "map", "filter")
_BATCH_FIELDS = {"targets", "oids", "max_organizations", "concurrency", "stop_after_failures"}
_RETIRED = {"fleet", "fleets", "role", "delegation", "delegations", "remote_workflow", "remote_workflows"}
_ORG_FIELDS = (_RETIRED - {"role"}) | {"organization", "organizations", "organization_keys"}
_OID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SECRET = re.compile(r"hive://secret/([^/\\${}\s\x00-\x1f\x7f-\x9f\ud800-\udfff]+)")
_REF = re.compile(r"\$[a-z][a-z0-9_-]{0,63}(?:\.[A-Za-z0-9_-]{1,64}){1,15}")
_ACTION = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*")
_EXTENSION = re.compile(r"[a-z][a-z0-9_-]{0,63}/[a-z][a-z0-9_-]{0,63}")
_RESPONDER = re.compile(r"apikey:[0-9a-f]{64}")
_ROUTING = {"oid", "org", "org_id", "organization", "organization_id", "target_oid", "region", "gateway", "route"}
_SENSITIVE = re.compile(r"secret|passw(?:or)?d|api[-_ ]?key|token|authorization|credential|private[-_ ]?key|"
                        r"cookie|identity|jwt|oauth|passphrase", re.I)
_SECRET_URI = re.compile(r"hive://secret/", re.I)
_CREDENTIAL = re.compile(
    r"hive://secret|^(?:basic|bearer)\s+\S+|\b[a-z][a-z0-9+.-]*://[^/\s@]+@|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\beyJ[\w-]{10,}\.[\w-]{10,}\.|"
    r"\b(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S{6,}", re.I)

# Offline approval and extension checks for LC operations. The controller
# still validates action availability, arguments and effective permissions.
_LC_WRITES = {
    "sensor.tag.add", "sensor.tag.remove", "sensor.release", "case.create", "case.update",
    "case.ingest_detection", "case.note", "case.add_entity", "case.assign", "feedback.notify",
    "feedback.ask", "reliable_task.create", "ai_agent.run", "playbook.run", "rule.set_enabled",
    "cloud.finding.resolve", "email.bulk.execute", "email.message.quarantine", "email.message.restore",
    "email.message.banner", "email.message.unbanner", "email.message.release",
    "email.message.move_to_spam", "email.message.trash",
}
_LC_EXTENSIONS = {
    "case.create": "ext-cases/create_case", "case.update": "ext-cases/update_case",
    "case.ingest_detection": "ext-cases/ingest_detection", "case.count": "ext-cases/get_case_count",
    "feedback.notify": "ext-feedback/request_acknowledgement", "feedback.ask": "ext-feedback/request_question",
    "reliable_task.create": "ext-reliable-tasking/task", "reliable_task.list": "ext-reliable-tasking/list",
    "playbook.run": "ext-playbook/run_playbook",
}


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _key(value: Any) -> None:
    match = _SECRET.fullmatch(value) if isinstance(value, str) else None
    if not match or len(match[1].encode("utf-8")) > 256:
        raise ValidationError("expected a literal controller Secret reference hive://secret/<name>")


def check_organization_keys(values: Any) -> list[str]:
    """Check the allowlist without resolving any Secret.

    Args:
        values: Literal controller Secret URIs.

    Returns:
        list: The references in the supplied order.

    Raises:
        ValidationError: For invalid, duplicate or excessive grants.
    """
    if not isinstance(values, list) or len(values) > MAX_ORGANIZATIONS:
        raise ValidationError("organization_keys must be a list of at most 2000 references")
    for value in values:
        _key(value)
    if len(set(values)) != len(values):
        raise ValidationError("organization_keys must be distinct")
    return values.copy()


def _oid(value: Any, controller: str | None = None) -> str:
    if not _matches(_OID, value) or not value.strip("0-"):
        raise ValidationError("expected a canonical lowercase nonzero organization UUID")
    if value == controller:
        raise ValidationError("omit organization to act in the controller itself")
    return value


def _pair(value: Any, controller: str | None, *, allow_ref: bool = False) -> None:
    if not isinstance(value, dict) or set(value) != {"oid", "api_key"}:
        raise ValidationError("expected exactly oid and api_key")
    _key(value["api_key"])
    if not (allow_ref and _matches(_REF, value["oid"])):
        _oid(value["oid"], controller)


def _targets(values: Any, controller: str | None) -> dict[str, dict[str, str]]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_ORGANIZATIONS:
        raise ValidationError("declare 1 to 2000 targets within the 128 KiB source limit")
    by_oid = {}
    for target in values:
        _pair(target, controller)
        if target["oid"] in by_oid:
            raise ValidationError("targets must have distinct organization IDs")
        by_oid[target["oid"]] = target
    return by_oid


def _select(declared: dict[str, Any], oids: Any, maximum: int) -> list[dict[str, str]]:
    if not isinstance(oids, list) or not 1 <= len(oids) <= maximum:
        raise ValidationError("select a nonempty list within max_organizations. Nothing is truncated")
    for oid in oids:
        if _oid(oid) not in declared:
            raise ValidationError("every selected organization must be declared in targets")
    if len(set(oids)) != len(oids):
        raise ValidationError("select each organization only once")
    return [declared[oid] for oid in oids]


def _parse(source: str) -> dict[str, Any]:
    _check_source(source)
    try:
        doc = load_json(source, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_json_constant)
    except ValueError as exc:
        # Do not echo malformed input, even a duplicate property name.
        raise ValidationError("expected strict workflow JSON without duplicate keys") from exc
    if not isinstance(doc, dict):
        raise ValidationError("the workflow source must be a JSON object")
    return doc


def _unsafe(value: Any, *, pattern: re.Pattern[str] = _CREDENTIAL, targeted: bool = False) -> bool:
    # Inputs, mocks and library content may contain phishing URLs and other
    # evidence. Only apply the credential heuristic to organization workflows.
    if isinstance(value, str):
        return bool(pattern.search(value))
    if isinstance(value, (list, tuple)):
        return any(_unsafe(v, pattern=pattern, targeted=targeted) for v in value)
    if isinstance(value, dict):
        return any(not isinstance(k, str) or pattern.search(k) or re.fullmatch("api[-_ ]?key", k, re.I)
                   or (targeted and _SENSITIVE.search(k)) or _unsafe(v, pattern=pattern, targeted=targeted)
                   for k, v in value.items())
    return False


def _issue(path: str, code: str, message: str) -> dict[str, str]:
    return {"path": path, "code": code, "message": message}


def _action(step: dict[str, Any]) -> str:
    use, name = step.get("use"), step.get("action")
    if use == "lc" and _matches(_ACTION, name) and len(name) <= 96:
        return "lc." + name
    if use == "extension" and _matches(_EXTENSION, name):
        return "extension:" + name
    if use in _SENSOR_ACTIONS and "action" not in step:
        args = step.get("with")
        if not isinstance(args, dict) or set(args) != {"sid"} or not isinstance(args["sid"], str):
            raise ValidationError("a sensor step needs exactly one string argument named sid")
        return use
    raise ValidationError("expected a literal LC action or extension/action, or a supported sensor step")


def _arguments(args: Any) -> None:
    if not isinstance(args, dict) or any(key.lower() in _ROUTING for key in args) or _unsafe(args, targeted=True):
        raise ValidationError("with must be an object without route overrides or credentials")


def _batch(step: dict[str, Any], controller: str | None) -> dict[str, dict[str, str]]:
    if set(step) - _BATCH_FIELDS - {"id", "use", "workflow", "sha256", "with", "when"}:
        raise ValidationError("for_each_org takes explicit targets, a pinned workflow, with and batch options only")
    if not _matches(WORKFLOW_NAME_RE, step.get("workflow")) or not _matches(SHA256_RE, step.get("sha256")):
        raise ValidationError("pin a literal controller workflow name and lowercase SHA-256")
    for key, high, default in (("max_organizations", MAX_ORGANIZATIONS, None),
                               ("concurrency", 32, 4), ("stop_after_failures", MAX_ORGANIZATIONS, 1)):
        n = step.get(key, default)
        if type(n) is not int or not 1 <= n <= high:
            raise ValidationError(f"{key} must be an integer from 1 to {high}")
    declared = _targets(step.get("targets"), controller)
    selector = step.get("oids", list(declared))
    if not _matches(_REF, selector):
        _select(declared, selector, step["max_organizations"])
    return declared


def _organization_step(step: Any) -> bool:
    # Inspect step positions only. Event payloads can themselves describe
    # organizations, and local steps can use fields such as mode or role.
    return isinstance(step, dict) and (
        step.get("use") in ("remote_workflow", "for_each_org")
        or bool(_ORG_FIELDS.intersection(step)) or _nested(step))


def _nested(step: dict[str, Any]) -> bool:
    branches = step.get("branches")
    return _organization_step(step.get("do")) or (
        isinstance(branches, list) and any(_organization_step(c) for c in branches))


def _uses_organizations(doc: dict[str, Any]) -> bool:
    steps = doc.get("steps")
    return bool(_ORG_FIELDS.intersection(doc)) or (
        isinstance(steps, list) and any(_organization_step(step) for step in steps))


def _approval(steps: list[Any], i: int) -> None:
    step = steps[i]
    before = steps[i - 1] if i > 0 else None
    if (not isinstance(before, dict) or before.get("use") != "approval"
            or "when" in before or "when" in step):
        raise ValidationError("place an unconditional approval immediately before this unconditional write")
    if step["use"] == "sensor.isolate":
        after = steps[i + 1] if i + 1 < len(steps) else None
        if (not isinstance(after, dict) or after.get("use") != "sensor.verify" or "when" in after
                or after.get("organization") != step["organization"] or after.get("with") != step.get("with")
                or before.get("with") != step.get("with")):
            raise ValidationError("approve and verify isolation with the same sensor and destination")
    if step.get("action") == "sensor.release" and before.get("with") != step.get("with"):
        raise ValidationError("approve the same sensor before release")
    if step.get("action") == "email.bulk.execute":
        preview = steps[i - 2] if i >= 2 else None
        args = step.get("with", {})
        if (not isinstance(preview, dict) or preview.get("use") != "lc" or preview.get("action") != "email.bulk.preview"
                or "when" in preview or "on_error" in preview or preview.get("organization") != step.get("organization")
                or not isinstance(preview.get("with"), dict) or args.get("confirm") != f"${preview.get('id')}.confirm"
                or any(k not in args or args[k] != preview["with"].get(k) for k in ("action", "msg_uuids"))):
            raise ValidationError("approve the exact email preview and destination before execution")


def _lint(doc: dict[str, Any], controller: str | None, *, reusable: bool = False) -> list[dict[str, str]]:
    issues = []
    steps = doc.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        return [_issue("steps", "invalid_source", "provide 1 to 64 steps")]
    if isinstance(doc.get("policy"), dict) and "organization_keys" in doc["policy"]:
        return [_issue("policy.organization_keys", "invalid_field", "grant keys only in the controller policy")]
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return [_issue(f"steps[{i}]", "invalid_step", "expected a step object")]
    # A pinned reusable can act on a target without targeting syntax of
    # its own. Only the batch planner knows when it needs those checks.
    if not reusable and not _uses_organizations(doc):
        if _unsafe(doc, pattern=_SECRET_URI):
            return [_issue("source", "invalid_source", "remove API keys and Secret references outside destination pairs")]
        return []
    if doc.get("schema") != 1 or type(doc.get("schema")) is not int or not isinstance(doc.get("inputs"), dict):
        issues.append(_issue("source", "invalid_source", "use schema 1 and declare an inputs object"))
    if set(doc) & (_RETIRED | _BATCH_FIELDS | {"organization_keys", "organization", "organizations", "mode"}):
        issues.append(_issue("source", "invalid_field", "target steps explicitly and grant keys only in policy"))
    if _unsafe({k: v for k, v in doc.items() if k != "steps"}):
        issues.append(_issue("source", "invalid_source", "remove credentials outside destination pairs"))
    batch = [i for i, step in enumerate(steps) if step.get("use") == "for_each_org"]
    if len(batch) > 1:
        issues.append(_issue("steps", "invalid_step", "use at most one for_each_org"))
    seen = {"input"}
    for i, step in enumerate(steps):
        path = f"steps[{i}]"
        use = step.get("use")
        if not isinstance(use, str) or not use:
            issues.append(_issue(path + ".use", "invalid_step", "expected a step kind"))
        if (use == "remote_workflow" or set(step) & (_RETIRED | {"mode", "organization_keys", "organizations"})
                or (use != "for_each_org" and _BATCH_FIELDS.intersection(step))):
            issues.append(_issue(path, "invalid_step", "use organization on direct steps or targets on for_each_org"))
        if _nested(step):
            issues.append(_issue(path, "invalid_step", "only top-level actions may target another organization"))
        if batch and i < batch[0] - 1 and use not in _PREPARATION:
            issues.append(_issue(path, "invalid_step", "only transform, map and filter may precede batch approval"))

        # Remove only closed, separately checked pairs. No dotted path, nested
        # object or array in arbitrary data can obtain the same exemption.
        data = step.copy()
        targeted = "organization" in step or use == "for_each_org"
        if targeted:
            try:
                _arguments(step.get("with", {}))
                if use == "for_each_org":
                    _batch(step, controller)
                    data.pop("targets")
                    selector = step.get("oids")
                    write = True
                else:
                    if batch or use not in _TARGETED_USES:
                        raise ValidationError("target a top-level LC, extension or sensor step outside a batch workflow")
                    pair = step["organization"]
                    _pair(pair, controller, allow_ref=True)
                    data.pop("organization")
                    selector = pair["oid"]
                    try:
                        _action(step)
                    except ValidationError as exc:
                        issues.append(_issue(path + ".action", "invalid_step", exc.raw_message))
                        continue
                    write = use in ("extension", "sensor.isolate") or step.get("action") in _LC_WRITES
                if _matches(_REF, selector):
                    root, name, *_ = selector[1:].split(".")
                    inputs = doc.get("inputs")
                    if root not in seen or (root == "input" and (not isinstance(inputs, dict) or name not in inputs)):
                        raise ValidationError("reference an existing input or earlier step")
                if write:
                    try:
                        _approval(steps, i)
                    except ValidationError as exc:
                        issues.append(_issue(path, "approval_required", exc.raw_message))
            except ValidationError as exc:
                issues.append(_issue(path, "invalid_step", exc.raw_message))
                continue
        if use == "signal" and _matches(_RESPONDER, data.get("responder")):
            # A private responder ID is public, unlike an API key.
            data.pop("responder")
        if _unsafe(data, targeted=targeted):
            issues.append(_issue(path, "invalid_source", "remove credentials outside destination pairs"))
        name = step.get("id")
        if not _matches(WORKFLOW_NAME_RE, name) or name in seen:
            issues.append(_issue(path + ".id", "invalid_step", "use a unique lowercase step ID"))
        else:
            seen.add(name)
    return issues


def lint_source(source: str, *, controller_oid: str | None = None) -> list[dict[str, str]]:
    """Check organization targeting locally without making any requests.

    Args:
        source: Exact JSON source text.
        controller_oid: Controller organization to exclude, when known.

    Returns:
        list: Issues with path, code and message. An empty list passes local checks.
    """
    try:
        return _lint(_parse(source), controller_oid)
    except ValidationError as exc:
        return [_issue("source", "invalid_source", exc.raw_message)]


def organization_status(run: dict[str, Any]) -> dict[str, Any]:
    """Read approval scope and receipts, with every run ID in the controller.

    Args:
        run: Run returned by Workflows.get_run.

    Returns:
        dict: Run ID, state, scope, target receipts, counts and optional organization_parent.

    Raises:
        WorkflowsError: If the organization metadata is malformed or ambiguous.
    """
    scope = run.get("organization_scope")
    parent = run.get("organization_parent")
    rows = run.get("organization_runs", [])
    counts: dict[str, int] = {}
    seen = set()
    try:
        if "organization_scope" in run:
            if not isinstance(scope, dict) or set(scope) != {"step", "targets"}:
                raise ValidationError("invalid organization_scope")
            check_name(scope["step"])
            _targets(scope["targets"], None)
        if "organization_parent" in run:
            if not isinstance(parent, dict) or set(parent) != {"run_id", "workflow", "step", "oid"}:
                raise ValidationError("invalid organization_parent")
            _oid(parent["oid"])
            check_name(parent["step"])
            check_name(parent["workflow"])
            _check_id("run_id", parent["run_id"])
        if not isinstance(rows, list):
            raise ValidationError("invalid organization_runs")
        for row in rows:
            if not isinstance(row, dict) or set(row) - {"step", "oid", "state", "reason", "run_id"}:
                raise ValidationError("invalid receipt")
            key = (check_name(row.get("step")), _oid(row.get("oid")))
            if key in seen:
                raise ValidationError("duplicate receipt")
            seen.add(key)
            if "run_id" in row:
                _check_id("run_id", row["run_id"])
            if "reason" in row:
                _check_id("reason", row["reason"])
            state = check_name(row.get("state"))
            counts[state] = counts.get(state, 0) + 1
        if "run_id" in run:
            _check_id("run_id", run["run_id"])
        if "state" in run:
            check_name(run["state"])
    except ValidationError:
        raise WorkflowsError("invalid organization metadata in controller run", status_code=200) from None
    return {"run_id": run.get("run_id"), "state": run.get("state"), "scope": scope,
            "targets": rows, "counts": dict(sorted(counts.items())), "organization_parent": parent}


def retry_subset(run: dict[str, Any], source: str) -> dict[str, Any]:
    """Suggest a subset for review without submitting or approving work.

    Args:
        run: Finished controller batch run with per-organization receipts.
        source: Exact source revision used by this run.

    Returns:
        dict: Original run_id, workflow and sha256, retry candidates, unknown
            outcomes to reconcile, other states and a partial inputs object
            only for a direct input selector.

    Raises:
        ValidationError: For active runs, mismatched sources or inconsistent subsets.
        WorkflowsError: For malformed run metadata.
    """
    status = organization_status(run)
    if status["state"] not in TERMINAL_RUN_STATES:
        raise ValidationError("wait for a finished run before reviewing retries")
    run_id = _check_id("run_id", status["run_id"])
    workflow = check_name(run.get("workflow"))
    digest = source_sha256(source)
    if run.get("sha256") != digest:
        raise ValidationError("source digest does not match this run")
    doc = _parse(source)
    if _lint(doc, None):
        raise ValidationError("resolve organization lint errors before reviewing retries")
    batch = next((s for s in doc["steps"] if s.get("use") == "for_each_org"), None)
    rows = status["targets"]
    if not batch or not rows or any(row["step"] != batch["id"] for row in rows):
        raise ValidationError("retry requires receipts from the pinned for_each_org step")
    declared = _batch(batch, None)
    selector = batch.get("oids", list(declared))
    received = [row["oid"] for row in rows]
    _select(declared, received, batch["max_organizations"])
    if isinstance(selector, list) and any(oid not in selector for oid in received):
        raise ValidationError("receipt outside the declared subset")
    out: dict[str, Any] = {
        "run_id": run_id, "workflow": workflow, "sha256": digest,
        "retry": [], "reconcile": [], "completed": [], "denied": [], "pending": [],
    }
    for row in rows:
        state = row["state"]
        if state == "unknown":
            group = "reconcile"
        elif state in RETRYABLE_STATES:
            group = "retry"
        elif state in ("completed", "denied"):
            group = state
        else:
            group = "pending"
        out[group].append(row["oid"])
    out["inputs"] = None
    out["note"] = ("Verify the policy still pins this digest. Review partial effects before retrying. "
                   "Reconcile unknown outcomes separately. "
                   "No run was started.")
    if isinstance(selector, str) and re.fullmatch(r"\$input\.[a-z][a-z0-9_-]{0,63}", selector):
        if out["retry"]:
            out["inputs"] = {selector.split(".")[1]: out["retry"].copy()}
    else:
        out["note"] += " This source has no direct subset input. Do not rerun the whole batch."
    return out


def _resolve(value: Any, inputs: dict[str, Any]) -> Any:
    if not _matches(_REF, value):
        return value
    if not value.startswith("$input."):
        raise ValidationError("the destination depends on an earlier step and is unknown before execution")
    result: Any = inputs
    for key in value.split(".")[1:]:
        if isinstance(result, dict) and key in result:
            result = result[key]
        elif isinstance(result, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(result):
            result = result[int(key)]
        else:
            raise ValidationError("the supplied inputs do not contain the destination reference")
    return result


def _read(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        record = fn()
    except LimaCharlieError as exc:
        if is_permission_denied(exc) or exc.status_code in (401, 403):
            raise ValidationError("controller record unreadable (permission denied)") from None
        if is_record_not_found(exc) or exc.status_code == 404:
            raise ValidationError("controller record or pinned revision missing") from None
        raise ValidationError("controller read failed") from None
    if not isinstance(record, dict):
        raise ValidationError("invalid controller response")
    if record.get("enabled", True) is not True:
        raise ValidationError("controller record disabled")
    return record


def _extension(step: dict[str, Any], policy: dict[str, Any]) -> None:
    extension = step["action"] if step["use"] == "extension" else _LC_EXTENSIONS.get(step.get("action"))
    allowed = policy.get("extensions")
    if extension and (not isinstance(allowed, list) or extension not in allowed):
        raise ValidationError(f"the policy does not grant {extension}")


class WorkflowOrganizations:
    """Plan organization dispatch using only the controller's Workflows client."""

    def __init__(self, org: Organization) -> None:
        self._wf = Workflows(org)

    def _policy(self, name: str, digest: str) -> dict[str, Any]:
        policy = _read(lambda: self._wf.get_policy(name)).get("policy")
        if not isinstance(policy, dict) or "fleets" in policy:
            raise ValidationError("invalid controller policy")
        if policy.get("paused"):
            raise ValidationError("the policy is paused")
        if policy.get("sha256") != digest:
            raise ValidationError("the policy does not approve this exact source")
        check_organization_keys(policy.get("organization_keys", []))
        return policy

    def _child(self, step: dict[str, Any]) -> dict[str, Any]:
        name, digest = step["workflow"], step["sha256"]
        policy = self._policy(name, digest)
        if (policy.get("allow_subflow") is not True or policy.get("max_active")
                or policy.get("max_starts_per_hour")):
            raise ValidationError("reusable policy needs allow_subflow and no admission limits")
        record = _read(lambda: self._wf.get_workflow(name))
        sources = [record, *record.get("revisions", [])]
        source = next((r["source"] for r in sources if isinstance(r, dict) and isinstance(r.get("source"), str)
                       and source_sha256(r["source"]) == digest), None)
        if source is None:
            raise ValidationError("the pinned controller revision is missing")
        doc = _parse(source)
        if _lint(doc, self._wf.oid, reusable=True):
            raise ValidationError("invalid reusable source")
        actions = []
        for child in doc["steps"]:
            prompt = child.get("prompt") or {}
            if ("organization" in child or "do" in child or "branches" in child or not isinstance(prompt, dict)
                    or prompt.get("channel") or prompt.get("escalate_channel")):
                raise ValidationError("unsupported nesting, targeting or notification in reusable workflow")
            if child.get("use") in (*_PREPARATION, "branch", "jump", "approval", "wait"):
                continue
            actions.append(_action(child))
            _arguments(child.get("with", {}))
            _extension(child, policy)
        return {"state": "checked", "actions": actions}

    def _budget(self, name: str, units: int, issues: list[dict[str, str]]) -> dict[str, Any]:
        usage = _read(lambda: self._wf.get_run_usage(workflow=name))
        rows = usage.get("workflows")
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValidationError("invalid controller workflow usage")
        out = {"month": usage.get("month"), "max_units": units}
        for label, row in (("workflow", rows[0]), ("organization", usage.get("organization"))):
            if not isinstance(row, dict):
                raise ValidationError("missing controller usage")
            limit, used = row.get("limit"), row.get("units")
            if type(limit) is not int or type(used) is not int or limit < -1 or used < 0:
                raise ValidationError("invalid controller usage or cap")
            remaining = None if limit == -1 else max(0, limit - used)
            fits = remaining is None or units <= remaining
            out[label] = {"limit": limit, "units": used, "remaining": remaining, "fits": fits}
            if not fits:
                issues.append(_issue("budget", "over_budget",
                                     f"{units} units exceed the controller {label}'s {remaining} remaining units"))
        return out

    def plan(self, workflow: str, *, source: str | None = None,
             inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Resolve destinations and check controller policies and monthly run caps.

        Only controller sources, policies and usage are read. No Secret,
        token exchange, catalog lookup or target request is made. A passing
        plan cannot establish that a key works or that a run will start.

        Args:
            workflow: Controller workflow name.
            source: Exact text to review, defaulting to the controller draft.
            inputs: Caller-supplied inputs used to resolve destination references.

        Returns:
            dict: Target steps, references, policy, max_units, budget, issues,
                ok and target_api_key_access (always unverified).

        Raises:
            ValidationError: For an invalid workflow name.
        """
        check_name(workflow)
        issues: list[dict[str, str]] = []
        out: dict[str, Any] = {"workflow": workflow, "steps": [], "issues": issues, "ok": False,
                               "target_api_key_access": "unverified", "max_units": None,
                               "budget": {"state": "unknown"}}
        try:
            if source is None:
                source = _read(lambda: self._wf.get_workflow(workflow)).get("source")
            doc = _parse(source)
            out["sha256"] = source_sha256(source)
            issues.extend(_lint(doc, self._wf.oid))
            if issues:
                return out
            if inputs is None:
                inputs = {}
            if not isinstance(inputs, dict):
                raise ValidationError("expected an inputs object")
            _check_inputs_size(inputs)
            if _uses_organizations(doc) and _unsafe(inputs):
                raise ValidationError("remove credentials from organization workflow inputs")
        except ValidationError as exc:
            issues.append(_issue("source", "invalid_source", exc.raw_message))
            return out

        policy = None
        try:
            policy = self._policy(workflow, out["sha256"])
            keys = set(policy.get("organization_keys", []))
            out["policy"] = {"approved": True, "organization_keys": sorted(keys)}
        except ValidationError as exc:
            out["policy"] = {"state": "unchecked"}
            issues.append(_issue("policy", "not_approved", exc.raw_message))

        units: int | None = 1
        required = set()
        for i, step in enumerate(doc["steps"]):
            if "organization" not in step and step.get("use") != "for_each_org":
                continue
            path = f"steps[{i}]"
            entry: dict[str, Any] = {"step": step["id"], "use": step["use"], "targets": None}
            out["steps"].append(entry)
            if step["use"] == "for_each_org":
                units = None
                declared = {pair["oid"]: pair for pair in step["targets"]}
                required.update(pair["api_key"] for pair in step["targets"])
                entry.update(workflow=step["workflow"], sha256=step["sha256"],
                             max_organizations=step["max_organizations"], concurrency=step.get("concurrency", 4),
                             stop_after_failures=step.get("stop_after_failures", 1))
                try:
                    selected = _resolve(step.get("oids", list(declared)), inputs)
                    entry["targets"] = _select(declared, selected, step["max_organizations"])
                    units = len(entry["targets"])
                except ValidationError as exc:
                    issues.append(_issue(path + ".oids", "invalid_target", exc.raw_message))
                try:
                    entry["child"] = self._child(step)
                except ValidationError as exc:
                    entry["child"] = {"state": "refused"}
                    issues.append(_issue(path + ".workflow", "invalid_child", exc.raw_message))
            else:
                pair = step["organization"]
                required.add(pair["api_key"])
                entry["action"] = _action(step)
                try:
                    oid = _oid(_resolve(pair["oid"], inputs), self._wf.oid)
                    entry["targets"] = [{"oid": oid, "api_key": pair["api_key"]}]
                except ValidationError as exc:
                    issues.append(_issue(path + ".organization.oid", "invalid_target", exc.raw_message))
                if policy is not None:
                    try:
                        _extension(step, policy)
                    except ValidationError as exc:
                        issues.append(_issue(path + ".action", "not_granted", exc.raw_message))
        if policy is not None:
            missing = sorted(required - keys)
            out["policy"]["missing_organization_keys"] = missing
            if missing:
                issues.append(_issue("policy.organization_keys", "not_granted",
                                     "the policy must grant every declared Secret, including unselected targets"))
        out["max_units"] = units
        if units is not None:
            try:
                out["budget"] = self._budget(workflow, units, issues)
            except ValidationError as exc:
                issues.append(_issue("budget", "unknown_budget", exc.raw_message))
        out["ok"] = not issues
        return out
