"""Snapshot health reads require complete, consistent server coverage."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from limacharlie.client import Client
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import Workflows, WorkflowsError
from limacharlie.workflow.contract import canonical

QUERY = {"workflow": "demo", "release_sha256": "a" * 64, "from_ms": 1000, "until_ms": 2000}
RUN = {
    "run_id": "b" * 64, "workflow": "demo", "release_sha256": "a" * 64,
    "artifact_sha256": "c" * 64, "bindings_sha256": "d" * 64,
    "created_ms": 1500, "deadline_ms": 3000, "state": "completed", "revision": "1", "trigger": "manual",
}
PAGE = {**QUERY, "snapshot_at": "1970-01-01T00:00:02Z", "covered_through_ms": 2000, "items": [RUN]}


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    send = Mock()
    monkeypatch.setattr(http, "_http", send)
    sdk = Workflows(Organization(Client(oid="00000000-0000-4000-8000-000000000001", jwt="test-only")))
    return sdk, send


def test_health_snapshot_pages(transport):
    sdk, send = transport
    first = {**PAGE, "items": [], "cursor": "next", "covered_through_ms": 0}
    send.side_effect = [(200, canonical(first)), (200, canonical(PAGE))]
    pages = list(sdk.pages("observe_runs", **QUERY))
    assert [p["covered_through_ms"] for p in pages] == [0, 2000]
    assert send.call_count == 2


@pytest.mark.parametrize("change", [
    {"covered_through_ms": 0},
    {"cursor": "next"},
    {"snapshot_at": "1970-01-01T00:00:01Z"},
    {"snapshot_at": "1970-01-01T00:00:02"},
    {"until_ms": 2001},
    {"items": [RUN, RUN]},
    {"items": [{**RUN, "created_ms": 2000}]},
    {"items": [{**RUN, "release_sha256": "e" * 64}]},
])
def test_health_refuses_incomplete_or_inconsistent_page(transport, change):
    sdk, send = transport
    send.return_value = (200, canonical({**deepcopy(PAGE), **change}))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.observe_runs(**QUERY)
    assert send.call_count == 1


@pytest.mark.parametrize("changed_snapshot", [False, True])
def test_health_pages_bind_snapshot_and_unique_runs(transport, changed_snapshot):
    sdk, send = transport
    first = {**PAGE, "cursor": "next", "covered_through_ms": 0}
    final = deepcopy(PAGE)
    if changed_snapshot:
        final["items"] = []
        final["snapshot_at"] = "1970-01-01T00:00:03Z"
    send.side_effect = [(200, canonical(first)), (200, canonical(final))]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        list(sdk.pages("observe_runs", **QUERY))
    assert send.call_count == 2


@pytest.mark.parametrize("change", [{}, {"from_ms": 999}, {"snapshot_at": "1970-01-01T00:00:03Z"}])
def test_health_server_selected_window(transport, change):
    sdk, send = transport
    send.return_value = (200, canonical({**PAGE, **change}))
    query = {"workflow": "demo", "release_sha256": "a" * 64, "window_ms": 1000}
    if change:
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.observe_runs(**query)
    else:
        assert sdk.observe_runs(**query)["covered_through_ms"] == 2000
    assert send.call_count == 1


@pytest.mark.parametrize("fraction", ["", ".1", ".12", ".123", ".1234", ".12345", ".123456", ".1234567", ".12345678", ".123456789", ".999999999", ".000999999"])
@pytest.mark.parametrize("clock,offset", [("00:00:02", "Z"), ("05:30:02", "+05:30")])
def test_health_accepts_server_fractional_precision(transport, fraction, clock, offset):
    sdk, send = transport
    until = 2000 + int((fraction.removeprefix(".") + "000")[:3])
    page = {**PAGE, "snapshot_at": "1970-01-01T" + clock + fraction + offset,
            "from_ms": until - 1000, "until_ms": until,
            "covered_through_ms": until, "items": []}
    send.return_value = (200, canonical(page))
    assert sdk.observe_runs(workflow="demo", release_sha256="a" * 64, window_ms=1000) == page
    assert send.call_count == 1


@pytest.mark.parametrize("snapshot", [
    "1970-01-01T00:00:02.1234567890Z",
    "1970-01-01T00:00:02,123Z",
    "1970-01-01T00:00:02.12345",
    "1970-01-01 00:00:02Z",
    "1970-02-30T00:00:02Z",
    "1970-01-01T00:00:02+25:00",
])
def test_health_refuses_malformed_snapshot(transport, snapshot):
    sdk, send = transport
    send.return_value = (200, canonical({**PAGE, "snapshot_at": snapshot}))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.observe_runs(**QUERY)
    assert send.call_count == 1
