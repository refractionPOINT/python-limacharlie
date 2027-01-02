"""Parity with the immutable engine assets and generated SDK."""

import inspect
import json
import runpy
from pathlib import Path

import pytest

from limacharlie.workflow import contract as c, models
from limacharlie.sdk._workflow_routes import WorkflowRoutes

DIR = Path(c.__file__).parent
VECTORS = json.loads((DIR / "vectors.json").read_bytes())


def test_contract_provenance():
    for name, digest in {
        "schema": "6d0b99eac7eed945e1a23198302424c5089df0b37d648cefbc13c2f9ee5d56b9",
        "routes": "5ed82acc11e2f7327e0a04a1da18f6db3200f0e47ca67dd4e98dcf96dbfcf10c",
        "vectors": "84d1028c9521fb6fad2a66a7ec823a342a8341f9e825a9618d2279a4f372eb74",
        "catalog": "9ce9fa591fcfe00a0a2d00daf0cae9c822ece325ed50cf09dbbe5ae12cf741ba",
    }.items():
        assert c.sha256((DIR / f"{name}.json").read_bytes()) == digest
    generator = runpy.run_path(str(Path(__file__).parents[2] / "tools/generate_workflows.py"))
    assert generator["models"]() == Path(models.__file__).read_text()
    assert generator["methods"]() == Path(inspect.getfile(WorkflowRoutes)).read_text()
    assert generator["operations"]() == (DIR / "skill" / "operations.md").read_text()
    for private in ("start_dr_run", "check_policy_write", "get_upload_targets"):
        assert private not in c.ROUTES
        assert not hasattr(WorkflowRoutes, private)
    for name, route in c.ROUTES.items():
        method = getattr(WorkflowRoutes, name)
        assert set(inspect.signature(method).parameters) - {"self"} == set(
            c.DEFS[route["request"]]["properties"]
        )


def test_a_connection_says_how_its_client_signs_in():
    record = {"host": "graph.example.com", "kind": "oauth2", "secret": "hive://secret/app", "token_url": "https://login.example.com/token"}
    for way in ("body", "basic", "private_key_jwt"):
        c.validate("WorkflowConnection", {**record, "client_auth": way})
    with pytest.raises(ValueError, match="client_auth"):
        c.validate("WorkflowConnection", {**record, "client_auth": "client_secret_jwt"})


@pytest.mark.parametrize("case", VECTORS["reply"], ids=lambda case: case["name"])
def test_replies_of_a_later_service(case):
    model, text = case["model"], case["text"]
    if "projected" not in case and not case.get("gateway"):
        with pytest.raises(ValueError):
            c.project(model, c.loads(text))
        return
    sent = c.loads(text)
    known, dropped = c.project(model, sent)
    # What only the gateway refuses, because it decides by it, a client passes on.
    assert known == case.get("projected", sent) and dropped == case.get("dropped", [])
    assert sent == c.loads(text), "the reply was changed in place"
    if case.get("later"):
        with pytest.raises(ValueError):
            c.validate(model, known)
    elif not case.get("gateway"):
        c.validate(model, known)
    if dropped:
        with pytest.raises(ValueError):
            c.validate(model, sent)


TEXTS = ("x", "a" * 64, "1", "YQ==", "a" * 32, "00000000-0000-4000-8000-000000000000", "2026-12-01T00:00:00Z",
         "00o" + "a" * 17, "00u" + "a" * 17, "abc", "/v1", "a.example")
GRANTED = {"Policy", "Capabilities", "BindingDetail", "Manifest"}


def _least(s):
    """The smallest value of a schema"""
    if "$ref" in s:
        return _least(c.DEFS[s["$ref"].split("/")[-1]])
    if "oneOf" in s:
        return _least(s["oneOf"][0])
    if "const" in s or "enum" in s:
        return s.get("const", s.get("enum", [None])[0])
    kind = s.get("type")
    if kind == "object":
        return {key: _least(s["properties"][key]) for key in s.get("required", ())}
    if kind == "array":
        return [_least(s["items"]) for _ in range(s.get("minItems", 0))]
    if kind == "string":
        return next(x for x in TEXTS if c._accepts(s, x))
    return {"integer": s.get("minimum"), "number": 0, "boolean": True}.get(kind)


def _with_later_values(s, inside=()):
    """Per closed list below a schema: its place, and the smallest value that holds LATER there"""
    if "$ref" in s:
        name = s["$ref"].split("/")[-1]
        if name not in inside:
            yield from (((name, *at), v) for at, v in _with_later_values(c.DEFS[name], (*inside, name)))
    elif "oneOf" in s:
        for variant in s["oneOf"]:
            yield from (((ONE_OF, *at), v) for at, v in _with_later_values(variant, inside))
    elif "enum" in s or isinstance(s.get("const"), str):
        yield (), LATER
    elif s.get("type") == "array":
        yield from (((*at, "[]"), [v]) for at, v in _with_later_values(s["items"], inside))
    elif s.get("type") == "object":
        least = _least(s)
        for key, sub in s.get("properties", {}).items():
            # A single value that must be there tells alternatives apart. One that can be left out is a list of one.
            apart = (ONE_OF,) if "const" in sub and key in s.get("required", ()) else ()
            yield from (((key, *apart, *at), {**least, key: v}) for at, v in _with_later_values(sub, inside))
        if isinstance(extra := s.get("additionalProperties"), dict):
            key = _least(s.get("propertyNames", {"type": "string"}))
            yield from ((("*", *at), {**least, key: v}) for at, v in _with_later_values(extra, inside))
            if "enum" in s.get("propertyNames", {}):
                yield ("<key>",), {**least, LATER: _least(extra)}


LATER = "a_later_value2"
ONE_OF = "<alternative>"


@pytest.mark.parametrize("model", sorted({route["response"] for route in c.ROUTES.values()}))
def test_later_value_of_every_closed_list(model):
    """A reply passes it on as text

    What a caller sends, what a reviewer grants and what tells alternatives apart has known values only.
    """
    for at, reply in _with_later_values({"$ref": f"#/$defs/{model}"}):
        with pytest.raises(ValueError):
            c.validate(model, reply)
        if {*GRANTED, ONE_OF} & set(at):
            with pytest.raises(ValueError):
                c.project(model, reply)
            continue
        assert c.project(model, reply) == (reply, []), at
        later = json.loads(json.dumps(reply).replace(LATER, "not a code"))
        with pytest.raises(ValueError):
            c.project(model, later)


def test_nested_alternatives_are_projected():
    value = {"literal": 1, "note": 1}
    for _ in range(25):
        value = {"op": "not", "args": [value], "note": 1}
    known, dropped = c.project("Value", value)
    assert "note" not in c.canonical(known).decode() and len(dropped) == 26


def test_vectors():
    for v in VECTORS["canonical"]:
        raw = c.canonical(c.loads(v["input"]))
        assert raw.decode() == v["canonical"]
        assert c.sha256(raw) == v["sha256"]
    for v in VECTORS["source"]:
        assert c.sha256(v["bytes"].encode()) == v["sha256"]
    c.validate("Plan", VECTORS["plan"])
    c.validate("Suite", VECTORS["suite"])
    c.validate("Catalog", c.CATALOG)
    for route in c.ROUTES.values():
        c.validate("Route", route)
    for bad in VECTORS["invalid_plan"]:
        with pytest.raises(ValueError):
            c.validate("Plan", bad)
    for bad in [*VECTORS["invalid_json"], "NaN", "1e16", b'"\xff"', "[" * 66 + "]" * 66]:
        with pytest.raises(ValueError):
            c.loads(bad)


def test_adapter_contract():
    for name in ["West / %2F 東京", "...", "é" * 512]:
        c.validate("AdapterInput", {"name": name})
        c.validate("AdapterResult", {"name": name, "enabled": False, "changed": False})
    for name in ["", ".", "..", "line\n", "\x7f", "é" * 512 + "a"]:
        with pytest.raises(ValueError):
            c.validate("AdapterInput", {"name": name})
    for version in ["", "a b", "é", "v" * 129]:
        with pytest.raises(ValueError):
            c.validate("AdapterSwitchInput", {"name": "West", "expected_version": version})
    for operation in ["adapter.disable@3", "adapter.enable@3"]:
        descriptor = c.CATALOG["operations"][operation]
        assert descriptor["inputs"] == "AdapterSwitchInput"
        assert descriptor["adapter"] == "lc"
        assert descriptor["receipt"] == "none"
        assert "lookup" not in descriptor
    with pytest.raises(ValueError):
        c.validate("AdapterResult", {"name": "West", "enabled": True})


@pytest.mark.parametrize(
    "name,value",
    [
        ("one", True),
        ("two", 2.0),
        ("key", "é" * 65),
        ("data", "AB=="),
        ("hash", "a" * 64 + "\n"),
        ("page", 0),
        ("page", 101),
        ("dec", "01"),
        ("Policy", {**VECTORS["policy_intent"][0]["policy"], "organization_keys": []}),
        ("Policy", {**VECTORS["policy_intent"][0]["policy"], "allow_manual": 1}),
        ("Policy", {**VECTORS["policy_intent"][0]["policy"], "limits": {"max_parallel_jobs": 1.0}}),
    ],
)
def test_strict_fields(name, value):
    with pytest.raises(ValueError):
        c.validate(name, value)


def test_numeric_underflow():
    # contract.TestNumericUnderflow at cba874d91.
    for number in ["1e-999", "-1E-999", "0.0001e-320", "-1e-324"]:
        with pytest.raises(ValueError):
            c.loads('{"n":' + number + "}")
    for number, expected in {
        "0e-999": 0,
        "-0.000E-999": 0,
        "1e-7": 1e-7,
        "-1.2e-7": -1.2e-7,
        "5e-324": 5e-324,
    }.items():
        assert c.loads(number) == expected


def described(name):
    """An operation without what it says for a reader and what it can refuse"""
    operation = dict(c.CATALOG["operations"][name])
    assert operation.pop("description")
    # Only an operation on a third party's service needs no permission of the organization.
    assert operation.pop("permissions", None) or operation["adapter"] == "okta"
    operation.pop("refusals", None)
    assert ("ext.request" in c.CATALOG["operations"][name].get("permissions", [])) == bool(operation.pop("extension", None))
    return operation


def test_people_and_machines_contract():
    for name, inputs, outputs in (
        ("entity.resolve@2", "EntityResolveInput", "EntityResolved"), ("entity.get@1", "EntityGetInput", "EntityCard"),
        ("entity.activity@1", "EntityActivityInput", "EntityActivity"),
    ):
        operation = described(name)
        assert operation.pop("optional_permissions")
        assert operation == {
            "inputs": inputs, "outputs": outputs, "adapter": "lc", "kind": "read",
            "version": "1", "receipt": "none", "approval": False,
        }
    asked: models.EntityResolveInput = {"type": "hostname", "value": "é" * 512}
    c.validate("EntityResolveInput", asked)
    for wrong in ({"value": asked["value"] + "a"}, {"value": ""}, {"value": "host\n"}, {"type": "name"}, {"at_ms": 999}):
        with pytest.raises(ValueError):
            c.validate("EntityResolveInput", {**asked, **wrong})
    result: models.EntityResolved = {
        "outcome": "possible",
        "candidates": [
            {"entity_id": "eh_abc", "kind": "host", "confidence": "possible", "via_type": "hostname", "approximate": True},
        ],
        "confirmed_count": 0,
        "possible_count": 1,
        "logons_status": "no_permission",
        "observed_at_ms": 1700000000000,
        "freshness": [{"source": "okta", "stale": True}],
    }
    c.validate("EntityResolved", result)
    for invalid in (
        {"outcome": "found"}, {"entity_id": "eu_OTHER"}, {"confidence": "possible"}, {"observed_at_ms": 0},
        {"candidates": result["candidates"] * 21}, {"match_count": 1},
    ):
        with pytest.raises(ValueError):
            c.validate("EntityResolved", {**result, **invalid})


PROVIDER_OPERATIONS = {
    "quota.sensor_plan@1": ("lc", "read", "QuotaPlanInput", "QuotaPlanResult"),
    "quota.sensor_raise@1": ("lc", "effect", "QuotaRaiseInput", "QuotaRaiseResult"),
    "mail.message@2": ("lc", "read", "MailInput", "MailRecord"),
    "mail.quarantine@2": ("lc", "effect", "MailQuarantineInput", "MailDispatch"),
    "mail.action@1": ("lc", "read", "MailActionInput", "MailObservation"),
    "okta.user@1": ("okta", "read", "OktaUserInput", "OktaUser"),
    "okta.suspend@1": ("okta", "effect", "OktaSuspendInput", "OktaDispatch"),
    "jira.inspect@1": ("jira", "read", "TicketLink", "TicketPlan"),
    "jira.sync@1": ("jira", "effect", "TicketSync", "TicketReceipt"),
}

MAIL_ID = "0f1e2d3c-4b5a-4968-8776-655443322110"
OKTA_USER = "00uabcdefghij0123456"
OKTA_ORG = "00o_ABCDEFGHIJ-12345"
HASH = "ab" * 32
QUARANTINE = {
    "msg_uuid": MAIL_ID, "provider": "m365", "mailbox_id": "Inbox / ü",
    "expected_updated_at": "2026-12-18T10:11:12.123456Z", "reason": "r" * 1024,
    "event_id": "e" * 128, "placement": "organization_policy",
}
LINK = {
    "case_number": 42, "case_id": MAIL_ID, "project_id": "10000", "issue_id": "10001",
    "origin": "jira", "field": "status", "case_status": "resolved", "jira_status": "3",
    "transition_id": "31",
}
PLAN = {
    "decision": "send", "cursor": "0", "case_revision": HASH, "jira_revision": HASH,
    "case_status": "resolved", "jira_status": "3", "peer_id": "", "content_sha256": HASH,
}
PROVIDER_SAMPLES = {
    "QuotaPlanInput": (
        {"increment": 20, "headroom": 0, "ceiling": 2147483647, "cooldown_seconds": 2592000},
        [{"cooldown_seconds": 0}, {"cooldown_seconds": 2592001}, {"ceiling": 2147483648},
         {"increment": -1}, {"headroom": "1"}],
    ),
    "QuotaPlanResult": (
        {"usage": 90, "quota": 100, "observed_at_ms": 1, "last_requested": 0, "revision": "0",
         "cooldown_until_ms": 0, "pending": False, "decision": "raise", "desired": 120},
        [{"decision": "decrease"}, {"revision": "01"}, {"revision": 1},
         {"revision": "1" * 20}, {"observed_at_ms": 0}, {"pending": 0}],
    ),
    "QuotaRaiseInput": (
        {"increment": 20, "headroom": 110, "ceiling": 200, "cooldown_seconds": 60,
         "event_id": "evt-1", "revision": "9223372036854775807", "expected_quota": 100,
         "desired": 120},
        [{"event_id": ""}, {"event_id": "e" * 129}, {"desired": 2147483648},
         {"revision": "-1"}, {"usage": 1}],
    ),
    "QuotaRaiseResult": ({"requested": 120}, [{"requested": -1}, {"paid": True}]),
    "MailInput": ({"msg_uuid": MAIL_ID}, [{"msg_uuid": MAIL_ID.upper()}, {"msg_uuid": "x"}]),
    "MailRecord": (
        {"msg_uuid": MAIL_ID, "found": False},
        [{"found": None}, {"found": "no"}, {"provider": "exchange"}, {"verdict": "clean"}, {"mailbox_id": ""},
         {"mailbox_id": "a\tb"}, {"updated_at": "2026-12-18"}, {"raw": ""}],
    ),
    "MailQuarantineInput": (
        QUARANTINE,
        [{"placement": "junk"}, {"reason": "r" * 1025}, {"reason": ""}, {"reason": "a\nb"},
         {"force": True}, {"expected_updated_at": "yesterday"}],
    ),
    "MailDispatch": (
        {"msg_uuid": MAIL_ID, "action_id": "0" * 32, "result": "pending"},
        [{"action_id": ""}, {"action_id": "A" * 32}, {"result": "applied"}],
    ),
    "MailActionInput": (
        {"request": QUARANTINE, "action_id": ""},
        [{"action_id": "0" * 31}, {"request": {**QUARANTINE, "placement": "inbox"}}],
    ),
    "MailObservation": (
        {"msg_uuid": MAIL_ID, "action_id": "f" * 32, "result": "ok",
         "placement": "quarantine_observed", "completed_at": "2026-12-18T10:11:12Z"},
        [{"placement": "quarantined"}, {"action_id": ""}, {"result": "unknown"}],
    ),
    "OktaUserInput": (
        {"user_id": OKTA_USER},
        [{"user_id": "jane@example.com"}, {"user_id": OKTA_USER[:-1]}, {"login": "jane"}],
    ),
    "OktaUser": (
        {"user_id": OKTA_USER, "org_id": OKTA_ORG, "principal_id": "00u" + "Z" * 17,
         "revision": "2026-12-18T10:11:12.000Z", "status": "LOCKED_OUT"},
        [{"status": "active"}, {"org_id": OKTA_USER}, {"revision": ""}],
    ),
    "OktaSuspendInput": (
        {"user_id": OKTA_USER, "org_id": OKTA_ORG, "principal_id": "00u" + "Z" * 17,
         "expected_revision": "2026-12-18T10:11:12.000Z", "expected_status": "ACTIVE",
         "event_id": "evt-1"},
        [{"expected_status": "SUSPENDED"}, {"principal_id": OKTA_ORG}, {"event_id": ""},
         {"reset_password": True}],
    ),
    "OktaDispatch": (
        {"user_id": OKTA_USER, "org_id": OKTA_ORG, "principal_id": "00u" + "Z" * 17,
         "revision": "2026-12-18T10:11:12.000Z", "acknowledged": True},
        [{"acknowledged": "yes"}, {"status": "SUSPENDED"}],
    ),
    "TicketLink": (
        LINK,
        [{"issue_id": "PROJ-1"}, {"issue_id": "0"}, {"case_number": 0},
         {"case_id": MAIL_ID.upper()}, {"origin": "email"}, {"field": "priority"},
         {"source_id": "g" * 36}, {"source_id": "a" * 37}, {"body": "text"}],
    ),
    "TicketPlan": (
        PLAN,
        [{"decision": "overwrite"}, {"case_revision": HASH.upper()}, {"cursor": ""},
         {"jira_status": ""}],
    ),
    "TicketSync": (
        {"link": LINK, "plan": PLAN, "event_id": "delivery-7"},
        [{"plan": {**PLAN, "text": "x"}}, {"link": {**LINK, "issue_id": "x"}}, {"event_id": ""}],
    ),
    "TicketReceipt": (
        {"cursor": "12", "origin": "cases", "field": "comment", "case_revision": HASH,
         "jira_revision": HASH, "note_id": MAIL_ID, "comment_id": "", "content_sha256": HASH},
        [{"field": "status_and_comment"}, {"note_id": "x"}, {"content": "text"}],
    ),
}


def test_provider_catalog():
    for name, (adapter, kind, inputs, outputs) in PROVIDER_OPERATIONS.items():
        assert described(name) == {
            "inputs": inputs, "outputs": outputs, "adapter": adapter, "kind": kind,
            "version": "1", "receipt": "none", "approval": kind == "effect",
        }
    # Every new definition is exercised below.
    names = {n for spec in PROVIDER_OPERATIONS.values() for n in spec[2:]}
    assert names == set(PROVIDER_SAMPLES)
    assert {v["adapter"] for v in c.CATALOG["operations"].values()} == {"lc", "cases", "okta", "jira", "feedback", "http"}


@pytest.mark.parametrize("name", sorted(PROVIDER_SAMPLES))
def test_provider_models(name):
    valid, invalid = PROVIDER_SAMPLES[name]
    c.validate(name, valid)
    for required in c.DEFS[name]["required"]:
        with pytest.raises(ValueError):
            c.validate(name, {k: v for k, v in valid.items() if k != required})
    for patch in invalid:
        with pytest.raises(ValueError):
            c.validate(name, {**valid, **patch})


@pytest.mark.parametrize("kind", ["sensor_quota", "ticket_pair"])
def test_reservation_release(kind):
    address = {"job_id": "1" * 64, "effect_id": "2" * 64,
               "at": {"step_id": "apply", "path": [], "attempt": 1}}
    job = dict(address, state="needs_resolution", revision="3", held_reservation=kind)
    c.validate("Job", job)
    with pytest.raises(ValueError):
        c.validate("Job", dict(job, held_reservation="other"))
    request = dict(address, run_id="3" * 64, expected_revision=job["revision"],
                   idempotency_key="release-once", evidence_ref="ops-42",
                   outcome="release_reservation")
    c.validate("ReconcileRunRequest", request)
    for change in ({"outcome": "retry"}, {"evidence_ref": ""}):
        with pytest.raises(ValueError):
            c.validate("ReconcileRunRequest", dict(request, **change))


def test_portable_digest_vectors():
    from limacharlie.sdk._workflow_wire import _policy
    from limacharlie.workflow.source import _package_id, profile_sha256

    package = VECTORS["package"]
    for order in ("entries", "shuffled"):
        assert _package_id(package[order]) == package["package_sha256"]
    for bad in package["invalid"]:
        with pytest.raises(ValueError):
            _package_id(bad)
    for case in VECTORS["profile"]:
        assert profile_sha256(case["profile"]) == case["profile_sha256"]
    for case in VECTORS["policy_intent"]:
        c.validate("Policy", case["policy"])
        _policy(case["policy"])
    assert profile_sha256({"config": {"nested": {}}}) != profile_sha256({})
    assert profile_sha256({"config": {"n": 1.0}}) == profile_sha256({"config": {"n": 1}})
    assert not hasattr(WorkflowRoutes, "check_policy_write")


def test_policy_limits_must_be_positive():
    from limacharlie.sdk._workflow_wire import _policy

    for key in ("run_seconds", "max_logical_operations", "max_parallel_jobs", "max_activity_attempts"):
        _policy({"limits": {key: 1}})
        for bad in (0, -1, True, 1.0, "1"):
            with pytest.raises(ValueError, match="invalid policy limit"):
                _policy({"limits": {key: bad}})
    for key in ("cpu_ms", "memory_mib_ms", "storage_bytes", "egress_bytes", "cost_micros"):
        _policy({"limits": {key: "1"}})
        _policy({"limits": {key: str(2**63 - 1)}})
        for bad in ("0", "01", "-1", "+1", " 1", "1.0", str(2**63), 1, True):
            with pytest.raises(ValueError, match="invalid policy limit"):
                _policy({"limits": {key: bad}})
    for key in ("provider_calls", "ai_tokens"):
        _policy({"limits": {key: 2**31 - 1}})
        for bad in (0, 2**31, False, "5"):
            with pytest.raises(ValueError, match="invalid policy limit"):
                _policy({"limits": {key: bad}})


def test_contract_schema_refuses_zero_limits():
    # The bundled schema holds every limit to 1 and up, as Hive does.
    policy = VECTORS["policy_intent"][0]["policy"]
    for key, least, refused in (("run_seconds", 1, (0,)), ("ai_tokens", 1, (0,)), ("cpu_ms", "1", ("0", "01"))):
        c.validate("Policy", {**policy, "limits": {key: least}})
        for value in refused:
            with pytest.raises(ValueError, match=f"limits.{key}"):
                c.validate("Policy", {**policy, "limits": {key: value}})
