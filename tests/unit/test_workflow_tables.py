"""The local table store replays the engine's shared conformance vectors."""

import json
from pathlib import Path

import pytest

from limacharlie.workflow import tables
from limacharlie.workflow.contract import sha256

VECTORS = json.loads((Path(tables.__file__).parent / "table_vectors.json").read_bytes())


def test_vector_file_is_the_pinned_contract_copy():
    raw = (Path(tables.__file__).parent / "table_vectors.json").read_bytes()
    assert sha256(raw) == "8c4861d65c242be86448c5cc2b22c83eadae002d5aa068485df342af901e631a"
    assert VECTORS["format"] == "limacharlie.workflow-table-vectors" and VECTORS["version"] == 1


def _resolve(op, names):
    op = dict(op)
    if isinstance(op.get("if_etag"), str) and op["if_etag"].startswith("$"):
        op["if_etag"] = names[op["if_etag"][1:]]
    return op


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[c["id"] for c in VECTORS["cases"]])
def test_table_vectors(case):
    store = tables.TableStore(VECTORS["tables"], strict=True)
    seen = set()
    for alias, rows in case["initial"].items():
        for key, row in rows.items():
            store.seed(alias, key, row["value"], etag=row["etag"], expires_at_ms=row.get("expires_at_ms"))
            seen.add(row["etag"])
    names = {}
    for step in case["steps"]:
        ops = [_resolve(op, names) for op in step["ops"]]
        before = store.live(step["now_ms"])
        if "error" in step:
            assert step["error"] == "invalid"
            with pytest.raises(tables.TableInvalid):
                store.apply(ops, step["now_ms"])
            assert store.live(step["now_ms"]) == before
            continue
        got = store.apply(ops, step["now_ms"])
        want = step["expect"]
        assert got["ok"] == want["ok"]
        assert got["conflicts"] == want["conflicts"]
        assert len(got["results"]) == len(want["results"])
        for result, expected in zip(got["results"], want["results"]):
            etag = expected.get("etag")
            assert {k: v for k, v in result.items() if k != "etag"} == {
                k: v for k, v in expected.items() if k not in ("etag", "etag_as")
            }
            if etag == "new":
                assert result["etag"] not in seen
                seen.add(result["etag"])
                if "etag_as" in expected:
                    names[expected["etag_as"]] = result["etag"]
            else:
                assert "etag" not in result
        if not got["ok"]:
            assert store.live(step["now_ms"]) == before
    assert store.live(case["final"]["at_ms"]) == case["final"]["records"]


def test_read_reports_absent_records_without_value():
    store = tables.TableStore({"flags": {"columns": {"shadow": "boolean"}, "ttl_seconds": 0, "max_records": 4}})
    store.apply([{"table": "flags", "key": "f", "op": "put", "value": {"shadow": True}}], 0)
    got = store.read([{"table": "flags", "key": "f"}, {"table": "flags", "key": "g"}], 10**15)
    assert got[0]["value"] == {"shadow": True} and "expires_at_ms" not in got[0]
    assert got[1] == {"table": "flags", "key": "g"}


def test_explicit_zeros_are_kept():
    # ttl_seconds 0 (never expires) differs from absent (the default TTL), and incr by 0 creates the record.
    never = tables.Table({"columns": {"n": "number"}, "ttl_seconds": 0, "max_records": 2})
    assert never.ttl_seconds == 0
    assert tables.Table({"columns": {"n": "number"}}).ttl_seconds == tables.DEFAULT_TTL_SECONDS
    store = tables.TableStore({"c": {"columns": {"n": "number"}, "ttl_seconds": 0, "max_records": 2}})
    got = store.apply([{"table": "c", "key": "k", "op": "incr", "column": "n", "by": 0}], 0)
    assert got["ok"] and got["results"][0]["value"] == {"n": 0}
    # Never expires: still there far in the future, with no expiry.
    assert store.live(10**15) == {"c": {"k": {"value": {"n": 0}}}}


@pytest.mark.parametrize("held", ["text", True])
def test_incr_refuses_a_value_that_is_not_a_number(held):
    store = tables.TableStore({"loose": None})
    store.apply([{"table": "loose", "key": "k", "op": "put", "value": {"n": held}}], 0)
    with pytest.raises(tables.TableInvalid):
        store.apply([{"table": "loose", "key": "k", "op": "incr", "column": "n", "by": 1}], 0)
    assert store.live(0)["loose"]["k"]["value"] == {"n": held}


def test_types_beyond_the_vectors():
    t = tables.Table({"columns": {"at": "timestamp", "run": "run", "det": "detection"}})
    assert t.accepts({"at": "2026-12-20T10:00:00Z", "run": "a" * 64, "det": "abc-1"})
    assert not t.accepts({"at": "yesterday"})
    assert not t.accepts({"run": "x"})
    assert not t.accepts({"det": "a b"})
    with pytest.raises(tables.TableInvalid):
        tables.Table({"columns": {"a": "string"}, "ttl_seconds": 0})
