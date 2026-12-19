"""Tests for limacharlie.sdk.spout module."""

from unittest.mock import MagicMock, patch
import pytest

from limacharlie.sdk.spout import Spout, _VALID_DATA_TYPES
from limacharlie.errors import ValidationError


class TestSpoutValidation:
    def test_invalid_data_type_raises(self):
        org = MagicMock()
        org.oid = "test-oid"
        org.client = MagicMock()
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None
        with pytest.raises(ValidationError, match="Invalid data type"):
            with patch("limacharlie.sdk.spout.requests") as mock_requests:
                Spout(org, "invalid_type")

    def test_valid_data_types(self):
        assert "event" in _VALID_DATA_TYPES
        assert "detect" in _VALID_DATA_TYPES
        assert "audit" in _VALID_DATA_TYPES
        assert "deployment" in _VALID_DATA_TYPES
        assert "billing" in _VALID_DATA_TYPES


class TestSpoutInit:
    @patch("limacharlie.sdk.spout.requests")
    def test_creates_with_api_key(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "my-key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "event")
        try:
            assert sp._oid == "test-oid"
            assert sp._spout_params["type"] == "event"
            assert sp._spout_params["api_key"] == "my-key"
        finally:
            sp.shutdown()

    @patch("limacharlie.sdk.spout.requests")
    def test_creates_with_filters(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "detect", tag="web", cat="lateral", sid="sid-1")
        try:
            assert sp._spout_params["tag"] == "web"
            assert sp._spout_params["cat"] == "lateral"
            assert sp._spout_params["sid"] == "sid-1"
        finally:
            sp.shutdown()


class TestSpoutShutdown:
    @patch("limacharlie.sdk.spout.requests")
    def test_shutdown(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "event")
        assert sp.is_running is True
        sp.shutdown()
        assert sp.is_running is False

    @patch("limacharlie.sdk.spout.requests")
    def test_double_shutdown_is_safe(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "event")
        sp.shutdown()
        sp.shutdown()  # Should not raise


class TestSpoutJwtAuth:
    @patch("limacharlie.sdk.spout.requests")
    def test_creates_with_jwt_when_no_api_key(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = None
        org.client._jwt = "my-jwt-token"
        org.client._uid = "uid-123"

        sp = Spout(org, "event")
        try:
            assert "api_key" not in sp._spout_params
            assert sp._spout_params["jwt"] == "my-jwt-token"
            assert sp._spout_params["uid"] == "uid-123"
        finally:
            sp.shutdown()


class TestSpoutExtraParams:
    @patch("limacharlie.sdk.spout.requests")
    def test_extra_params_merged(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "event", extra_params={"custom_key": "custom_val"})
        try:
            assert sp._spout_params["custom_key"] == "custom_val"
            assert sp._spout_params["type"] == "event"
        finally:
            sp.shutdown()


class TestSpoutStreamUrl:
    @patch("limacharlie.sdk.spout.requests")
    def test_posts_to_correct_url(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "detect")
        try:
            call_args = mock_requests.post.call_args
            assert call_args[0][0] == "https://stream-tmp.limacharlie.io/test-oid"
            assert call_args[1]["stream"] is True
        finally:
            sp.shutdown()


class TestSpoutDropped:
    @patch("limacharlie.sdk.spout.requests")
    def test_dropped_counter(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.iter_lines.return_value = iter([])
        mock_requests.post.return_value = mock_response

        org = MagicMock()
        org.oid = "test-oid"
        org.client._api_key = "key"
        org.client._jwt = None
        org.client._uid = None

        sp = Spout(org, "event")
        try:
            assert sp.dropped == 0
            sp._dropped = 5
            assert sp.dropped == 5
            sp.reset_dropped()
            assert sp.dropped == 0
        finally:
            sp.shutdown()


# ---------------------------------------------------------------------------
# Reconnect pacing, Retry-After and limit errors
# ---------------------------------------------------------------------------

import email.utils
import threading
import time

import limacharlie.sdk.spout as spout_mod
from limacharlie.errors import ApiError, SpoutLimitError


def _org():
    org = MagicMock()
    org.oid = "test-oid"
    org.client._api_key = "key"
    org.client._jwt = None
    org.client._uid = None
    return org


def _resp(status=200, lines=(), headers=None, text=""):
    r = MagicMock()
    r.status_code = status
    r.iter_lines.return_value = iter(list(lines))
    r.headers = headers or {}
    r.text = text
    return r


_CONNECTED = b'{"__trace":"connected"}'


def _driven_spout(mock_requests, responses, max_waits=None, max_posts=None):
    """Build a Spout without its background thread and record its waits.

    ``responses`` are returned by successive POSTs (the first one opens the
    spout). The run stops after ``max_waits`` waits or ``max_posts`` POSTs.
    """
    posts = {"n": 0}
    queue_ = list(responses)

    def post(*args, **kwargs):
        posts["n"] += 1
        if max_posts is not None and posts["n"] > max_posts:
            sp._is_stop = True
            return _resp(200, [])
        return queue_.pop(0) if queue_ else _resp(503)

    mock_requests.post.side_effect = post
    with patch.object(spout_mod.Spout, "_handle_connection"):
        sp = spout_mod.Spout(_org(), "event")
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if max_waits is not None and len(waits) >= max_waits:
            sp._is_stop = True

    sp._wait = wait
    return sp, waits, posts


@pytest.fixture
def no_jitter():
    # random.uniform(a, b) -> b makes each wait exactly the current backoff.
    with patch.object(spout_mod.random, "uniform", side_effect=lambda a, b: b):
        yield


class TestSpoutReconnectBackoff:
    @patch("limacharlie.sdk.spout.requests")
    def test_backoff_grows_and_caps(self, mock_requests, no_jitter):
        # Empty first session, then every reconnect fails with 503.
        sp, waits, _ = _driven_spout(mock_requests, [_resp(200, [])], max_waits=9)
        sp._handle_connection()
        assert waits == [1, 2, 4, 8, 16, 32, 60, 60, 60]

    @patch("limacharlie.sdk.spout.requests")
    def test_jitter_stays_within_half_to_full_backoff(self, mock_requests):
        sp, waits, _ = _driven_spout(mock_requests, [_resp(200, [])], max_waits=8)
        sp._handle_connection()
        for got, cap in zip(waits, [1, 2, 4, 8, 16, 32, 60, 60]):
            assert cap / 2 <= got <= cap

    @patch("limacharlie.sdk.spout.requests")
    def test_backoff_resets_after_connected(self, mock_requests, no_jitter):
        sp, waits, _ = _driven_spout(mock_requests, [
            _resp(200, []),               # empty session -> wait 1
            _resp(503),                   # failed reconnect -> wait 2
            _resp(200, [_CONNECTED]),     # healthy session -> resets, no wait
            _resp(503),                   # failed reconnect -> wait 1 again
        ], max_waits=3)
        sp._handle_connection()
        assert waits == [1, 2, 1]

    @patch("limacharlie.sdk.spout.requests")
    def test_healthy_session_reconnects_without_waiting(self, mock_requests, no_jitter):
        sp, waits, posts = _driven_spout(mock_requests, [
            _resp(200, [_CONNECTED, b'{"a": 1}']),
            _resp(200, [_CONNECTED, b'{"a": 2}']),
            _resp(200, [_CONNECTED]),
        ], max_posts=3)
        sp._handle_connection()
        assert waits == []
        assert posts["n"] == 4  # initial + 2 reconnects + the stopping call
        assert sp.get(timeout=0) == {"a": 1}
        assert sp.get(timeout=0) == {"a": 2}

    @patch("limacharlie.sdk.spout.requests")
    def test_connection_error_backs_off(self, mock_requests, no_jitter):
        sp, waits, _ = _driven_spout(mock_requests, [_resp(200, [])], max_waits=3)
        mock_requests.post.side_effect = OSError("network down")
        sp._handle_connection()
        assert waits == [1, 2, 4]

    @patch("limacharlie.sdk.spout.requests")
    def test_raw_mode_connected_resets_backoff(self, mock_requests, no_jitter):
        mock_requests.post.side_effect = None
        responses = [_resp(200, []), _resp(503), _resp(200, [_CONNECTED]), _resp(503)]
        mock_requests.post.side_effect = lambda *a, **k: responses.pop(0) if responses else _resp(503)
        with patch.object(spout_mod.Spout, "_handle_connection"):
            sp = spout_mod.Spout(_org(), "event", is_parse=False)
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) >= 3:
                sp._is_stop = True

        sp._wait = wait
        sp._handle_connection()
        assert waits == [1, 2, 1]
        assert sp.get(timeout=0) == _CONNECTED  # raw lines still reach the caller

    def test_shutdown_interrupts_wait(self):
        with patch("limacharlie.sdk.spout.requests") as mock_requests, \
                patch.object(spout_mod, "_RECONNECT_BACKOFF_INITIAL_SEC", 30.0):
            mock_requests.post.side_effect = [_resp(200, [])] + [_resp(503)] * 10
            sp = spout_mod.Spout(_org(), "event")
            time.sleep(0.2)  # let the thread reach its wait
            start = time.monotonic()
            sp.shutdown()
            assert time.monotonic() - start < 2
            assert not sp._threads[0].is_alive()


class TestSpoutRetryAfter:
    @patch("limacharlie.sdk.spout.requests")
    def test_429_waits_for_retry_after(self, mock_requests, no_jitter):
        sp, waits, _ = _driven_spout(mock_requests, [
            _resp(200, [_CONNECTED]),
            _resp(429, headers={"Retry-After": "30"}, text="error: too many live streams"),
            _resp(429, headers={"Retry-After": "5"}),
        ], max_waits=2)
        sp._handle_connection()
        # Retry-After wins when it is longer than the backoff, never shorter.
        assert waits == [30, 5]
        assert sp.error is None  # a limit on reconnect is waited out, not fatal

    @patch("limacharlie.sdk.spout.requests")
    def test_429_without_retry_after_uses_backoff(self, mock_requests, no_jitter):
        sp, waits, _ = _driven_spout(mock_requests, [
            _resp(200, [_CONNECTED]), _resp(429), _resp(429),
        ], max_waits=2)
        sp._handle_connection()
        assert waits == [1, 2]

    def test_parse_retry_after(self):
        parse = spout_mod._parse_retry_after
        assert parse("120") == 120
        assert parse(" 2.5 ") == 2.5
        assert parse("-4") == 0
        assert parse("100000") == spout_mod._RETRY_AFTER_MAX_SEC
        assert parse(None) is None
        assert parse("") is None
        assert parse("soon") is None
        when = email.utils.formatdate(time.time() + 90, usegmt=True)
        assert 80 <= parse(when) <= 91


class TestSpoutLimitErrors:
    @patch("limacharlie.sdk.spout.requests")
    def test_open_429_raises_limit_error(self, mock_requests):
        mock_requests.post.return_value = _resp(
            429, headers={"Retry-After": "15"}, text="error: too many live streams")
        with pytest.raises(SpoutLimitError) as exc:
            spout_mod.Spout(_org(), "event")
        assert exc.value.retry_after == 15
        assert exc.value.status_code == 429
        assert isinstance(exc.value, ApiError)  # existing except ApiError still works

    @patch("limacharlie.sdk.spout.requests")
    def test_open_other_error_stays_api_error(self, mock_requests):
        mock_requests.post.return_value = _resp(500, text="boom")
        with pytest.raises(ApiError) as exc:
            spout_mod.Spout(_org(), "event")
        assert not isinstance(exc.value, SpoutLimitError)

    @patch("limacharlie.sdk.spout.requests")
    def test_limit_error_line_surfaces_and_stops(self, mock_requests):
        mock_requests.post.return_value = _resp(200, [b"error: too many outputs"])
        sp = spout_mod.Spout(_org(), "event")
        try:
            with pytest.raises(SpoutLimitError, match="too many outputs"):
                sp.wait_connected(timeout=2)
            sp._threads[0].join(timeout=2)
            assert not sp._threads[0].is_alive()
            assert sp.error == "error: too many outputs"
            assert mock_requests.post.call_count == 1  # no reconnect loop
        finally:
            sp.shutdown()

    @patch("limacharlie.sdk.spout.requests")
    def test_generic_error_line_is_unchanged(self, mock_requests):
        # Servers that report every failure as HTTP 200 + "error: internal error".
        mock_requests.post.return_value = _resp(200, [b"error: internal error"])
        sp = spout_mod.Spout(_org(), "event")
        try:
            with pytest.raises(ApiError) as exc:
                sp.wait_connected(timeout=2)
            assert not isinstance(exc.value, SpoutLimitError)
            assert mock_requests.post.call_count == 1
        finally:
            sp.shutdown()

    @patch("limacharlie.sdk.spout.requests")
    def test_reconnect_auth_failure_is_fatal(self, mock_requests, no_jitter):
        sp, waits, posts = _driven_spout(mock_requests, [
            _resp(200, [_CONNECTED]), _resp(401, text="unauthorized"),
        ], max_waits=5)
        sp._handle_connection()
        assert sp.error == "error: HTTP 401: unauthorized"
        assert posts["n"] == 2
        with pytest.raises(ApiError):
            sp.wait_connected(timeout=0)

    @patch("limacharlie.sdk.spout.requests")
    def test_stream_command_loop_exits_on_error(self, mock_requests):
        from limacharlie.commands.stream import _stream_loop
        mock_requests.post.return_value = _resp(200, [b"error: too many live streams"])
        sp = spout_mod.Spout(_org(), "event")
        sp.get = MagicMock(return_value=None)  # skip the 5 s queue wait
        sp._threads[0].join(timeout=2)
        with pytest.raises(SpoutLimitError):
            _stream_loop(sp)
        assert not sp.is_running
