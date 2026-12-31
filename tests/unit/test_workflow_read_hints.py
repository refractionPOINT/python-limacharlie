"""The generated types of what a read selects, also for every starter that the service offers. Offline only."""

import ast
import base64
import json
from pathlib import Path

import pytest

from limacharlie.workflow.contract import CATALOG, DEFS
from limacharlie.workflow.stubs import _projection
from tests.unit.test_workflow_project import LOCK, _cli, install, project, service  # noqa: F401

# The projects of the service's template library, by their name. It leaves out what `init` and `stubs` do not read:
# the lock and the pytest files.
STARTERS = json.loads((Path(__file__).parent / "fixtures/workflows/starters.json").read_text(encoding="utf-8"))
TYPING = Path(__file__).parents[1] / "typing"
READS = {name: op for name, op in CATALOG["operations"].items() if op["kind"] == "read"}


@pytest.fixture
def adapters(monkeypatch):
    """The pins of the adapters that the starters use, for the stand-in of the tool: ask for it before ``project``"""
    blob = {"sha256": "a" * 64, "size": 6, "media_type": "application/json"}
    monkeypatch.setitem(LOCK, "adapters", {name: {"version": "1", "blob": blob} for name in ("cases", "feedback", "http", "lc")})


@pytest.mark.parametrize("name", STARTERS)
def test_a_project_and_its_types_from_each_starter(adapters, project, service, tmp_path, name):  # noqa: F811
    files = {path: base64.b64encode(text.encode()).decode() for path, text in STARTERS[name].items()}
    service.starters = {name: {"name": name, "files": files}}
    root = tmp_path / "new"
    for command in (["init", str(root), "--template", name], ["lock", "--project", str(root)],
                    ["stubs", "--project", str(root), "--out", str(tmp_path / "again.pyi")]):
        result = _cli(*command)
        assert result.exit_code == 0, result.stderr
    made = (root / "workflow_types.pyi").read_text()
    ast.parse(made)
    assert (tmp_path / "again.pyi").read_text() == made


def selected(operation, *pointers):
    """What the types say of these pointers: the type of each member, with a ? when it can be missing"""

    def plain(shape):
        if isinstance(shape, str):
            return str(shape)
        return {k + "?" * (k not in shape["required"]): plain(v) for k, v in shape["properties"].items()}

    return plain(_projection(READS[operation], list(pointers), DEFS))


def shape_of(schema):
    while "$ref" in schema:
        schema = DEFS[schema["$ref"].split("/")[-1]]
    return schema


# Each member of a read's result, and whether the contract leaves its form to who answers.
MEMBERS = [
    (operation, field, shape_of(schema) == {}) for operation, op in READS.items()
    for field, schema in DEFS[op["outputs"]].get("properties", {}).items()
]


def test_the_answers_in_a_form_of_their_own():
    assert [m[:2] for m in MEMBERS if m[2]] == [("extension.read@1", "data"), ("http.get@1", "json"), ("http.query@1", "json")]


@pytest.mark.parametrize("operation, field, free", MEMBERS)
def test_each_member_of_each_read(operation, field, free):
    name = field + "?" * free
    assert list(selected(operation, f"/{field}")) == [name]
    if free:
        assert selected(operation, f"/{field}") == {name: "Any"}
        assert selected(operation, f"/{field}/ticket/id") == {name: {"ticket?": {"id?": "Any"}}}
    else:
        with pytest.raises(ValueError, match="unknown read projection"):
            _projection(READS[operation], [f"/{field}/invented"], DEFS)
    with pytest.raises(ValueError, match="unknown read projection"):
        _projection(READS[operation], [f"/{field}x/id"], DEFS)


def test_members_below_an_answer_in_its_own_form():
    assert selected("extension.read@1", "/data/a/b", "/data/a/c", "/data/d", "/omitted") == {
        "data?": {"a?": {"b?": "Any", "c?": "Any"}, "d?": "Any"}, "omitted": selected("extension.read@1", "/omitted")["omitted"],
    }
    # Every answer has its status.
    assert selected("http.get@1", "/json/id", "/status") == {"json?": {"id?": "Any"}, "status": "int"}
    # A name in a pointer has ~1 for / and ~0 for ~.
    assert selected("http.get@1", "/json/a~1b/c~0d") == {"json?": {"a/b?": {"c~d?": "Any"}}}


@pytest.mark.parametrize("operation, pointers", [
    ("extension.read@1", ["/data", "/data/x"]), ("extension.read@1", ["/data/x", "/data"]),
    ("http.get@1", ["/json/a", "/json/a/b/c"]), ("cases.receipt@2", ["/receipt", "/receipt/outcome"]),
])
def test_a_member_beside_one_inside_it_is_whole(operation, pointers):
    whole = min(pointers, key=len)
    assert selected(operation, *pointers) == selected(operation, whole)


def test_a_wrong_member_inside_a_selected_one_is_refused():
    for operation, pointers in (("cases.receipt@2", ["/receipt", "/receipt/invented"]), ("http.get@1", ["/status", "/status/x"])):
        with pytest.raises(ValueError, match="unknown read projection"):
            _projection(READS[operation], pointers, DEFS)


def test_a_member_whose_name_starts_like_another():
    assert selected("http.get@1", "/json/a", "/json/ab") == {"json?": {"a?": "Any", "ab?": "Any"}}


def test_the_types_that_mypy_reads_are_the_generated_ones(project, service, tmp_path):  # noqa: F811
    """tests/typing/workflow_reads.py is checked with mypy against this file, so it has to be what `stubs` writes"""
    root = tmp_path / "reads"
    assert _cli("init", str(root)).exit_code == 0
    manifest = root / "workflow.toml"
    manifest.write_text(manifest.read_text() + """
[reads.ticket]
operation = "extension.read@1"
binding = "lc"
projection = ["/data/number", "/data/owner/name", "/omitted"]
max_calls = 1

[reads.verdict]
operation = "http.get@1"
binding = "web"
projection = ["/json", "/json/score", "/status"]
max_calls = 1
""")
    assert _cli("lock", "--project", str(root)).exit_code == 0
    assert _cli("stubs", "--project", str(root), "--out", str(tmp_path / "out.pyi")).exit_code == 0
    assert (tmp_path / "out.pyi").read_text() == (TYPING / "workflow_reads_types.pyi").read_text()
