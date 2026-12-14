"""The private read-only integration runner. Entirely offline: no socket is opened and no DNS is used."""

import base64
import datetime
import json
import logging
import os
import socket
import ssl
import uuid
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from limacharlie.errors import AuthenticationError, ValidationError
from limacharlie.sdk import workflow_private as wp
from limacharlie.sdk.workflows import WorkflowsError

OID = "11111111-2222-3333-4444-555555555555"
SHA = "a" * 64
RUN_ID = "b" * 64
SERVER = "cmdb.corp.internal"
API_KEY = str(uuid.uuid4())
CRED = "s3cr3t-cmdb-token"
PERMS = ["workflow.run.get", "workflow.exec"]


# ---------------------------------------------------------------------------
# Certificates and files
# ---------------------------------------------------------------------------

def _cert(subject, issuer_name, issuer_key, key, *, ca, san=None):
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
               .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(days=1))
               .not_valid_after(now + datetime.timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if ca:
        builder = builder.add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False),
            critical=True)
    if san:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


def _pem(obj):
    if isinstance(obj, x509.Certificate):
        return obj.public_bytes(serialization.Encoding.PEM)
    return obj.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("test ca", "test ca", ca_key, ca_key, ca=True)
    other_key = ec.generate_private_key(ec.SECP256R1())
    other = _cert("other ca", "other ca", other_key, other_key, ca=True)
    srv_key = ec.generate_private_key(ec.SECP256R1())
    srv = _cert(SERVER, "test ca", ca_key, srv_key, ca=False, san=SERVER)
    rogue_key = ec.generate_private_key(ec.SECP256R1())
    rogue = _cert(SERVER, "other ca", other_key, rogue_key, ca=False, san=SERVER)
    files = {}
    for name, data in (("ca.pem", _pem(ca)), ("srv.pem", _pem(srv) + _pem(srv_key)),
                       ("rogue.pem", _pem(rogue) + _pem(rogue_key)), ("other-ca.pem", _pem(other))):
        p = d / name
        p.write_bytes(data)
        os.chmod(p, 0o644)
        files[name] = str(p)
    return files


def _secret(path, value, mode=0o600):
    path.write_text(value + "\n")
    os.chmod(path, mode)
    return str(path)


def _config(tmp_path, pki, **over):
    endpoint = {"address": "10.20.30.40", "port": 8443, "server_name": SERVER, "ca_file": pki["ca.pem"],
                "path": "/api/v2/summary?view=short", "credential_file": _secret(tmp_path / "cred", CRED),
                "credential_header": "Authorization", "credential_prefix": "Bearer "}
    endpoint.update(over.pop("endpoint", {}))
    doc = {"version": 1, "oid": OID, "api_key_file": _secret(tmp_path / "key", API_KEY), "poll_seconds": 30,
           "actions": [{"workflow": "enrich", "sha256": SHA, "step": "asset", "action": "cmdb-asset",
                        "endpoint": endpoint, "fields": {"owner": "data.owner", "tickets": "data.tickets.0.count"}}]}
    doc.update(over)
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(doc))
    os.chmod(path, 0o644)
    return str(path), doc


def _jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


GOOD_CLAIMS = {"oid": [OID], "perms": PERMS, "kid": "key-9", "uid": "", "email": "runner"}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestAddress:
    @pytest.mark.parametrize("addr", ["10.0.0.1", "172.16.5.5", "172.31.255.254", "192.168.1.10", "fd12:3456::1"])
    def test_private_addresses(self, addr):
        assert wp.check_address(addr)

    @pytest.mark.parametrize("addr", [
        "127.0.0.1", "::1", "169.254.169.254", "169.254.1.1", "fe80::1", "fd00:ec2::254", "8.8.8.8",
        "100.64.0.1", "172.32.0.1", "0.0.0.0", "::", "224.0.0.1", "::ffff:10.0.0.1", "cmdb.corp.internal",
        "10.0.0.1:443", "", None, 167772161,
    ])
    def test_refused(self, addr):
        with pytest.raises(ValidationError):
            wp.check_address(addr)


class TestConfig:
    def test_valid_config_and_defaults(self, tmp_path, pki):
        path, _ = _config(tmp_path, pki)
        config = wp.load_config(path)
        endpoint = config["actions"][0]["endpoint"]
        assert endpoint["timeout_seconds"] == wp.DEFAULT_TIMEOUT_SECONDS
        assert endpoint["max_response_bytes"] == wp.DEFAULT_MAX_RESPONSE_BYTES
        assert config["actions"][0]["fields"] == {"owner": ["data", "owner"], "tickets": ["data", "tickets", "0", "count"]}

    @pytest.mark.parametrize("over, match", [
        ({"url": "https://x"}, "unknown field"),
        ({"version": 2}, "version"),
        ({"oid": "AAAAAAAA-2222-3333-4444-555555555555"}, "lowercase UUID"),
        ({"poll_seconds": 5}, "10 to 3600"),
        ({"actions": []}, "1 to 16"),
        ({"endpoint": {"path": "/a/../admin"}}, "dot segments"),
        ({"endpoint": {"path": "/a/%2e%2e/admin"}}, "dot segments"),
        ({"endpoint": {"path": "//evil.example/x"}}, "fixed absolute path"),
        ({"endpoint": {"path": "https://evil.example/"}}, "fixed absolute path"),
        ({"endpoint": {"path": "/a b"}}, "fixed absolute path"),
        ({"endpoint": {"path": "/a\r\nX-Injected: 1"}}, "fixed absolute path"),
        ({"endpoint": {"server_name": "10.20.30.40"}}, "not an IP"),
        ({"endpoint": {"server_name": "CMDB.corp"}}, "lowercase"),
        ({"endpoint": {"credential_header": "Host"}}, "header name"),
        ({"endpoint": {"credential_header": "Proxy-Authorization"}}, "header name"),
        ({"endpoint": {"credential_prefix": "Bearer\n"}}, "printable ASCII"),
        ({"endpoint": {"method": "POST"}}, "unknown field"),
        ({"endpoint": {"timeout_seconds": 31}}, "1 to 30"),
        ({"endpoint": {"max_response_bytes": 2 * 1024 * 1024}}, "1 to 1048576"),
        ({"endpoint": {"address": "169.254.169.254"}}, "metadata"),
        ({"endpoint": {"ca_file": "ca.pem"}}, "absolute"),
    ])
    def test_refused(self, tmp_path, pki, over, match):
        _, doc = _config(tmp_path, pki, **over)
        with pytest.raises(ValidationError, match=match):
            wp.check_config(doc)

    def test_duplicate_action_and_bad_fields(self, tmp_path, pki):
        _, doc = _config(tmp_path, pki)
        doc["actions"].append(dict(doc["actions"][0]))
        with pytest.raises(ValidationError, match="configured twice"):
            wp.check_config(doc)
        _, doc = _config(tmp_path, pki)
        doc["actions"][0]["fields"] = {"owner": "data/owner"}
        with pytest.raises(ValidationError, match="parts"):
            wp.check_config(doc)
        doc["actions"][0]["fields"] = {}
        with pytest.raises(ValidationError, match="1 to 32"):
            wp.check_config(doc)

    def test_credential_header_needs_a_file(self, tmp_path, pki):
        _, doc = _config(tmp_path, pki)
        del doc["actions"][0]["endpoint"]["credential_file"]
        with pytest.raises(ValidationError, match="go with credential_file"):
            wp.check_config(doc)

    def test_duplicate_keys_in_the_file(self, tmp_path, pki):
        path, _ = _config(tmp_path, pki)
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write(text.replace('"version": 1,', '"version": 1, "version": 1,'))
        with pytest.raises(ValidationError, match="duplicate key"):
            wp.load_config(path)

    def test_secret_files_must_be_private(self, tmp_path, pki):
        path, doc = _config(tmp_path, pki)
        os.chmod(doc["api_key_file"], 0o640)
        with pytest.raises(wp.PrivateRunnerError, match="readable by group or others"):
            wp.load_config(path)
        os.chmod(doc["api_key_file"], 0o600)
        os.chmod(doc["actions"][0]["endpoint"]["credential_file"], 0o604)
        with pytest.raises(wp.PrivateRunnerError, match="readable by group or others"):
            wp.load_config(path)

    def test_config_must_not_be_writable_by_others(self, tmp_path, pki):
        path, _ = _config(tmp_path, pki)
        os.chmod(path, 0o666)
        with pytest.raises(wp.PrivateRunnerError, match="writable by group or others"):
            wp.load_config(path)

    def test_bad_ca_file(self, tmp_path, pki):
        bad = tmp_path / "bad.pem"
        bad.write_text("not a certificate")
        path, _ = _config(tmp_path, pki, endpoint={"ca_file": str(bad)})
        with pytest.raises(wp.PrivateRunnerError, match="CA file"):
            wp.load_config(path)

    def test_secret_file_contents(self, tmp_path):
        assert wp.read_secret_file(_secret(tmp_path / "a", "abc")) == "abc"
        for value in ("", "a b", "é"):
            with pytest.raises(wp.PrivateRunnerError, match="one secret"):
                wp.read_secret_file(_secret(tmp_path / "b", value))


# ---------------------------------------------------------------------------
# TLS (in memory) and the pinned connection
# ---------------------------------------------------------------------------

def _handshake(client_ctx, server_cert, server_name):
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(server_cert)
    c_in, c_out, s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_ctx.wrap_bio(c_in, c_out, server_hostname=server_name)
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    done = {"c": False, "s": False}
    for _ in range(20):
        for name, obj in (("c", client), ("s", server)):
            if not done[name]:
                try:
                    obj.do_handshake()
                    done[name] = True
                except ssl.SSLWantReadError:
                    pass
        s_in.write(c_out.read())
        c_in.write(s_out.read())
        if all(done.values()):
            return True
    return False


class TestTLS:
    def test_context_settings(self, pki):
        ctx = wp.tls_context(pki["ca.pem"])
        assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
        assert len(ctx.get_ca_certs()) == 1

    def test_server_signed_by_the_pinned_ca(self, pki):
        assert _handshake(wp.tls_context(pki["ca.pem"]), pki["srv.pem"], SERVER)

    def test_wrong_server_name_is_refused(self, pki):
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(wp.tls_context(pki["ca.pem"]), pki["srv.pem"], "other.corp.internal")

    def test_another_ca_is_refused(self, pki):
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(wp.tls_context(pki["ca.pem"]), pki["rogue.pem"], SERVER)


class TestPinnedConnection:
    def _endpoint(self):
        return {"address": "10.20.30.40", "port": 8443, "server_name": SERVER, "timeout_seconds": 5}

    def test_connects_to_the_ip_with_sni_and_no_dns(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("10.20.30.40", 8443)
        ctx = MagicMock()
        with patch.object(wp.socket, "create_connection", return_value=sock) as create, \
                patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS used")):
            conn = wp._open_connection(self._endpoint(), ctx)
            conn.connect()
        create.assert_called_once_with(("10.20.30.40", 8443), timeout=5)
        ctx.wrap_socket.assert_called_once_with(sock, server_hostname=SERVER)
        assert conn.host == SERVER

    def test_host_header_has_no_port_on_443(self):
        conn = wp._open_connection({**self._endpoint(), "port": 443}, MagicMock())
        sent = []
        conn.send = sent.append
        conn.putrequest("GET", "/x")
        conn.endheaders()
        assert b"Host: " + SERVER.encode() + b"\r\n" in b"".join(sent)

    def test_peer_mismatch_is_refused(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("10.9.9.9", 8443)
        ctx = MagicMock()
        with patch.object(wp.socket, "create_connection", return_value=sock):
            with pytest.raises(wp.PrivateRequestError, match="peer_mismatch"):
                wp._open_connection(self._endpoint(), ctx).connect()
        sock.close.assert_called_once()
        ctx.wrap_socket.assert_not_called()


# ---------------------------------------------------------------------------
# The fixed request
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status=200, body=b"{}", headers=None, read_error=None):
        self.status = status
        self._body = body
        self._headers = {"Content-Type": "application/json"} if headers is None else headers
        self._read_error = read_error

    def getheader(self, name):
        return self._headers.get(name)

    def read(self, n):
        if self._read_error:
            raise self._read_error
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk


class FakeConnection:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse()
        self.error = error
        self.requests = []
        self.closed = False

    def request(self, method, path, headers=None):
        self.requests.append((method, path, dict(headers or {})))
        if self.error:
            raise self.error

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


ENDPOINT = {"address": "10.20.30.40", "port": 443, "server_name": SERVER, "ca_file": "/x", "path": "/v1/a?b=c",
            "credential_file": "/c", "credential_header": "X-Api-Key", "timeout_seconds": 5,
            "max_response_bytes": 64}


def _fetch(conn, credential=CRED, endpoint=ENDPOINT):
    return wp.fetch(endpoint, MagicMock(), credential, opener=lambda e, c: conn)


class TestFetch:
    def test_one_fixed_get(self):
        conn = FakeConnection(FakeResponse(body=b'{"a": 1}'))
        assert _fetch(conn) == {"a": 1}
        assert conn.requests == [("GET", "/v1/a?b=c", {
            "Accept": "application/json", "User-Agent": "limacharlie-private-runner", "Connection": "close",
            "X-Api-Key": CRED})]
        assert conn.closed

    def test_prefix_and_no_credential(self):
        conn = FakeConnection()
        _fetch(conn, endpoint={**ENDPOINT, "credential_prefix": "Bearer "})
        assert conn.requests[0][2]["X-Api-Key"] == "Bearer " + CRED
        conn = FakeConnection()
        _fetch(conn, credential=None)
        assert "X-Api-Key" not in conn.requests[0][2]

    @pytest.mark.parametrize("response, code", [
        (FakeResponse(status=302, headers={"Location": "https://evil.example/"}), "redirect_refused"),
        (FakeResponse(status=500), "http_500"),
        (FakeResponse(status=200, headers={"Content-Type": "text/html"}), "not_json"),
        (FakeResponse(headers={"Content-Type": "application/json", "Content-Length": "65"}), "too_large"),
        (FakeResponse(body=b'{"a": "' + b"x" * 80 + b'"}'), "too_large"),
        (FakeResponse(body=b'{"a": 1, "a": 2}'), "bad_json"),
        (FakeResponse(body=b'{"a": NaN}'), "bad_json"),
        (FakeResponse(read_error=socket.timeout()), "timeout"),
    ])
    def test_failures_have_fixed_codes(self, response, code):
        conn = FakeConnection(response)
        with pytest.raises(wp.PrivateRequestError) as err:
            _fetch(conn)
        assert err.value.code == code
        assert conn.closed

    @pytest.mark.parametrize("error, code", [
        (ssl.SSLCertVerificationError("bad cert"), "tls_error"),
        (socket.timeout(), "timeout"),
        (ConnectionRefusedError(), "connect_error"),
    ])
    def test_connection_failures(self, error, code):
        with pytest.raises(wp.PrivateRequestError) as err:
            _fetch(FakeConnection(error=error))
        assert err.value.code == code


class TestMapFields:
    def test_only_mapped_scalars(self):
        answer = {"data": {"owner": "alice", "tickets": [{"count": 3}], "obj": {"a": 1}, "long": "x" * 1025,
                           "flag": False, "none": None, "big": 2 ** 60, "pi": 3.5}}
        fields = {"owner": ["data", "owner"], "tickets": ["data", "tickets", "0", "count"],
                  "obj": ["data", "obj"], "long": ["data", "long"], "flag": ["data", "flag"],
                  "none": ["data", "none"], "missing": ["data", "nope"], "idx": ["data", "tickets", "01"],
                  "big": ["data", "big"], "pi": ["data", "pi"], "out": ["data", "tickets", "5"]}
        data, omitted = wp.map_fields(answer, fields)
        assert data == {"owner": "alice", "tickets": 3, "flag": False, "none": None, "pi": 3.5}
        assert omitted == 6


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

class TestIdentity:
    def test_dedicated_key(self):
        assert wp.check_identity(wp.token_claims(_jwt(GOOD_CLAIMS)), OID) == "apikey:key-9"

    @pytest.mark.parametrize("change, match", [
        ({"perms": PERMS + ["workflow.approve"]}, "exactly"),
        ({"perms": ["workflow.exec"]}, "exactly"),
        ({"perms": None}, "exactly"),
        ({"uid": "user-1"}, "user API key"),
        ({"oid": [OID, "22222222-2222-3333-4444-555555555555"]}, "exactly the configured"),
        ({"oid": ["22222222-2222-3333-4444-555555555555"]}, "exactly the configured"),
        ({"kid": ""}, "no API key id"),
        ({"kid": "a/b"}, "no API key id"),
    ])
    def test_refused(self, change, match):
        with pytest.raises(wp.PrivateRunnerError, match=match):
            wp.check_identity({**GOOD_CLAIMS, **change}, OID)

    def test_undecodable_token(self):
        with pytest.raises(wp.PrivateRunnerError, match="decoded"):
            wp.token_claims("garbage")

    def test_connect_uses_the_key_file_and_never_the_token_cache(self, tmp_path, pki):
        path, _ = _config(tmp_path, pki)
        config = wp.load_config(path)
        sent = []

        def endpoint(self, auth):
            sent.append(dict(auth))
            return _jwt(GOOD_CLAIMS)

        with patch("limacharlie.client.Client._call_jwt_endpoint", endpoint), \
                patch("limacharlie.jwt_cache.get_cached_jwt", side_effect=AssertionError("cache read")), \
                patch("limacharlie.jwt_cache.put_cached_jwt", side_effect=AssertionError("cache write")):
            workflows, identity = wp.connect(config)
            assert identity() == "apikey:key-9"
            workflows._org.client.refresh_jwt()  # a refresh after a 401 keeps the cache out too
        assert sent[0]["secret"] == API_KEY and sent[0]["oid"] == OID and "uid" not in sent[0]
        assert all("expiry" in s for s in sent) and len(sent) == 2

    def test_connect_refuses_a_broad_key(self, tmp_path, pki):
        path, _ = _config(tmp_path, pki)
        config = wp.load_config(path)
        token = _jwt({**GOOD_CLAIMS, "perms": PERMS + ["secret.get"]})
        with patch("limacharlie.client.Client._call_jwt_endpoint", return_value=token):
            with pytest.raises(wp.PrivateRunnerError, match="exactly"):
                wp.connect(config)


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

def _run(**over):
    run = {"run_id": RUN_ID, "workflow": "enrich", "sha256": SHA, "state": "waiting", "step": "asset",
           "private_action": "cmdb-asset", "signal_id": "sig-1"}
    run.update(over)
    return run


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def runner_parts(tmp_path, pki):
    path, _ = _config(tmp_path, pki)
    config = wp.load_config(path)
    wf = MagicMock()
    wf.list_runs.return_value = {"runs": [{"run_id": RUN_ID, "workflow": "enrich", "state": "waiting"}], "cursor": ""}
    wf.get_run.return_value = _run()
    fetcher = MagicMock(return_value={"data": {"owner": "alice", "tickets": [{"count": 3}], "secret": "x"}})
    clock = Clock()
    runner = wp.PrivateRunner(config, wf, lambda: "apikey:key-9", fetcher=fetcher, clock=clock)
    return runner, wf, fetcher, clock


class TestRunner:
    def test_matching_run_is_answered_with_mapped_fields_only(self, runner_parts):
        runner, wf, fetcher, _ = runner_parts
        assert runner.run_once() == {"signalled": 1, "skipped": 0, "failed": 0}
        wf.list_runs.assert_called_once_with(state="waiting", workflow="enrich", cursor=None)
        wf.get_run.assert_called_once_with(RUN_ID)
        endpoint, _ctx, credential = fetcher.call_args.args
        assert endpoint["address"] == "10.20.30.40" and credential == CRED
        wf.signal_run.assert_called_once_with(RUN_ID, "asset", "sig-1", {"owner": "alice", "tickets": 3})

    @pytest.mark.parametrize("change", [
        {"sha256": "c" * 64}, {"step": "other"}, {"private_action": "other"}, {"private_action": None},
        {"workflow": "other"}, {"run_id": "d" * 64}, {"state": "running"}, {"signal_id": None},
        {"signal_id": "a/b"}, {"responder": "apikey:someone-else"},
    ])
    def test_anything_different_is_skipped_without_a_request(self, runner_parts, change):
        runner, wf, fetcher, _ = runner_parts
        wf.get_run.return_value = _run(**change)
        assert runner.run_once()["skipped"] == 1
        fetcher.assert_not_called()
        wf.signal_run.assert_not_called()

    def test_matching_responder_is_accepted(self, runner_parts):
        runner, wf, _, _ = runner_parts
        wf.get_run.return_value = _run(responder="apikey:key-9")
        assert runner.run_once()["signalled"] == 1

    def test_non_canonical_run_ids_are_not_read(self, runner_parts):
        runner, wf, _, _ = runner_parts
        wf.list_runs.return_value = {"runs": [{"run_id": "../x"}, {"run_id": "B" * 64}, "junk"], "cursor": ""}
        runner.run_once()
        wf.get_run.assert_not_called()

    def test_a_signal_is_sent_once(self, runner_parts):
        runner, wf, fetcher, clock = runner_parts
        wf.signal_run.side_effect = WorkflowsError("timeout", status_code=504)
        assert runner.run_once()["failed"] == 1
        clock.now += 30 * 24 * 3600
        assert runner.run_once()["skipped"] == 1
        assert wf.signal_run.call_count == 1 and fetcher.call_count == 1

    def test_failed_request_retried_with_backoff_at_most_three_times(self, runner_parts):
        runner, wf, fetcher, clock = runner_parts
        fetcher.side_effect = wp.PrivateRequestError("timeout")
        assert runner.run_once()["failed"] == 1
        assert runner.run_once()["skipped"] == 1  # backing off
        for _ in range(5):
            clock.now += 700
            runner.run_once()
        assert fetcher.call_count == wp.MAX_ATTEMPTS
        wf.signal_run.assert_not_called()

    def test_identity_is_rechecked_every_cycle(self, runner_parts):
        runner, wf, _, _ = runner_parts
        runner._identity = MagicMock(side_effect=wp.PrivateRunnerError("the runner's key must hold exactly"))
        with pytest.raises(wp.PrivateRunnerError):
            runner.run_once()
        wf.list_runs.assert_not_called()

    def test_cycle_is_bounded(self, runner_parts):
        runner, wf, fetcher, _ = runner_parts
        pages = iter([{"runs": [{"run_id": f"{i:064x}"} for i in range(p * 50, p * 50 + 50)], "cursor": f"c{p}"}
                      for p in range(10)])
        wf.list_runs.side_effect = lambda **kw: next(pages)
        wf.get_run.side_effect = lambda run_id: _run(run_id=run_id, signal_id="s" + run_id[-6:])
        counts = runner.run_once()
        assert counts["signalled"] == wp.MAX_RUNS_PER_CYCLE
        assert wf.list_runs.call_count <= wp.MAX_PAGES_PER_CYCLE

    def test_logs_hold_no_secret_or_value(self, runner_parts, caplog):
        runner, wf, fetcher, _ = runner_parts
        caplog.set_level(logging.DEBUG)
        runner.run_once()
        fetcher.side_effect = wp.PrivateRequestError("http_500")
        runner._clock.now += 61
        wf.get_run.return_value = _run(signal_id="sig-2")
        runner.run_once()
        text = caplog.text
        assert RUN_ID in text and "http_500" in text
        for leaked in (CRED, API_KEY, "alice", "Bearer"):
            assert leaked not in text

    def test_run_forever_stops(self, runner_parts):
        import threading

        runner, wf, _, _ = runner_parts
        stop = threading.Event()
        wf.list_runs.side_effect = lambda **kw: (stop.set(), {"runs": [], "cursor": ""})[1]
        runner.run_forever(stop)
        assert wf.list_runs.call_count == 1

    def test_listing_failure_waits_for_the_next_cycle(self, runner_parts):
        import threading

        runner, wf, _, _ = runner_parts
        stop = threading.Event()

        def fail(**kw):
            stop.set()
            raise WorkflowsError("forbidden", status_code=403)
        wf.list_runs.side_effect = fail
        runner.run_forever(stop)

    def test_transient_refresh_does_not_stop_runner(self, runner_parts, caplog):
        runner, wf, _, _ = runner_parts
        stop = MagicMock()
        stop.is_set.side_effect = [False, False, True]
        wf.list_runs.side_effect = [AuthenticationError(CRED), {"runs": []}]
        runner.run_forever(stop)
        assert wf.list_runs.call_count == 2 and CRED not in caplog.text

    @pytest.mark.parametrize("method", ["get_run", "signal_run"])
    def test_refresh_errors_are_isolated(self, runner_parts, caplog, method):
        runner, wf, _, _ = runner_parts
        getattr(wf, method).side_effect = AuthenticationError(CRED)
        assert runner.run_once()["failed"] == 1 and CRED not in caplog.text
        getattr(wf, method).side_effect = wp.PrivateRunnerError("identity")
        runner._clock.now += 61
        wf.get_run.return_value = _run(signal_id="new")
        with pytest.raises(wp.PrivateRunnerError):
            runner.run_once()

    def test_cursor_and_read_budget(self, runner_parts):
        runner, wf, _, _ = runner_parts
        page = {"runs": [{"run_id": RUN_ID}], "cursor": "next"}
        wf.list_runs.side_effect = [page] * wp.MAX_PAGES_PER_CYCLE + [{"runs": []}]
        runner.run_once()
        assert wf.get_run.call_count == 1
        runner.run_once()
        assert wf.list_runs.call_args.kwargs["cursor"] == "next"


def test_deep_response_is_bad_json():
    conn = FakeConnection(FakeResponse(body=b"[" * 12000 + b"]" * 12000))
    with pytest.raises(wp.PrivateRequestError) as exc:
        _fetch(conn, endpoint={**ENDPOINT, "max_response_bytes": 32768})
    assert exc.value.code == "bad_json"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires O_NOFOLLOW")
def test_refuse_secret_symlink(tmp_path):
    target = _secret(tmp_path / "secret", "example")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(wp.PrivateRunnerError):
        wp.read_secret_file(str(link))


def test_ca_file_with_utf8_comment(tmp_path, pki):
    ca = tmp_path / "ca.pem"
    with open(pki["ca.pem"], "rb") as f:
        ca.write_bytes("# Autorité\n".encode() + f.read())
    assert len(wp.tls_context(str(ca)).get_ca_certs()) == 1


def test_listing_error_resets_cursor(runner_parts):
    runner, wf, _, _ = runner_parts
    runner._cursors["enrich"] = "old"
    wf.list_runs.side_effect = [WorkflowsError("expired", status_code=400), {"runs": []}]
    with pytest.raises(WorkflowsError):
        runner.run_once()
    runner.run_once()
    assert wf.list_runs.call_args.kwargs["cursor"] is None


def test_listing_error_allows_next_workflow(runner_parts):
    runner, wf, _, _ = runner_parts
    actions = runner._config["actions"]
    actions.append({**actions[0], "workflow": "audit"})
    runner._cursors["audit"] = "old"
    wf.list_runs.side_effect = [WorkflowsError("expired", status_code=400), wf.list_runs.return_value]
    assert runner.run_once() == {"failed": 1, "signalled": 1, "skipped": 0}
    assert [call.kwargs["workflow"] for call in wf.list_runs.call_args_list] == ["audit", "enrich"]
    assert "audit" not in runner._cursors
    wf.signal_run.assert_called_once()


@pytest.mark.parametrize("label", [b"TRUSTED CERTIFICATE", b"X509 CERTIFICATE"])
def test_reject_mixed_ca_bundle(tmp_path, pki, label):
    ca = tmp_path / "mixed.pem"
    with open(pki["ca.pem"], "rb") as f:
        cert = f.read()
    ca.write_bytes(cert + cert.replace(b"CERTIFICATE", label))
    with pytest.raises(wp.PrivateRunnerError, match="cannot load the CA file"):
        wp.tls_context(str(ca))


def test_webhook_and_private_response_depth_bound():
    from limacharlie.sdk.workflows import _check_webhook_body

    def body(depth):
        return b'{"a":' * depth + b'0' + b'}' * depth

    _check_webhook_body(body(64))
    assert _fetch(FakeConnection(FakeResponse(body=body(64))), endpoint={**ENDPOINT, "max_response_bytes": 1024}) == json.loads(body(64))
    with pytest.raises(ValidationError):
        _check_webhook_body(body(65))
    with pytest.raises(wp.PrivateRequestError) as exc:
        _fetch(FakeConnection(FakeResponse(body=body(65))), endpoint={**ENDPOINT, "max_response_bytes": 1024})
    assert exc.value.code == "bad_json"
