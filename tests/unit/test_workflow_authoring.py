"""Hosted authoring client checks with offline package fixtures and fake transport."""

import base64
from copy import deepcopy

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical, loads
from limacharlie.workflow.generation import newest
from tests.unit.test_sdk_workflows import ID, sdk, send
from tests.unit.test_workflow_project import ARTIFACT, BUNDLE, LOCK


GENERATION = newest().id


def starter():
    manifest = BUNDLE["manifest"]
    files = {f["path"]: BUNDLE["blobs"][f["blob"]["sha256"]] for f in manifest["source"]}
    files.update(
        {
            "workflow.lock": BUNDLE["blobs"][manifest["lock"]["sha256"]],
            "pylock.toml": BUNDLE["blobs"][LOCK["pylock"]["sha256"]],
            "tests/workflow.json": BUNDLE["blobs"][manifest["suite"]["sha256"]],
        }
    )
    return {"name": "decision", "files": files}


def catalog():
    return {
        **{key: deepcopy(LOCK[key]) for key in ("runtime", "compiler", "catalog", "adapters")},
        "starters": [{"name": "decision", "purpose": "Decide", "uses": ["detections"]}],
    }


def compile_request():
    return {
        "upload_id": "source-upload",
        "project_sha256": ID,
        "source_tree_sha256": ID,
        "lock_sha256": ID,
        "suite_sha256": ID,
        "runtime_id": LOCK["runtime"]["id"],
        "idempotency_key": "compile-once",
    }


def details():
    return {
        "release_sha256": ID,
        "artifact_sha256": ARTIFACT,
        "bindings_sha256": ID,
        "proof_sha256": ID,
        "revision": "71",
        "profile": "default",
        "author": "source-author",
        "config": {},
        "tested": True,
        "package_sha256": ID,
        "intent_sha256": ID,
        "bindings": [
            {
                "kind": "connection",
                "alias": "tickets",
                "name": "tickets",
                "endpoint": "https://tickets.invalid",
            }
        ],
        "gate": {"approved": True, "revoked": False, "reviewer": "reviewer"},
    }


def report():
    return {
        "build_id": "bound-tests",
        "artifact_sha256": ARTIFACT,
        "revision": "19",
        "items": [
            {
                "phase": "bound",
                "suite_id": "smoke",
                "case_id": "flagged",
                "state": "completed",
                "passed": True,
                "clock_ms": 10,
                "issues": [],
                "steps": [],
                "offset": 0,
                "more": False,
            }
        ],
    }


def test_the_catalog_names_each_starter_once(sdk, send):
    expected = catalog()
    send.return_value = 200, canonical(expected)
    assert sdk.get_authoring_catalog() == expected
    assert send.call_args.args[0].endswith("/packages/authoring/catalog")
    assert send.call_args.args[1] == "GET"
    expected["starters"] *= 2
    send.return_value = 200, canonical(expected)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_authoring_catalog()


@pytest.mark.parametrize("asked", [None, "newest", GENERATION])
def test_a_starter_keeps_its_exact_files(sdk, send, asked):
    send.return_value = 200, canonical(starter())
    assert sdk.get_starter(name="decision", generation=asked) == starter()
    query = f"?generation={asked}" if asked else ""
    assert send.call_args.args[0].endswith(f"/packages/authoring/starters/decision{query}")
    assert send.call_args.args[1] == "GET"


@pytest.mark.parametrize("change", ["generation", "lock", "size", "case", "suite", "name", "missing"])
def test_inconsistent_starter_is_rejected(sdk, send, change):
    value = starter()
    files = value["files"]
    if change == "generation":
        lock = loads(base64.b64decode(files["workflow.lock"]))
        lock["compiler"]["blob"]["sha256"] = "f" * 64
        files["workflow.lock"] = base64.b64encode(canonical(lock)).decode()
    elif change == "missing":
        del files["pyproject.toml"]
    elif change == "lock":
        files["pylock.toml"] = base64.b64encode(b"changed lock").decode()
    elif change == "size":
        files["large.txt"] = base64.b64encode(b"x" * (256 << 10)).decode()
    elif change == "case":
        files["FLOW.py"] = files["flow.py"]
    elif change == "suite":
        files["workflow.toml"] = base64.b64encode(b'runtime = "x"\nsuite = []\n').decode()
    else:
        value["name"] = "another"
    send.return_value = 200, canonical(value)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_starter(name="decision", generation=GENERATION)
    assert send.call_count == 1


OLDER, NEWER = "6" * 64, "7" * 64


def served():
    """The catalog of a region with two generations, as it answers for the newer one"""
    value = catalog()
    own = {key: deepcopy(value[key]) for key in ("runtime", "compiler", "catalog")}
    older = deepcopy(own)
    older["catalog"]["sha256"] = "e" * 64
    value["generations"] = [{"id": NEWER, "epoch": 7, **own}, {"id": OLDER, "epoch": 6, **older}]
    return value


@pytest.mark.parametrize("asked", ["newest", NEWER])
def test_the_generations_that_a_region_builds_with(sdk, send, asked):
    send.return_value = 200, canonical(served())
    assert sdk.get_authoring_catalog(generation=asked) == served()
    assert send.call_args.args[0].endswith(f"/packages/authoring/catalog?generation={asked}")


def test_a_later_field_of_a_runtime_does_not_hide_the_list(sdk, send):
    value = served()
    for row in (value, *value["generations"]):
        row["runtime"]["later"] = 1
    send.return_value = 200, canonical(value)
    assert sdk.get_authoring_catalog(generation="newest") == value


@pytest.mark.parametrize("asked, change", [
    (OLDER, lambda v: None),  # The answer is for the other one.
    (ID, lambda v: None),
    ("newest", lambda v: v.pop("generations")),
    ("newest", lambda v: v["generations"][0]["catalog"].update(sha256=ID)),
    (NEWER, lambda v: v["generations"][0].update(epoch=5)),
    (NEWER, lambda v: v["generations"][1].update(id=NEWER)),
])
def test_an_answer_for_another_generation_is_refused(sdk, send, asked, change):
    value = served()
    change(value)
    send.return_value = 200, canonical(value)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_authoring_catalog(generation=asked)


def test_compile_lost_reply_is_not_resubmitted(sdk, send):
    send.return_value = 502, b""
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.compile_project(**compile_request())
    assert send.call_count == 1
    assert send.call_args.args[1] == "POST"
    assert loads(send.call_args.args[2]) == compile_request()


def test_cli_compile_wait_reads_build(sdk, send, monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    monkeypatch.setattr("limacharlie.sdk._workflow_packages.time.sleep", lambda delay: None)
    request = tmp_path / "compile.json"
    request.write_bytes(canonical(compile_request()))
    send.side_effect = [
        (202, canonical(dict(build_id="source-build", state="queued", revision="1", package_sha256=ID))),
        (
            200,
            canonical(
                {
                    "build_id": "source-build",
                    "state": "completed",
                    "revision": "7",
                    "package_sha256": ID,
                    "artifact_sha256": ARTIFACT,
                }
            ),
        ),
    ]
    result = CliRunner().invoke(
        cli,
        [
            "--output",
            "json",
            "workflow",
            "builds",
            "compile",
            "--file",
            str(request),
            "--wait",
            "10",
        ],
    )
    assert result.exit_code == 0, result.output
    assert loads(result.output)["artifact_sha256"] == ARTIFACT
    assert loads(result.output)["package_sha256"] == ID
    assert [call.args[1] for call in send.call_args_list] == ["POST", "GET"]
    assert send.call_args_list[1].args[0].endswith("/packages/builds/source-build")


def test_build_report_pages_pin_identity(sdk, send):
    first, last = report(), report()
    first["cursor"] = "opaque-next"
    last["items"][0]["phase"] = "authored"
    send.side_effect = [(200, canonical(first)), (200, canonical(last))]
    pages = list(sdk.pages("get_build_report", build_id="bound-tests", limit=1))
    assert [page["items"][0]["phase"] for page in pages] == ["bound", "authored"]
    assert loads(send.call_args.args[2]) == {"cursor": "opaque-next", "limit": 1}
    last["revision"] = "20"
    send.side_effect = [(200, canonical(first)), (200, canonical(last))]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        list(sdk.pages("get_build_report", build_id="bound-tests", limit=1))


def test_build_report_refuses_contradictory_pass(sdk, send):
    value = report()
    value["items"][0]["issues"] = [
        {"code": "assertion_failed", "message": "Expected output differs"}
    ]
    send.return_value = 200, canonical(value)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_build_report(build_id="bound-tests")


def test_release_details_match_revision_and_projection(sdk, send):
    value = details()
    send.return_value = 200, canonical(value)
    assert sdk.get_release_details(release_sha256=ID, expected_revision="71") == value
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release_details(release_sha256=ID, expected_revision="72")
    value["bindings"][0]["endpoint"] = "https://tickets.invalid/private/path"
    send.return_value = 200, canonical(value)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release_details(release_sha256=ID, expected_revision="71")
