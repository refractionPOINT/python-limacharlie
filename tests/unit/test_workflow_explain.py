"""A document refused offline says which field is wrong, in the service's words."""

import copy
import json
import random

import pytest

from limacharlie.sdk._workflow_wire import _policy
from limacharlie.workflow.contract import DEFS, validate
from limacharlie.workflow.explain import plain_name

POLICY = {
    "version": 3,
    "package_sha256": "a" * 64,
    "profile": "default",
    "profile_sha256": "b" * 64,
    "queue": {"ttl_seconds": 600},
    "connections": {"slack": {"host": "hooks.example.com", "kind": "bearer", "secret": "hive://secret/slack"}},
}
HASH = "a string of 64 lowercase hexadecimal characters (a SHA-256 digest)"
# Looks like a credential, in no issuer's format.
SECRET = "canaryKey_" + "9f8e7d6c5b4a39281706"


def edited(change):
    document = copy.deepcopy(POLICY)
    change(document)
    return document


@pytest.mark.parametrize(
    "change,message",
    [
        (
            lambda p: p["queue"].update(ttl_seconds=1),
            "queue.ttl_seconds must be a whole number from 300 to 604800",
        ),
        (
            lambda p: p["queue"].update(ttl_seconds="600"),
            "queue.ttl_seconds must be a whole number from 300 to 604800, not a string",
        ),
        (lambda p: p.update(max_actve=1), "max_actve is not a known field; did you mean max_active?"),
        (
            lambda p: p.update(ttl_seconds=600),
            "ttl_seconds is not a known field here; did you mean queue.ttl_seconds?",
        ),
        (lambda p: p.pop("package_sha256"), f"package_sha256 is required and must be {HASH}"),
        (lambda p: p.update(package_sha256="A" * 64), f"package_sha256 must be {HASH}"),
        (
            lambda p: p.update(inspect_step_values="yes"),
            "inspect_step_values must be a boolean (true or false), not a string",
        ),
        (lambda p: p.update(connections=[]), "connections must be an object, not a list"),
        (lambda p: p.update(version=2), "version must be 3"),
        (lambda p: p.update({SECRET: 1}), "the record has an unknown field, whose name is not shown"),
        (lambda p: p.update({"pass word": 1}), "the record has an unknown field, whose name is not shown"),
    ],
)
def test_policy_mistakes(change, message):
    with pytest.raises(ValueError) as refused:
        validate("Policy", edited(change))
    assert str(refused.value) == message


def test_a_name_that_is_not_allowed_is_not_shown():
    with pytest.raises(ValueError) as refused:
        validate("WorkflowTable", {"columns": {SECRET: "string"}})
    message = str(refused.value)
    assert "name is not shown" in message and SECRET not in message


def test_secret_pasted_for_a_reference():
    policy = edited(lambda p: p["connections"]["slack"].update(secret=SECRET))
    with pytest.raises(ValueError) as refused:
        validate("Policy", policy)
        _policy(policy)
    assert "connections.slack.secret must be hive://secret/<name>" in str(refused.value)
    assert SECRET not in str(refused.value)


def test_inspect_step_values_needs_only_seconds():
    policy = dict(POLICY, inspect_step_values=True, inspect_seconds=1200)
    validate("Policy", policy)
    _policy(policy)


def test_place_in_a_larger_document():
    with pytest.raises(ValueError, match=r"^content\.suite_sha256 must be a string of 64"):
        validate("hash", "x", "content.suite_sha256")


def test_plain_name():
    assert all(map(plain_name, ("a", "queue", "max_active", "http-hosts", "a" * 64)))
    assert not any(
        map(plain_name, ("", "a b", "é", "a.b", "a[1]", "1", "a" * 65, "a\n", SECRET, "c" * 32, "AKIAIOSFODNN7EXAMPLE"))
    )


def test_refusal_never_holds_a_value():
    # Names shown are the schema's or plain ones; every value here is a canary.
    rng = random.Random(1)
    canaries = [SECRET, "Passw0rd!", 777123777, [SECRET], {"x y": "Passw0rd!"}, {SECRET: 777123777}]
    known = sorted({name for d in DEFS.values() for name in d.get("properties", {})})
    refused = 0
    for _ in range(3000):
        document = copy.deepcopy(POLICY)
        for _ in range(rng.randint(1, 3)):
            place = rng.choice([d for d in (document, document.get("queue"), document.get("connections")) if isinstance(d, dict)])
            name = rng.choice([*place, rng.choice(known), SECRET, "Passw0rd!"])
            place[name] = copy.deepcopy(rng.choice(canaries))
        try:
            validate("Policy", document)
        except ValueError as exc:
            refused += 1
            text = str(exc)
            assert 0 < len(text) <= 512
            assert not any(part in text for part in ("4eC39", "Passw0rd", "777123777", "x y")), json.dumps(text)
    assert refused > 2900
