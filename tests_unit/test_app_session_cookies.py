"""ExApp sessions must not send back cookies that Nextcloud set on an earlier request."""

import threading
import typing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nc_py_api import AsyncNextcloudApp, NextcloudApp


class _Handler(BaseHTTPRequestHandler):
    cookies_received: typing.ClassVar[list[str | None]] = []

    def do_GET(self):  # noqa: N802 pylint: disable=invalid-name
        self.cookies_received.append(self.headers.get("Cookie"))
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


def test_session_cookie_is_not_sent_back(nextcloud):
    adapter = NextcloudApp()._session.adapter
    adapter.get(f"{nextcloud}/status.php")
    adapter.get(f"{nextcloud}/status.php")
    assert _Handler.cookies_received == [None, None]


@pytest.mark.asyncio
async def test_session_cookie_is_not_sent_back_async(nextcloud):
    adapter = AsyncNextcloudApp()._session.adapter
    await adapter.get(f"{nextcloud}/status.php")
    await adapter.get(f"{nextcloud}/status.php")
    assert _Handler.cookies_received == [None, None]
