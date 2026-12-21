"""Tests for writing to the admin audit log of Nextcloud, including failed AppAPI authentication of requests."""

import asyncio
from base64 import b64encode
from typing import Annotated
from unittest import mock

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from nc_py_api import AsyncNextcloudApp, NextcloudApp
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


def _version(major: int) -> dict:
    return {"major": major, "minor": 0, "micro": 0, "string": f"{major}.0.0", "extended_support": False}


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
def test_failed_authentication_is_audited(client, capsys, headers, reason, user_id):
    test_client, audit_log = client
    response = test_client.get("/action", headers=headers)
    assert response.status_code == 401
    audit_log.assert_awaited_once_with(
        "test_app.app_api_auth.failed",
        "Failed AppAPI authentication of a request: {reason}",
        {"reason": reason, "userId": user_id, "remoteAddress": "testclient", "path": "/action", "suppressed": 0},
    )
    assert "wrong_secret" not in str(audit_log.await_args)
    printed = capsys.readouterr().out
    assert "wrong_secret" not in printed
    assert "right_secret" not in printed


def test_successful_authentication_is_not_audited(client):
    test_client, audit_log = client
    response = test_client.get("/action", headers=_headers())
    assert response.status_code == 200
    audit_log.assert_not_awaited()


def test_audit_log_failure_does_not_change_the_response(client):
    test_client, audit_log = client
    audit_log.side_effect = RuntimeError("AppAPI too old")
    response = test_client.get("/action", headers=_headers(secret="wrong_secret"))
    assert response.status_code == 401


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
    audit_log.side_effect = RuntimeError("Nextcloud unreachable")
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


async def test_failures_during_a_failed_audit_write_are_kept():
    app = FastAPI()
    app.add_middleware(AppAPIAuthMiddleware)
    nextcloud_back = asyncio.Event()

    async def unreachable_nextcloud(*_args):
        await nextcloud_back.wait()
        raise RuntimeError("Nextcloud unreachable")

    with (
        mock.patch.object(
            AsyncNextcloudApp, "audit_log", new_callable=mock.AsyncMock, side_effect=unreachable_nextcloud
        ) as audit_log,
        mock.patch.object(integration_fastapi, "time") as clock,
    ):
        clock.monotonic.return_value = 1000.0
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as c:
            first = asyncio.create_task(c.get("/action"))
            while not audit_log.await_count:
                await asyncio.sleep(0)
            for _ in range(2):
                assert (await c.get("/action")).status_code == 401
            nextcloud_back.set()
            assert (await first).status_code == 401

            audit_log.side_effect = None
            clock.monotonic.return_value = 1000.0 + integration_fastapi.AUDIT_THROTTLE_SECONDS
            assert (await c.get("/action")).status_code == 401
    assert audit_log.await_args.args[2]["suppressed"] == 3


def test_slow_audit_log_does_not_hold_back_the_401(client, monkeypatch):
    test_client, audit_log = client
    monkeypatch.setattr(integration_fastapi, "AUDIT_TIMEOUT_SECONDS", 0.05)

    async def unreachable_nextcloud(*_args):
        await asyncio.sleep(30)

    audit_log.side_effect = unreachable_nextcloud
    response = test_client.get("/action", headers=_headers(secret="wrong_secret"))
    assert response.status_code == 401
    assert response.elapsed.total_seconds() < 5


def test_client_values_are_truncated(client):
    test_client, audit_log = client
    long = "x" * 1000
    test_client.get(f"/{long}", headers=_headers(user=long, secret="wrong_secret"))
    parameters = audit_log.await_args.args[2]
    assert parameters["userId"] == long[: integration_fastapi.AUDIT_VALUE_MAX_LENGTH]
    assert len(parameters["path"]) == integration_fastapi.AUDIT_VALUE_MAX_LENGTH


@pytest.mark.parametrize("auth", [BAD_PADDING, NOT_UTF8])
def test_undecodable_header_is_rejected_without_the_middleware(auth):
    app = FastAPI()

    @app.get("/action")
    async def action(_nc: Annotated[AsyncNextcloudApp, Depends(anc_app)]):
        return {"ok": True}

    response = TestClient(app, raise_server_exceptions=False).get(
        "/action", headers={**_headers(), "AUTHORIZATION-APP-API": auth}
    )
    assert response.status_code == 401
