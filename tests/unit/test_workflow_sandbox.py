"""Code that a sandbox stops, which validate names before a run. Offline only."""

import json

import pytest
from limacharlie.workflow.project import WorkflowProject
from limacharlie.workflow.sandbox import check_sandbox
from limacharlie.workflow.toolchain import Toolchain
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_publish_again import run

DOC = {
    "entry": "flow:main",
    "activities": {"look": {"entry": "activities:look"}},
    "reads": {"events": {"operation": "search.query@1"}, "pages": {"operation": "search.query@2"}, "sensor": {"operation": "sensor.get@2"}},
}


def check(code, **others):
    files = {"activities.py": code.encode(), **{path.replace("__", "/") + ".py": text.encode() for path, text in others.items()}}
    found = check_sandbox(DOC, files)
    for f in found:
        assert (f["code"], f["severity"]) == ("sandbox_limit", "warning") and f["hint"]
    return [(f["span"]["path"], files[f["span"]["path"]][f["span"]["start_byte"]:f["span"]["end_byte"]].decode(), f["message"]) for f in found]


@pytest.mark.parametrize("code, called, what", [
    ("import requests\nrequests.get('x')", "requests.get", "requests.get opens a connection"),
    ("import requests as r\nwith r.Session() as s: pass", "r.Session", "requests.Session opens a connection"),
    ("from urllib.request import urlopen as o\no('x')", "o", "urllib.request.urlopen opens a connection"),
    ("import urllib.request\nurllib.request.urlopen('x')", "urllib.request.urlopen", "opens a connection"),
    ("from http import client\nclient.HTTPSConnection('x')", "client.HTTPSConnection", "http.client.HTTPSConnection opens"),
    ("import socket\nsocket.create_connection(('x', 1))", "socket.create_connection", "opens a connection"),
    ("def look(ctx, i):\n    import boto3\n    return boto3.client('ec2')", "boto3.client", "opens a connection"),
    ("import threading\nthreading.Thread(target=print).start()", "threading.Thread", "starts a thread"),
    ("from concurrent.futures import ThreadPoolExecutor\nThreadPoolExecutor(4)", "ThreadPoolExecutor", "starts a thread"),
    ("import concurrent.futures as cf\ncf.ProcessPoolExecutor()", "cf.ProcessPoolExecutor", "starts a process"),
    ("import subprocess\nsubprocess.run(['ls'])", "subprocess.run", "starts a process"),
    ("import os\nos.fork()", "os.fork", "starts a process"),
])
def test_a_call_that_a_sandbox_stops(code, called, what):
    (found,) = check(code)
    assert found[:2] == ("activities.py", called)
    assert what in found[2] and found[2].endswith("a step can't do that.")


@pytest.mark.parametrize("code", [
    # A package that only could do it, and the parts of the same modules that need no network.
    "import requests, boto3, socket, threading, subprocess, multiprocessing",
    "from requests.models import PreparedRequest\nPreparedRequest()",
    "from urllib.parse import urlparse\nurlparse('x')",
    "import socket\nsocket.inet_aton('10.0.0.1')",
    "import threading\nthreading.Lock()",
    "import os\nos.path.join('a', 'b')\nos.environ.get('x')",
    "import asyncio\nasyncio.run(f())",
    # A name of the project's own.
    "def get(x): return x\nget('requests')",
    "class C:\n    def run(self): return self.subprocess.run()",
    "this is not python",
])
def test_code_that_works_in_a_sandbox(code):
    assert check(code) == []


def test_it_follows_what_the_activities_import_and_nothing_else():
    calls = "import requests\nrequests.get('x')"
    assert [f[0] for f in check("from lib import deep", lib____init__="", lib__deep=f"from . import low\n{calls}", lib__low=calls)] == [
        "lib/deep.py", "lib/low.py",
    ]
    # A tool that no activity uses runs on the author's computer.
    assert check("import json", tools=calls, flow=calls) == []
    # The project's own module has the name of a package.
    assert check(calls, requests="def get(x): return x") == []


def test_a_search_in_the_code_of_an_activity():
    code = "def look(ctx, inputs):\n    ctx.read('sensor', {})\n    ctx.read('pages', {})\n    return ctx.read(%s'events', {})"
    for how in ("", "alias="):
        ((_, called, message),) = check(code.replace("'events', {}", "'events'") % how)
        assert called.startswith("ctx.read(") and "waits 2 minutes at most" in message


def test_validate_shows_the_line_and_strict_does_not_count_it(install, tmp_path, monkeypatch):  # noqa: F811
    Toolchain.install(*install)
    project = WorkflowProject(tmp_path / "sample")
    project.init(template="activity@1")
    project.lock()
    monkeypatch.setattr(WorkflowProject, "validate", lambda self: {"ok": True, "diagnostics": []})
    path = project.root / "decisions" / "classify.py"
    path.write_text(path.read_text() + "\n\ndef fetch(url):\n    import requests\n    return requests.get(url)\n")
    line = len(path.read_text().splitlines())
    for more in ((), ("--strict",)):
        result = run("validate", "--project", project.root, *more)
        assert result.exit_code == 0, result.stdout + result.stderr
        assert [d["code"] for d in json.loads(result.stdout)["diagnostics"]] == ["sandbox_limit"]
    shown = run("validate", "--project", project.root, output="table")
    assert f"classify.py:{line}" in shown.stderr
