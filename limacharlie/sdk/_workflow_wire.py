"""Operation-specific routing checks beyond the generated shapes."""

from __future__ import annotations

import re
import time
import unicodedata
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from urllib.parse import urlencode, urlsplit

from ..workflow.contract import LIMITS, ROUTES, binary, canonical, loads, project, sha256, unknown_fields, validate
from ..workflow.explain import plain_name
from ..workflow.tables import valid_key
from ._workflow_http import _object_path

_ECHOES = frozenset(
    """
    artifact_sha256 bindings_sha256 release_sha256 proof_sha256 sha256 offset approval_id job_id run_id
    evidence_id export_id replay_id revocation_id build_id session_id
    step_id workflow period table key action connection delivery_id at from_ms until_ms parent_run_id
""".split()
)


# contract MaxRecordTables: one atomic batch spans at most this many tables.
MAX_RECORD_TABLES = 4
# A signal's or a callback's value (canonical JSON).
MAX_VALUE_BYTES = 64 << 10
# The inputs of a keyed start (canonical JSON): the event must fit the run's
# queue whether it starts the run or joins it.
MAX_KEYED_INPUT_BYTES = LIMITS["queue_message_bytes"]
# A run graph page holds up to one plan's nodes; every other page 100 rows.
_PAGE_ROWS = {"RunGraph": 512}
# The sources of one usage page when the caller sets no limit. The service
# bounds the size of one response, which a page of a few hundred exceeds.
USAGE_SOURCES = 100


def _require(condition, message="inconsistent workflow response"):
    if not condition:
        raise ValueError(message)


def _all_known(model, data, what):
    """Refuse to replace a stored record that has fields of a later version: the new one would not have them"""
    if later := unknown_fields(model, data):
        raise ValueError(
            f"the stored {what} has fields that this version does not know, and this write would remove them: "
            f"{', '.join(later)}. Nothing was written. Update first: pip install --upgrade limacharlie"
        )


def _snapshot_ms(value):
    """Parse the server's RFC3339Nano snapshot on every supported Python.

    Python 3.10 accepts only 3/6 fractional digits in fromisoformat. Parse
    whole seconds separately, then truncate the fraction with integer math
    to match Go UnixMilli without rounding across a millisecond boundary.
    """
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    )
    _require(match is not None, "invalid snapshot timestamp")
    seconds, fraction, offset = match.groups()
    instant = datetime.fromisoformat(seconds + ("+00:00" if offset == "Z" else offset))
    delta = instant - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000 + int(((fraction or "") + "000")[:3])


def _oid(value):
    _require(
        isinstance(value, str) and str(uuid.UUID(value)) == value and uuid.UUID(value).int,
        "invalid organization ID",
    )
    return value


def _period(value, *, days):
    """Check a UTC month, or with days also one UTC day, that the calendar has"""
    said = "expected a month as YYYY-MM" + (" or a day as YYYY-MM-DD" if days else "")
    _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}(?:-[0-9]{2})?" if days else r"[0-9]{4}-[0-9]{2}", value), said)
    try:
        date.fromisoformat(value if len(value) == 10 else value + "-01")
    except ValueError:
        raise ValueError(said) from None


def _text(value, size=512):
    _require(
        isinstance(value, str)
        and value
        and len(value.encode()) <= size
        and all(unicodedata.category(c) not in ("Cc", "Cf") for c in value),
        "invalid workflow identifier",
    )


def _key(value):
    """Run keys and record keys follow one rule"""
    _require(valid_key(value), "a key is 1 to 256 bytes of UTF-8 without control characters")


def _made(revision, expected, *, stop):
    """Check the revision that a change made

    A denial and a revocation take effect whatever revision the caller names, so that something can be stopped
    at the first press. So theirs says nothing about the named one: it can even be lower, when the caller read a
    revision that the service no longer has. What lets something happen makes the next one.
    """
    # The schema has checked that both are canonical.
    _require(int(revision) > 0 if stop else int(revision) == int(expected) + 1)


def _segment(value):
    _require(
        value not in (".", "..") and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value),
        "invalid path identifier",
    )
    return value


# Limits the contract writes as decimal strings; the others are JSON integers.
_DECIMAL_LIMITS = frozenset({"cpu_ms", "memory_mib_ms", "storage_bytes", "egress_bytes", "cost_micros"})
_INTEGER_LIMIT_MAX = {
    "run_seconds": 2592000,
    "max_logical_operations": 4096,
    "max_parallel_jobs": 16,
    "max_activity_attempts": 4,
}


def _policy_limit(key, value):
    """Whether value is a canonical positive limit: no bool, float or "01"."""
    if key in _DECIMAL_LIMITS:
        return (type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None
                and int(value) <= 2**63 - 1)
    return type(value) is int and 1 <= value <= _INTEGER_LIMIT_MAX.get(key, 2**31 - 1)


def _entry(parent, alias, field):
    if plain_name(alias):
        return f"{parent}.{alias}.{field}"
    return f"{field} in an entry of {parent} whose name is not shown"


def _secret_ref(field, ref):
    """Refuse anything but a reference, naming the field and never the value"""
    message = f"{field} must be hive://secret/<name>, the name of a secret and not the secret itself"
    _require(isinstance(ref, str) and re.fullmatch(r"hive://secret/[^/?#\s]+", ref), message)
    try:
        _text(ref, 526)
    except ValueError:
        raise ValueError(message) from None


def _once(field, entries, key=str):
    """Refuse an entry that repeats one before it"""
    seen: dict[str, int] = {}
    for i, entry in enumerate(entries):
        first = seen.setdefault(key(entry), i)
        _require(first == i, f"{field}[{i}] repeats {field}[{first}]")


def _approver(entry):
    """An entry of approvers as the service compares it: the case of the letters a-z in an address does not count"""
    return entry if entry.startswith("key:") else re.sub("[A-Z]", lambda m: m[0].lower(), entry)


def _settings(policy):
    """Refuse the settings of a policy to write that could never have an effect, as the service does.

    The policy fits its schema. One that is only read is not checked: it may be
    older than a rule.
    """
    monitor = policy.get("monitor", {})
    approvals, questions = monitor.get("approvals", False), "questions" in monitor
    _require(
        "monitor" not in policy or monitor.get("failures") or approvals or questions
        or monitor.keys() & {"silence_seconds", "slow_seconds", "volume_per_hour", "backlog_runs", "queue_depth", "lag_seconds"},
        "monitor must turn on at least one of failures, approvals, questions, silence_seconds, slow_seconds, "
        "volume_per_hour, backlog_runs, queue_depth or lag_seconds (omit monitor for none)",
    )
    _require(
        "approval_channel" not in monitor or approvals or questions,
        "monitor.approval_channel needs monitor.approvals or monitor.questions, whose messages it takes",
    )
    reminders = monitor.get("approval_reminders_seconds", [])
    _require(
        not reminders or approvals,
        "monitor.approval_reminders_seconds needs monitor.approvals: true, the message that it repeats",
    )
    for i in range(1, len(reminders)):
        _require(
            reminders[i] > reminders[i - 1],
            f"monitor.approval_reminders_seconds[{i}] must be more than the entry before it: each counts from when "
            "the approval was asked for",
        )
    escalation = monitor.get("approval_escalation", {})
    _require(not escalation or approvals, "monitor.approval_escalation needs monitor.approvals: true")
    later = "monitor.approval_escalation.approvers"
    _once("approvers", policy.get("approvers", ()), _approver)
    _once(later, escalation.get("approvers", ()), _approver)
    _require(
        "approvers" not in escalation or "approvers" in policy,
        f"{later} needs approvers: without that list everybody who holds workflow.approve may decide from the start",
    )
    _require(
        "ai_max_budget_usd" not in policy,
        "ai_max_budget_usd is not supported: most AI providers do not report a price; bound the AI agents of a "
        "workflow with limits.ai_tokens",
    )
    _require(
        "ai_max_steps" not in policy,
        "ai_max_steps is not supported: bound the AI agents of a workflow with limits.ai_tokens",
    )
    if "ai_agents" in policy:
        agents = policy["ai_agents"]
        _require(agents, "ai_agents must hold from 1 to 16 entries (omit it for none)")
        _require(len(agents) <= 16, "ai_agents must hold at most 16 entries")
        for i, name in enumerate(agents):
            try:
                validate("agent_name", name)
            except ValueError:
                raise ValueError(
                    f"ai_agents[{i}] must be the name of an ai_agent record: 1 to 256 bytes without a slash or a "
                    "control character"
                ) from None
        _once("ai_agents", agents)
        _require(
            "ai_tokens" in policy.get("limits", {}),
            "limits.ai_tokens is required with ai_agents: how many tokens one run may use",
        )


def _policy(policy):
    for key in ("identity", "webhook_secret"):
        if key in policy:
            _secret_ref(key, policy[key])
    for alias, connection in policy.get("connections", {}).items():
        _secret_ref(_entry("connections", alias, "secret"), connection["secret"])
    for alias, target in policy.get("targets", {}).items():
        _oid(target["oid"])
        _secret_ref(_entry("targets", alias, "api_key"), target["api_key"])
    for key, value in policy.get("limits", {}).items():
        _require(_policy_limit(key, value), "invalid policy limit")
    if "capture" in policy:
        capture = policy["capture"]
        fields = capture["fields"]
        _require(
            1 <= len(fields) <= 256
            and len(set(fields)) == len(fields)
            and 60 <= capture["retention_seconds"] <= 2592000,
            "invalid capture policy",
        )


def _scalars(fields, table=False):
    # A table record may omit any column, so an empty record is valid.
    _require(len(fields) <= (32 if table else 64))
    for k, v in fields.items():
        _text(k, 1024)
        if table:
            validate("id", k)
        _require(
            type(v) in (str, int, float, bool) or (v is None and not table),
            "invalid scalar projection",
        )


def _record_ops(ops):
    """Check an atomic RecordOp batch beyond its schema.

    The engine refuses the same shapes; checking here keeps a malformed batch
    from ever being sent with an idempotency key the caller might reuse.
    """
    seen = set()
    tables = set()
    for op in ops:
        _key(op["key"])
        kind = op["op"]
        pair = (op["table"], op["key"])
        _require(pair not in seen, "each table and key may appear once per batch")
        seen.add(pair)
        tables.add(op["table"])
        _require(not (op.get("if_absent") and "if_etag" in op), "use if_etag or if_absent, not both")
        if kind in ("put", "merge"):
            _require(
                "value" in op and "column" not in op and "by" not in op,
                f"{kind} needs a value and no column or by",
            )
            _scalars(op["value"], table=True)
        elif kind == "incr":
            _require(
                "column" in op and "by" in op and "value" not in op,
                "incr needs a column and by and no value",
            )
        else:
            _require(
                not {"value", "column", "by", "ttl_seconds"} & op.keys(),
                "delete takes no value, column, by or ttl_seconds",
            )
    _require(len(tables) <= MAX_RECORD_TABLES, "a batch spans at most 4 tables")


def _webhook_key(key, what="a webhook key"):
    """Check a key or reference sent in a header, where padding is trimmed on the way."""
    _key(key)
    _require(key.strip(" \t") == key, f"{what} has no leading or trailing space or tab")


def _key_header(key):
    """The key's UTF-8 bytes, which are what is signed, as the Latin-1 text HTTP libraries send unchanged"""
    return key.encode().decode("latin-1")


def _keyed_inputs(inputs):
    _require(len(canonical(inputs)) <= MAX_KEYED_INPUT_BYTES, "keyed start inputs are limited to 16 KiB")


def _keyed_start(request):
    _require(
        not ("delay_seconds" in request and "start_at_ms" in request),
        "use delay_seconds or start_at_ms, not both",
    )
    if "key" in request:
        _key(request["key"])
        if "body" in request:
            _webhook_key(request["key"])
            _keyed_inputs(loads(request["body"].encode()))
        else:
            _keyed_inputs(request["inputs"])


# What list_runs takes as a state and no run is in: its runs have states of their own.
RUN_FILTERS = ("failed_any", "needs_person")

# The service's bound on the reason of revoke and clear_revocation.
REVOCATION_REASON_BYTES = 256


def _inventory(files):
    sizes: dict[str, int] = {}
    totals: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    for f in files:
        key, size, kind = f["sha256"], f["size"], f["kind"]
        _require(sizes.setdefault(key, size) == size, "conflicting upload lengths")
        counts[kind] += 1
        totals[kind] += size
        _require(
            totals[kind] <= LIMITS.get(kind + "_bytes", LIMITS["source_bytes"]),
            "upload size limit exceeded",
        )
    _require(
        counts["source"] <= LIMITS["source_files"] and counts["wheel"] <= LIMITS["wheels"],
        "upload file limit exceeded",
    )
    return sizes


def _signed(body, content):
    """The raw body and the proof headers of a call that a signature protects instead of a token"""
    raw = body["body"].encode()
    _require(
        len(raw) <= 65536
        and content(loads(raw))
        and re.fullmatch("[A-Za-z0-9_-]{1,128}", body["id"])
        and re.fullmatch("0|[1-9][0-9]{0,11}", body["timestamp"]),
        "invalid webhook",
    )
    return raw, {
        "Content-Type": "application/json",
        "X-Workflow-Id": body["id"],
        "X-Workflow-Signature": body["signature"],
        "X-Workflow-Timestamp": body["timestamp"],
    }


def _prepare(op, oid, request):
    route = ROUTES[op]
    validate(route["request"], request)
    if op == "create_upload":
        for target in request.get("targets", []):
            _oid(target)
    for name in (
        "cursor",
        "idempotency_key",
        "delivery_id",
        "correlation",
        "build_id",
        "upload_id",
        "runtime_id",
        "reason",
        "operation",
        "state",
    ):
        if name in request:
            _text(request[name], {"cursor": 4096, "reason": REVOCATION_REASON_BYTES}.get(name, 512))
    if "workflow" in request:
        validate("id", request["workflow"])
    if "period" in request:
        _period(request["period"], days=op == "run_usage")
    if "consent" in request:
        _require(request["consent"] is True, "live access requires explicit consent")
    if "files" in request:
        _inventory(request["files"])
    for name, most in (("inputs", LIMITS["input_bytes"]), ("value", MAX_VALUE_BYTES)):
        if name in request:
            _require(len(canonical(request[name])) <= most, f"workflow {name} too large")
    if op == "search_records" and "key" in request:
        _key(request["key"])
    if op in ("add_review", "decide") and "note" in request:
        # It has no condition, and a note would read like one.
        _require(request["decision"] != "approve", "a note goes with a denial: an approval takes none")
    if op == "answer":
        _key(request["reference"])
    if op == "answer_webhook":
        _webhook_key(request["reference"], "a reference")
        # The signature covers only the ID, so it is also the idempotency key.
        _require(request["idempotency_key"] == request["id"], "the idempotency key of a signed answer is its id")
    if op == "change_records":
        _record_ops(request["ops"])
    if op in ("start_run", "start_webhook_run"):
        _keyed_start(request)
    if op == "run_usage" and "by" not in request:
        _require(not {"cursor", "limit"} & request.keys(), "cursor and limit need by: source")
    if op == "run_usage" and "by" in request:
        _require(len(request["period"]) == 7, "by: source needs a month, YYYY-MM")
    if op == "revoke":
        if request["selector"] == "org":
            _require(request["value"] == oid, "wrong organization")
        else:
            validate("id" if request["selector"] == "workflow" else "hash", request["value"])
    body = request.copy()
    path = route["path"]
    for field in re.findall(r"{(\w+)}", path):
        path = path.replace("{" + field + "}", _segment(body.pop(field)))
    path = f"workflows/{oid}" + path
    if route["method"] == "GET":
        return path + ("?" + urlencode(body) if body else ""), None, None
    if op == "start_webhook_run":
        raw, headers = _signed(body, lambda value: isinstance(value, dict))
        if "key" in body:
            headers["X-Workflow-Key"] = _key_header(body["key"])
        if body.get("delay_seconds"):
            headers["X-Workflow-Delay"] = str(body["delay_seconds"])
        if body.get("flush"):
            headers["X-Workflow-Flush"] = "1"
        return path, raw, headers
    if op == "answer_webhook":
        # The body is the answer itself, any JSON value.
        raw, headers = _signed(body, lambda value: True)
        headers["X-Workflow-Slug"] = body["workflow"]
        headers["X-Workflow-Kind"] = body["kind"]
        headers["X-Workflow-Reference"] = _key_header(body["reference"])
        headers["X-Workflow-Signal"] = body["name"]
        return path, raw, headers
    _require(len(canonical(request)) <= 1 << 20, "workflow request too large")
    return path, canonical(body), None


def _response_limit(model):
    if model in ("AuthoringCatalog", "BuildReport", "ReleaseDetails", "StarterProject"):
        return 512 << 10
    if model == "Upload":
        return 8 << 20
    if model == "PlanView":
        return 4 << 20
    if model in ("PackageChunk", "ExportChunk"):
        return 384 << 10
    if model in ("Inspection", "ApprovalDetail", "Sample"):
        # The service's 1 MiB of result, plus its envelope.
        return (1 << 20) + (4 << 10)
    if model in (
        "Receipt",
        "Delivery",
        "Budget",
        "Fence",
        "Probe",
        "Export",
        "Capture",
        "ScheduleStatus",
        "ReadSession",
        "Operations",
        "HeldDecision",
    ):
        return 16 << 10
    return 2 << 20


def _served(asked, out):
    """Check that the answer is for the generation that was asked for, and the order of the list

    Two generations may have the same epoch, which is only a name for people. The first of the list is the newest.
    """
    listed = {row["id"]: row for row in out.get("generations", [])}
    epochs = [row["epoch"] for row in listed.values()]
    _require(len(listed) == len(out.get("generations", [])) and epochs == sorted(epochs, reverse=True))
    if asked is None:
        return
    # The pins are compared, and no id is computed: a later service can have fields in them that were left out here.
    row = next(iter(listed.values()), None) if asked == "newest" else listed.get(asked)
    _require(row is not None and all(row[key] == out[key] for key in ("runtime", "compiler", "catalog")))


def _starter(req, out):
    """Check that a starter is the one that was asked for, and a whole project with a lock for that generation"""
    from ..workflow.files import check_path, toml

    _require(out["name"] == req["name"])
    files = {}
    folded = set()
    for name, data in out["files"].items():
        check_path(name)
        folded.add(name.casefold())
        files[name] = binary(data)
    _require(len(folded) == len(files) and sum(map(len, files.values())) <= 256 << 10)
    _require(all(name in files for name in ("workflow.toml", "workflow.lock", "pyproject.toml", "pylock.toml")))
    lock = loads(files["workflow.lock"])
    validate("Lock", lock)
    if req.get("generation", "newest") != "newest":
        # The ID of a generation is the hash of its three pins.
        pins = {key: lock[key] for key in ("runtime", "compiler", "catalog")}
        _require(sha256(canonical(pins)) == req["generation"])
    _require(
        lock["pylock"]["sha256"] == sha256(files["pylock.toml"])
        and lock["pylock"]["size"] == len(files["pylock.toml"])
    )
    _require(lock["dependency_spec_sha256"] == sha256(files["pyproject.toml"]))
    project = toml(files["workflow.toml"])
    _require(
        project.get("runtime") == lock["runtime"]["id"]
        and isinstance(project.get("suite"), str)
        and project["suite"] in files
    )


# What is said about a policy or a run holds after that expires, also when it does on the way here.
_OUTLIVES = {
    "ActivationStatus", "ActivationStatusPage", "AttentionPage", "FleetActivationPage", "Health", "HealthPage", "Release",
    "ReviewTarget",
}


def _drop_expired(op, out, now_ms):
    if op in ("search_records", "list_replays"):
        # A row may expire between the read and this check: it is gone, the
        # rest of the page is not.
        out["items"] = [r for r in out["items"] if r.get("expires_at_ms", now_ms + 1) > now_ms]


def _verify(op, oid, req, out):
    model = ROUTES[op]["response"]
    project(model, out)
    rows = out.get("items", [])
    if "items" in out:
        most = _PAGE_ROWS.get(model, 100)
        _require(len(rows) <= min(req.get("limit", most), most))
    for row in [out, *rows]:
        for field in _ECHOES & req.keys() & row.keys():
            # A change of a run that this one started names that run.
            _require(row[field] == req[field] or (op, field) == ("list_run_changes", "run_id"))
        for field in (
            "run_id",
            "evidence_id",
            "export_id",
            "revocation_id",
            "replay_id",
            "job_id",
            "effect_id",
        ):
            if field in row:
                validate("hash", row[field])
        for field in ("state", "reason", "disposition"):
            if field not in row or field == "reason" and model == "ApprovalDetail":
                # The reason of an approval is a text of the workflow's author, with values of the run.
                continue
            if field == "reason" and op == "list_revocations":
                # What a person wrote with the revocation, not a code.
                _require(0 < len(row[field].encode()) <= REVOCATION_REASON_BYTES)
            else:
                _require(re.fullmatch("[a-zA-Z][a-zA-Z0-9_.:-]{0,127}", row[field]))
        for field in ("workflow", "via_child"):
            if field in row:
                validate("id", row[field])
        if "cursor" in row:
            _text(row["cursor"], 4096)
            _require(row["cursor"] != req.get("cursor"))
        if op in ("list_runs", "list_jobs") and req.get("state") not in (None, *RUN_FILTERS) and row is not out:
            _require(row["state"] == req["state"])
        if op == "list_releases" and row is not out:
            _require(row["review"] == req.get("state", "awaiting_review"))
        if op == "list_activation_status" and req.get("expired") and row is not out:
            _require(row.get("disabled_because") == "expired")
        if op == "search_records" and row is not out:
            _scalars(row["value"], True)
    if op == "change_records":
        if out["ok"]:
            _require(
                not out["conflicts"]
                and [(r["table"], r["key"]) for r in out["results"]]
                == [(o["table"], o["key"]) for o in req["ops"]]
            )
            for result, o in zip(out["results"], req["ops"]):
                _require(result["action"] in (o["op"], "noop") and (result["action"] == "noop") <= (o["op"] == "delete"))
        else:
            _require(not out["results"] and out["conflicts"])
            pairs = {(o["table"], o["key"]) for o in req["ops"]}
            _require(all((c["table"], c["key"]) in pairs for c in out["conflicts"]))
    if op in ("start_run", "start_webhook_run") and "key" in out:
        _require(out["key"] == req.get("key"))
    if op in ("start_run", "start_webhook_run") and "workflow" in out:
        _require(out["workflow"] == req["workflow"])
    if op == "preview_revocation":
        _require((out["selector"], out["value"]) == (req["selector"], req["value"]) and "generation" in out)
    if op == "list_record_uses":
        _require((out["selector"], out["value"]) == (req["selector"], req["value"]))
        # Nobody checks a table, and it has no version of its own in a release.
        _require(req["selector"] == "connection" or "last_check" not in out and not any("unusable_because" in r for r in rows))
        # Only a table has records, and "at least" says something of their number alone.
        _require("records" not in out or req["selector"] == "table")
        _require("records_at_least" not in out or "records" in out)
    if op == "list_revocations":
        for row in rows:
            _require(all(row[k] == req[k] for k in ("selector", "value") if k in req))
    if model == "RunHealthPage":
        snapshot_ms = _snapshot_ms(out["snapshot_at"])
        _require(
            out["from_ms"] < out["until_ms"] <= snapshot_ms
            and out["covered_through_ms"] == (0 if out.get("cursor") else out["until_ms"])
        )
        if "window_ms" in req:
            _require(
                req["window_ms"] > 0
                and out["until_ms"] - out["from_ms"] == req["window_ms"]
                and out["until_ms"] == snapshot_ms
            )
        _require(len({row["run_id"] for row in rows}) == len(rows))
        _require(all(out["from_ms"] <= row["created_ms"] < out["until_ms"] for row in rows))
    elif model == "Usage":
        # Only a split by source has sources and a cursor. They are ordered.
        sources = [row["source_oid"] for row in out.get("sources", [])]
        _require("by" in req or not sources and "cursor" not in out)
        _require(len(sources) <= req.get("limit", 0) and bool(sources) >= ("cursor" in out))
        _require(all(a < b for a, b in zip(sources, sources[1:])))
    elif model == "AuthoringCatalog":
        _served(req.get("generation"), out)
        _require(len({starter["name"] for starter in out["starters"]}) == len(out["starters"]))
    elif model == "StarterProject":
        _starter(req, out)
    elif model == "BuildReport":
        _require(all(not row["passed"] or not row["issues"] for row in rows))
    elif model == "ReleaseDetails":
        _require(req["expected_revision"] == out["revision"])
        _require(
            len(out["bindings"]) <= req.get("limit", 100)
            and len(canonical(out["config"])) <= 64 << 10
        )
        for binding in out["bindings"]:
            if "endpoint" in binding:
                endpoint = binding["endpoint"]
                parsed = urlsplit(endpoint)
                _require(
                    parsed.scheme in {"http", "https"}
                    and parsed.netloc
                    and parsed.username is None
                    and parsed.password is None
                    and endpoint == parsed.scheme + "://" + parsed.netloc
                )
    elif model == "ReleaseHistoryPage":
        # Each entry carries the policy fields a rollback writes back.
        for row in rows:
            policy = row["policy"]
            _require(policy.get("package_sha256") == row["package_sha256"])
            _require(policy.get("profile") == row["profile"])
            _policy(policy)
    elif model == "StepIO":
        # Values of a step that nobody names are not those of the requested one.
        # A refusal has no values, and may come without the step.
        _require(not out["available"] or "step_id" not in req or "step_id" in out)
        # Values travel only when the service says they are available.
        if not out["available"]:
            _require(
                not {"input", "output", "response"} & out.keys()
                and not out["input_truncated"]
                and not out["output_truncated"]
                and not out.get("response_truncated")
            )
        # A step returned something, or it was refused. A value that is too large
        # to show leaves only its flag.
        _require(not all(side in out or out.get(f"{side}_truncated") for side in ("output", "response")))
    elif model == "ItemLabels":
        # A job that is not one of the run is not in the answer.
        _require(out["available"] or not rows)
        _require({row["job_id"] for row in rows} <= set(req["job_ids"]) and len({row["job_id"] for row in rows}) == len(rows))
    elif model == "Release":
        policy = out["policy"]
        _policy(policy)
        _text(out["policy_etag"])
        _require(policy["package_sha256"] == out["package_sha256"])
        _require(policy["profile"] == out["profile"])
    elif model == "ReviewTarget" and op == "add_review":
        verdict = {"approve": "approved", "deny": "denied", "revoke": "revoked"}
        _require(out["review"] == verdict[req["decision"]])
        _made(out["revision"], req["expected_revision"], stop=req["decision"] != "approve")
    elif model == "HeldDecision":
        # With another outcome nobody knows what became of the action.
        _require(out["outcome"] in ("sends", "asks_approval", "dropped"))
        _require((out["outcome"] == "dropped") == (req["decision"] == "drop"))
        _require(("approval_id" in out) == (out["outcome"] == "asks_approval"))
    elif model == "Replay":
        # Revisions are opaque. A comparison describes only a completed
        # evaluation, and its own state must agree with the replay. Of a state
        # that this version does not know, only the second is sure.
        if "comparison" in out:
            _require(out["comparison"]["state"] == out["state"])
            _require(out["state"] not in {"evaluating", "failed", "timed_out"})
        else:
            _require(out["state"] not in {"matched", "different", "incomplete", "nondeterministic"})
    elif model == "Artifact":
        _require(out["artifact_sha256"] == sha256(canonical(out["manifest"])))
    elif model == "Budget":
        _require(req.get("workflow") == out.get("workflow"))
        if op == "set_run_budget":
            _require(
                req["limit"] == out["limit"]
                and int(out["revision"]) == int(req["expected_revision"]) + 1
            )
        elif out["revision"] == "0":
            _require(out["limit"] == "0")
    elif model == "Build":
        _segment(out["build_id"])
    elif model == "Upload":
        _segment(out["upload_id"])
        _require(set(req.get("targets", [])) == set(out.get("targets", [])))
        sizes = _inventory(req["files"])
        _require([(s["sha256"], s["size"]) for s in out["slots"]] == list(sizes.items()))
        _require(len({s["slot"] for s in out["slots"]}) == len(sizes))
        _require(len({_object_path(s["url"]) for s in out["slots"]}) == len(sizes))
        for slot in out["slots"]:
            _text(slot["slot"])
    elif model in ("PackageChunk", "ExportChunk"):
        b = binary(out["data"])
        end = out["offset"] + len(b)
        _require(
            len(b) <= LIMITS["chunk_bytes"]
            and end <= out["size"]
            and (b or out["eof"])
            and out["eof"] == (end == out["size"])
        )
        if out["offset"] == 0 and out["eof"]:
            _require(sha256(b) == out["sha256"])
    elif model == "Fence":
        _require(out["denied"] == (op == "revoke"))
        _made(out["generation"], req["expected_generation"], stop=op == "revoke")
    elif model == "ReadSession" and op != "get_read_session":
        _require(out["state"] == ("open" if op == "create_read_session" else "closed"))
    elif model == "Inspection":
        # An approval and a sample may show lists and objects too, such as the
        # tags of a sensor or the query of a request.
        _scalars(out["fields"])
    if model not in _OUTLIVES and op not in {"close_read_session", "delete_evidence", "search_records", "list_replays"}:
        for row in [out, *rows]:
            if "expires_at_ms" in row:
                _require(row["expires_at_ms"] > time.time() * 1000, "expired workflow response")
