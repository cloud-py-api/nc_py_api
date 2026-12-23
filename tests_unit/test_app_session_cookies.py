"""ExApp sessions must not send back cookies that Nextcloud set on an earlier request."""

import threading
import typing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nc_py_api import AsyncNextcloudApp, NextcloudApp, options


class _Handler(BaseHTTPRequestHandler):
    cookies_received: typing.ClassVar[list[str | None]] = []

    def do_GET(self):  # noqa: N802 pylint: disable=invalid-name
        self.cookies_received.append(self.headers.get("Cookie"))
        if self.path == "/index.php/login":
            self.send_response(303)
            self.send_header("Location", "/status.php")
        else:
            self.send_response(200)
        self.send_header("Set-Cookie", "nc_session=abc; Path=/; HttpOnly")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        pass


@pytest.fixture
def nextcloud(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    for k, v in {"APP_ID": "test_app", "APP_VERSION": "1.0.0", "APP_SECRET": "s", "NEXTCLOUD_URL": url}.items():
        monkeypatch.setenv(k, v)
    _Handler.cookies_received = []
    yield url
    server.shutdown()


def _assert_session_cookie_not_sent_back():
    # XDEBUG_SESSION may be set on purpose, only the cookie from Nextcloud must not come back
    assert len(_Handler.cookies_received) == 6
    for cookies in _Handler.cookies_received:
        assert "nc_session" not in [c.split("=")[0].strip() for c in (cookies or "").split(";")]


def test_session_cookie_is_not_sent_back(nextcloud):
    session = NextcloudApp()._session
    for adapter in (session.adapter, session.adapter_dav):
        adapter.get(f"{nextcloud}/index.php/login")
        adapter.get(f"{nextcloud}/status.php")
    _assert_session_cookie_not_sent_back()


@pytest.mark.asyncio
async def test_session_cookie_is_not_sent_back_async(nextcloud):
    session = AsyncNextcloudApp()._session
    for adapter in (session.adapter, session.adapter_dav):
        await adapter.get(f"{nextcloud}/index.php/login")
        await adapter.get(f"{nextcloud}/status.php")
    _assert_session_cookie_not_sent_back()


def test_xdebug_cookie_is_still_sent(nextcloud, monkeypatch):
    monkeypatch.setattr(options, "XDEBUG_SESSION", "dbg")
    session = NextcloudApp()._session
    for adapter in (session.adapter, session.adapter_dav):
        adapter.get(f"{nextcloud}/status.php")
    assert _Handler.cookies_received == ["XDEBUG_SESSION=dbg"] * 2
