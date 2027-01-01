"""The author's own keys of the items of a map: run item-labels and run jobs --labels. Offline only."""

import json

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_workflow_waits import asked, invoke, pages
from tests.unit.test_workflow_wave2 import ID, cli_sdk, sdk, send  # noqa: F401


def job(n, *path, step="close"):
    return {
        "job_id": f"{n:064x}", "state": "completed", "revision": "1",
        "at": {"step_id": step, "attempt": 1, "path": [{"scope": scope, "key": key} for scope, key in path]},
    }


def labels(*rows, **more):
    return {"run_id": ID, "available": True, "items": [{"job_id": f"{n:064x}", "labels": list(names)} for n, *names in rows], **more}


def test_the_keys_of_items(cli_sdk, send):  # noqa: F811
    answer = labels((1, "ws-14", ""))
    send.side_effect = pages(answer)
    result = invoke("run", "item-labels", "--run-id", ID, "--job-id", f"{1:064x}", "--job-id", f"{2:064x}")
    assert result.exit_code == 0 and json.loads(result.stdout) == answer, result.stderr
    assert asked(send) == [{"job_ids": [f"{1:064x}", f"{2:064x}"]}]
    assert send.call_args.args[0].endswith(f"/runs/{ID}/item-labels")


@pytest.mark.parametrize("answer", [
    labels((3, "other")), labels((1, "a"), (1, "b")), labels((1, "a"), available=False, reason="inspection_disabled"),
])
def test_an_answer_about_other_jobs_is_refused(sdk, send, answer):  # noqa: F811
    send.side_effect = pages(answer)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_item_labels(run_id=ID, job_ids=[f"{1:064x}"])


def test_the_steps_are_shown_with_them(cli_sdk, send):  # noqa: F811
    jobs = [job(1, ("each", "0a1b"), ("part", "2c3d")), job(2, step="main"), job(3, ("each", "4e5f"))]
    send.side_effect = pages({"items": jobs}, labels((1, "ws-14‮", ""), (3, "srv-2")))
    shown = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", "run", "jobs", "--run-id", ID, "--labels"])
    assert shown.exit_code == 0, shown.stderr
    # A step outside a map has none, so nobody asks for it.
    assert asked(send)[1] == {"job_ids": [f"{1:064x}", f"{3:064x}"]}
    assert "each[ws-14\\U0000202E]/part[2c3d]/close" in shown.stdout and "each[srv-2]/close" in shown.stdout and "main" in shown.stdout

    send.side_effect = pages({"items": jobs}, labels((1, "ws-14", ""), (3, "srv-2")))
    items = json.loads(invoke("run", "jobs", "--run-id", ID, "--labels").stdout)["items"]
    assert [item.get("item_labels") for item in items] == [["ws-14", ""], None, ["srv-2"]]

    # Without the option the hash stays, and nobody asks for a value.
    send.side_effect, before = pages({"items": jobs}), send.call_count
    assert "item_labels" not in invoke("run", "jobs", "--run-id", ID).stdout and send.call_count == before + 1


def test_many_steps_are_asked_for_in_parts(cli_sdk, send):  # noqa: F811
    jobs = [job(n, ("each", f"{n:04x}")) for n in range(1, 251)]
    parts = [range(1, 101), range(101, 201), range(201, 251)]
    send.side_effect = pages(
        {"items": jobs[:100], "cursor": "c1"}, {"items": jobs[100:200], "cursor": "c2"}, {"items": jobs[200:]},
        *(labels(*((n, f"host-{n}") for n in part)) for part in parts),
    )
    result = invoke("run", "jobs", "--run-id", ID, "--all", "--labels")
    assert result.exit_code == 0, result.stderr
    assert [item["item_labels"] for item in json.loads(result.stdout)["items"]] == [[f"host-{n}"] for n in range(1, 251)]


def test_the_jobs_stay_when_the_keys_are_refused(cli_sdk, send):  # noqa: F811
    first, second = job(1, ("each", "0a1b")), job(2, ("each", "4e5f"))
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    send.side_effect = [*pages({"items": [first], "cursor": "c1"}, {"items": [second]}), refused]
    shown = invoke("run", "jobs", "--run-id", ID, "--all", "--labels")
    # Somebody asked for the keys, so without them the command did not do all of it.
    assert shown.exit_code == 4 and json.loads(shown.stdout)["items"] == [first, second]
    assert "The keys of the items could not be read: " in shown.stderr and "needs workflow.evidence.get" in shown.stderr


def test_the_keys_that_were_read_stay(cli_sdk, send):  # noqa: F811
    jobs = [job(n, ("each", f"{n:04x}")) for n in range(1, 102)]
    read = labels(*((n, f"host-{n}") for n in range(1, 101)))
    send.side_effect = [*pages({"items": jobs[:100], "cursor": "c1"}, {"items": jobs[100:]}, read), (404, b"")]
    shown = invoke("run", "jobs", "--run-id", ID, "--all", "--labels")
    items = json.loads(shown.stdout)["items"]
    assert shown.exit_code == 4 and items[99]["item_labels"] == ["host-100"] and "item_labels" not in items[100]
    # No permission is missing.
    assert "Some keys of the items could not be read: " in shown.stderr and "workflow.evidence.get" not in shown.stderr


@pytest.mark.parametrize("reason, said", [
    ("inspection_disabled", "Set inspect_step_values: true"), ("inspection_no_time", "its inspect_seconds was 0"),
])
def test_keys_that_are_not_there(cli_sdk, send, reason, said):  # noqa: F811
    none = labels(available=False, reason=reason)
    send.side_effect = pages(none)
    assert said in invoke("run", "item-labels", "--run-id", ID, "--job-id", f"{1:064x}").stderr
    send.side_effect = pages({"items": [job(1, ("each", "0a1b"))]}, none)
    shown = invoke("run", "jobs", "--run-id", ID, "--labels")
    assert shown.exit_code == 0 and len(json.loads(shown.stdout)["items"]) == 1
    assert f"The keys of the items are not there ({reason})." in shown.stderr and said in shown.stderr
