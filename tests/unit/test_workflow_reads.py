"""Reads that a connection declares (http.query@1): records written from a file, and the calls that use them."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from limacharlie.errors import ValidationError
from limacharlie.sdk.configs import Configs
from limacharlie.sdk.hive import Hive, HiveRecord
from limacharlie.workflow.clouds import check_clouds
from limacharlie.workflow.contract import CATALOG, DEFS
from limacharlie.workflow.generation import newest
from limacharlie.workflow.reads import not_text
from limacharlie.workflow.testing import Fakes, Fault
from limacharlie.workflow.testing.http import wrong_template, wrong_values
from limacharlie.workflow.testing.run import _Session, _Stop, WorkflowTestError

OPERATION = {"inputs": "HttpQueryInput", "outputs": "HttpResponse", "kind": "read", "refusals": ["http_refused"]}
VENDOR = yaml.safe_load("""
host: api.vendor.example
kind: bearer
secret: hive://secret/vendor
reads:
  - name: search_devices
    path: /v1/{tenant}/devices/search
    query:
      api-version: {value: "2026-06-01"}
      cursor: {free: true}
    headers:
      X-Region: {value: eu}
    fixed:
      deep: {list: [1, true, null]}
    free: [filter, page_size]
  - name: form_search
    path: /search
    body: form
    fixed: {kind: device}
    free: [text]
""")


@pytest.mark.parametrize("reads, at, took", [
    ("[{name: a, path: /s, query: {api-version: {value: 2026-06-01}}}]", "reads[0].query.api-version.value", "a date"),
    ("[{name: a, path: /s, query: {v: {value: 010}}}]", "reads[0].query.v.value", "a number"),
    ("[{name: a, path: /s}, {name: b, path: /s, headers: {X-All: {value: on}}}]", "reads[1].headers.X-All.value", "true or false"),
    ("[{name: a, path: /s, free: [filter, on]}]", "reads[0].free[1]", "true or false"),
    ("[{name: 7, path: /s}]", "reads[0].name", "a number"),
    ("[{name: a, path: /s, query: {on: {free: true}}}]", "a name in reads[0].query", "true or false"),
    ("[{name: a, path: /s, fixed: {window: {since: 2026-06-01}}}]", "reads[0].fixed.window.since", "a date"),
    ("[{name: a, path: /s, fixed: {window: [{1: x}]}}]", "a name in reads[0].fixed.window[0]", "a number"),
    ("[{name: a, path: /s, body: form, fixed: {limit: 10}}]", "reads[0].fixed.limit", "a number"),
    ("[{name: a, path: /, action: DescribeInstances, fixed: {Version: 2016-11-15}}]", "reads[0].fixed.Version", "a date"),
    ("[{name: a, path: /, action: DescribeInstances, fixed: {A: [x, 7]}}]", "reads[0].fixed.A", "a number"),
])
def test_what_yaml_took_for_something_else(reads, at, took):
    said = not_text({"reads": yaml.safe_load(reads)})
    assert said == f"{at} has to be text, and YAML reads it as {took}. Put it in quotes."


@pytest.mark.parametrize("data", [
    VENDOR, {}, None, {"reads": None}, {"reads": "x"}, {"reads": [None, {"query": 1, "headers": [], "free": "x", "fixed": 3}]},
    # A number and a boolean are JSON, and a body of JSON may have them.
    {"reads": [{"name": "a", "path": "/s", "fixed": {"limit": 10, "all": True}}]},
])
def test_what_is_text_or_for_the_service_to_refuse(data):
    assert not_text(data) is None


def test_a_wrong_record_is_not_sent():
    wrong = copy.deepcopy(VENDOR)
    wrong["reads"][0]["query"] = yaml.safe_load("api-version: {value: 2026-06-01}")
    at = r"reads\[0\]\.query\.api-version\.value has to be text, and YAML reads it as a date"
    org = MagicMock(oid="00000000-0000-4000-8000-000000000001")
    for write in ("set", "validate"):
        with pytest.raises(ValidationError, match=f"vendor: {at}"):
            getattr(Hive(org, "workflow_connection"), write)(HiveRecord("vendor", wrong))
    config = {"version": 3, "hives": {"workflow_connection": {"vendor": {"data": wrong}}}}
    with pytest.raises(ValidationError, match=f"hives.workflow_connection.vendor: {at}"):
        Configs(org).push(config, sync_hives={"workflow_connection": True})
    org.client.request.assert_not_called()
    # What isn't pushed isn't checked, and neither is another hive.
    assert Configs._selected(config, {})["hives"] == {}
    org.client.request.return_value = {}
    Hive(org, "lookup").set(HiveRecord("vendor", {"reads": [{"name": 7}]}))
    Hive(org, "workflow_connection").set(HiveRecord("vendor", VENDOR))
    assert org.client.request.call_count == 2


DOC = {
    "entry": "flow:main",
    "connections": {"vendor": {"adapter": "http@1", "operations": ["http.query@1"]}},
    "reads": {"devices": {"operation": "http.query@1", "binding": "vendor", "max_calls": 1}},
}


def check(tmp_path, args, *records, doc=DOC):
    flow = f'async def main(w, event):\n    return await w.read("ask", "devices", args={args})\n'.encode()
    for i, record in enumerate(records or [VENDOR]):
        (tmp_path / f"{i}.yaml").write_text(yaml.safe_dump({"hives": {"workflow_connection": {"vendor": {"data": record}}}}))
    return check_clouds(doc, {"flow.py": flow}, [tmp_path], {"connections": {"vendor": "vendor"}})


SEARCH = {"entry": "search_devices", "params": {"tenant": "a"}}


@pytest.mark.parametrize("args, why", [
    ({**SEARCH, "json": {"filter": "x"}, "query": {"cursor": "c"}}, None),
    # Services take these for one name.
    ({**SEARCH, "json": {"pageSize": 5}}, None),
    ({"entry": "form_search", "form": {"text": "x"}}, None),
    ({"entry": "other"}, "the connection has no read other; add it to `reads` of the record, or use a name that is there"),
    ({"entry": "search_devices"}, "`params` has to have exactly the places of the entry's path"),
    ({"entry": "form_search", "params": {"a": "b"}}, "`params` has to have exactly the places of the entry's path"),
    ({**SEARCH, "form": {"filter": "x"}}, "the connection says that the body is JSON; write it as `json`"),
    ({"entry": "form_search", "json": {"text": "x"}}, "the connection says that the body is a form; write it as `form`"),
    ({**SEARCH, "query": {"api_version": "1"}}, "the connection sets the query parameter api_version itself; leave it out of the step"),
    ({**SEARCH, "headers": {"X-Region": "us"}}, "the connection sets the header X-Region itself; leave it out of the step"),
    ({**SEARCH, "json": {"Deep": 1}}, "the connection sets the field Deep itself; leave it out of the step"),
    ({**SEARCH, "json": {"sort": 1}}, "the connection doesn't leave the field sort to the step; add it to `free` of the entry"),
])
def test_a_step_and_the_entry_that_it_names(tmp_path, args, why):
    found = check(tmp_path, args)
    assert [f["message"] for f in found] == ([f"step ask: {why}"] if why else [])
    if why:
        assert (found[0]["code"], found[0]["severity"], found[0]["span"]["path"]) == ("connection_refused", "error", "flow.py")


def test_what_only_a_run_or_another_organization_knows(tmp_path):
    for args in ("event", '{"entry": event["x"]}', '{"entry": "search_devices", "params": event["p"], "json": event["body"]}'):
        assert check(tmp_path, args) == []
    # One organization has the entry, and the other one doesn't.
    assert check(tmp_path, {"entry": "other"}, VENDOR, {**VENDOR, "reads": [{"name": "other", "path": "/s"}]}) == []
    (tmp_path / "1.yaml").unlink()
    (tmp_path / "0.yaml").unlink()
    flow = b'async def main(w, event):\n    return await w.read("ask", "devices", args={"entry": "other"})\n'
    assert check_clouds(DOC, {"flow.py": flow}, [tmp_path], {"connections": {"vendor": "vendor"}}) == []


def test_a_record_with_wrong_forms_stops_nothing(tmp_path):
    # The service refuses them when they are saved. Other records in the folder can still be looked at.
    entry = {"name": "search_devices", "path": "/v1/{tenant}", "fixed": 5, "free": 5, "query": 5, "headers": [1]}
    args = {**SEARCH, "json": {"filter": "x"}, "query": {"q": "y"}}
    for record in ({"kind": "bearer", "reads": [entry, 5]}, {"kind": "bearer", "reads": 5}, {"reads": [entry]}, {"kind": ["aws"]}):
        assert all(f["code"] == "connection_refused" for f in check(tmp_path, args, record))


def test_the_entries_of_the_project_file(tmp_path):
    doc = copy.deepcopy(DOC)
    doc["reads"]["devices"]["entries"] = ["gone", "search_devices"]
    (found,) = check(tmp_path, "event", doc=doc)
    assert found["message"].startswith("workflow.toml: reads.devices.entries has gone, and the connection has no such read")


def test_the_form_of_a_request():
    assert wrong_template({"entry": "a", "json": {}, "form": {"a": "b"}}) == "the body is json or form, not both"
    assert wrong_template({"entry": "a", "headers": {"Authorization": "x"}}) == "the code cannot set the header 'Authorization'"
    assert wrong_template({"entry": "a", "params": {"any": "x"}, "json": {}}) is None
    assert "slash" in wrong_values({"entry": "a", "params": {"any": "x/y"}})
    assert ".." in wrong_values({"entry": "a", "params": {"any": ".."}})
    assert wrong_values({"entry": "a", "params": {"any": "x"}, "query": {"q": "y"}}) is None


@pytest.fixture
def ask():
    """ctx.read of an activity that may ask for one entry, in a generation with the operation"""
    generation = newest()
    catalog = {**generation.catalog, "operations": {**generation.catalog["operations"], "http.query@1": OPERATION}}
    reads = {"devices": {
        "operation": "http.query@1", "binding": "vendor", "projection": ["/json/n"], "max_calls": 3, "entries": ["search_devices"],
    }}
    manifest = {"activities": {"look": {"reads": ["devices"]}}, "capabilities": {"reads": reads}}
    fakes = Fakes()
    project = SimpleNamespace(
        manifest=manifest, steps={}, children={}, generation=SimpleNamespace(catalog=catalog, defs={**generation.defs, **DEFS}),
    )
    session = _Session(project, fakes, fakes.clock_ms)
    message = {"alias": "look", "at": {"step_id": "look", "path": [], "attempt": 1}, "now_ms": fakes.clock_ms}
    return fakes, lambda args, key="k": session.activity_read(message, "devices", args, key)


def test_an_activity_asks_for_an_entry_that_it_lists(ask):
    fakes, read = ask
    fakes.reads["devices"] = lambda request: {"status": 200, "json": {"n": request["json"]["filter"], "token": "t"}}
    assert read({**SEARCH, "json": {"filter": "x"}}) == {"json": {"n": "x"}}
    with pytest.raises(_Stop) as stop:
        read({"entry": "form_search"}, "other")
    assert isinstance(stop.value.error, WorkflowTestError)
    assert "list 'form_search' in the entries of this read in workflow.toml" in str(stop.value.error)


def test_a_declared_read_fails_as_a_read(monkeypatch):
    monkeypatch.setitem(CATALOG["operations"], "http.query@1", OPERATION)
    for operation in ("http.get@1", "http.query@1"):
        failed = Fault("failed", "unknown", response={"status": 503}).result("read", operation)
        assert json.dumps(failed) == '{"status": "failed", "code": "unknown", "value": {"status": 503}}'
        with pytest.raises(ValueError, match="404 is an ordinary answer"):
            Fault("failed", "http_refused", response={"status": 404}).result("read", operation)
