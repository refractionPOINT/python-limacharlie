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
    # legion_workflows cf1e5003eac1233c52c5b1de4a1d3c3b55fbd7cc
    for name, digest in {
        "schema": "a99cfe9ff97755d17578158c72d07dc487eef8d8ccc15011ce1bedea1f864aec",
        "routes": "0756c1628b7425875af870a5a4b0fcd72a414c16e34f44de69d12fc0ea735949",
        "vectors": "0e4d22cc1cd98e45c3d7cae55974f45f9a2956b462b11907dcd35bdd9bf857ba",
        "catalog": "6b2ba35bfc319db47db414fcea7d1571c18d564b049149c8c26febb267d68a7a",
    }.items():
        assert c.sha256((DIR / f"{name}.json").read_bytes()) == digest
    generator = runpy.run_path(str(Path(__file__).parents[2] / "tools/generate_workflows.py"))
    assert generator["models"]() == Path(models.__file__).read_text()
    assert generator["methods"]() == Path(inspect.getfile(WorkflowRoutes)).read_text()
    assert not hasattr(WorkflowRoutes, "start_dr_run")
    for name, route in c.ROUTES.items():
        method = getattr(WorkflowRoutes, name)
        assert set(inspect.signature(method).parameters) - {"self"} == set(
            c.DEFS[route["request"]]["properties"]
        )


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
    for operation in ["adapter.disable@1", "adapter.enable@1"]:
        descriptor = c.CATALOG["operations"][operation]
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
        ("ProposedPolicy", {"organization_keys": []}),
        ("ProposedPolicy", {"allow_manual": 1}),
        ("ProposedPolicy", {"limits": {"max_parallel_jobs": 1.0}}),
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


def test_host_lookup_contract():
    descriptor = c.CATALOG["operations"]["entity.resolve@1"]
    assert descriptor == {
        "inputs": "EntityInput", "outputs": "EntityResult", "adapter": "lc", "kind": "read",
        "version": "1", "receipt": "none", "approval": False,
    }
    identifier: models.EntityInput = {"type": "hostname", "value": "é" * 512}
    result: models.EntityResult = {
        "input": identifier,
        "index_ready": True,
        "match_count": 0,
        "possible_count": 1,
        "ambiguous": False,
        "entity_id": "",
        "confidence": "none",
        "approximate": False,
        "source_count": 1,
        "stale_source_count": 1,
        "observed_at_ms": 1700000000000,
    }
    c.validate("EntityResult", result)
    for invalid in (
        {"input": {"type": "ip", "value": "localhost"}},
        {"input": dict(identifier, value=identifier["value"] + "a")},
        {"possible_count": 17},
        {"entity_id": "eu_other"},
        {"confidence": "possible"},
        {"sightings": []},
    ):
        with pytest.raises(ValueError):
            c.validate("EntityResult", {**result, **invalid})
