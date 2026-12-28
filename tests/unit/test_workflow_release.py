"""The toolchain that limacharlie downloads: the whole path against a local HTTPS server."""

import contextlib
import errno
import json
import os
import re
import runpy
import ssl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.workflow import Toolchain, WorkflowProject, generation, release, toolchain
from limacharlie.workflow.contract import CATALOG, canonical, loads, sha256
from limacharlie.workflow.generation import PINS, Generation
from tests.unit.test_workflow_project import (  # noqa: F401  (fixture)
    DOCUMENT, LOCK, RECEIPT, fake_python, install, manifest_doc,
)

ROOT = Path(__file__).parents[2]
FILL = runpy.run_path(str(ROOT / "tools/workflow_toolchain.py"))
HOST = toolchain.host_platform()
SHIPPED = release.table()


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    path = tmp_path_factory.mktemp("tls") / "localhost.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost", "-keyout", path, "-out", f"{path}.crt"],
        check=True, capture_output=True,
    )
    path.write_text(path.read_text() + Path(f"{path}.crt").read_text())
    return path


@pytest.fixture
def host(certificate, monkeypatch):
    """Serve ``files`` over https and record the requests. A value may be a (status, headers, body)."""
    files, seen = {}, []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            answer = files.get(self.path, (404, {}, b""))
            status, headers, body = answer if isinstance(answer, tuple) else (200, {}, answer)
            self.send_response(status)
            for name, value in {"Content-Length": str(0 if callable(body) else len(body)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            if callable(body):
                return body(self.wfile)
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.setenv("no_proxy", "localhost")
    monkeypatch.delenv(release.NO_DOWNLOAD, raising=False)
    try:
        yield files, seen, f"https://localhost:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def published(install, host, monkeypatch):  # noqa: F811
    """A release of the synthetic tool, as the only entry in the table of this version"""
    exe, manifest, digest, python = install
    files, seen, origin = host
    files["/1/tool.json"], files["/1/tool"] = manifest.read_bytes(), exe.read_bytes()
    table = {
        "epoch": 6,
        "version": "1.2.3",
        **{key: LOCK[key] for key in PINS},
        "platforms": {
            HOST: {
                "manifest": {"url": f"{origin}/1/tool.json", "size": len(files["/1/tool.json"]), "sha256": digest},
                "binary": {"url": f"{origin}/1/tool", "size": len(files["/1/tool"])},
            }
        },
    }
    monkeypatch.setattr(release, "table", lambda: [table])
    monkeypatch.setattr(generation, "_document", lambda epoch: DOCUMENT)
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [python])
    return table


def installed():
    return {p.name for p in toolchain._HOME.iterdir()} if toolchain._HOME.exists() else set()


def entry(published):
    return published["platforms"][HOST]


def test_first_use_downloads_verifies_and_installs(published, host, install, tmp_path, capsys):  # noqa: F811
    files, seen, origin = host
    WorkflowProject(tmp_path / "demo").init()
    assert (tmp_path / "demo" / "flow.py").is_file()
    out, err = capsys.readouterr()
    size = sum(f["size"] for f in entry(published).values()) / 1e6
    assert out == "" and err == (
        f"limacharlie: downloaded {size:.1f} MB from {origin[8:]}, verified and installed the Workflows toolchain "
        f"1.2.3 ({HOST}) in {toolchain._HOME}. Its compiler uses {install[3]}.\n"
    )
    assert [path for path, _ in seen] == ["/1/tool.json", "/1/tool"]
    for _, headers in seen:
        assert not {"authorization", "cookie"} & {k.lower() for k in headers}
    digest = entry(published)["manifest"]["sha256"]
    tool = sha256(files["/1/tool"])
    assert installed() == {".lock", f"release-{digest}.json", tool}
    assert (toolchain._HOME / tool).stat().st_mode & 0o777 == 0o700
    # Later uses take it from the disk, also without network, and say nothing.
    files.clear()
    result = Toolchain(download=False).verify()
    assert result["manifest_sha256"] == digest and "this version of limacharlie" in result["trust"]["distributor"]
    assert len(seen) == 2 and capsys.readouterr().err == ""


@pytest.mark.parametrize("name, change", [
    ("/1/tool.json", lambda raw: raw[:-2] + b" }"),
    ("/1/tool.json", lambda raw: raw + b"\n"),
    ("/1/tool.json", lambda raw: raw[:-1]),
    ("/1/tool", lambda raw: raw[:-1] + b"#"),
    ("/1/tool", lambda raw: raw + b"\n"),
    ("/1/tool", lambda raw: b""),
])
def test_changed_file_never_runs(published, host, tmp_path, monkeypatch, name, change):
    files, _, _ = host
    monkeypatch.setattr(toolchain, "_exchange", lambda *a: pytest.fail("ran the tool before the digests matched"))
    files[name] = change(files[name])
    with pytest.raises(ValueError, match="digest mismatch|expected size"):
        Toolchain()
    assert installed() <= {".lock"}


@pytest.fixture
def refused(published, host):
    files, seen, origin = host

    def check(answer, match):
        files["/1/tool"] = answer
        with pytest.raises(ValueError, match=match) as e:
            Toolchain()
        assert type(e.value) is ValueError and "tool install --binary" in str(e.value)
        assert installed() == {".lock"}

    return check


def test_download_failures_are_explained(refused, published, host, monkeypatch, tmp_path):
    files, seen, origin = host
    good = files["/1/tool"]
    refused((503, {}, b""), "cannot download https://localhost.*/1/tool: HTTP 503")
    refused((200, {"Content-Length": str(len(good))}, good[:-5]), "expected size")
    for url in ("http://localhost:1/x", "file:///etc/hostname", "ftp://localhost/x"):
        refused((302, {"Location": url}, b""), "not https|HTTP 302")
    for url in ("https://[bad/", f"https://{'a' * 64}.test/x", "https://localhost:port/"):
        refused((302, {"Location": url}, b""), "cannot download .*/1/tool: .+ Try again")
    # A host with another certificate is not trusted, digest or not.
    monkeypatch.setenv("SSL_CERT_FILE", os.devnull)
    refused(good, "(?i)certificate")


def test_redirect_to_https_is_followed(published, host):
    files, seen, origin = host
    files["/elsewhere"], files["/1/tool"] = files["/1/tool"], (302, {"Location": f"{origin}/elsewhere"}, b"")
    assert Toolchain().verify()["platform"] == HOST
    assert [path for path, _ in seen] == ["/1/tool.json", "/1/tool", "/elsewhere"]


def test_redirect_body_is_not_read(published, host):
    files, seen, origin = host
    more = Event()

    def endless(out):
        # Not one byte of the announced body comes before the test is over.
        more.wait()

    files["/elsewhere"] = files["/1/tool"]
    files["/1/tool"] = (302, {"Location": f"{origin}/elsewhere", "Content-Length": str(600 << 20)}, endless)
    try:
        assert Toolchain().verify()["platform"] == HOST
    finally:
        more.set()


@pytest.mark.parametrize("status, line", [
    (100, b"HTTP/1.1 100 Continue\r\n\r\n"),
    (100, b"x"),
    (200, b"x"),
    (200, b""),
])
def test_deadline_covers_every_step(refused, monkeypatch, status, line):
    """Endless interim answers, status line and body, and silence: no idle timeout ends the first three"""
    over, download = Event(), release.download

    def forever(out):
        with contextlib.suppress(OSError):
            while not over.wait(0.01):
                out.write(line)
                out.flush()

    def hurry(url, size):
        # Only the executable: the manifest before it must arrive.
        monkeypatch.setattr(release, "_BASE_SECONDS", 0.3 if url.endswith("/tool") else 60)
        return download(url, size)

    # The size of the stand-in does not move the deadline: a newer Python stops at 100 interim answers by itself.
    monkeypatch.setattr(release, "_MIN_BYTES_PER_SECOND", 1 << 40)
    monkeypatch.setattr(release, "download", hurry)
    try:
        refused((status, {"Content-Length": str(1 << 20)}, forever), "cannot download .*/1/tool: too slow")
    finally:
        over.set()


def test_table_url_must_be_https(published, host):
    entry(published)["binary"]["url"] = "http://localhost/1/tool"
    with pytest.raises(ValueError, match="not https"):
        Toolchain()


def test_downloads_can_be_turned_off(published, host, monkeypatch):
    _, seen, _ = host
    monkeypatch.setenv(release.NO_DOWNLOAD, "1")
    for use in (Toolchain, Toolchain.install_release):
        with pytest.raises(ValueError, match="LC_NO_TOOLCHAIN_DOWNLOAD turns downloads off: install it from its files: .*tool install --binary"):
            use()
    monkeypatch.delenv(release.NO_DOWNLOAD)
    with pytest.raises(ValueError, match="missing workflow-tool of generation 6: download it with limacharlie workflow tool install, or"):
        Toolchain(download=False)
    assert seen == [] and installed() == {".lock"}


def test_nothing_to_download(install, host, monkeypatch, published):  # noqa: F811
    published["platforms"] = {"plan9-mips": entry(published)}
    with pytest.raises(ValueError, match=f"none to download for {HOST}, only for plan9-mips"):
        Toolchain()
    published["platforms"] = {}
    with pytest.raises(ValueError, match="none to download. Install it from its files: limacharlie workflow tool install"):
        Toolchain()
    assert host[1] == []


def test_parallel_first_uses_download_once(published, host, capsys):
    _, seen, _ = host
    with ThreadPoolExecutor(8) as pool:
        tools = list(pool.map(lambda _: Toolchain(), range(8)))
    assert len({tool._binary for tool in tools}) == 1 and len(seen) == 2
    assert capsys.readouterr().err.count("\n") == 1


def test_installation_from_files_comes_first(published, host, install):  # noqa: F811
    _, seen, _ = host
    Toolchain.install(*install)
    assert "digest you supplied" in Toolchain().verify()["trust"]["distributor"]
    assert seen == []
    # tool install without files goes back to the release, reusing the same executable.
    assert "this version of limacharlie" in Toolchain.install_release()[0]["trust"]["distributor"]
    assert [path for path, _ in seen] == ["/1/tool.json"] and RECEIPT not in installed()


def test_upgrade_leaves_an_old_installation_behind(published, host, install, monkeypatch):  # noqa: F811
    """A toolchain that an older limacharlie used is not an error: the right one is fetched"""
    Toolchain.install(*install)
    old = loads((toolchain._HOME / RECEIPT).read_bytes())
    (toolchain._HOME / RECEIPT).unlink()
    path = toolchain._HOME / "installed.json"
    old["manifest"]["pins"]["compiler"]["blob"]["sha256"] = "0" * 64
    old["manifest_sha256"] = sha256(canonical(old["manifest"]))
    toolchain.write_file(path, canonical(old))
    assert "this version of limacharlie" in Toolchain().verify()["trust"]["distributor"]
    # The older limacharlie, in another environment, still has its own.
    assert path.read_bytes() == canonical(old)
    published["platforms"] = {}
    with pytest.raises(ValueError, match="missing workflow-tool of generation 6, and this version of limacharlie has none"):
        Toolchain()


def test_an_installation_from_files_by_an_older_limacharlie_still_works(published, host, install):  # noqa: F811
    """Its receipt has the same content, under the name that had room for one generation"""
    done = Toolchain.install(*install)
    old = toolchain._HOME / "installed.json"
    (toolchain._HOME / RECEIPT).rename(old)
    assert Toolchain().verify() == done and Toolchain.verify_all() == ([done], [])
    # The next one from files comes first, and leaves it: the older limacharlie, in another environment, reads only this.
    raw = old.read_bytes()
    Toolchain.install(*install)
    assert RECEIPT in installed() and old.read_bytes() == raw
    # The published toolchain can only be used without either.
    Toolchain.install_release()
    assert not {RECEIPT, "installed.json"} & installed()


def test_changed_installation_from_files_is_refused(published, host, install):  # noqa: F811
    """Also when the change makes it look like one of another version"""
    Toolchain.install(*install)
    path = toolchain._HOME / RECEIPT
    receipt = loads(path.read_bytes())
    receipt["manifest"]["version"] = "0.9.0"
    path.write_bytes(canonical(receipt))
    with pytest.raises(ValueError, match="receipt was modified"):
        Toolchain()
    assert host[1] == []


def test_release_receipt_must_be_the_one_of_this_version(published, host, install, tmp_path):  # noqa: F811
    """A receipt that is only consistent with itself does not vouch for its executable"""
    files, seen, _ = host
    Toolchain()
    path = toolchain._HOME / f"release-{entry(published)['manifest']['sha256']}.json"
    good, marker = path.read_bytes(), tmp_path / "ran"
    other = f"#!/bin/sh\ntouch {marker}\n".encode()
    receipt = loads(good)
    receipt["manifest"]["sha256"] = sha256(other)
    receipt["manifest_sha256"] = sha256(canonical(receipt["manifest"]))
    toolchain.write_file(toolchain._HOME / sha256(other), other, 0o700)
    path.write_bytes(canonical(receipt))
    with pytest.raises(ValueError, match="download it with"):
        Toolchain(download=False)
    assert Toolchain().verify()["sha256"] == sha256(files["/1/tool"])
    assert path.read_bytes() == good and not marker.exists()
    assert [p for p, _ in seen] == ["/1/tool.json", "/1/tool", "/1/tool.json"]


def test_changed_python_is_found_again_without_a_download(published, host, install, capsys):  # noqa: F811
    _, seen, _ = host
    python = install[3]
    before = Toolchain().verify()
    fake_python(python, "cpython 3 13 8")
    capsys.readouterr()
    after = Toolchain(download=False).verify()
    assert (before["python"]["version"], after["python"]["version"]) == ("3.13.7", "3.13.8")
    assert len(seen) == 2 and "refreshed the Workflows toolchain 1.2.3" in capsys.readouterr().err
    # A changed executable is never used. It is fetched again, or refused without network.
    tool = toolchain._HOME / before["sha256"]
    tool.write_bytes(b"#!/bin/sh\nexit 0\n")
    with pytest.raises(ValueError, match="download it with"):
        Toolchain(download=False)
    assert Toolchain().verify()["sha256"] == sha256(tool.read_bytes()) == before["sha256"]
    assert [path for path, _ in seen] == ["/1/tool.json", "/1/tool", "/1/tool"]


def test_install_refreshes_a_launcher_that_starts_another_python(published, host, install, tmp_path, monkeypatch, capsys):  # noqa: F811
    _, seen, _ = host
    version = tmp_path / "version"
    version.write_text("cpython 3 13 7")
    launcher = install[3]
    launcher.write_text(f"#!/bin/sh\ncat {version}\n")
    assert Toolchain.install_release()[0]["python"]["version"] == "3.13.7"
    version.write_text("cpython 3 13 8")
    with pytest.raises(ValueError, match="version changed, run workflow tool install again"):
        Toolchain().verify()
    capsys.readouterr()
    assert Toolchain.install_release()[0]["python"]["version"] == "3.13.8"
    assert "refreshed" in capsys.readouterr().err and len(seen) == 2


def test_interrupted_download_ends(published, host, monkeypatch):
    """After Ctrl-C the thread stops, although the host goes on sending"""
    files, _, _ = host
    over, ended, started = Event(), Event(), Event()

    def forever(out):
        try:
            while not over.wait(0.01):
                out.write(b"x")
                out.flush()
                started.set()
        except OSError:
            ended.set()

    files["/1/tool"] = (200, {"Content-Length": str(1 << 30)}, forever)
    entry(published)["binary"]["size"] = 1 << 30

    class Interrupted(Thread):
        def join(self, timeout=None):
            assert started.wait(60)
            raise KeyboardInterrupt

    monkeypatch.setattr(release.threading, "Thread", Interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            release.download(entry(published)["binary"]["url"], 1 << 30)
        assert ended.wait(60)
    finally:
        over.set()


def test_python_candidates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("here", "bin"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "python3.13").touch()
    (tmp_path / "python3.13").touch()
    monkeypatch.setattr(release, "_PYTHON_DIRS", ())
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "here", str(tmp_path / "bin"), str(tmp_path / "none")]))
    monkeypatch.setattr(sys, "version_info", (3, 12, 0))
    assert release.python_candidates() == [tmp_path / "bin/python3.13"]
    monkeypatch.setattr(sys, "version_info", (3, 13, 0))
    first = tmp_path / "here/python3.13"
    assert release.python_candidates(str(first)) == [first, Path(sys.executable), tmp_path / "bin/python3.13"]


@pytest.mark.parametrize("content", ["#!/nonexistent/interpreter\n", "\x7fELF not for this machine"])
def test_broken_python_is_passed_over(published, install, tmp_path, monkeypatch, content):  # noqa: F811
    bad = tmp_path / "py" / "broken"
    bad.write_text(content)
    bad.chmod(0o755)
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [bad, install[3]])
    assert Toolchain().verify()["python"]["path"] == str(install[3])
    with pytest.raises(ValueError, match=f"cannot run {bad}: "):
        Toolchain.install_release(bad)
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [bad])
    install[3].unlink()
    with pytest.raises(ValueError, match=f"none was found. {bad} was refused: cannot run"):
        Toolchain()


def test_system_errors_name_the_directory(published, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(toolchain, "write_file", full)
    with pytest.raises(ValueError, match=f"toolchain in {toolchain._HOME}: .*No space left") as e:
        Toolchain()
    assert type(e.value) is ValueError


def test_no_usable_python_downloads_nothing(published, host, tmp_path, monkeypatch):
    bad = fake_python(tmp_path / "py" / "other", "cpython 3 12 1")
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [bad])
    with pytest.raises(ValueError, match="needs CPython 3.13.*other was refused: must be CPython 3.13.*--python /path"):
        Toolchain()
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [])
    with pytest.raises(ValueError, match="none was found. Install it"):
        Toolchain()
    assert host[1] == []


def test_private_group(monkeypatch):
    import grp
    import pwd

    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(pwd, "getpwall", lambda: [me])

    def group(name, members=()):
        monkeypatch.setattr(grp, "getgrgid", lambda gid: grp.struct_group((name, "x", gid, list(members))))
        return toolchain._private_group(me.pw_gid)

    assert group(me.pw_name) and group(me.pw_name, [me.pw_name])
    assert not group("users") and not group(me.pw_name, ["someone"])
    monkeypatch.setattr(grp, "getgrgid", lambda gid: grp.struct_group((me.pw_name, "x", gid, [])))
    assert not toolchain._private_group(me.pw_gid + 1)
    # A user whose primary group it is does not appear among the members.
    other = pwd.struct_passwd(("bob", "x", me.pw_uid + 1, me.pw_gid, "", "/", "/bin/sh"))
    with monkeypatch.context() as patch:
        patch.setattr(pwd, "getpwall", lambda: [me, other])
        assert not group(me.pw_name)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert toolchain._private_group(80)
    for mode, shared in [(0o755, False), (0o775, False), (0o777, True), (0o757, True)]:
        monkeypatch.setattr(toolchain, "_private_group", lambda gid: True)
        assert toolchain._others_can_write(os.stat_result((mode, *[0] * 9))) is shared


def test_command_installs_on_first_need(published, host, install, tmp_path):  # noqa: F811
    run = CliRunner(mix_stderr=False).invoke
    done = run(cli, ["workflow", "tool", "verify"])
    assert done.exit_code == 4 and "download it with limacharlie workflow tool install" in done.stderr and host[1] == []
    done = run(cli, ["workflow", "tool", "install", "--binary", str(install[0])])
    assert done.exit_code == 4 and "--binary, --manifest, --sha256 and --python together" in done.stderr
    done = run(cli, ["--output", "json", "workflow", "init", str(tmp_path / "demo")])
    assert done.exit_code == 0 and json.loads(done.stdout) == {"project": str(tmp_path / "demo")}
    loaded, after = done.stderr.splitlines()
    assert loaded.startswith("limacharlie: downloaded") and after.startswith("Next: ")
    done = run(cli, ["workflow", "lock", "--project", str(tmp_path / "demo")])
    assert done.exit_code == 0 and done.stderr == ""
    other = fake_python(tmp_path / "py" / "chosen")
    install[3].unlink()
    # The synthetic tool checks its interpreter, so this one must have the same name.
    other.rename(install[3])
    done = run(cli, ["--output", "json", "workflow", "tool", "install", "--python", str(install[3])])
    assert done.exit_code == 0 and json.loads(done.stdout)["generations"][0]["python"]["path"] == str(install[3])
    assert len(host[1]) == 2


def test_project_of_another_toolchain_says_what_to_run(published, tmp_path):
    root = tmp_path / "my demo"
    project = WorkflowProject(root)
    project.init()
    project.lock()
    lock = loads((root / "workflow.lock").read_bytes())
    lock["compiler"]["blob"]["sha256"] = "0" * 64
    (root / "workflow.lock").write_bytes(canonical(lock))
    done = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "build", "--project", str(root), "--out", "x"])
    command = f"limacharlie workflow lock --project '{root}'"
    message = json.loads(done.stderr)["diagnostics"][0]["message"]
    # Somebody may have moved it to a newer generation: never only "lock again".
    assert done.exit_code == 4 and message == (
        "the project is locked for a generation of the toolchain that this version of limacharlie does not have: update it "
        "with pip install --upgrade limacharlie. If you have the latest version, the generation is no longer supported: run "
        f"{command} --upgrade"
    )
    with pytest.raises(ValueError, match="update it with pip install --upgrade limacharlie"):
        project.lock()
    project.lock(upgrade=True)
    with (root / "pyproject.toml").open("a") as f:
        f.write("# changed\n")
    with pytest.raises(ValueError, match="does not match the project and its toolchain: run limacharlie workflow lock"):
        project.build()
    toml = (root / "workflow.toml").read_text()
    (root / "workflow.toml").write_text(toml.replace("runtime = ", "runtime = 'other' # "))
    want = f'set runtime = "{LOCK["runtime"]["id"]}" and target = .* in it, then run {re.escape(command)} --wheels-dir wheels$'
    with pytest.raises(ValueError, match=want):
        WorkflowProject(root, wheels_dir="wheels").lock()


def test_shipped_table():
    """What a release needs, as far as it can be seen without a download"""
    epochs = {int(p.stem) for p in FILL["FOLDER"].glob("*.json")}
    assert epochs == {e["epoch"] for e in SHIPPED} and FILL["OLDEST"] in epochs
    assert [e["epoch"] for e in SHIPPED] == sorted(epochs, reverse=True)
    assert Generation(SHIPPED[0]).catalog == CATALOG
    assert len({Generation(e).id for e in SHIPPED}) == len(SHIPPED)
    for entry in SHIPPED:
        assert set(entry) == {"epoch", "version", *PINS, "platforms"}
        assert FILL["_fits"](Generation(entry))
        assert set(entry["platforms"]) == set(FILL["PLATFORMS"])
        for files in entry["platforms"].values():
            assert all(f["url"].startswith("https://") and f["size"] > 0 for f in files.values())


def test_adding_to_the_table(tmp_path, monkeypatch):
    monkeypatch.setattr(generation, "_document", lambda epoch: DOCUMENT)
    table = [{**SHIPPED[0], "epoch": 6}]
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name in FILL["PLATFORMS"]:
        exe = bundle / f"workflow-tool-{name}"
        exe.write_text(name)
        Path(f"{exe}.json").write_bytes(canonical(manifest_doc(exe, platform=name)))
    make, add = FILL["make"], FILL["add"]
    made = make(bundle, 6, "1.2.3", "https://files.example.test/toolchain/1.2.3/")
    raw = (bundle / "workflow-tool-linux-arm64.json").read_bytes()
    assert made["platforms"]["linux-arm64"] == {
        "manifest": {
            "url": "https://files.example.test/toolchain/1.2.3/workflow-tool-linux-arm64.json",
            "size": len(raw), "sha256": sha256(raw),
        },
        "binary": {"url": "https://files.example.test/toolchain/1.2.3/workflow-tool-linux-arm64", "size": 11},
    }
    # Other files for a generation that is there. A new one comes beside it, never in its place.
    assert add(table, made) == [made] and made.keys() == SHIPPED[0].keys()
    later = {**made, "epoch": 7, "catalog": {**made["catalog"], "sha256": "7" * 64}}
    assert add(table, later) == [later, *table] and add([later], made) == [later, made]
    for entry, why in (({**later, "epoch": 6}, "other pins, which never change"), ({**made, "epoch": 7}, "the same pins")):
        with pytest.raises(ValueError, match=f"generation 6 is in the table with {why}"):
            add(table, entry)
    for url in ("http://files.example.test/x", "https://user@files.example.test/x", "https://files.example.test/x?y"):
        with pytest.raises(ValueError, match="plain https URL"):
            make(bundle, 6, "1.2.3", url)
    exe = bundle / "workflow-tool-linux-arm64"
    changes = [
        ({"platform": "linux-amd64"}, "another platform"),
        ({"sha256": "0" * 64}, "digest mismatch"),
        ({"pins": dict(LOCK, compiler=dict(LOCK["compiler"], version="9"))}, "Lock|manifest version"),
        ({"pins": dict(LOCK, runtime=dict(LOCK["runtime"], id="other"))}, "same pins"),
    ]
    for change, error in changes:
        Path(f"{exe}.json").write_bytes(canonical(manifest_doc(exe, **{"platform": "linux-arm64", **change})))
        with pytest.raises(ValueError, match=error):
            make(bundle, 6, "1.2.3", "https://files.example.test/x")
    for name in FILL["PLATFORMS"]:
        exe = bundle / f"workflow-tool-{name}"
        other = dict(LOCK, catalog=dict(LOCK["catalog"], size=1))
        Path(f"{exe}.json").write_bytes(canonical(manifest_doc(exe, platform=name, pins=other)))
    with pytest.raises(ValueError, match=r"generations/6\.json has another catalog than the bundle"):
        make(bundle, 6, "1.2.3", "https://files.example.test/x")


def test_a_release_needs_its_files_published(published, host, tmp_path):
    """What the publication to PyPI checks first, with the files of every platform on a local server"""
    files, _, origin = host
    tool = files["/1/tool"]

    def check(entry, save=None):
        return FILL["check"]([entry], {6}, save)

    for name in FILL["PLATFORMS"]:
        doc = loads(files["/1/tool.json"])
        doc["platform"] = name
        raw = files[f"/2/{name}.json"] = canonical(doc)
        published["platforms"][name] = {
            "manifest": {"url": f"{origin}/2/{name}.json", "size": len(raw), "sha256": sha256(raw)},
            "binary": {"url": f"{origin}/1/tool", "size": len(tool)},
        }
    assert check(published, tmp_path) == []
    assert (tmp_path / "6/workflow-tool-darwin-arm64").read_bytes() == tool
    assert (tmp_path / "6/workflow-tool-darwin-arm64.json").read_bytes() == files["/2/darwin-arm64.json"]
    # Never a release that lacks a generation, above all not one with only the newest.
    needs = ["generation 6 has no entry: publish its toolchain and add it before the release"]
    assert FILL["check"]([], {6}) == needs and FILL["check"]([], set()) == needs
    assert FILL["check"]([published], {6, 7}) == [needs[0].replace("6", "7")]
    assert "generation 6 has no generations/6.json" in FILL["check"]([published], set())
    other = check({**published, "catalog": {**published["catalog"], "sha256": "0" * 64}})
    assert other[0] == "generation 6: its catalog is not the one that its entry pins" and len(other) == 5
    fewer = {k: v for k, v in published["platforms"].items() if k != "darwin-arm64"}
    assert check({**published, "platforms": fewer}) == ["generation 6: the table has no files for darwin-arm64"]
    # Another manifest under the same name, as when a file was published again.
    files["/2/linux-arm64.json"] = files["/2/linux-arm64.json"][:-1] + b" "
    assert [w.split(":")[1] for w in check(published)] == [" linux-arm64"]
    files["/1/tool"] = tool[:-1] + b"#"
    assert len(check(published)) == 4 and "other content" in check(published)[0]
    del files["/1/tool"]
    assert "HTTP 404" in check(published)[0]


def test_windows_is_sent_to_wsl(monkeypatch):
    monkeypatch.setattr(toolchain.os, "name", "nt")
    for use in (Toolchain, Toolchain.install_release):
        with pytest.raises(ValueError, match="not on Windows. Install limacharlie in WSL"):
            use()
