"""The credentials of an outside answer that a step doesn't get. The cases are the contract's."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from limacharlie.workflow.generation import newest
from limacharlie.workflow.testing import Fakes, Fault
from limacharlie.workflow.testing.run import _Session, _Stop
from limacharlie.workflow.withheld import Held, credential_name, withhold

CASES = json.loads((Path(__file__).parent / "fixtures" / "workflow_withheld_fields.json").read_bytes())
EVERYTHING = ["/content_type", "/json", "/status", "/text"]
TOKEN = "marker-of-a-token"


def test_names():
    names = CASES["names"]
    assert [name for name in names["withheld"] if not credential_name(name)] == []
    assert [name for name in names["kept"] if credential_name(name)] == []


@pytest.mark.parametrize("case", CASES["answers"], ids=lambda case: case["about"])
def test_answers(case):
    got, held = withhold(case["given"], case.get("projection", EVERYTHING), [])
    assert got == case["gets"]
    # The run holds what the step named, and nothing else.
    assert all(text in json.dumps(got) for text in held)
    assert bool(held) == ("marker" in json.dumps(got))


def test_a_step_always_learns_why_there_is_no_body():
    answer = {"status": 200, "content_type": "text/csv", "omitted": "too_large"}
    assert withhold(answer, ["/json", "/status"], [])[0] == {"status": 200, "omitted": "too_large"}


def test_no_projection_names_the_items_of_a_list():
    # The place of an item is written like that of a member called "*", which alone a projection can name.
    named = ["/json", "/json/*/token"]
    got, held = withhold({"json": [{"id": "a", "token": TOKEN}]}, named, [])
    assert got == {"json": [{"id": "a"}], "withheld_fields": ["/json/*/token"]} and held == []
    got, held = withhold({"json": {"*": {"token": TOKEN}}}, named, [])
    assert got == {"json": {"*": {"token": TOKEN}}} and held == [TOKEN]


def test_too_many_and_too_long():
    many = {f"k{n:02}": {"token": TOKEN} for n in range(40)}
    got, _ = withhold({"status": 200, "json": many}, ["/json"], [])
    assert got["withheld_fields"] == [f"/json/k{n:02}/token" for n in range(32)] and got["withheld_more"] is True
    got, _ = withhold({"status": 200, "json": {"x" * 256: {"token": TOKEN}}}, ["/json"], [])
    assert "withheld_fields" not in got and got["withheld_more"] is True
    # What is over the room of the run is withheld as if nobody named it.
    full = [f"held-{n:03}" for n in range(256)]
    got, held = withhold({"status": 200, "json": {"token": TOKEN}}, ["/json/token"], full)
    assert got == {"withheld_fields": ["/json/token"]} and held == full


def test_a_held_credential_is_found():
    held = Held([TOKEN, "short"])
    text = base64.b64encode(b"user:" + TOKEN.encode()).decode()
    for value in (
        TOKEN, f"a {TOKEN} b", {"x": [TOKEN]}, {TOKEN: 1}, text, TOKEN.replace("-", "%2d"), TOKEN.replace("-", "&#45;"),
        TOKEN.replace("-", "\\u002d"),
    ):
        assert held.in_(value), value
    assert not any(map(held.in_, ("short", "marker", 7, None, ["a"], "100% \\ & more")))
    assert not Held([]).in_(TOKEN)


def session_of(*projection):
    """A session whose activity reads a service and a lookup"""
    reads = {
        "login": {"operation": "http.get@1", "binding": "api", "projection": list(projection), "max_calls": 2, "paths": ["/login"]},
        "known": {"operation": "lookup.get@1", "binding": "list", "projection": ["/found"], "max_calls": 2},
    }
    manifest = {"activities": {"look": {"reads": ["known", "login"]}}, "capabilities": {"reads": reads}}
    fakes = Fakes()
    fakes.reads["login"] = {"status": 200, "json": {"id": 7, "token": TOKEN}}
    fakes.reads["known"] = {"found": False, "value": {}}
    session = _Session(SimpleNamespace(manifest=manifest, steps={}, children={}, generation=newest()), fakes, fakes.clock_ms)
    return session, {"alias": "look", "at": {"step_id": "look", "path": [], "attempt": 1}, "now_ms": fakes.clock_ms}


def test_an_activity_gets_what_it_gets_live():
    session, message = session_of("/json")
    assert session.activity_read(message, "login", {"path": "/login"}, "a") == {
        "json": {"id": 7}, "withheld_fields": ["/json/token"],
    }
    assert not message["credentials"]


def test_an_activity_makes_no_data_of_a_credential():
    session, message = session_of("/json/id", "/json/token")
    assert session.activity_read(message, "login", {"path": "/login"}, "a") == {"json": {"id": 7, "token": TOKEN}}
    assert message["credentials"] == [TOKEN]
    # Another outside service may have it, and LimaCharlie's own operation may not.
    session.activity_read(message, "login", {"path": "/login", "query": {"t": TOKEN}}, "b")
    with pytest.raises(_Stop) as stop:
        session.activity_read(message, "known", {"lookup": "list", "key": f"x-{TOKEN}"}, "c")
    assert stop.value.fault == {"status": "failed", "code": "credential_in_data"}
    (step, why), = session.failures
    assert step == "look" and why.startswith("ctx.read('known'): 'key' holds a value that looks like a credential")
    assert TOKEN not in why


def test_a_credential_of_an_earlier_step_counts():
    session, message = session_of("/json")
    message["credentials"] = [TOKEN]
    with pytest.raises(_Stop) as stop:
        session.activity_read(message, "known", {"lookup": "list", "key": TOKEN}, "a")
    assert stop.value.fault["code"] == "credential_in_data"
    assert Fault("failed", "credential_in_data").result("activity") == {"status": "failed", "code": "credential_in_data"}
