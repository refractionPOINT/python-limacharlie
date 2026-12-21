"""The local table store replays the engine's shared conformance vectors."""

import json
from pathlib import Path

import pytest

from limacharlie.workflow import tables
from limacharlie.workflow.contract import sha256

VECTORS = json.loads((Path(tables.__file__).parent / "table_vectors.json").read_bytes())


def test_vector_file_is_the_pinned_contract_copy():
    raw = (Path(tables.__file__).parent / "table_vectors.json").read_bytes()
    assert sha256(raw) == "6ed2454a0ec995b7eece598f22e45a543ed11c3840e0fbaabf1ade89d850e7d9"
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


@pytest.mark.parametrize("name, ok", [
    *((name, True) for name in VECTORS["columns"]["accept"]), *((name, False) for name in VECTORS["columns"]["refuse"]),
])
def test_column_names(name, ok):
    """One rule for declared columns, for a table without them, and for incr."""
    def use(columns, op):
        store = tables.TableStore({"t": columns and {"columns": columns}})
        return store.apply([{"table": "t", "key": "k", **op}], 0)["ok"]

    put, incr = {"op": "put", "value": {name: 1}}, {"op": "incr", "column": name, "by": 1}
    for columns, op in (({name: "number"}, put), (None, put), (None, incr)):
        if ok:
            assert use(columns, op)
        else:
            with pytest.raises(ValueError):
                use(columns, op)


@pytest.mark.parametrize("name", ["api__key", "private--key", "session_-id"])
def test_a_secret_column_name_may_have_several_separators(name):
    with pytest.raises(tables.TableInvalid, match="names a secret"):
        tables.Table({"columns": {name: "string"}})


def test_read_reports_absent_records_with_an_empty_value():
    store = tables.TableStore({"flags": {"columns": {"shadow": "boolean"}, "ttl_seconds": 0, "max_records": 4}})
    store.apply([{"table": "flags", "key": "f", "op": "put", "value": {"shadow": True}}], 0)
    got = store.read([{"table": "flags", "key": "f"}, {"table": "flags", "key": "g"}], 10**15)
    assert got[0]["value"] == {"shadow": True} and "expires_at_ms" not in got[0]
    assert got[1] == {"table": "flags", "key": "g", "value": {}}


KEYS = [
    ("https://host.example/a?b=c", True),
    ("C:\\Users\\x", True),
    ("\u00e9" * 128, True),
    ("\u00e9" * 129, False),
    ("", False),
    ("a\nb", False),
    ("a\x7f", False),
    ("\ud800", False),
    (7, False),
]


@pytest.mark.parametrize("key, ok", KEYS)
def test_one_key_rule_for_reads_writes_and_seeds(key, ok):
    assert tables.valid_key(key) is ok
    for use in (
        lambda store: store.read([{"table": "t", "key": key}], 0),
        lambda store: store.apply([{"table": "t", "key": key, "op": "put", "value": {"n": 1}}], 0),
        lambda store: store.seed("t", key, {"n": 1}),
    ):
        store = tables.TableStore({"t": {"columns": {"n": "number"}}})
        if ok:
            use(store)
        else:
            with pytest.raises(tables.TableInvalid):
                use(store)


def test_read_bounds():
    store = tables.TableStore({f"t{i}": {"columns": {"n": "number"}} for i in range(5)})
    keys = [{"table": f"t{i % 4}", "key": str(i)} for i in range(32)]
    assert len(store.read(keys, 0)) == 32
    for bad in ([], [*keys, {"table": "t0", "key": "more"}], [keys[0], keys[0]],
                [{"table": f"t{i}", "key": "k"} for i in range(5)], [{"table": "t0"}]):
        with pytest.raises(tables.TableInvalid):
            store.read(bad, 0)


def test_ttl_bounds():
    for ttl, ok in ((60, True), (59, False), (1, False)):
        if ok:
            assert tables.Table({"columns": {"n": "number"}, "ttl_seconds": ttl}).ttl_seconds == ttl
        else:
            with pytest.raises(tables.TableInvalid):
                tables.Table({"columns": {"n": "number"}, "ttl_seconds": ttl})
    store = tables.TableStore({"t": {"columns": {"n": "number"}, "ttl_seconds": 3600}})
    for ttl, ok in ((60, True), (3600, True), (59, False), (3601, False)):
        op = {"table": "t", "key": "k", "op": "put", "value": {"n": 1}, "ttl_seconds": ttl}
        if ok:
            assert store.apply([op], 0)["ok"]
            assert store.live(0)["t"]["k"]["expires_at_ms"] == ttl * 1000
        else:
            with pytest.raises(tables.TableInvalid):
                store.apply([op], 0)


def test_ops_take_only_their_own_fields():
    store = tables.TableStore({"t": {"columns": {"n": "number"}}})
    for extra in (
        {"op": "put", "value": {"n": 1}, "column": "n"},
        {"op": "merge", "value": {"n": 1}, "by": 1},
        {"op": "incr", "column": "n", "by": 1, "value": {"n": 1}},
    ):
        with pytest.raises(tables.TableInvalid):
            store.apply([{"table": "t", "key": "k", **extra}], 0)


def test_a_seed_of_a_bounded_table_never_expires():
    store = tables.TableStore({"t": {"columns": {"n": "number"}, "ttl_seconds": 0, "max_records": 2}})
    store.seed("t", "k", {"n": 1}, expires_at_ms=1)
    assert store.live(10**15)["t"]["k"]["value"] == {"n": 1}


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
    # Without a definition, columns still need a column's name.
    with pytest.raises(tables.TableInvalid):
        store.apply([{"table": "loose", "key": "k", "op": "put", "value": {"Not A Column": 1}}], 0)


def test_types_beyond_the_vectors():
    t = tables.Table({"columns": {"at": "timestamp", "run": "run", "det": "detection"}})
    assert t.accepts({"at": "2026-12-20T10:00:00Z", "run": "a" * 64, "det": "abc-1"})
    for at in ("2026-12-20T10:00:00.123456789Z", "2026-12-20T10:00:00+01:30"):
        assert t.accepts({"at": at})
    for at in ("yesterday", "2026-12-20", "2026-12-20T10:00:00", "2026-12-20 10:00:00Z", "2026-13-20T10:00:00Z"):
        assert not t.accepts({"at": at})
    assert not t.accepts({"run": "x"})
    assert not t.accepts({"det": "a b"})
    with pytest.raises(tables.TableInvalid):
        tables.Table({"columns": {"a": "string"}, "ttl_seconds": 0})
