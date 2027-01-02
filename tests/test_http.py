"""The authorizers' HTTP client under injected faults, against a real keep-alive HTTP server."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from helpers import corpora, oracle_top_k, queries, subjects
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from wardowl import (
    AuthorizationError,
    Document,
    Hit,
    InMemoryBackend,
    MetadataACLAuthorizer,
    PermissionedRetriever,
    Subject,
)
from wardowl.authorizers import CircuitBreaker, CircuitOpenError, _http
from wardowl.authorizers._http import JsonClient
from wardowl.authorizers.opa import OPAAuthorizer
from wardowl.authorizers.spicedb import SpiceDBAuthorizer

BOB = Subject("bob", ["eng"])
HITS = [Hit("a", "t", 1.0, {"allowed_groups": ["eng"]}), Hit("b", "t", 0.5, {"allowed_groups": ["hr"]})]


def _decisions(payload):
    """What a correct OPA policy answers: the reference rules, applied to the posted input."""
    data = payload["input"]
    subject = Subject(data["subject"]["id"], data["subject"]["groups"])
    hits = [Hit(r["id"], "", 0.0, r["metadata"]) for r in data["resources"]]
    return MetadataACLAuthorizer().check(subject, hits)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep connections alive, like OPA and OpenFGA

    def do_GET(self):
        assert self.headers["Content-Length"] is None  # a GET carries no body
        self._answer({"input": {"subject": {"id": "bob", "groups": []}, "resources": []}})

    def do_POST(self):
        self._answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

    def _answer(self, payload):
        srv = self.server
        srv.asked.append((self.command, self.path))
        with srv.lock:
            srv.requests.append(self.client_address[1])  # the client port identifies the connection
            action = srv.script.pop(0) if srv.script else "ok"
        if action == "reset":  # close without answering
            self.close_connection = True
            return
        if action == "slow":
            time.sleep(0.4)
        responses = {"503": (503, {}), "400": (400, {}), "302": (302, {"Location": "/elsewhere"})}
        status, extra = responses.get(action, (200, {}))
        answer = {"result": _decisions(payload)}
        if action.startswith("big"):
            answer["padding"] = "x" * 2000
        body = b"not json" if action == "badjson" else json.dumps(answer).encode()
        if action == "drip":  # a correct answer, status line and headers included, one byte at a time
            self.close_connection = True
            head = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
            with contextlib.suppress(OSError):  # until the client gives up
                for byte in head.encode() + body:
                    self.wfile.write(bytes([byte]))
                    time.sleep(0.02)
            return
        if action == "big-chunked":  # no length announced: the size shows only while reading
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for piece in (body[:1000], body[1000:]):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.write(b"0\r\n\r\n")
            return
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(status)
            for key, value in extra.items():
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        if action == "ok-then-close":  # answer as if keeping the connection, then drop it while idle
            self.close_connection = True

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.lock = threading.Lock()
    srv.requests, srv.script, srv.asked = [], [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield srv
    srv.shutdown()
    srv.server_close()


def test_connections_are_kept_alive_and_reused(server):
    authz = OPAAuthorizer(server.url)
    for _ in range(5):
        assert authz.check(BOB, HITS) == [True, False]
    assert len(server.requests) == 5 and len(set(server.requests)) == 1


def test_a_connection_closed_while_idle_is_replaced_without_using_a_retry(server):
    server.script = ["ok-then-close"]
    authz = OPAAuthorizer(server.url, retries=0)
    assert authz.check(BOB, HITS) == [True, False]
    time.sleep(0.05)  # let the server close the idle connection
    assert authz.check(BOB, HITS) == [True, False]
    assert len(set(server.requests)) == 2


@pytest.mark.parametrize("fault", ["503", "reset"])
def test_transient_failures_are_retried_once(server, fault):
    server.script = [fault]
    assert OPAAuthorizer(server.url).check(BOB, HITS) == [True, False]
    assert len(server.requests) == 2
    server.requests.clear()
    server.script = [fault, fault]
    with pytest.raises(AuthorizationError):
        OPAAuthorizer(server.url).check(BOB, HITS)
    assert len(server.requests) == 2
    server.requests.clear()
    server.script = [fault]
    with pytest.raises(AuthorizationError):
        OPAAuthorizer(server.url, retries=0).check(BOB, HITS)
    assert len(server.requests) == 1


@pytest.mark.parametrize("fault", ["slow", "400", "badjson", "302"])
def test_timeouts_client_errors_bad_answers_and_redirects_are_not_retried(server, fault):
    server.script = [fault]
    with pytest.raises(AuthorizationError):
        OPAAuthorizer(server.url, timeout=0.2).check(BOB, HITS)
    assert len(server.requests) == 1


@pytest.mark.parametrize("proxied", [False, True])
@pytest.mark.parametrize("payload", [None, {"input": {"subject": {"id": "bob", "groups": []}, "resources": []}}])
def test_it_reads_json_and_leaves_most_statuses_to_the_caller(server, proxied, payload):
    client = JsonClient(server.url + "/wiki", service="test", timeout=2, headers={}, max_response_bytes=1000)
    client._opener = client._make_opener() if proxied else None
    assert client.read_json("/user?id=a%40b", "a user", payload) == (200, {"result": []})
    method = "GET" if payload is None else "POST"
    assert server.asked == [(method, "/wiki/user?id=a%40b")]
    server.script = ["503", "ok", "400"]
    assert client.read_json("/user", "a user", payload)[0] == 200  # asked twice
    assert client.read_json("/user", "a user", payload) == (400, None)
    if not proxied:
        server.script = ["302"]
        assert client.read_json("/user", "a user", payload) == (302, None)
    for fault, message in (
        (["503", "503"], "a user failed: HTTP 503"),
        (["badjson"], "a user returned invalid JSON"),
        (["big"], "a user answered with more than 1000 bytes"),
        (["reset", "reset"], "a user failed"),
    ):
        server.script = list(fault)
        with pytest.raises(AuthorizationError, match=message):
            client.read_json("/user?id=a%40b", "a user", payload)
    assert {used for used, _ in server.asked} == {method}


def _proxy_client(server, timeout=2):
    client = JsonClient(server.url, service="test", timeout=timeout, headers={}, max_response_bytes=1000)
    client._opener = client._make_opener()  # as if a proxy applied; without proxy variables urllib connects directly
    return client


def test_the_urllib_path_retries_a_transient_failure(server):
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    assert _proxy_client(server).post_json("/x", payload, "test") == {"result": []}
    server.script = ["503"]
    assert _proxy_client(server).post_json("/x", payload, "test") == {"result": []}
    assert len(server.requests) == 3


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("302", "returned HTTP 302"),
        ("400", "returned HTTP 400"),
        ("slow", "timed out"),
        ("drip", "timed out"),
        ("big", "more than 1000 bytes"),
        ("big-chunked", "more than 1000 bytes"),
    ],
)
def test_the_urllib_path_rejects_faults_without_retrying(server, fault, message):
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    server.script = [fault]
    client = _proxy_client(server, timeout=0.2 if fault in {"slow", "drip"} else 2)
    with pytest.raises(AuthorizationError, match=message):
        client.post_json("/x", payload, "test")
    assert len(server.requests) == 1


def test_the_urllib_path_requires_tls_for_https(server):
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    tls = JsonClient(server.url.replace("http://", "https://"), service="test", timeout=1, headers={}, retries=0)
    tls._opener = tls._make_opener()
    with pytest.raises(AuthorizationError):  # the test server speaks no TLS
        tls.post_json("/x", payload, "test")


def test_proxy_variables_decide_whether_urllib_is_used(monkeypatch):
    for name in ("http_proxy", "https_proxy", "no_proxy"):  # Python prefers the lowercase ones
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "")
    assert JsonClient("http://opa.internal:8181", service="t", timeout=1, headers={})._opener
    monkeypatch.setenv("NO_PROXY", "opa.internal")
    assert not JsonClient("http://opa.internal:8181", service="t", timeout=1, headers={})._opener


def test_requests_through_a_proxy_do_not_read_the_machines_certificates_again(server, monkeypatch):
    for name in ("http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", server.url)  # the test server answers as the proxy
    monkeypatch.setenv("NO_PROXY", "")
    client = JsonClient("http://opa.internal:8181", service="t", timeout=2, headers={})
    read = []
    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", lambda self, *args: read.append(args))
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    for _ in range(3):
        assert client.post_json("/x", payload, "test") == {"result": []}
    assert len(server.requests) == 3
    assert read == []


def test_the_circuit_breaker_pauses_requests_then_probes(server):
    now = [0.0]
    breaker = CircuitBreaker(failures=2, reset_after=10, clock=lambda: now[0])
    authz = OPAAuthorizer(server.url, retries=0, circuit_breaker=breaker)
    server.script = ["503", "503"]
    for _ in range(2):
        with pytest.raises(AuthorizationError):
            authz.check(BOB, HITS)
    assert breaker.is_open and len(server.requests) == 2
    with pytest.raises(AuthorizationError):  # paused: the server is not contacted
        authz.check(BOB, HITS)
    assert len(server.requests) == 2
    now[0] = 10.0
    server.script = ["503"]
    with pytest.raises(AuthorizationError):  # the probe fails, so the breaker opens again at once
        authz.check(BOB, HITS)
    assert breaker.is_open and len(server.requests) == 3
    now[0] = 20.0
    assert authz.check(BOB, HITS) == [True, False]  # the probe succeeds and closes the breaker
    assert not breaker.is_open


def test_client_errors_do_not_open_the_breaker(server):
    breaker = CircuitBreaker(failures=1)
    authz = OPAAuthorizer(server.url, circuit_breaker=breaker)
    server.script = ["400", "badjson"]
    for _ in range(2):
        with pytest.raises(AuthorizationError):
            authz.check(BOB, HITS)
    assert not breaker.is_open


def test_breaker_and_client_validate_their_settings():
    with pytest.raises(ValueError):
        CircuitBreaker(failures=0)
    with pytest.raises(ValueError):
        OPAAuthorizer("http://opa:8181", retries=-1)
    with pytest.raises(ValueError):
        OPAAuthorizer("https://")
    with pytest.raises(ValueError):
        OPAAuthorizer("http://opa:8181", timeout=0)
    with pytest.raises(ValueError):
        OPAAuthorizer("http://opa:8181", max_response_bytes=0)


def test_total_timeout_must_be_a_positive_number_of_seconds():
    for bad in (0, -1, float("nan"), float("inf"), True, "5"):
        with pytest.raises(ValueError, match="total_timeout"):
            JsonClient("http://opa:8181", service="t", timeout=1, headers={}, total_timeout=bad)
        with pytest.raises(ValueError, match="total_timeout"):
            SpiceDBAuthorizer("http://spicedb:8443", total_timeout=bad)
    assert JsonClient("http://opa:8181", service="t", timeout=1, headers={}).deadline() is None
    client = JsonClient("http://opa:8181", service="t", timeout=1, headers={}, total_timeout=5)
    before = time.monotonic()
    deadline = client.deadline()
    assert deadline is not None
    assert before + 5 <= deadline <= time.monotonic() + 5


@pytest.mark.parametrize("proxied", [False, True])
@pytest.mark.parametrize("shared", [False, True])
def test_a_response_completed_after_the_deadline_is_refused(server, monkeypatch, proxied, shared):
    # A socket can become readable before its timeout while the caller resumes too late.
    clock = [0.0]
    monkeypatch.setattr(_http, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    breaker = CircuitBreaker(failures=1)
    client = JsonClient(server.url, service="test", timeout=2, headers={}, breaker=breaker)
    client._opener = client._make_opener() if proxied else None
    read = client._read

    def late_read(response):
        raw = read(response)
        clock[0] = 1.5 if shared else 2.5
        return raw

    monkeypatch.setattr(client, "_read", late_read)
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    with pytest.raises(AuthorizationError, match="total_timeout ran out" if shared else "timed out after") as exc:
        client.post_json("/x", payload, "test", deadline=1.0 if shared else None)
    assert isinstance(exc.value.__cause__, TimeoutError)
    assert len(server.requests) == 1
    assert breaker.is_open == (not shared)


def test_total_timeout_ends_the_request_in_flight_and_sends_nothing_after_it(server):
    breaker = CircuitBreaker(failures=1)
    client = JsonClient(server.url, service="test", timeout=2.0, headers={}, breaker=breaker, total_timeout=0.3)
    payload = {"input": {"subject": {"id": "bob", "groups": ["eng"]}, "resources": []}}
    deadline = client.deadline()  # one call's: shared by all its requests
    assert client.post_json("/x", payload, "test", deadline=deadline) == {"result": []}
    server.script = ["slow"]  # answers after 0.4 s: past total_timeout, well within timeout
    with pytest.raises(AuthorizationError, match="timed out: total_timeout ran out") as cut:
        client.post_json("/x", payload, "test", deadline=deadline)
    assert isinstance(cut.value.__cause__, TimeoutError)
    # A socket's timeout can fire a little before time.monotonic() reaches the deadline (Windows'
    # clock is coarse), and a request with time left is still sent: wait until none is left.
    while time.monotonic() <= deadline:
        time.sleep(0.01)
    with pytest.raises(AuthorizationError, match="was not sent: total_timeout ran out") as late:
        client.post_json("/x", payload, "test", deadline=deadline)
    assert isinstance(late.value.__cause__, TimeoutError) and len(server.requests) == 2
    # The caller ran out of time, which shows nothing about the service: the breaker stays closed.
    assert not breaker.is_open
    assert client.post_json("/x", payload, "test", deadline=client.deadline()) == {"result": []}  # a new call


def test_a_probe_released_without_an_outcome_leaves_the_breaker_open_for_the_next_one():
    now = [0.0]
    breaker = CircuitBreaker(failures=1, reset_after=10, clock=lambda: now[0])
    breaker.allow()
    breaker.record(False)
    now[0] = 10.0
    breaker.allow()  # the probe
    with pytest.raises(AuthorizationError):
        breaker.allow()  # one probe at a time
    breaker.release()
    assert breaker.is_open
    breaker.allow()  # the next probe
    breaker.record(True)
    assert not breaker.is_open


def test_timeout_bounds_the_whole_call_not_each_read(monkeypatch):
    # Advance the clock for each byte to exercise the HTTP parser and socket deadline
    # without depending on an HTTP handler thread being scheduled within 300 ms.
    clock = [0.0]
    requests: list[bytes] = []
    body = b'{"result": [true, false]}'
    response = (
        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
    )

    class DripResponse(io.BytesIO):
        def __init__(self, connection):
            super().__init__(response)
            self.connection = connection

        def readinto(self, buffer):
            delay = 0.02
            remaining = self.connection.timeout
            clock[0] += min(delay, remaining)
            if remaining < delay:
                raise TimeoutError("timed out receiving the next byte")
            return super().readinto(memoryview(buffer)[:1])

    class DripConnection:
        def __init__(self, timeout):
            self.timeout = timeout

        def settimeout(self, timeout):
            self.timeout = timeout

        def setsockopt(self, *_args):
            pass

        def makefile(self, *_args):
            return DripResponse(self)

        def sendall(self, data):
            if data.startswith(b"POST "):
                requests.append(data)

        def close(self):
            pass

    def connect(_address, timeout, _source_address):
        return DripConnection(timeout)

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(_http, "_create_connection", connect)
    monkeypatch.setattr(_http, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))

    with pytest.raises(AuthorizationError, match="timed out") as cut:
        OPAAuthorizer("http://127.0.0.1:1", timeout=0.3).check(BOB, HITS)
    assert isinstance(cut.value.__cause__, TimeoutError)
    assert clock[0] == pytest.approx(0.3)
    assert len(requests) == 1  # a timeout is not retried


class _FakeSocket:
    """A socket on a fake clock: connecting takes `seconds`, then fails with `error` or succeeds."""

    def __init__(self, clock, seconds, error=None):
        self.clock, self.seconds, self.error = clock, seconds, error
        self.timeouts, self.connected, self.closed = [], False, False

    def settimeout(self, value):
        self.timeouts.append(value)

    def connect(self, address):
        if self.seconds >= self.timeouts[-1]:
            self.clock[0] += self.timeouts[-1]
            raise TimeoutError("timed out")
        self.clock[0] += self.seconds
        if self.error is not None:
            raise self.error
        self.connected = True

    def setsockopt(self, *args):
        pass

    def close(self):
        self.closed = True


def _fake_network(monkeypatch, *connects, lookup=0.0):
    """Puts _http on a fake clock and network: the host resolves in `lookup` seconds to one address
    per (seconds, error) in `connects`. Returns the clock and the sockets made, in order."""
    clock, made, pending = [0.0], [], list(connects)

    def getaddrinfo(host, port, family, kind):
        clock[0] += lookup
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"10.0.0.{i}", port)) for i in range(len(connects))]

    def new_socket(family, kind, proto):
        made.append(_FakeSocket(clock, *pending.pop(0)))
        return made[-1]

    network = SimpleNamespace(getaddrinfo=getaddrinfo, socket=new_socket, SOCK_STREAM=socket.SOCK_STREAM)
    monkeypatch.setattr(_http, "socket", network)
    monkeypatch.setattr(_http, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    return clock, made


def test_each_address_and_the_tls_handshake_get_only_the_time_left(monkeypatch):
    # Each address used to get the whole timeout, and the TLS handshake all of it again.
    _, made = _fake_network(monkeypatch, (0.3, ConnectionRefusedError()), (0.1, None), lookup=0.2)
    handshakes = []

    def wrap_socket(sock, server_hostname):
        handshakes.append((server_hostname, sock.timeouts[-1]))
        return sock

    tls = SimpleNamespace(verify_mode=ssl.CERT_REQUIRED, check_hostname=True, wrap_socket=wrap_socket)
    conn = _http._HTTPSConnection("authz.internal", 443, context=tls)
    _http._deadline.at = 1.0  # as post_json sets it
    try:
        conn.connect()
    finally:
        _http._deadline.at = None
    refused, accepted = made
    assert refused.timeouts == pytest.approx([0.8]) and refused.closed  # the lookup took 0.2 of 1 s
    assert accepted.timeouts == pytest.approx([0.5, 0.4]) and accepted.connected and not accepted.closed
    assert [name for name, _ in handshakes] == ["authz.internal"] and handshakes[0][1] == pytest.approx(0.4)


def test_a_connect_or_lookup_that_uses_up_the_timeout_times_out_without_trying_another_address(monkeypatch):
    client = JsonClient("http://authz.internal:8181", service="test", timeout=0.5, headers={}, retries=0)
    client._opener = None  # whatever the proxy variables say
    _, made = _fake_network(monkeypatch, (5.0, None), (0.0, None))
    with pytest.raises(AuthorizationError, match=r"timed out after 0.5 s"):
        client.post_json("/x", {}, "test")
    assert len(made) == 1 and made[0].timeouts == [0.5] and made[0].closed
    _, made = _fake_network(monkeypatch, (0.0, None), lookup=0.6)  # resolving is not bounded, but counted
    with pytest.raises(AuthorizationError, match=r"timed out after 0.5 s"):
        client.post_json("/x", {}, "test")
    assert made == []


@pytest.mark.parametrize("fault", ["big", "big-chunked"])
def test_an_answer_over_max_response_bytes_is_refused(server, fault):
    server.script = [fault]
    with pytest.raises(AuthorizationError, match="more than 1000 bytes"):
        OPAAuthorizer(server.url, max_response_bytes=1000).check(BOB, HITS)
    assert len(server.requests) == 1  # not retried
    server.script = [fault]
    assert OPAAuthorizer(server.url, max_response_bytes=10_000).check(BOB, HITS) == [True, False]


def test_a_connection_made_before_fork_is_not_reused_after_it(server, monkeypatch):
    authz = OPAAuthorizer(server.url)
    assert authz.check(BOB, HITS) == [True, False]
    monkeypatch.setattr(_http, "os", SimpleNamespace(getpid=lambda: -1))  # as in a forked child
    assert authz.check(BOB, HITS) == [True, False]  # on a connection of its own
    assert authz.check(BOB, HITS) == [True, False]  # which it then keeps
    assert len(server.requests) == 3 and server.requests[0] != server.requests[1] == server.requests[2]


@pytest.mark.skipif(not hasattr(os, "fork") or sys.platform == "darwin", reason="needs fork() (unsafe on macOS)")
def test_a_forked_child_never_shares_the_parents_connection(server):
    # With gunicorn --preload, workers forked after a request would otherwise share one socket and
    # could read each other's permission answers.
    authz = OPAAuthorizer(server.url)
    assert authz.check(BOB, HITS) == [True, False]
    pid = os.fork()
    if pid == 0:  # the child: always leave at once, without running the rest of the tests
        code = 1
        try:
            code = 0 if authz.check(BOB, HITS) == [True, False] else 2
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert authz.check(BOB, HITS) == [True, False]
    assert len(server.requests) == 3 and server.requests[0] == server.requests[2] != server.requests[1]


def test_tls_settings_and_credentials_are_refused_where_they_would_not_protect(monkeypatch):
    for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    tls = ssl.create_default_context()
    with pytest.raises(ValueError, match="ssl_context"):
        OPAAuthorizer("http://opa.internal:8181", ssl_context=tls)  # it would be ignored
    OPAAuthorizer("https://opa.internal:8181", ssl_context=tls)
    token = {"Authorization": "Bearer secret"}
    for insecure in (
        lambda: OPAAuthorizer("http://opa.internal:8181", headers=token),
        lambda: OPAAuthorizer("http://10.0.0.5:8181", headers={"authorization": "Bearer secret"}),
        lambda: SpiceDBAuthorizer("http://spicedb.internal:8443", "secret"),
    ):
        with pytest.raises(ValueError, match="allow_insecure"):
            insecure()
    OPAAuthorizer("http://opa.internal:8181", headers=token, allow_insecure=True)
    SpiceDBAuthorizer("http://spicedb.internal:8443", "secret", allow_insecure=True)
    SpiceDBAuthorizer("https://spicedb.internal:8443", "secret")
    SpiceDBAuthorizer("http://spicedb.internal:8443")  # no token to leak
    for local in ("http://localhost:8181", "http://127.0.0.1:8181", "http://127.8.0.1:8181", "http://[::1]:8181"):
        OPAAuthorizer(local, headers=token)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "")
    with pytest.raises(ValueError, match="allow_insecure"):
        OPAAuthorizer("http://127.0.0.1:8181", headers=token)  # through the proxy, it would leave this machine


FAULTS = st.sampled_from(["ok", "503", "reset", "ok-then-close", "400", "badjson", "302"])


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    docs=corpora(max_size=12),
    subject=subjects,
    query=queries,
    k=st.integers(1, 5),
    faults=st.lists(FAULTS, max_size=6),
)
def test_under_any_faults_retrieval_is_exact_or_fails_closed(server, docs, subject, query, k, faults):
    server.script = list(faults)
    retriever = PermissionedRetriever(
        InMemoryBackend(docs), OPAAuthorizer(server.url), strategy="postfilter", max_candidates=len(docs) + k
    )
    try:
        result = retriever.retrieve(query, subject, k)
    except AuthorizationError:
        return
    assert [h.id for h in result.hits] == oracle_top_k(docs, subject, query, k)


def test_a_refused_connection_is_kept_as_the_cause_of_the_failure():
    # Monitoring reads the cause (RetrievalEvent.cause) to tell an unreachable service from a bad answer.
    with pytest.raises(AuthorizationError) as failure:
        OPAAuthorizer("http://127.0.0.1:9", retries=0, timeout=2).check(BOB, HITS)
    assert isinstance(failure.value.__cause__, OSError)


@pytest.mark.parametrize(
    "error",
    [OSError, ConnectionResetError, ssl.SSLCertVerificationError],
)
def test_a_failure_names_its_kind_but_not_its_text(monkeypatch, error):
    # The text can name hosts and credentials, and agent frameworks show the message to the model.
    details = "could not reach opa.internal:8181 as svc-wardowl (password hunter2)"

    def send(self, path, body, deadline):
        raise error(details)

    monkeypatch.setattr(JsonClient, "_send", send)
    with pytest.raises(AuthorizationError) as failure:
        OPAAuthorizer("http://127.0.0.1:9", retries=0).check(BOB, HITS)
    assert "hunter2" not in str(failure.value) and "opa.internal" not in str(failure.value)
    assert details in str(failure.value.__cause__)  # kept for the logs
    if error is not ssl.SSLCertVerificationError:
        assert str(failure.value).endswith(f"failed: {error.__name__}")


def test_an_open_circuit_breaker_is_the_cause_of_the_failures_it_refuses(server):
    # Monitoring tells a paused service from a malformed answer, which has no cause.
    events = []
    breaker = CircuitBreaker(failures=1, reset_after=60)
    authz = OPAAuthorizer(server.url, retries=0, circuit_breaker=breaker)
    backend = InMemoryBackend([Document("a", "leave", {"allowed_groups": ["eng"]})])
    retriever = PermissionedRetriever(backend, authz, strategy="postfilter", observers=[events.append])
    server.script = ["503"]
    with pytest.raises(AuthorizationError) as first:
        authz.check(BOB, HITS)
    assert breaker.is_open and first.value.__cause__ is None  # an error status: no cause
    with pytest.raises(AuthorizationError) as paused:
        authz.check(BOB, HITS)
    assert isinstance(paused.value.__cause__, CircuitOpenError) and len(server.requests) == 1
    with pytest.raises(AuthorizationError):
        retriever.retrieve("leave", BOB)
    assert [(e.error, e.cause) for e in events] == [("AuthorizationError", "CircuitOpenError")]
