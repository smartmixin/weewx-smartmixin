"""Real urllib against a real HTTP server on 127.0.0.1 (the loopback `http` exception)."""

import http.server
import json
import threading
import time

import pytest

from helpers import KEY
from user import smartmixin as sm

PATH = "/api/push/v1/weewx"


class Recorder:
    def __init__(self):
        self.requests = []
        self.replies = {}  # path -> (status, headers, body) or callable(handler)


def _handler(recorder):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            recorder.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                }
            )
            reply = recorder.replies.get(self.path, (404, {}, b""))
            if callable(reply):
                reply = reply(self)
            status, headers, payload = reply
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _serve
        do_POST = _serve

    return Handler


@pytest.fixture
def serve(monkeypatch):
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    servers = []

    def start():
        recorder = Recorder()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(recorder))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        recorder.base = "http://127.0.0.1:%d" % server.server_address[1]
        return recorder

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _client(recorder, timeout=5):
    post_url, state_url = sm.parse_server_url(recorder.base + PATH)
    return sm.SmartMixinClient(KEY, post_url, state_url, timeout=timeout)


def test_post_over_the_wire(serve):
    rec = serve()
    rec.replies[PATH] = (200, {"Content-Type": "application/json"}, {"stored": 1, "duplicates": 0})
    body = b'{"records":[{"dateTime":1765880100,"usUnits":1,"interval":5,"outTemp":50.0}]}'
    reply = _client(rec).post(body)
    assert reply.status == 200 and reply.body == {"stored": 1, "duplicates": 0}
    got = rec.requests[0]
    assert got["method"] == "POST" and got["path"] == PATH
    assert got["body"] == body
    assert got["headers"]["Content-Length"] == str(len(body))
    assert got["headers"]["Authorization"] == "Bearer " + KEY
    assert got["headers"]["Content-Type"] == "application/json; charset=utf-8"
    assert got["headers"]["Accept"] == "application/json"
    assert got["headers"]["User-Agent"] == sm.user_agent()


def test_state_round_trip(serve):
    rec = serve()
    state = {
        "newest": 1765880100,
        "oldest": 1734344100,
        "protocol": "weewx",
        "server_time": 1765880412,
        "max_records_per_request": 500,
    }
    rec.replies[PATH + "/state"] = (200, {"Content-Type": "application/json"}, state)
    reply = _client(rec).get_state()
    assert reply.status == 200 and reply.body == state
    assert rec.requests[0]["method"] == "GET"
    assert rec.requests[0]["headers"]["Authorization"] == "Bearer " + KEY


def test_error_reply_over_the_wire(serve):
    rec = serve()
    rec.replies[PATH] = (
        503,
        {"Retry-After": "3600"},
        {"detail": {"code": "push_stations_disabled", "message": "paused"}},
    )
    reply = _client(rec).post(b'{"records":[]}')
    assert (reply.status, reply.code, reply.retry_after) == (503, "push_stations_disabled", "3600")


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_not_followed(serve, status):
    target = serve()
    target.replies[PATH] = (200, {}, {"stored": 1})
    origin = serve()
    origin.replies[PATH] = (status, {"Location": target.base + PATH}, b"")
    reply = _client(origin).post(b'{"records":[]}')
    assert reply.status == status
    assert target.requests == []
    assert sm.classify(reply.status, reply.code, reply.retry_after).kind == sm.BLOCK


def test_timeout_is_a_transport_error(serve):
    rec = serve()

    def slow(handler):
        time.sleep(1.5)
        return (200, {}, {"stored": 1})

    rec.replies[PATH] = slow
    with pytest.raises(sm.TransportError):
        _client(rec, timeout=0.5).post(b'{"records":[]}')


def test_connection_refused_is_a_transport_error():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    post_url, state_url = sm.parse_server_url("http://127.0.0.1:%d%s" % (port, PATH))
    with pytest.raises(sm.TransportError) as info:
        sm.SmartMixinClient(KEY, post_url, state_url, timeout=2).get_state()
    assert info.value.cert_problem is False
