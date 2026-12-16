"""Multi-organization Workflows for LimaCharlie v2 (experimental).

A controller organization's workflow can act in other organizations of the
same regional site, but only where each of those organizations has said so
itself. Nothing here adds a permission, reads a credential of another
organization, or grants access through an Organization Group.

Two Hive records, both under the ``workflow_policy.*`` permissions (like
``workflow_table``) and both synced only when named (never by ``--all``):

- ``workflow_fleet/<slug>`` in the controller: ``{"oids": [...]}``, 1 to
  :data:`MAX_FLEET_OIDS` other organizations, never the controller itself. A
  named fleet is an explicit list: importing an Organization Group writes a
  snapshot of its member OIDs (:meth:`WorkflowFleets.import_group`), and a
  later change to the group changes nothing until someone imports it again.
- ``workflow_delegation/<role>`` in each target: the grant that lets one
  source organization's named workflows act here, with a local identity
  (``hive://secret/...`` of the target) and exact action names, and/or run
  target-local workflows pinned by digest. Without it a source can do
  nothing in the target.

A source workflow's policy names which fleets it may use with which roles
(``fleets``: fleet slug -> role slugs; see :func:`check_policy_fleets`).

A source (schema 1, catalog capability :data:`CAPABILITY`) reaches targets
three ways: an ``organization`` block on a top-level ``lc``, ``sensor.get``,
``sensor.verify``, ``sensor.isolate`` or ``extension`` step; a
``remote_workflow`` step; or one ``for_each_org`` step that runs an approved
workflow once per destination. :func:`lint_source` checks the parts of that
grammar the service can be expected to refuse, locally and before anything is
sent; the service decides.

Run metadata: ``GET /runs/{id}`` may carry ``organization_scope``,
``organization_runs`` and ``delegated_from``; :func:`organization_status`
reads them. :func:`retry_subset` builds the explicit OID list of a new run
that retries the tenants that did not finish, and never includes a tenant
whose outcome is ``unknown`` (a write that may have happened).

:meth:`WorkflowFleets.plan` is a client-side dry run: it resolves a run's
targets against the named fleet and the policy, and shows what it could read
of the budget and each target's grant. Whatever it cannot read is
``unknown``; the service checks the effective authority again on dispatch.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, TYPE_CHECKING

from ._workflow_json import load_json
from ..errors import LimaCharlieError, ValidationError
from .hive import Hive, is_permission_denied, is_record_not_found
from .workflows import (
    SHA256_RE,
    WORKFLOW_NAME_RE,
    Workflows,
    WorkflowsError,
    _CREATE_ONLY_ETAG,
    _quote,
    _record_errors,
    check_name,
    source_sha256,
)

if TYPE_CHECKING:
    from .organization import Organization


FLEET_HIVE = "workflow_fleet"
DELEGATION_HIVE = "workflow_delegation"
CAPABILITY = "multi_org"

MAX_FLEET_OIDS = 2000
MAX_DELEGATION_WORKFLOWS = 64
MAX_DELEGATION_ACTIONS = 128
MAX_REMOTE_WORKFLOWS = 64
MAX_POLICY_FLEETS = 32
MAX_FLEET_ROLES = 32
MAX_ORGANIZATIONS = 2000
MAX_CONCURRENCY = 32
DEFAULT_CONCURRENCY = 4
DEFAULT_STOP_AFTER_FAILURES = 1

SENSOR_ACTIONS = ("sensor.get", "sensor.verify", "sensor.isolate")
TARGETED_USES = ("lc", "extension") + SENSOR_ACTIONS
FOR_EACH_MODES = ("delegated", "remote")

# Steps allowed in a fleet coordinator before its approval.
_PRE_APPROVAL_USES = ("transform", "map", "filter")

# Per-target states of organization_runs: the run states and the fleet states.
ORGANIZATION_STATES = (
    "pending", "running", "waiting", "skipped", "blocked", "failed", "unknown",
    "completed", "denied", "cancelled", "expired",
)
# A new run may retry these: the target's run was never dispatched, was
# refused before it acted, or failed or was cancelled with nothing in doubt.
RETRYABLE_STATES = ("skipped", "blocked", "failed", "cancelled", "expired")

_SLUG_RE = WORKFLOW_NAME_RE
_OID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ZERO_OID = "00000000-0000-0000-0000-000000000000"
_SECRET_REF_RE = re.compile(r"^hive://secret/[^/\s]+$")
_BARE_ACTION_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
_EXT_ACTION_RE = re.compile(r"^extension:([a-z][a-z0-9_-]{0,63})/([a-z][a-z0-9_-]{0,63})$")
_REF_RE = re.compile(r"^\$[a-z][a-z0-9_-]{0,63}(\.[A-Za-z0-9_-]{1,64}){1,15}$")
_INPUT_REF_RE = re.compile(r"^\$input\.([A-Za-z0-9_-]{1,64})$")

_fleet_errors = _record_errors(
    "Fleets are the hive 'workflow_fleet': reading needs workflow_policy.get, writing workflow_policy.set, "
    "deleting workflow_policy.del.")
_delegation_errors = _record_errors(
    "Delegations are the hive 'workflow_delegation' of the target organization: reading needs "
    "workflow_policy.get, writing workflow_policy.set and secret.get on the identity, deleting "
    "workflow_policy.del. Granting remote_workflows also needs workflow_policy.get on each named "
    "workflow's enabled policy and secret.get on its identity and every secret it references, "
    "including shared connections' secrets, plus read access to referenced connections, tables, AI agents and fleets.")


# ---------------------------------------------------------------------------
# Strict JSON and field checks
# ---------------------------------------------------------------------------

def _strict_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        if value is None:
            raise ValueError(f"{key!r} is null")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def load_strict_json(text: str | bytes, what: str = "record") -> dict[str, Any]:
    """Parse a fleet or delegation record as strict JSON.

    Duplicate keys, ``null`` values, NaN or Infinity and a top-level value
    that is not an object are refused.

    Args:
        text: The JSON text.
        what: The name used in an error.

    Returns:
        dict: The object.

    Raises:
        ValidationError: If the text is not a strict JSON object.
    """
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"{what} is not UTF-8") from exc
    try:
        value = load_json(text, object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValidationError(f"{what} is not strict JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{what} must be a JSON object")
    for item in value.values():
        _no_null(item, what)
    return value


def _no_null(value: Any, what: str) -> None:
    if value is None:
        raise ValidationError(f"{what} must not hold null")
    if isinstance(value, list):
        for item in value:
            _no_null(item, what)


def check_oid(value: Any, field: str = "oid") -> str:
    """Check an organization ID: a canonical lowercase, nonzero UUID.

    Args:
        value: The OID.
        field: The name used in an error.

    Returns:
        str: The OID.

    Raises:
        ValidationError: If it is not a canonical lowercase nonzero UUID.
    """
    if not isinstance(value, str) or not _OID_RE.fullmatch(value) or value == _ZERO_OID:
        raise ValidationError(f"{field} must be a canonical lowercase, nonzero UUID, got {value!r}")
    return value


def _slug(field: str, value: Any) -> str:
    if not isinstance(value, str) or not _SLUG_RE.fullmatch(value):
        raise ValidationError(f"{field} must be a slug matching ^[a-z][a-z0-9_-]{{0,63}}$, got {value!r}")
    return value


def _unknown(field: str, data: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValidationError(f"{field}: unknown field(s): {', '.join(unknown)}")


def _list(field: str, values: Any, low: int, high: int) -> list[Any]:
    if not isinstance(values, list):
        raise ValidationError(f"{field} must be a list")
    if not low <= len(values) <= high:
        raise ValidationError(f"{field} must list {low} to {high} entries")
    return values


def check_oid_list(values: Any, field: str = "oids", *, exclude: str | None = None,
                   maximum: int = MAX_FLEET_OIDS) -> list[str]:
    """Check a list of 1 to ``maximum`` unique OIDs.

    Args:
        values: The list.
        field: The name used in an error.
        exclude: An OID the list must not hold (the controller itself).
        maximum: The most OIDs allowed.

    Returns:
        list: The OIDs, in the given order.

    Raises:
        ValidationError: On a bad, repeated or excluded OID, or a bad count.
    """
    out: list[str] = []
    seen: set[str] = set()
    for value in _list(field, values, 1, maximum):
        check_oid(value, f"{field} entry")
        if value in seen:
            raise ValidationError(f"{field} lists {value} twice")
        if exclude is not None and value == exclude:
            raise ValidationError(f"{field} must not list the controller organization itself ({value})")
        seen.add(value)
        out.append(value)
    return out


def check_fleet_record(data: Any, controller_oid: str | None = None) -> dict[str, Any]:
    """Check a ``workflow_fleet`` record's data.

    Args:
        data: ``{"oids": [...]}``: 1 to 2000 unique other organizations.
        controller_oid: The organization the record is written in; it may
            not list itself.

    Returns:
        dict: The checked data.

    Raises:
        ValidationError: If the data has the wrong shape.
    """
    if not isinstance(data, dict):
        raise ValidationError("a fleet record must be an object")
    _unknown("fleet record", data, {"oids"})
    if "oids" not in data:
        raise ValidationError("a fleet record needs oids")
    return {"oids": check_oid_list(data["oids"], exclude=controller_oid)}


def check_action_name(value: Any, field: str = "actions entry") -> str:
    """Check a delegated action name.

    One of ``lc.<bare action>`` (bare: 1 to 96 of ``[a-z][a-z0-9_.-]*``),
    ``sensor.get``, ``sensor.verify``, ``sensor.isolate`` or
    ``extension:<extension slug>/<action slug>``. No wildcard.

    Args:
        value: The name.
        field: The name used in an error.

    Returns:
        str: The name.

    Raises:
        ValidationError: If the name has another shape.
    """
    if isinstance(value, str):
        if value in SENSOR_ACTIONS:
            return value
        if value.startswith("lc.") and _BARE_ACTION_RE.fullmatch(value[3:]):
            return value
        if _EXT_ACTION_RE.fullmatch(value):
            return value
    raise ValidationError(
        f"{field} {value!r} must be lc.<action>, sensor.get, sensor.verify, sensor.isolate or "
        "extension:<extension>/<action> (exact names, no wildcard)")


def check_delegation_record(data: Any, target_oid: str | None = None) -> dict[str, Any]:
    """Check a ``workflow_delegation`` record's data (written in the TARGET).

    Args:
        data: ``{source_oid, workflows, identity?, actions?,
            remote_workflows?}``. ``source_oid`` is the controller, distinct
            from the target. ``workflows``: 1 to 64 source workflow slugs.
            ``actions``: 1 to 128 exact action names
            (:func:`check_action_name`); ``identity`` (a local
            ``hive://secret/<name>``) is required with ``actions`` and only
            with them. ``remote_workflows``: 1 to 64 target workflow slugs ->
            the exact digest approved. At least one of ``actions`` and
            ``remote_workflows``.
        target_oid: The organization the record is written in.

    Returns:
        dict: The checked data.

    Raises:
        ValidationError: If the data has the wrong shape.
    """
    if not isinstance(data, dict):
        raise ValidationError("a delegation record must be an object")
    _unknown("delegation record", data,
             {"source_oid", "workflows", "identity", "actions", "remote_workflows"})
    if "source_oid" not in data:
        raise ValidationError("a delegation record needs source_oid")
    out: dict[str, Any] = {"source_oid": check_oid(data["source_oid"], "source_oid")}
    if target_oid is not None and out["source_oid"] == target_oid:
        raise ValidationError("source_oid must be another organization than the one holding the grant")
    if "workflows" not in data:
        raise ValidationError("a delegation record needs workflows (the source workflow slugs)")
    workflows: list[str] = []
    for value in _list("workflows", data["workflows"], 1, MAX_DELEGATION_WORKFLOWS):
        _slug("workflows entry", value)
        if value in workflows:
            raise ValidationError(f"workflows lists {value!r} twice")
        workflows.append(value)
    out["workflows"] = workflows
    if "actions" not in data and "remote_workflows" not in data:
        raise ValidationError("a delegation record needs actions, remote_workflows or both")
    if "actions" in data:
        actions: list[str] = []
        for value in _list("actions", data["actions"], 1, MAX_DELEGATION_ACTIONS):
            check_action_name(value)
            if value in actions:
                raise ValidationError(f"actions lists {value!r} twice")
            actions.append(value)
        if "identity" not in data:
            raise ValidationError("identity (a local hive://secret/<name>) is required with actions")
        identity = data["identity"]
        if not isinstance(identity, str) or not _SECRET_REF_RE.fullmatch(identity):
            raise ValidationError("identity must be a local secret reference hive://secret/<name>")
        out["identity"] = identity
        out["actions"] = actions
    elif "identity" in data:
        raise ValidationError("identity is only for a delegation with actions")
    if "remote_workflows" in data:
        remote = data["remote_workflows"]
        if not isinstance(remote, dict) or not 1 <= len(remote) <= MAX_REMOTE_WORKFLOWS:
            raise ValidationError(f"remote_workflows must map 1 to {MAX_REMOTE_WORKFLOWS} workflow slugs to digests")
        for name, digest in remote.items():
            _slug(f"remote_workflows key {name!r}", name)
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise ValidationError(f"remote_workflows[{name!r}] must be 64 lowercase hex characters")
        out["remote_workflows"] = dict(sorted(remote.items()))
    return out


def check_policy_fleets(fleets: Any) -> dict[str, list[str]]:
    """Check a policy's ``fleets`` grant.

    Args:
        fleets: Fleet slug -> 1 to 32 unique role slugs; at most 32 fleets.

    Returns:
        dict: The checked grant, sorted by fleet.

    Raises:
        ValidationError: If the grant has the wrong shape.
    """
    if not isinstance(fleets, dict) or not 1 <= len(fleets) <= MAX_POLICY_FLEETS:
        raise ValidationError(f"fleets must map 1 to {MAX_POLICY_FLEETS} fleet slugs to role lists")
    out: dict[str, list[str]] = {}
    for fleet, roles in sorted(fleets.items()):
        _slug(f"fleets key {fleet!r}", fleet)
        checked: list[str] = []
        for role in _list(f"fleets[{fleet!r}]", roles, 1, MAX_FLEET_ROLES):
            _slug(f"fleets[{fleet!r}] entry", role)
            if role in checked:
                raise ValidationError(f"fleets[{fleet!r}] lists {role!r} twice")
            checked.append(role)
        out[fleet] = checked
    return out


# ---------------------------------------------------------------------------
# Source lint
# ---------------------------------------------------------------------------

def _issue(path: str, code: str, message: str) -> dict[str, str]:
    return {"path": path, "code": code, "message": message}


def _is_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(_REF_RE.fullmatch(value))


def _check_org_block(path: str, org: Any, *, oid: str, issues: list[dict[str, str]]) -> None:
    """``oid``: "required", "forbidden"."""
    if not isinstance(org, dict):
        issues.append(_issue(path, "invalid_organization", "organization must be an object"))
        return
    allowed = {"fleet", "role"} | ({"oid"} if oid == "required" else set())
    unknown = sorted(set(org) - allowed)
    if unknown:
        issues.append(_issue(path, "invalid_organization", f"unknown field(s): {', '.join(unknown)}"))
    for key in ("fleet", "role"):
        if not isinstance(org.get(key), str) or not _SLUG_RE.fullmatch(org[key]):
            issues.append(_issue(f"{path}.{key}", "invalid_organization",
                                 f"{key} must be a literal slug (never a $ reference)"))
    if oid == "required":
        value = org.get("oid")
        if not (_is_ref(value) or (isinstance(value, str) and _OID_RE.fullmatch(value) and value != _ZERO_OID)):
            issues.append(_issue(f"{path}.oid", "invalid_organization",
                                 "oid must be a canonical lowercase UUID or a reference to an input or previous step"))


def _approval_before(steps: list[Any], i: int) -> bool:
    if i == 0:
        return False
    prev = steps[i - 1]
    return isinstance(prev, dict) and prev.get("use") == "approval" and "when" not in prev


def _nested_steps(step: dict[str, Any]) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(step.get("do"), dict):
        out.append(("do", step["do"]))
    branches = step.get("branches")
    for j, branch in enumerate(branches if isinstance(branches, list) else []):
        out.append((f"branches[{j}]", branch))
    return out


def _targeted_descendants(step: dict[str, Any], prefix: str = "", depth: int = 0) -> list[str]:
    """Paths of every nested child, at any depth, that targets another organization."""
    out: list[str] = []
    if depth > 64:  # the service refuses deeper sources; stop rather than recurse without end
        return out
    for sub, child in _nested_steps(step):
        if not isinstance(child, dict):
            continue
        path = f"{prefix}{sub}"
        if "organization" in child or child.get("use") in ("remote_workflow", "for_each_org"):
            out.append(path)
        out.extend(_targeted_descendants(child, f"{path}.", depth + 1))
    return out


def required_action(step: dict[str, Any]) -> str | None:
    """Name the delegated action a targeted step needs in the target's grant.

    Args:
        step: A source step.

    Returns:
        str | None: ``lc.<action>``, the sensor action, or
            ``extension:<extension>/<action>``; None for another step.
    """
    use = step.get("use")
    action = step.get("action")
    if use == "lc" and isinstance(action, str) and _BARE_ACTION_RE.fullmatch(action):
        return f"lc.{action}"
    if use in SENSOR_ACTIONS:
        return use
    if use == "extension" and isinstance(action, str) and _EXT_ACTION_RE.fullmatch(f"extension:{action}"):
        return f"extension:{action}"
    return None


def lint_source(source: str) -> list[dict[str, str]]:
    """Check a source's multi-organization parts locally (nothing is sent).

    Covers the organization blocks, ``remote_workflow`` and
    ``for_each_org`` steps: literal fleet and role, OID or ``$`` reference,
    the unconditional approval each needs, no organization in nested or
    ``subflow`` children, one ``for_each_org`` per workflow with only
    transforms, maps and filters before its approval, and no other targeted
    step in a fleet coordinator. A source without any of these yields no
    issue. The service validates the whole source and decides.

    Args:
        source: The source text.

    Returns:
        list: Issues ``{path, code, message}``; empty when none was found.

    Raises:
        ValidationError: If the source is not a JSON object.
    """
    doc = _loose(source)
    issues: list[dict[str, str]] = []
    for key in ("fleets", "delegation", "delegations", "organization", "organizations"):
        if key in doc:
            issues.append(_issue(key, "invalid_field",
                                 f"a source cannot declare {key}: fleets live in the policy, delegations in the target"))
    steps = doc.get("steps")
    if not isinstance(steps, list):
        return issues
    fleet_steps = [i for i, s in enumerate(steps) if isinstance(s, dict) and s.get("use") == "for_each_org"]
    if len(fleet_steps) > 1:
        issues.append(_issue(f"steps[{fleet_steps[1]}]", "invalid_step", "a workflow holds at most one for_each_org"))
    coordinator = bool(fleet_steps)
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        path = f"steps[{i}]"
        use = step.get("use")
        for sub in _targeted_descendants(step):
            issues.append(_issue(f"{path}.{sub}", "invalid_step",
                                 "a nested foreach or parallel child cannot target another organization"))
        if use == "subflow" and "organization" in step:
            issues.append(_issue(path, "invalid_step", "a subflow child cannot target another organization; "
                                 "use remote_workflow"))
            continue
        if use == "for_each_org":
            _lint_for_each(path, step, steps, i, issues)
            continue
        if use == "remote_workflow":
            if coordinator:
                issues.append(_issue(path, "invalid_step", "a fleet coordinator holds no other organization-targeted step"))
            _lint_remote(path, step, issues)
            if not _approval_before(steps, i):
                issues.append(_issue(path, "approval_required",
                                     "place remote_workflow right after an unconditional approval"))
            continue
        if "organization" not in step:
            continue
        if use not in TARGETED_USES:
            issues.append(_issue(f"{path}.organization", "invalid_step",
                                 f"only {', '.join(TARGETED_USES)} steps can target another organization"))
            continue
        if coordinator:
            issues.append(_issue(path, "invalid_step", "a fleet coordinator holds no other organization-targeted step"))
        _check_org_block(f"{path}.organization", step["organization"], oid="required", issues=issues)
        if use in ("lc", "extension") and required_action(step) is None:
            issues.append(_issue(f"{path}.action", "invalid_step", "expected a literal action name"))
        if use == "sensor.isolate":
            verify = steps[i + 1] if i + 1 < len(steps) else None
            if not isinstance(verify, dict) or verify.get("use") != "sensor.verify" or "when" in verify:
                issues.append(_issue(path, "invalid_step", "follow isolation immediately with unconditional sensor.verify"))
            elif verify.get("organization") != step["organization"]:
                issues.append(_issue(f"steps[{i + 1}].organization", "invalid_step",
                                     "verify must target the isolated organization"))
        if use in ("extension", "sensor.isolate") and not _approval_before(steps, i):
            issues.append(_issue(path, "approval_required",
                                 "a targeted write needs an unconditional approval immediately before it"))
    return issues


def _loose(source: str) -> dict[str, Any]:
    # Sources may hold null literals in step data; parse without the record rules.
    try:
        doc = load_json(source, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValidationError(f"source is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValidationError("source must be a JSON object")
    return doc


def _lint_remote(path: str, step: dict[str, Any], issues: list[dict[str, str]]) -> None:
    unknown = sorted(set(step) - {"id", "use", "organization", "workflow", "sha256", "with"})
    if unknown:
        issues.append(_issue(path, "invalid_step", f"remote_workflow: unknown field(s): {', '.join(unknown)}"))
    if "organization" not in step:
        issues.append(_issue(path, "invalid_step", "remote_workflow needs organization {fleet, role, oid}"))
    else:
        _check_org_block(f"{path}.organization", step["organization"], oid="required", issues=issues)
    _lint_pin(path, step, issues)


def _lint_pin(path: str, step: dict[str, Any], issues: list[dict[str, str]]) -> None:
    if not isinstance(step.get("workflow"), str) or not _SLUG_RE.fullmatch(step["workflow"]):
        issues.append(_issue(f"{path}.workflow", "invalid_step", "workflow must be a literal slug"))
    if not isinstance(step.get("sha256"), str) or not SHA256_RE.fullmatch(step["sha256"]):
        issues.append(_issue(f"{path}.sha256", "invalid_step", "sha256 must be a literal 64-character lowercase digest"))
    if "with" in step and not isinstance(step["with"], dict):
        issues.append(_issue(f"{path}.with", "invalid_step", "with must be an object"))


def _lint_for_each(path: str, step: dict[str, Any], steps: list[Any], i: int,
                   issues: list[dict[str, str]]) -> None:
    allowed = {"id", "use", "organization", "workflow", "sha256", "with", "max_organizations",
               "concurrency", "stop_after_failures", "mode", "oids"}
    unknown = sorted(set(step) - allowed)
    if unknown:
        issues.append(_issue(path, "invalid_step", f"for_each_org: unknown field(s): {', '.join(unknown)}"))
    if "organization" not in step:
        issues.append(_issue(path, "invalid_step", "for_each_org needs organization {fleet, role}"))
    else:
        _check_org_block(f"{path}.organization", step["organization"], oid="forbidden", issues=issues)
    _lint_pin(path, step, issues)
    if step.get("mode", "delegated") not in FOR_EACH_MODES:
        issues.append(_issue(f"{path}.mode", "invalid_step", "mode must be delegated (default) or remote"))
    bounds = (("max_organizations", 1, MAX_ORGANIZATIONS, True), ("concurrency", 1, MAX_CONCURRENCY, False),
              ("stop_after_failures", 1, MAX_ORGANIZATIONS, False))
    for key, low, high, required in bounds:
        value = step.get(key)
        if value is None and not required:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            issues.append(_issue(f"{path}.{key}", "invalid_step", f"{key} must be an integer from {low} to {high}"))
    if "oids" in step:
        oids = step["oids"]
        if isinstance(oids, str):
            if not _is_ref(oids):
                issues.append(_issue(f"{path}.oids", "invalid_step", "oids must be a literal OID list or a $ reference"))
        else:
            try:
                check_oid_list(oids, f"{path}.oids", maximum=MAX_ORGANIZATIONS)
            except ValidationError as exc:
                issues.append(_issue(f"{path}.oids", "invalid_step", exc.raw_message))
            else:
                limit = step.get("max_organizations")
                if isinstance(limit, int) and not isinstance(limit, bool) and len(oids) > limit:
                    issues.append(_issue(f"{path}.oids", "invalid_step",
                                         "oids lists more organizations than max_organizations (nothing is truncated)"))
    if not _approval_before(steps, i):
        issues.append(_issue(path, "approval_required",
                             "place for_each_org right after an unconditional approval"))
    for j in range(max(0, i - 1)):
        before = steps[j]
        if isinstance(before, dict) and before.get("use") not in _PRE_APPROVAL_USES:
            issues.append(_issue(f"steps[{j}]", "invalid_step",
                                 "before a fleet's approval only transform, map and filter steps are allowed"))


def targeted_steps(source: str) -> list[dict[str, Any]]:
    """List a source's top-level organization-targeted steps.

    Args:
        source: The source text.

    Returns:
        list: The step objects whose ``use`` is ``for_each_org`` or
            ``remote_workflow`` or that carry an ``organization`` block.
    """
    doc = _loose(source)
    steps = doc.get("steps") if isinstance(doc.get("steps"), list) else []
    return [s for s in steps if isinstance(s, dict)
            and (s.get("use") in ("for_each_org", "remote_workflow") or "organization" in s)]


def delegated_actions(source: str) -> list[str]:
    """List the delegated actions a child workflow run by ``for_each_org`` would need.

    In the default ``delegated`` mode every ``lc``, sensor and extension step
    of the child acts in the target with the target's role, so each needs its
    exact name in the target's ``actions``.

    Args:
        source: The child workflow's source text.

    Returns:
        list: Sorted unique action names.
    """
    doc = _loose(source)
    found: set[str] = set()

    def walk(step: Any, depth: int) -> None:
        if not isinstance(step, dict) or depth > 64:
            raise ValidationError("invalid delegated step or nesting depth")
        name = required_action(step)
        if step.get("use") in ("lc", "extension") and not name:
            raise ValidationError("invalid delegated action name")
        if name:
            found.add(name)
        for _, child in _nested_steps(step):
            walk(child, depth + 1)

    for step in doc.get("steps") if isinstance(doc.get("steps"), list) else []:
        walk(step, 0)
    return sorted(found)


# ---------------------------------------------------------------------------
# Run metadata
# ---------------------------------------------------------------------------

def organization_status(run: dict[str, Any]) -> dict[str, Any]:
    """Read a run's multi-organization metadata (carries no values or credentials).

    Args:
        run: A run as :meth:`Workflows.get_run` returns it.

    Returns:
        dict: ``run_id``, ``state``, ``scope`` (``organization_scope``:
            ``{step, fleet, role, oids}`` while a delegated approval is
            pending, or None), ``targets`` (``organization_runs``: one
            ``{step, oid, state, run_id?, reason?}`` per target), ``counts``
            (targets per state) and ``delegated_from`` (on a target's audit
            run: ``{oid, run_id, workflow, step, role}``, or None).

    Raises:
        WorkflowsError: If the metadata has the wrong shape.
    """
    scope = run.get("organization_scope")
    if scope is not None:
        if not isinstance(scope, dict) or not isinstance(scope.get("oids"), list):
            raise WorkflowsError("the run's organization_scope has the wrong shape", status_code=200)
    targets = run.get("organization_runs")
    if targets is None:
        targets = []
    if not isinstance(targets, list):
        raise WorkflowsError("the run's organization_runs has the wrong shape", status_code=200)
    counts: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    for entry in targets:
        if not isinstance(entry, dict) or not isinstance(entry.get("oid"), str) \
                or not isinstance(entry.get("state"), str):
            raise WorkflowsError("an organization_runs entry has the wrong shape", status_code=200)
        row = {k: entry[k] for k in ("step", "oid", "state", "run_id", "reason") if k in entry}
        rows.append(row)
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    origin = run.get("delegated_from")
    if origin is not None and not isinstance(origin, dict):
        raise WorkflowsError("the run's delegated_from has the wrong shape", status_code=200)
    return {
        "run_id": run.get("run_id"),
        "state": run.get("state"),
        "scope": scope,
        "targets": rows,
        "counts": dict(sorted(counts.items())),
        "delegated_from": origin,
    }


def retry_subset(run: dict[str, Any], source: str | None = None, *, step: str | None = None) -> dict[str, Any]:
    """Build the explicit target subset for a new run that retries a finished fleet run.

    Retries only the tenants whose state is in :data:`RETRYABLE_STATES`:
    never dispatched, refused before acting, failed or cancelled with nothing
    in doubt. A tenant ``unknown`` may have had a write applied: it is listed
    in ``reconcile`` and never retried. ``completed`` and ``denied`` (a
    person said no) are left out too. Nothing is started here.

    Args:
        run: The finished parent run (:meth:`Workflows.get_run`).
        source: The parent's exact source; with it, ``inputs`` holds the
            input that selects the subset when ``for_each_org.oids`` is a
            ``$input.<name>`` reference.
        step: The ``for_each_org`` step id when the run has several targeted steps.

    Returns:
        dict: ``retry`` (OIDs, in run order), ``reconcile`` (OIDs whose
            outcome is unknown), ``completed``, ``denied``, ``pending``
            (still active), ``inputs`` (``{name: retry}``, or None when the
            source does not take its subset from an input) and ``note``.

    Raises:
        ValidationError: If the run is still active, or the metadata is missing.
    """
    from .workflows import TERMINAL_RUN_STATES
    if run.get("state") not in TERMINAL_RUN_STATES:
        raise ValidationError(f"run {run.get('run_id')} is {run.get('state')}: wait until it finishes, or cancel it")
    status = organization_status(run)
    targets = [t for t in status["targets"] if step is None or t.get("step") == step]
    if not targets:
        raise ValidationError("the run has no organization_runs to retry")
    steps = {t.get("step") for t in targets}
    if len(steps) > 1:
        raise ValidationError(f"the run targeted organizations in several steps ({', '.join(sorted(map(str, steps)))}); give step")
    out: dict[str, Any] = {"retry": [], "reconcile": [], "completed": [], "denied": [], "pending": []}
    for t in targets:
        state = t["state"]
        if state in RETRYABLE_STATES:
            out["retry"].append(t["oid"])
        elif state == "unknown":
            out["reconcile"].append(t["oid"])
        elif state == "completed":
            out["completed"].append(t["oid"])
        elif state == "denied":
            out["denied"].append(t["oid"])
        else:
            out["pending"].append(t["oid"])
    out["inputs"] = None
    note = ("Start a new run with exactly these OIDs. Reconcile each 'reconcile' OID in its own "
            "organization first: its write may have been applied.")
    if source is not None:
        fleet = [s for s in targeted_steps(source) if s.get("use") == "for_each_org"]
        ref = fleet[0].get("oids") if fleet else None
        match = _INPUT_REF_RE.fullmatch(ref) if isinstance(ref, str) else None
        if match and out["retry"]:
            out["inputs"] = {match.group(1): list(out["retry"])}
        elif fleet:
            note = ("This source does not take its target subset from an input ($input.<name> in "
                    "for_each_org.oids), so a retry cannot be limited to these OIDs; add such an input first. "
                    + note)
    out["note"] = note
    return out


# ---------------------------------------------------------------------------
# Records and planning
# ---------------------------------------------------------------------------

def _unknown_entry(reason: str) -> dict[str, Any]:
    return {"state": "unknown", "reason": reason}


# Fixed reasons for a target that could not be inspected. They never carry an
# exception's text: that can hold another organization's response or a token
# endpoint's answer.
_TARGET_UNREADABLE = "cannot inspect: the organization could not be read"
_TARGET_NO_ACCESS = "cannot inspect: no access to this organization"
_TARGET_INVALID_STEP = "cannot inspect: the step's organization block, action or pin is invalid"


def _is_slug(value: Any) -> bool:
    return isinstance(value, str) and bool(_SLUG_RE.fullmatch(value))


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _readable(fn: Callable[[], Any]) -> tuple[Any, str | None]:
    """Call ``fn``; turn a permission refusal or a missing record into a reason."""
    try:
        return fn(), None
    except LimaCharlieError as exc:
        if is_permission_denied(exc) or getattr(exc, "status_code", None) in (401, 403):
            return None, "cannot inspect: permission denied"
        if is_record_not_found(exc) or getattr(exc, "status_code", None) == 404:
            return None, "missing"
        raise


class WorkflowFleets:
    """Fleets, delegations and multi-organization planning (experimental).

    Fleet records live in the controller; delegation records live in each
    target and are written there, with that organization's own credentials.
    """

    def __init__(self, org: Organization) -> None:
        """Create a client.

        Args:
            org: The organization the records are read from and written in.
        """
        self._org = org
        self._wf = Workflows(org)

    @property
    def oid(self) -> str:
        """The organization's OID."""
        return self._wf.oid

    # -- fleets ---------------------------------------------------------

    @_fleet_errors
    def list_fleets(self) -> list[dict[str, Any]]:
        """List the controller's fleets. Needs ``workflow_policy.get``.

        Returns:
            list: ``name``, ``data`` (``oids``) and the record metadata.
        """
        return self._wf._list_records(FLEET_HIVE)

    @_fleet_errors
    def get_fleet(self, name: str) -> dict[str, Any]:
        """Read a fleet. Needs ``workflow_policy.get``.

        Args:
            name: The fleet slug.

        Returns:
            dict: ``name``, ``data`` and the record metadata.
        """
        return self._wf._get_record(FLEET_HIVE, name)

    @_fleet_errors
    def set_fleet(self, name: str, data: dict[str, Any], *, etag: str | None = None) -> dict[str, Any]:
        """Create a fleet, or replace it whole at a known revision. Needs ``workflow_policy.set``.

        The service rechecks a changed membership; a run already started
        keeps the targets it was approved with, and members removed here are
        refused on later dispatches.

        Args:
            name: The fleet slug.
            data: ``{"oids": [...]}`` (see :func:`check_fleet_record`).
            etag: The revision to replace; omit to create only.

        Returns:
            dict: ``name``, ``data`` and ``created``.

        Raises:
            ValidationError: If the data has the wrong shape.
        """
        return self._wf._set_record(FLEET_HIVE, name, check_fleet_record(data, self.oid), etag)

    @_fleet_errors
    def delete_fleet(self, name: str) -> dict[str, Any]:
        """Delete a fleet. Needs ``workflow_policy.del``.

        Args:
            name: The fleet slug.

        Returns:
            dict: The Hive's answer.
        """
        return self._wf._hive_delete(FLEET_HIVE, name)

    def group_snapshot(self, group_id: str) -> list[str]:
        """Read an Organization Group's current member OIDs (a one-time snapshot).

        Args:
            group_id: The group ID.

        Returns:
            list: The member OIDs other than the controller, sorted.

        Raises:
            ValidationError: If the group lists no other organization, or an
                OID is not canonical.
        """
        resp = self._org.get_group(group_id)
        group = resp.get("group", resp) if isinstance(resp, dict) else {}
        orgs = group.get("orgs") if isinstance(group, dict) else None
        if not isinstance(orgs, list):
            raise ValidationError(f"group {group_id!r} returned no organization list")
        oids: set[str] = set()
        for entry in orgs:
            oid = entry.get("org_id") if isinstance(entry, dict) else None
            oids.add(check_oid(oid, "group member org_id"))
        oids.discard(self.oid)
        if not oids:
            raise ValidationError(f"group {group_id!r} holds no organization other than this one")
        if len(oids) > MAX_FLEET_OIDS:
            raise ValidationError(f"group {group_id!r} holds {len(oids)} organizations; a fleet holds at most {MAX_FLEET_OIDS}")
        return sorted(oids)

    def import_group(self, name: str, group_id: str, *, etag: str | None = None,
                     dry_run: bool = False) -> dict[str, Any]:
        """Write a fleet from a snapshot of an Organization Group's members.

        Group membership grants nothing: the fleet is the explicit list
        written now, and a later change to the group changes nothing until
        it is imported again. Replacing an existing fleet needs its ``etag``,
        so a running set is never enlarged by accident; ``added`` and
        ``removed`` show the change.

        Args:
            name: The fleet slug.
            group_id: The Organization Group.
            etag: The fleet revision to replace; omit to create only.
            dry_run: Show the change without writing it.

        Returns:
            dict: ``name``, ``group_id``, ``oids``, ``exists``, ``added``
                and ``removed`` (against the fleet as it is now, always read),
                ``etag`` (the current revision, when the fleet exists),
                ``refused`` (why a write would be refused, on a dry run),
                ``written`` and, when written, ``created``. When the fleet
                cannot be read, ``exists``, ``added`` and ``removed`` are None
                and ``current`` says why.

        Raises:
            WorkflowsError: If the fleet exists and ``etag`` is missing or
                stale (exit code 1), or ``etag`` is given for a fleet that
                does not exist or cannot be read.
        """
        check_name(name)
        oids = self.group_snapshot(group_id)
        record, why = _readable(lambda: self.get_fleet(name))
        out: dict[str, Any] = {"name": name, "group_id": group_id, "oids": oids}
        if record is None and why != "missing":
            # Without the current list the change cannot be shown; never guess it.
            if etag is not None:
                raise WorkflowsError(f"cannot read the fleet {name!r} to compare revision {etag}",
                                     status_code=403, exit_code=1)
            out.update({"exists": None, "current": _unknown_entry(f"workflow_fleet/{name} {why}"),
                        "added": None, "removed": None})
        else:
            exists = record is not None
            current = [o for o in _as_list(_as_dict(_as_dict(record).get("data")).get("oids")) if isinstance(o, str)]
            out.update({"exists": exists, "added": sorted(set(oids) - set(current)),
                        "removed": sorted(set(current) - set(oids))})
            if exists:
                out["etag"] = record.get("etag")
                if etag is None:
                    out["refused"] = f"the fleet {name!r} exists: give its etag to replace it"
                elif record.get("etag") != etag:
                    raise WorkflowsError(f"the fleet {name!r} changed since revision {etag}; read it again",
                                         status_code=409, exit_code=1)
            elif etag is not None:
                raise WorkflowsError(f"the fleet {name!r} does not exist; omit the etag to create it",
                                     status_code=409, exit_code=1)
        out["written"] = False
        if dry_run:
            return out
        if "refused" in out:
            raise WorkflowsError(f"{out['refused']} (current revision {out['etag']})", status_code=409, exit_code=1)
        written = self.set_fleet(name, {"oids": oids}, etag=etag)
        out["written"] = True
        out["created"] = written["created"]
        return out

    # -- delegations (in the target) -------------------------------------

    @_delegation_errors
    def list_delegations(self) -> list[dict[str, Any]]:
        """List the grants this organization gives to source organizations. Needs ``workflow_policy.get``.

        Returns:
            list: ``name`` (the role), ``data`` and the record metadata.
        """
        return self._wf._list_records(DELEGATION_HIVE)

    @_delegation_errors
    def get_delegation(self, role: str) -> dict[str, Any]:
        """Read a grant. Needs ``workflow_policy.get``.

        Args:
            role: The role slug.

        Returns:
            dict: ``name``, ``data`` and the record metadata.
        """
        return self._wf._get_record(DELEGATION_HIVE, role)

    @_delegation_errors
    def set_delegation(self, role: str, data: dict[str, Any], *, etag: str | None = None) -> dict[str, Any]:
        """Create a grant in this (target) organization, or replace it at a known revision.

        Needs ``workflow_policy.set`` and, with ``identity``, ``secret.get``
        on that secret. With ``remote_workflows``, the writer must also be
        able to read, in this organization, each named workflow's enabled
        policy (``workflow_policy.get``) and the secrets it uses
        (``secret.get``): its identity and every secret it references,
        including those of shared connections, plus read access to its
        connections, tables, AI agents and fleets. The service checks this when
        a grant is created or widened (a new workflow or digest), and when
        it is re-enabled (:meth:`set_enabled`) or its expiry is extended.
        Changing ``identity``, ``actions`` or ``workflows`` revokes the
        authority of runs already under way.

        Args:
            role: The role slug.
            data: See :func:`check_delegation_record`.
            etag: The revision to replace; omit to create only.

        Returns:
            dict: ``name``, ``data`` and ``created``.

        Raises:
            ValidationError: If the data has the wrong shape.
        """
        return self._wf._set_record(DELEGATION_HIVE, role, check_delegation_record(data, self.oid), etag)

    @_delegation_errors
    def delete_delegation(self, role: str) -> dict[str, Any]:
        """Delete a grant. Needs ``workflow_policy.del``.

        Args:
            role: The role slug.

        Returns:
            dict: The Hive's answer.
        """
        return self._wf._hive_delete(DELEGATION_HIVE, role)

    def set_enabled(self, hive: str, name: str, enabled: bool, *, etag: str | None = None) -> dict[str, Any]:
        """Enable or disable a fleet or delegation record, keeping its data and other metadata.

        Disabling a delegation is the target's emergency stop: no source can
        act through it from then on. Re-enabling a delegation that grants
        ``remote_workflows`` needs the same read access as writing it (see
        :meth:`set_delegation`). Sent once, fenced by the record's etag.

        Args:
            hive: :data:`FLEET_HIVE` or :data:`DELEGATION_HIVE`.
            name: The record name.
            enabled: The new state.
            etag: The revision the caller read; refused if it changed.

        Returns:
            dict: ``name``, ``hive``, ``enabled``.

        Raises:
            ValidationError: On another hive or a bad argument.
        """
        if hive not in (FLEET_HIVE, DELEGATION_HIVE):
            raise ValidationError(f"hive must be {FLEET_HIVE} or {DELEGATION_HIVE}")
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean")
        errors = _fleet_errors if hive == FLEET_HIVE else _delegation_errors
        return errors(self._set_enabled)(hive, check_name(name), enabled, etag)

    def _set_enabled(self, hive: str, name: str, enabled: bool, etag: str | None) -> dict[str, Any]:
        record = Hive(self._org, hive).get_metadata(name)
        if etag is not None and etag != record.etag:
            raise WorkflowsError(f"the {hive} record {name!r} changed since revision {etag}; read it again",
                                 status_code=409, exit_code=1)
        mtd: dict[str, Any] = {"enabled": enabled}
        for key in ("expiry", "tags", "comment", "ui_actions"):
            value = getattr(record, key, None)
            if value is not None:
                mtd[key] = value
        params = {"etag": record.etag or _CREATE_ONLY_ETAG, "usr_mtd": json.dumps(mtd)}
        self._wf._mutate_record(
            "POST", f"hive/{hive}/{_quote(self.oid, safe='')}/{_quote(name, safe='')}/mtd", params=params)
        return {"name": name, "hive": hive, "enabled": enabled}

    # -- planning ---------------------------------------------------------

    def plan(
        self,
        workflow: str,
        *,
        source: str | None = None,
        inputs: dict[str, Any] | None = None,
        target_access: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        """Dry-run a multi-organization workflow locally: what it would target, and what is known of it.

        Reads only. For each targeted step it resolves the targets against
        the named fleet and the workflow's policy, and shows the exact OIDs,
        role, digest, concurrency, failure stop and maximum units against
        the current monthly cap. With ``target_access`` it also reads each
        target's grant and, in ``remote`` use, the target's workflow policy.
        What cannot be read is ``unknown``, never assumed allowed. The
        service checks the effective authority again on dispatch.

        Args:
            workflow: The source workflow's name in this organization.
            source: Its exact source; read from the record when omitted.
            inputs: The run inputs a ``$input`` reference resolves against.
            target_access: Called with a target OID; returns a
                :class:`WorkflowFleets` for that organization, or None when the
                caller has no access to it.

        Returns:
            dict: ``workflow``, ``sha256``, ``policy`` (``approved``,
                ``fleets``) , ``budget``, ``max_units``, ``steps`` (one entry
                per targeted step) and ``issues`` (local lint and resolution
                problems). ``ok`` is True only when nothing known blocks it.
        """
        check_name(workflow)
        inputs = inputs or {}
        if source is None:
            source = self._wf.get_workflow(workflow)["source"]
        digest = source_sha256(source)
        issues = lint_source(source)
        out: dict[str, Any] = {"workflow": workflow, "sha256": digest, "issues": issues}

        policy, why = _readable(lambda: self._wf.get_policy(workflow))
        if policy is None:
            out["policy"] = _unknown_entry(f"workflow_policy {why}")
            grants: dict[str, list[str]] | None = None
        else:
            data = _as_dict(policy.get("policy"))
            grants = {k: v for k, v in _as_dict(data.get("fleets")).items() if isinstance(v, list)}
            out["policy"] = {"approved": data.get("sha256") == digest, "sha256": data.get("sha256"),
                             "enabled": policy.get("enabled"), "fleets": grants}
            if not policy.get("enabled", True) or data.get("paused"):
                issues.append(_issue("policy", "inactive", "the controller policy is disabled or paused"))
            if data.get("sha256") != digest:
                issues.append(_issue("policy", "not_approved",
                                     "the policy does not approve this exact source"))

        steps: list[dict[str, Any]] = []
        fleets: dict[str, Any] = {}
        units: int | None = 1  # One controller run, unless this is a fleet coordinator.
        for step in targeted_steps(source):
            entry = self._plan_step(step, inputs, grants, fleets, issues)
            if step.get("use") == "for_each_org":
                if entry.get("oids") is None:
                    units = None  # the selection is known only at run time, or could not be read
                elif units is not None:
                    units = len(entry["oids"])
            steps.append(entry)
        out["steps"] = steps
        out["max_units"] = units
        out["budget"] = (self._budget(workflow, units) if units is not None
                         else _unknown_entry("the targets are not known before the run"))
        for label in ("workflow", "organization"):
            cap = out["budget"].get(label)
            if isinstance(cap, dict) and cap.get("fits") is False:
                issues.append(_issue("budget", "over_budget",
                                     f"{units} units do not fit the {label}'s remaining monthly cap "
                                     f"({cap.get('remaining')} of {cap.get('limit')})"))

        if target_access is not None:
            for entry in steps:
                if entry.get("use") == "for_each_org" and entry.get("mode") == "delegated":
                    entry["child"] = (self._child_check(entry) if entry.get("_pinned")
                                      else _unknown_entry("the child workflow or digest is invalid"))
                for target in entry.get("targets", []):
                    target["grant"] = self._inspect_target(target_access, target["oid"], entry, workflow)
        for entry in steps:
            entry.pop("_pinned", None)
            entry.pop("_valid_org", None)
        grants_seen = [t.get("grant", {}).get("state") for e in steps for t in e.get("targets", [])]
        out["refused_targets"] = grants_seen.count("refused")
        out["unknown_targets"] = grants_seen.count("unknown") + (
            len(grants_seen) if target_access is None else 0)
        out["ok"] = (not issues and out["refused_targets"] == 0
                     and all(entry.get("child", {}).get("state") != "refused" for entry in steps))
        return out

    def _fleet(self, name: str, cache: dict[str, Any]) -> tuple[list[str] | None, str | None]:
        if name not in cache:
            record, why = _readable(lambda: self.get_fleet(name))
            if record is None:
                cache[name] = (None, f"workflow_fleet/{name} {why}")
            elif not record.get("enabled", True):
                cache[name] = (None, f"workflow_fleet/{name} is disabled")
            else:
                oids = _as_dict(record.get("data")).get("oids")
                if isinstance(oids, list) and all(isinstance(o, str) for o in oids):
                    cache[name] = (list(oids), None)
                else:
                    cache[name] = (None, f"workflow_fleet/{name} has an invalid oids list")
        return cache[name]

    def _plan_step(self, step: dict[str, Any], inputs: dict[str, Any], grants: dict[str, list[str]] | None,
                   fleets: dict[str, Any], issues: list[dict[str, str]]) -> dict[str, Any]:
        org = _as_dict(step.get("organization"))
        fleet, role = org.get("fleet"), org.get("role")
        step_id = step.get("id") if isinstance(step.get("id"), str) else None
        path = f"step {step_id}"
        valid_org = _is_slug(fleet) and _is_slug(role)
        # A malformed block is already a lint issue; keep it out of lookups that assume a slug.
        entry: dict[str, Any] = {"step": step_id, "use": step.get("use"),
                                 "fleet": fleet if _is_slug(fleet) else None,
                                 "role": role if _is_slug(role) else None,
                                 "_valid_org": valid_org}
        if valid_org and grants is not None and role not in grants.get(fleet, []):
            issues.append(_issue(path, "not_granted",
                                 f"the policy's fleets does not grant role {role!r} in fleet {fleet!r}"))
        members, why = self._fleet(fleet, fleets) if _is_slug(fleet) else (None, "invalid fleet")
        if why:
            entry["fleet_state"] = "unknown"
            entry["reason"] = why
        selected: list[str] | None
        if step.get("use") == "for_each_org":
            entry.update({
                "mode": step.get("mode", "delegated"),
                "workflow": step.get("workflow"),
                "sha256": step.get("sha256"),
                "max_organizations": step.get("max_organizations"),
                "concurrency": step.get("concurrency", DEFAULT_CONCURRENCY),
                "stop_after_failures": step.get("stop_after_failures", DEFAULT_STOP_AFTER_FAILURES),
                "_pinned": _is_slug(step.get("workflow")) and _is_digest(step.get("sha256")),
            })
            selector = step.get("oids")
            if selector is None:
                selected = members
            else:
                selected = self._resolve(selector, inputs, path, issues, many=True)
            limit = step.get("max_organizations")
            if selected is not None and isinstance(limit, int) and not isinstance(limit, bool) \
                    and len(selected) > limit:
                issues.append(_issue(path, "too_many",
                                     f"{len(selected)} organizations selected; max_organizations is {limit} "
                                     "(nothing is truncated)"))
        else:
            if step.get("use") == "remote_workflow":
                entry.update({"workflow": step.get("workflow"), "sha256": step.get("sha256"),
                              "_pinned": _is_slug(step.get("workflow")) and _is_digest(step.get("sha256"))})
            else:
                entry["action"] = required_action(step)
            selected = self._resolve(org.get("oid"), inputs, path, issues, many=False)
        if selected is not None and members is not None:
            outside = [o for o in selected if o not in members]
            if outside:
                issues.append(_issue(path, "not_in_fleet",
                                     f"not members of fleet {fleet!r}: {', '.join(outside)} (no silent intersection)"))
        entry["oids"] = selected
        entry["targets"] = [{"oid": o} for o in (selected or [])]
        return entry

    def _resolve(self, selector: Any, inputs: dict[str, Any], path: str, issues: list[dict[str, str]],
                 *, many: bool) -> list[str] | None:
        if isinstance(selector, str) and selector.startswith("$"):
            match = _INPUT_REF_RE.fullmatch(selector)
            if not match:
                return None  # a prior step's output: known only at run time
            if match.group(1) not in inputs:
                issues.append(_issue(path, "missing_input", f"{selector} is not in the inputs"))
                return None
            selector = inputs[match.group(1)]
        try:
            if many:
                return check_oid_list(selector, f"{path} oids", maximum=MAX_ORGANIZATIONS)
            return [check_oid(selector, f"{path} oid")]
        except ValidationError as exc:
            issues.append(_issue(path, "invalid_target", exc.raw_message))
            return None

    def _budget(self, workflow: str, units: int) -> dict[str, Any]:
        usage, why = _readable(lambda: self._wf.get_run_usage(workflow=workflow))
        if usage is None:
            return _unknown_entry(f"run usage {why}")
        usage = _as_dict(usage)
        rows = _as_list(usage.get("workflows"))
        row = _as_dict(rows[0]) if rows else {}
        org = _as_dict(usage.get("organization"))
        out: dict[str, Any] = {"month": usage.get("month"), "max_units": units}
        for label, r in (("workflow", row), ("organization", org)):
            limit, used = r.get("limit"), r.get("units", 0)
            if not isinstance(used, int) or isinstance(used, bool):
                out[label] = _unknown_entry("the usage it read has the wrong shape")
            elif isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
                remaining = max(0, limit - used)
                out[label] = {"limit": limit, "units": used, "remaining": remaining,
                              "fits": units <= remaining}
            else:
                out[label] = {"limit": limit, "units": used, "remaining": None, "fits": True}
        return out

    def _inspect_target(self, access: Callable[[str], Any], oid: str, entry: dict[str, Any],
                        workflow: str) -> dict[str, Any]:
        """One target's grant, isolated: whatever goes wrong reading it makes only it ``unknown``."""
        pinned_use = entry.get("use") in ("remote_workflow", "for_each_org")
        if not entry.get("_valid_org") or not entry.get("_pinned" if pinned_use else "action"):
            return _unknown_entry(_TARGET_INVALID_STEP)
        try:
            target = access(oid)
            if target is None or getattr(target, "oid", None) != oid:
                return _unknown_entry(_TARGET_NO_ACCESS)
            return self._target_grant(target, entry, workflow)
        except Exception:  # noqa: BLE001 - per target: auth, network, 5xx or a malformed answer
            # Fixed text only: the exception may hold the target's response.
            return _unknown_entry(_TARGET_UNREADABLE)

    def _target_grant(self, target: WorkflowFleets, entry: dict[str, Any], workflow: str) -> dict[str, Any]:
        record, why = _readable(lambda: target.get_delegation(entry["role"]))
        if record is None:
            if why == "missing":
                return {"state": "refused", "reason": f"no workflow_delegation/{entry['role']}"}
            return _unknown_entry(f"workflow_delegation {why}")
        data = _as_dict(record.get("data"))
        reasons: list[str] = []
        if not record.get("enabled", True):
            reasons.append("the grant is disabled")
        if data.get("source_oid") != self.oid:
            reasons.append("the grant names another source organization")
        if workflow not in _as_list(data.get("workflows")):
            reasons.append(f"the grant does not list workflow {workflow!r}")
        mode = entry.get("mode")
        use = entry.get("use")
        if use == "remote_workflow" or mode == "remote":
            pinned = _as_dict(data.get("remote_workflows")).get(entry.get("workflow"))
            if pinned != entry.get("sha256"):
                reasons.append(f"remote_workflows does not approve {entry.get('workflow')!r} at this digest")
            else:
                policy, pwhy = _readable(lambda: target._wf.get_policy(entry["workflow"]))
                if policy is None:
                    if not reasons:
                        return _unknown_entry(f"target workflow_policy {pwhy}")
                else:
                    pdata = _as_dict(policy.get("policy"))
                    if not policy.get("enabled", True) or pdata.get("paused"):
                        reasons.append("the target policy is disabled or paused")
                    if not pdata.get("allow_subflow"):
                        reasons.append("the target's policy does not set allow_subflow")
                    if pdata.get("sha256") != entry.get("sha256"):
                        reasons.append("the target's policy approves another digest")
        elif use == "for_each_org":
            check = entry.get("child", {})
            if check.get("state") == "refused":
                reasons.append(check["reason"])
            if not _as_list(data.get("actions")):
                reasons.append("the role has no action grants")
            needed = check.get("actions")
            if needed is None:
                if not reasons:
                    return _unknown_entry("cannot verify the child workflow source and policy")
            else:
                missing = [a for a in needed if a not in _as_list(data.get("actions"))]
                if missing:
                    reasons.append(f"actions does not grant {', '.join(missing)}")
        else:
            action = entry.get("action")
            if action and action not in _as_list(data.get("actions")):
                reasons.append(f"actions does not grant {action}")
        if reasons:
            return {"state": "refused", "reason": "; ".join(reasons)}
        return {"state": "eligible"}

    def _child_check(self, entry: dict[str, Any]) -> dict[str, Any]:
        # Resolve once per plan, never cache a policy across two dry runs.
        name, digest = entry["workflow"], entry["sha256"]
        policy, why = _readable(lambda: self._wf.get_policy(name))
        if policy is None:
            return _unknown_entry(f"child policy {why}")
        data = _as_dict(policy.get("policy"))
        if (not policy.get("enabled", True) or data.get("paused") or not data.get("allow_subflow")
                or data.get("sha256") != digest or data.get("max_active") or data.get("max_starts_per_hour")):
            return {"state": "refused", "reason": "the child policy does not permit this delegated version"}
        record, why = _readable(lambda: self._wf.get_revision(name, digest))
        if not record:
            return _unknown_entry(f"child source {why}")
        source = _as_dict(record).get("source")
        try:
            steps = _loose(source).get("steps") if isinstance(source, str) else None
        except ValidationError:
            steps = None
        if not isinstance(steps, list):
            return _unknown_entry("the child source has the wrong shape")
        for step in steps:
            if not isinstance(step, dict):
                return _unknown_entry("invalid child step")
            prompt = _as_dict(step.get("prompt"))
            # Only foreach and parallel can own nested steps. Neither is
            # supported in a delegated child, including under a branch.
            if ("do" in step or "branches" in step or "organization" in step or prompt.get("channel") or prompt.get("escalate_channel")
                    or (not required_action(step) and step.get("use") not in
                        ("transform", "map", "filter", "branch", "jump", "approval", "wait"))):
                return {"state": "refused", "reason": "the child contains an unsupported delegated step"}
        return {"state": "checked", "actions": delegated_actions(source)}


__all__ = [
    "CAPABILITY", "DELEGATION_HIVE", "FLEET_HIVE", "RETRYABLE_STATES", "WorkflowFleets",
    "check_action_name", "check_delegation_record", "check_fleet_record", "check_oid", "check_oid_list",
    "check_policy_fleets", "delegated_actions", "lint_source", "load_strict_json", "organization_status",
    "retry_subset", "targeted_steps",
]
