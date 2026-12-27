"""Tests for writing to the admin audit log of Nextcloud, including failed AppAPI authentication of requests."""

import asyncio
import logging
from base64 import b64encode
from typing import Annotated
from unittest import mock

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from nc_py_api import AsyncNextcloudApp, NextcloudApp, NextcloudException
from nc_py_api.ex_app import AppAPIAuthMiddleware, anc_app, integration_fastapi

ENV = {
    "APP_ID": "test_app",
    "APP_VERSION": "1.0.0",
    "APP_SECRET": "right_secret",
    "NEXTCLOUD_URL": "http://nextcloud.invalid",
}
ENTRY = ("test_app.item.created", "Item {item} was created", {"item": "a"})
BAD_PADDING = "abc"
NOT_UTF8 = b64encode(b"\xff\xfe:s").decode()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    _set_version(monkeypatch, 36)


def _version(major: int) -> dict:
    return {"major": major, "minor": 0, "micro": 0, "string": f"{major}.0.0", "extended_support": False}


def _set_version(monkeypatch, major: int) -> None:
    async def srv_version(_self):
        return _version(major)

    monkeypatch.setattr(AsyncNextcloudApp, "srv_version", property(srv_version))


def _headers(app_id: str = "test_app", secret: str = "right_secret", user: str = "admin") -> dict[str, str]:
    return {
        "EX-APP-ID": app_id,
        "EX-APP-VERSION": "1.0.0",
        "AUTHORIZATION-APP-API": b64encode(f"{user}:{secret}".encode()).decode(),
    }


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(AppAPIAuthMiddleware)

    @app.get("/action")
    async def action():
        return {"ok": True}

    with mock.patch.object(AsyncNextcloudApp, "audit_log", new_callable=mock.AsyncMock) as audit_log:
        yield TestClient(app), audit_log


@pytest.mark.parametrize(("major", "sent"), [(35, False), (36, True), (37, True)])
def test_audit_log_is_only_sent_from_nextcloud_36(major, sent):
    nc = NextcloudApp()
    with (
        mock.patch.object(
            type(nc._session), "nc_version", new_callable=mock.PropertyMock, return_value=_version(major)
        ),
        mock.patch.object(nc._session, "ocs") as ocs,
    ):
        nc.audit_log(*ENTRY)
    if sent:
        ocs.assert_called_once_with(
            "POST",
            "/ocs/v1.php/apps/app_api/api/v1/audit_log",
            json={"operation": ENTRY[0], "message": ENTRY[1], "parameters": ENTRY[2]},
        )
    else:
        ocs.assert_not_called()


def test_audit_log_parameters_are_optional():
    nc = NextcloudApp()
    with (
        mock.patch.object(type(nc._session), "nc_version", new_callable=mock.PropertyMock, return_value=_version(36)),
        mock.patch.object(nc._session, "ocs") as ocs,
    ):
        nc.audit_log(ENTRY[0], "Item was created")
    assert ocs.call_args.kwargs["json"]["parameters"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("major", "sent"), [(35, False), (36, True)])
async def test_async_audit_log_is_only_sent_from_nextcloud_36(major, sent):
    nc = AsyncNextcloudApp()

    async def nc_version():
        return _version(major)

    with (
        mock.patch.object(
            type(nc._session), "nc_version", new_callable=mock.PropertyMock, side_effect=lambda: nc_version()
        ),
        mock.patch.object(nc._session, "ocs", new_callable=mock.AsyncMock) as ocs,
    ):
        await nc.audit_log(*ENTRY)
    if sent:
        ocs.assert_awaited_once_with(
            "POST",
            "/ocs/v1.php/apps/app_api/api/v1/audit_log",
            json={"operation": ENTRY[0], "message": ENTRY[1], "parameters": ENTRY[2]},
        )
    else:
        ocs.assert_not_awaited()


@pytest.mark.parametrize(
    ("headers", "reason", "user_id"),
    [
        (_headers(secret="wrong_secret"), "invalid_secret", "admin"),
        (_headers(app_id="other_app"), "wrong_app_id", ""),
        ({}, "missing_headers", ""),
        ({**_headers(), "AUTHORIZATION-APP-API": BAD_PADDING}, "invalid_secret", ""),
        ({**_headers(), "AUTHORIZATION-APP-API": NOT_UTF8}, "invalid_secret", ""),
    ],
)
def test_failed_authentication_is_audited(client, capsys, caplog, headers, reason, user_id):
    test_client, audit_log = client
    with caplog.at_level(logging.WARNING, logger="nc_py_api.ex_app.integration_fastapi"):
        response = test_client.get("/action", headers=headers)
    assert response.status_code == 401
    audit_log.assert_awaited_once_with(
        "test_app.app_api_auth.failed",
        "Failed AppAPI authentication of a request: {reason}",
        {"reason": reason, "userId": user_id, "remoteAddress": "testclient", "path": "/action", "suppressed": 0},
    )
    assert "wrong_secret" not in str(audit_log.await_args)
    assert capsys.readouterr().out == ""
    assert len(caplog.records) == 1
    assert "wrong_secret" not in caplog.text
    assert "right_secret" not in caplog.text


def test_failed_authentication_behind_harp_is_audited(client):
    test_client, audit_log = client
    # HaRP reaches the ExApp through a Unix socket, which has no client address
    assert TestClient(test_client.app, client=None).get("/action").status_code == 401
    assert audit_log.await_args.args[2]["remoteAddress"] == ""


def test_successful_authentication_is_not_audited(client):
    test_client, audit_log = client
    response = test_client.get("/action", headers=_headers())
    assert response.status_code == 200
    audit_log.assert_not_awaited()


def test_audit_log_failure_does_not_change_the_response(client, caplog, capsys):
    test_client, audit_log = client
    audit_log.side_effect = RuntimeError("AppAPI too old")
    with caplog.at_level(logging.WARNING, logger="nc_py_api.ex_app.integration_fastapi"):
        response = test_client.get("/action", headers=_headers(secret="wrong_secret"))
    assert response.status_code == 401
    assert capsys.readouterr().out == ""
    assert any(
        "Failed to write to the audit log: RuntimeError AppAPI too old" in r.getMessage() for r in caplog.records
    )


def test_heartbeat_is_not_audited(client):
    test_client, audit_log = client
    test_client.get("/heartbeat")
    audit_log.assert_not_awaited()


def test_failed_authentication_is_audited_once_per_reason_a_minute(client):
    test_client, audit_log = client
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        for _ in range(3):
            assert test_client.get("/action", headers=_headers(secret="wrong_secret")).status_code == 401
        assert test_client.get("/action").status_code == 401
        assert [c.args[2]["reason"] for c in audit_log.await_args_list] == ["invalid_secret", "missing_headers"]

        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action", headers=_headers(secret="wrong_secret")).status_code == 401

        clock.monotonic.return_value = 1000.0 + 2 * integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action", headers=_headers(secret="wrong_secret")).status_code == 401
    assert [c.args[2]["suppressed"] for c in audit_log.await_args_list] == [0, 0, 2, 0]


def test_failures_are_counted_again_when_the_audit_log_fails(client):
    test_client, audit_log = client
    audit_log.side_effect = NextcloudException(503)
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        assert test_client.get("/action").status_code == 401
        assert test_client.get("/action").status_code == 401

        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401

        audit_log.side_effect = None
        clock.monotonic.return_value = 1000.0 + 2 * integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 3


@pytest.mark.parametrize(("error", "suppressed"), [(RuntimeError("Nextcloud unreachable"), 3), (None, 2)])
async def test_failures_during_an_audit_write_are_kept(error, suppressed):
    app = FastAPI()
    app.add_middleware(AppAPIAuthMiddleware)
    nextcloud_back = asyncio.Event()

    async def slow_nextcloud(*_args):
        await nextcloud_back.wait()
        if error:
            raise error

    with (
        mock.patch.object(
            AsyncNextcloudApp, "audit_log", new_callable=mock.AsyncMock, side_effect=slow_nextcloud
        ) as audit_log,
        mock.patch.object(integration_fastapi, "time") as clock,
    ):
        clock.monotonic.return_value = 1000.0
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as c:
            first = asyncio.create_task(c.get("/action"))
            async with asyncio.timeout(5):
                while not audit_log.await_count:
                    await asyncio.sleep(0)
            for _ in range(2):
                assert (await c.get("/action")).status_code == 401
            assert audit_log.await_count == 1
            nextcloud_back.set()
            assert (await first).status_code == 401

            audit_log.side_effect = None
            clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
            assert (await c.get("/action")).status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == suppressed


async def test_401_is_sent_before_the_audit_log_is_written(client):
    test_client, audit_log = client
    events = []
    audit_log.side_effect = lambda *_args: events.append("audit_log")

    async def send(message):
        events.append(message["type"])

    scope = {"type": "http", "method": "GET", "path": "/action", "query_string": b"", "headers": []}
    await test_client.app(scope, None, send)
    assert events == ["http.response.start", "http.response.body", "audit_log"]


async def test_client_that_never_reads_does_not_hold_back_the_audit_log(client):
    test_client, audit_log = client
    written = asyncio.Event()
    audit_log.side_effect = lambda *_args: written.set()

    async def send(_message):
        await written.wait()

    scope = {"type": "http", "method": "GET", "path": "/action", "query_string": b"", "headers": []}
    async with asyncio.timeout(5):
        await test_client.app(scope, None, send)


async def test_failure_is_audited_when_the_401_cannot_be_sent(client):
    test_client, audit_log = client
    scope = {"type": "http", "method": "GET", "path": "/action", "query_string": b"", "headers": []}
    with pytest.raises(OSError, match="client is gone"):
        await test_client.app(scope, None, mock.AsyncMock(side_effect=OSError("client is gone")))
    audit_log.assert_awaited_once()


async def test_failure_is_counted_when_the_audit_log_is_cancelled(client):
    test_client, audit_log = client
    scope = {"type": "http", "method": "GET", "path": "/action", "query_string": b"", "headers": []}

    async def hanging_nextcloud(*_args):
        await asyncio.sleep(5)

    audit_log.side_effect = hanging_nextcloud
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await test_client.app(scope, None, mock.AsyncMock())
        audit_log.side_effect = None
        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        await test_client.app(scope, None, mock.AsyncMock())
    assert audit_log.await_args.args[2]["suppressed"] == 1


def test_failures_are_counted_again_when_the_audit_log_hangs(client, monkeypatch):
    test_client, audit_log = client
    monkeypatch.setattr(integration_fastapi, "AUDIT_TIMEOUT_SECONDS", 0.05)

    async def hanging_nextcloud(*_args):
        await asyncio.sleep(5)

    audit_log.side_effect = hanging_nextcloud
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        assert test_client.get("/action").status_code == 401

        audit_log.side_effect = None
        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 1


def test_audit_log_is_paused_when_nextcloud_rejects_the_ex_app(client):
    test_client, audit_log = client
    audit_log.side_effect = NextcloudException(401)
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        assert test_client.get("/action").status_code == 401

        audit_log.side_effect = None
        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401
        assert test_client.get("/action", headers=_headers(secret="wrong_secret")).status_code == 401
        assert audit_log.await_count == 1

        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_REJECTED_PAUSE_SECONDS
        assert test_client.get("/action").status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 2


def test_audit_log_is_paused_when_nextcloud_is_too_old(client, monkeypatch):
    test_client, audit_log = client
    _set_version(monkeypatch, 35)
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        assert test_client.get("/action").status_code == 401

        _set_version(monkeypatch, 36)
        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401
        audit_log.assert_not_awaited()

        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_REJECTED_PAUSE_SECONDS
        assert test_client.get("/action").status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 2


def test_signed_request_ends_the_pause_of_the_audit_log(client):
    test_client, audit_log = client
    audit_log.side_effect = NextcloudException(401)
    with mock.patch.object(integration_fastapi, "time") as clock:
        clock.monotonic.return_value = 1000.0
        assert test_client.get("/action").status_code == 401

        audit_log.side_effect = None
        assert test_client.get("/action", headers=_headers()).status_code == 200
        clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
        assert test_client.get("/action").status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 1


def test_client_values_are_truncated(client):
    test_client, audit_log = client
    long = "x" * 1000
    TestClient(test_client.app, client=(long, 1)).get(f"/{long}", headers=_headers(user=long, secret="wrong_secret"))
    parameters = audit_log.await_args.args[2]
    assert parameters["userId"] == long[: integration_fastapi.AUDIT_VALUE_MAX_LENGTH]
    assert len(parameters["remoteAddress"]) == integration_fastapi.AUDIT_VALUE_MAX_LENGTH
    assert len(parameters["path"]) == integration_fastapi.AUDIT_VALUE_MAX_LENGTH


@pytest.mark.parametrize("auth", [BAD_PADDING, NOT_UTF8])
def test_undecodable_header_is_rejected_without_the_middleware(auth, caplog, capsys):
    app = FastAPI()

    @app.get("/action")
    async def action(_nc: Annotated[AsyncNextcloudApp, Depends(anc_app)]):
        return {"ok": True}

    with caplog.at_level(logging.WARNING, logger="nc_py_api.ex_app.integration_fastapi"):
        response = TestClient(app, raise_server_exceptions=False).get(
            "/action", headers={**_headers(), "AUTHORIZATION-APP-API": auth}
        )
    assert response.status_code == 401
    assert capsys.readouterr().out == ""
    assert len(caplog.records) == 1
