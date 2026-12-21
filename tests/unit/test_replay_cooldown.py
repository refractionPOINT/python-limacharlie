"""Replay cooldown answers and the no-resend contract of ``Replay.run``.

The replay API can decline to start a replay: HTTP 200 with
``stats.stop_reason: cooldown``, no results, and a ``Retry-After`` header. These
tests drive the real SDK transport (``Client.request`` over ``urlopen``) against
a loopback HTTP server, so header parsing, header case, and the number of
requests actually sent are what the code does, not what a mock assumes.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.request import urlopen

import pytest
from click.testing import CliRunner

import limacharlie.client as client_mod
from limacharlie.cli import cli
from limacharlie.commands._replay_completeness import (
    COOLDOWN_EXIT_CODE,
    cooldown_wait_seconds,
    report_cooldown,
    run_replay,
)
from limacharlie.errors import ApiError
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.replay import Replay, is_cooldown

OID = "11111111-2222-3333-4444-555555555555"
REPLAY_HOST = "replay.invalid"

COOLDOWN_ERROR = (
    "replay not started: an identical replay recently stopped on its time limit "
    "and would end the same way: retry after about 5 minutes, or send it for "
    "fewer sensors, or for a time range that does not overlap this one"
)


def _cooldown_body() -> dict:
    return {
        "stats": {"n_proc": 0, "results_partial": True, "stop_reason": "cooldown"},
        "results": [],
        "did_match": False,
        "error": COOLDOWN_ERROR,
    }


def _deadline_body() -> dict:
    return {
        "stats": {"n_proc": 500, "results_partial": True, "stop_reason": "request_deadline"},
        "results": [],
        "did_match": False,
        "error": "replay request deadline (9m0s) reached",
    }


def _complete_body() -> dict:
    return {"stats": {"n_proc": 10, "stop_reason": ""}, "results": [], "did_match": False}


@pytest.fixture
def server(monkeypatch):
    """Loopback replay endpoint answering from a queue of scripted responses.

    Each queued item is ``(status, headers, body, delay_s)``. ``headers`` is a
    list of ``(name, value)`` pairs sent verbatim, so a test controls header
    case. Requests to ``https://replay.invalid/`` are redirected here.
    """
    answers: list[tuple[int, list[tuple[str, str]], dict, float]] = []
    seen: list[tuple[bytes, float]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((body, time.monotonic()))
            status, headers, payload, delay = answers.pop(0) if answers else (200, [], _complete_body(), 0.0)
            if delay:
                time.sleep(delay)
            raw = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    local = f"http://127.0.0.1:{srv.server_port}/"

    def loopback_only(request, **kwargs):
        assert request.full_url.startswith(f"https://{REPLAY_HOST}/")
        request.full_url = local + request.full_url[len(f"https://{REPLAY_HOST}/"):]
        kwargs.pop("context", None)
        return urlopen(request, **kwargs)

    monkeypatch.setattr(client_mod, "urlopen", loopback_only)
    client = client_mod.Client(oid=OID, jwt="test.jwt.signature", timeout=5)
    org = Organization(client)
    monkeypatch.setattr(org, "get_urls", lambda: {"replay": REPLAY_HOST})
    try:
        yield Replay(org), client, answers, seen
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _run(replay: Replay) -> dict:
    return replay.run(rule_name="r", start=1700000000, end=1700003600)


class TestSdkCooldown:
    def test_cooldown_answer_carries_retry_after(self, server):
        replay, _, answers, seen = server
        answers.append((200, [("Retry-After", "300")], _cooldown_body(), 0.0))
        data = _run(replay)
        assert is_cooldown(data)
        assert data["retry_after"] == 300
        assert data["stats"]["results_partial"] is True
        assert data["error"] == COOLDOWN_ERROR
        assert len(seen) == 1

    def test_lowercase_header_is_read(self, server):
        # HTTP/2 front ends send header names in lowercase.
        replay, _, answers, _ = server
        answers.append((200, [("retry-after", "42")], _cooldown_body(), 0.0))
        assert _run(replay)["retry_after"] == 42

    @pytest.mark.parametrize("headers", [
        pytest.param([], id="absent"),
        pytest.param([("Retry-After", "")], id="empty"),
        pytest.param([("Retry-After", "soon")], id="garbage"),
        pytest.param([("Retry-After", "-5")], id="negative"),
        pytest.param([("Retry-After", "1.5")], id="fractional"),
    ])
    def test_unusable_retry_after_is_none(self, server, headers):
        replay, _, answers, _ = server
        answers.append((200, headers, _cooldown_body(), 0.0))
        data = _run(replay)
        assert is_cooldown(data)
        assert "retry_after" in data and data["retry_after"] is None

    def test_body_field_of_same_name_is_kept(self, server):
        replay, _, answers, _ = server
        body = {**_cooldown_body(), "retry_after": 17}
        answers.append((200, [("Retry-After", "300")], body, 0.0))
        assert _run(replay)["retry_after"] == 17

    def test_cooldown_is_not_resent(self, server):
        replay, _, answers, seen = server
        answers.append((200, [("Retry-After", "1")], _cooldown_body(), 0.0))
        _run(replay)
        assert len(seen) == 1

    def test_request_deadline_answer_is_unchanged(self, server):
        # A Retry-After on any other answer is not copied into it.
        replay, _, answers, seen = server
        answers.append((200, [("Retry-After", "300")], _deadline_body(), 0.0))
        data = _run(replay)
        assert data == _deadline_body()
        assert not is_cooldown(data)
        assert len(seen) == 1

    def test_gateway_timeout_is_not_resent(self, server):
        replay, _, answers, seen = server
        answers.extend([(504, [], {"error": "upstream timeout"}, 0.0), (200, [], _complete_body(), 0.0)])
        with pytest.raises(ApiError) as exc:
            _run(replay)
        assert exc.value.status_code == 504
        assert len(seen) == 1

    def test_read_timeout_is_not_resent(self, server):
        replay, client, answers, seen = server
        client._timeout = 0.3
        answers.extend([(200, [], _complete_body(), 1.5), (200, [], _complete_body(), 0.0)])
        with pytest.raises(TimeoutError):
            _run(replay)
        time.sleep(1.5)  # let the slow handler finish so a resend would have been seen
        assert len(seen) == 1

    def test_other_requests_still_retry_gateway_timeouts(self, server):
        # The shared client keeps its default: only Replay.run opts out.
        _, client, answers, seen = server
        answers.extend([(504, [], {"error": "x"}, 0.0), (200, [], {"ok": True}, 0.0)])
        with patch.object(client_mod.time, "sleep"):
            assert client.request("POST", "", alt_root=f"https://{REPLAY_HOST}/", raw_body=b"{}") == {"ok": True}
        assert len(seen) == 2


class TestClientResponseHeaders:
    def test_success_headers_are_returned_lowercased(self, server):
        _, client, answers, _ = server
        answers.append((200, [("X-Custom", "v"), ("retry-after", "9")], {"ok": True}, 0.0))
        headers: dict[str, str] = {}
        client.request("POST", "", alt_root=f"https://{REPLAY_HOST}/", raw_body=b"{}", response_headers=headers)
        assert headers["x-custom"] == "v"
        assert headers["retry-after"] == "9"

    def test_headers_left_empty_when_request_raises(self, server):
        _, client, answers, _ = server
        answers.append((400, [("Retry-After", "9")], {"error": "bad"}, 0.0))
        headers: dict[str, str] = {}
        with pytest.raises(ApiError):
            client.request("POST", "", alt_root=f"https://{REPLAY_HOST}/", raw_body=b"{}", response_headers=headers)
        assert headers == {}


class TestIsCooldown:
    @pytest.mark.parametrize("data", [
        None, [], "cooldown", {}, {"stats": None}, {"stats": "cooldown"},
        {"stats": {"stop_reason": "request_deadline"}}, {"stats": {"stop_reason": "COOLDOWN"}},
    ])
    def test_not_cooldown(self, data):
        assert not is_cooldown(data)


class TestRunReplayWait:
    """``--wait`` sleeps for the whole Retry-After before its one re-send."""

    def _recorder(self, answers):
        events: list[tuple[str, object]] = []
        queue = list(answers)

        def send():
            events.append(("send", None))
            return queue.pop(0)

        def sleep(seconds):
            events.append(("sleep", seconds))

        return events, send, sleep

    def test_without_wait_sends_once(self):
        events, send, sleep = self._recorder([{**_cooldown_body(), "retry_after": 300}])
        data = run_replay(send, wait=False, sleep=sleep)
        assert is_cooldown(data)
        assert events == [("send", None)]

    def test_wait_sleeps_full_retry_after_before_resend(self):
        events, send, sleep = self._recorder([{**_cooldown_body(), "retry_after": 300}, _complete_body()])
        data = run_replay(send, wait=True, sleep=sleep)
        assert data == _complete_body()
        assert events == [("send", None), ("sleep", 300), ("send", None)]

    def test_second_cooldown_is_not_resent_again(self):
        events, send, sleep = self._recorder([
            {**_cooldown_body(), "retry_after": 1}, {**_cooldown_body(), "retry_after": 1}, _complete_body()])
        data = run_replay(send, wait=True, sleep=sleep)
        assert is_cooldown(data)
        assert events == [("send", None), ("sleep", 1), ("send", None)]

    @pytest.mark.parametrize("retry_after", [None, -1, 3601, 999_999_999, True, "300", 1.5])
    def test_unusable_retry_after_never_resends(self, retry_after):
        events, send, sleep = self._recorder([{**_cooldown_body(), "retry_after": retry_after}])
        run_replay(send, wait=True, sleep=sleep)
        assert events == [("send", None)]

    def test_missing_retry_after_key_never_resends(self):
        events, send, sleep = self._recorder([_cooldown_body()])
        run_replay(send, wait=True, sleep=sleep)
        assert events == [("send", None)]

    def test_wait_does_not_resend_other_stops(self):
        events, send, sleep = self._recorder([{**_deadline_body(), "retry_after": 5}])
        run_replay(send, wait=True, sleep=sleep)
        assert events == [("send", None)]

    def test_boundary_values_are_waited_on(self):
        assert cooldown_wait_seconds({**_cooldown_body(), "retry_after": 0}) == 0
        assert cooldown_wait_seconds({**_cooldown_body(), "retry_after": 3600}) == 3600


@pytest.fixture
def replay_sdk():
    with patch("limacharlie.commands.dr.Client"), \
         patch("limacharlie.commands.dr.Organization"), \
         patch("limacharlie.commands.dr.ReplaySDK") as dr_sdk, \
         patch("limacharlie.commands.replay_cmd.Client"), \
         patch("limacharlie.commands.replay_cmd.Organization"), \
         patch("limacharlie.commands.replay_cmd.ReplaySDK") as run_sdk:
        dr_inst, run_inst = MagicMock(), MagicMock()
        dr_sdk.return_value = dr_inst
        run_sdk.return_value = run_inst
        yield dr_inst, run_inst


def _dr_replay(*extra):
    return ["--output", "json", "dr", "replay", "--name", "r", "--start", "1700000000", "--end", "1700003600", *extra]


def _replay_run(*extra):
    return ["--output", "json", "replay", "run", "--name", "r", "--start", "1700000000", "--end", "1700003600", *extra]


class TestCliCooldown:
    @pytest.mark.parametrize("args,which", [(_dr_replay(), 0), (_replay_run(), 1)], ids=["dr-replay", "replay-run"])
    def test_cooldown_exits_non_zero_with_advice(self, replay_sdk, args, which):
        inst = replay_sdk[which]
        inst.run.return_value = {**_cooldown_body(), "retry_after": 300}
        with patch("limacharlie.commands._replay_completeness.time.sleep") as sleep:
            result = CliRunner(mix_stderr=False).invoke(cli, args)
        assert result.exit_code == COOLDOWN_EXIT_CODE, result.output
        assert inst.run.call_count == 1
        sleep.assert_not_called()
        assert json.loads(result.stdout)["stats"]["stop_reason"] == "cooldown"
        assert "replay not started" in result.stderr
        assert "about 300 seconds" in result.stderr
        assert COOLDOWN_ERROR in result.stderr
        assert "--wait" in result.stderr
        assert "PARTIAL" not in result.stderr

    def test_cooldown_without_retry_after(self, replay_sdk):
        dr_inst, _ = replay_sdk
        dr_inst.run.return_value = {**_cooldown_body(), "retry_after": None}
        result = CliRunner(mix_stderr=False).invoke(cli, _dr_replay("--wait"))
        assert result.exit_code == COOLDOWN_EXIT_CODE
        assert dr_inst.run.call_count == 1
        assert "did not say when" in result.stderr
        assert "Pass --wait" not in result.stderr

    def test_cooldown_reported_under_quiet(self, replay_sdk):
        dr_inst, _ = replay_sdk
        dr_inst.run.return_value = {**_cooldown_body(), "retry_after": 300}
        result = CliRunner(mix_stderr=False).invoke(cli, ["--quiet", *_dr_replay()])
        assert result.exit_code == COOLDOWN_EXIT_CODE
        assert result.stdout == ""
        assert "replay not started" in result.stderr

    @pytest.mark.parametrize("args,which", [(_dr_replay("--wait"), 0), (_replay_run("--wait"), 1)],
                             ids=["dr-replay", "replay-run"])
    def test_wait_resends_once_after_retry_after(self, replay_sdk, args, which):
        inst = replay_sdk[which]
        inst.run.side_effect = [{**_cooldown_body(), "retry_after": 120}, _complete_body()]
        with patch("limacharlie.commands._replay_completeness.time.sleep") as sleep:
            result = CliRunner(mix_stderr=False).invoke(cli, args)
        assert result.exit_code == 0, result.output
        sleep.assert_called_once_with(120)
        assert inst.run.call_count == 2
        assert inst.run.call_args_list[0] == inst.run.call_args_list[1]
        assert "Waiting 120s" in result.stderr

    @pytest.mark.parametrize("args,which", [(_dr_replay("--wait"), 0), (_replay_run("--wait"), 1)],
                             ids=["dr-replay", "replay-run"])
    def test_second_cooldown_after_wait_does_not_suggest_wait(self, replay_sdk, args, which):
        inst = replay_sdk[which]
        inst.run.side_effect = [{**_cooldown_body(), "retry_after": 120}, {**_cooldown_body(), "retry_after": 90}]
        with patch("limacharlie.commands._replay_completeness.time.sleep") as sleep:
            result = CliRunner(mix_stderr=False).invoke(cli, args)
        assert result.exit_code == COOLDOWN_EXIT_CODE, result.output
        sleep.assert_called_once_with(120)
        assert inst.run.call_count == 2
        assert "about 90 seconds" in result.stderr
        assert "Pass --wait" not in result.stderr
        assert "re-send after waiting" in result.stderr

    def test_request_deadline_still_warns_and_exits_zero(self, replay_sdk):
        dr_inst, _ = replay_sdk
        dr_inst.run.return_value = _deadline_body()
        with patch("limacharlie.commands._replay_completeness.time.sleep") as sleep:
            result = CliRunner(mix_stderr=False).invoke(cli, _dr_replay("--wait"))
        assert result.exit_code == 0, result.output
        assert dr_inst.run.call_count == 1
        sleep.assert_not_called()
        assert "replay results are PARTIAL" in result.stderr
        assert "replay not started" not in result.stderr


def test_report_cooldown_ignores_other_answers(capsys):
    assert report_cooldown(_deadline_body()) is False
    assert report_cooldown(None) is False
    assert capsys.readouterr().err == ""
