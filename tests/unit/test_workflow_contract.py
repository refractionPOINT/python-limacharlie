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
    # legion_workflows 1a51866b0b9f01838ac363388636695edf92da61
    for name, digest in {
        "schema": "e13e25af56a7c9d9fcc32540ae1ccde7dfa401284406650c3edb1c60d670fe61",
        "routes": "296a4920922890edf0fcb73d05549fe3b744526c121b75af4dba885da5f0aca6",
        "vectors": "0e4d22cc1cd98e45c3d7cae55974f45f9a2956b462b11907dcd35bdd9bf857ba",
        "catalog": "68054d59ef6a5f664c6d6c90d8ed9ebd3d80a3ed17a026f12a3d099dc7598be5",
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
