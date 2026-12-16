"""SmartMixinClient: request building, reply parsing, transport errors (plan §2)."""

import email.utils
import http.client
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request

import pytest
import weewx

from helpers import KEY, KEY_PREFIX, NGINX_413, TEST_STATE_URL, TEST_URL, FakeResponse, error_body
from user import smartmixin as sm

BODY = b'{"records":[{"dateTime":1765880100,"usUnits":1,"interval":5}]}'


def test_authorization_header_unredirected(make_client, fake_server):
    make_client(key=KEY).post(BODY)
    req = fake_server.requests[0]
    assert req.unredirected == {"Authorization": "Bearer " + KEY}
    assert "Authorization" not in req.headers


def test_headers(make_client, fake_server):
    make_client().post(BODY)
    h = fake_server.requests[0].headers
    assert h["Content-type"] == "application/json; charset=utf-8"
    assert h["Accept"] == "application/json"
    assert h["User-agent"] == sm.user_agent()


def test_user_agent_format():
    ua = sm.user_agent()
    py = "%d.%d.%d" % sys.version_info[:3]
    assert ua == "weewx-smartmixin/%s weewx/%s python/%s" % (sm.VERSION, weewx.__version__, py)
    assert len(ua) <= 128
    assert all(32 <= ord(c) < 127 for c in ua)


def test_user_agent_sanitized(monkeypatch):
    monkeypatch.setattr(weewx, "__version__", "5.4.0\r\nX-Evil: 1" + "9" * 300)
    ua = sm.user_agent()
    assert len(ua) <= 128
    assert "\r" not in ua and "\n" not in ua


def test_post_request(make_client, fake_server):
    reply = make_client(timeout=17).post(BODY)
    req = fake_server.requests[0]
    assert req.method == "POST"
    assert req.url == TEST_URL
    assert req.data == BODY
    assert req.headers["Content-length"] == str(len(BODY))
    assert req.timeout == 17
    assert reply.status == 200
    assert reply.body["stored"] == 1


def test_get_state_request(make_client, fake_server):
    fake_server.newest = 1765880100
    reply = make_client().get_state()
    req = fake_server.requests[0]
    assert req.method == "GET"
    assert req.url == TEST_STATE_URL
    assert req.data is None
    assert req.unredirected == {"Authorization": "Bearer " + KEY}
    assert reply.status == 200
    assert reply.body["newest"] == 1765880100


def test_error_reply_json(make_client, fake_server):
    fake_server.reply(
        "POST",
        401,
        error_body("unknown_key", "Unknown or revoked key"),
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )
    reply = make_client().post(BODY)
    assert reply.status == 401
    assert reply.code == "unknown_key"
    assert reply.message == "Unknown or revoked key"
    assert reply.body == error_body("unknown_key", "Unknown or revoked key")


def test_error_reply_html(make_client, fake_server):
    fake_server.reply("POST", 413, NGINX_413)
    reply = make_client().post(BODY)
    assert (reply.status, reply.code, reply.body) == (413, None, None)


def test_error_reply_empty(make_client, fake_server):
    fake_server.reply("POST", 502, b"")
    reply = make_client().post(BODY)
    assert (reply.status, reply.code, reply.body) == (502, None, None)


def test_success_with_bad_json(make_client, fake_server):
    fake_server.reply("POST", 200, b"<html>ok</html>")
    reply = make_client().post(BODY)
    assert reply.status == 200
    assert reply.body is None


def test_json_that_is_not_an_object(make_client, fake_server):
    fake_server.reply("POST", 400, b'["x"]')
    reply = make_client().post(BODY)
    assert (reply.status, reply.code, reply.body) == (400, None, None)


def test_detail_as_string(make_client, fake_server):
    fake_server.reply("POST", 400, {"detail": "bad things"})
    reply = make_client().post(BODY)
    assert reply.code is None
    assert reply.message == "bad things"


def test_message_sanitized(make_client, fake_server):
    message = "line1\nline2\x1b[31m\x00" + "x" * 500
    fake_server.reply("POST", 400, error_body("invalid_payload", message))
    reply = make_client().post(BODY)
    assert len(reply.message) <= 200
    assert not any(ord(c) < 32 or ord(c) == 127 for c in reply.message)


def test_code_sanitized(make_client, fake_server):
    fake_server.reply("POST", 400, error_body("Bad Code\n" * 20))
    assert make_client().post(BODY).code is None


def test_response_read_is_bounded(make_client):
    big = FakeResponse(200, b'{"stored":1,"pad":"' + b"x" * 200000 + b'"}')
    client = make_client()
    client._open = lambda req, timeout=None: big
    reply = client.post(BODY)
    assert big.read_sizes and all(n is not None and n <= 65536 for n in big.read_sizes)
    assert reply.status == 200 and reply.body is None


def test_retry_after_captured(make_client, fake_server):
    fake_server.reply("POST", 429, error_body("throttled"), headers={"Retry-After": "60"})
    reply = make_client().post(BODY)
    assert reply.retry_after == "60"
    assert reply.code == "throttled"


# -- Retry-After -----------------------------------------------------------------------------

NOW = 1765880100.0


@pytest.mark.parametrize(
    "value, expected",
    [
        ("120", 120),
        (" 60 ", 60),
        ("0", 1),
        ("999999", 6 * 3600),
        ("abc", 77),
        ("", 77),
        (None, 77),
        ("-5", 77),
        ("1.5", 77),
    ],
)
def test_parse_retry_after_seconds(value, expected):
    assert sm.parse_retry_after(value, 77, now=NOW) == expected


def test_parse_retry_after_http_date():
    value = email.utils.formatdate(NOW + 90, usegmt=True)
    assert sm.parse_retry_after(value, 77, now=NOW) == 90


def test_parse_retry_after_http_date_in_past():
    value = email.utils.formatdate(NOW - 90, usegmt=True)
    assert sm.parse_retry_after(value, 77, now=NOW) == 1


def test_parse_retry_after_http_date_far_future():
    value = email.utils.formatdate(NOW + 86400 * 3, usegmt=True)
    assert sm.parse_retry_after(value, 77, now=NOW) == sm.RETRY_AFTER_MAX_S


def test_retry_after_max():
    assert sm.RETRY_AFTER_MAX_S == 6 * 3600


# -- transport errors ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("Name or service not known"),
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
        socket.timeout("timed out"),
        ConnectionResetError(104, "Connection reset by peer"),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        ssl.SSLError("record layer failure"),
    ],
)
def test_transport_errors_wrapped(make_client, fake_server, exc):
    fake_server.fail("POST", exc)
    with pytest.raises(sm.TransportError) as info:
        make_client().post(BODY)
    assert info.value.cert_problem is False
    assert KEY not in str(info.value) and KEY not in repr(info.value)


def test_certificate_problem_flagged(make_client, fake_server):
    fake_server.fail(
        "GET",
        urllib.error.URLError(
            ssl.SSLCertVerificationError(1, "certificate verify failed: certificate has expired")
        ),
    )
    with pytest.raises(sm.TransportError) as info:
        make_client().get_state()
    assert info.value.cert_problem is True


def test_read_failure_wrapped(make_client):
    class Broken(FakeResponse):
        def read(self, amt=None):
            raise socket.timeout("read timed out")

    client = make_client()
    client._open = lambda req, timeout=None: Broken(200)
    with pytest.raises(sm.TransportError):
        client.post(BODY)


# -- the key stays hidden --------------------------------------------------------------------


def test_client_repr_hides_key(make_client):
    client = make_client()
    for text in (repr(client), str(client)):
        assert KEY not in text
        assert KEY_PREFIX in text
    assert client.key_prefix == KEY_PREFIX
    assert KEY not in repr(vars(client).keys())


def test_client_refuses_bad_key():
    with pytest.raises(sm.ConfigError):
        sm.SmartMixinClient("short", TEST_URL, TEST_STATE_URL)


# -- redirects -------------------------------------------------------------------------------


def test_opener_refuses_redirects():
    opener = sm.SmartMixinClient._build_opener()
    redirect_handlers = [
        h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
    ]
    assert len(redirect_handlers) == 1
    handler = redirect_handlers[0]
    req = urllib.request.Request(TEST_URL, data=BODY, method="POST")
    req.add_unredirected_header("Authorization", "Bearer " + KEY)
    for code in (301, 302, 303, 307, 308):
        assert (
            handler.redirect_request(req, None, code, "moved", {}, "https://elsewhere.test/")
            is None
        )


def test_opener_https_handler_verifies_certificates():
    opener = sm.SmartMixinClient._build_opener()
    https = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert https
    context = https[0]._context
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_user_agent_regex():
    assert re.match(
        r"^weewx-smartmixin/\d+\.\d+\.\d+ weewx/\S+ python/\d+\.\d+\.\d+$", sm.user_agent()
    )
