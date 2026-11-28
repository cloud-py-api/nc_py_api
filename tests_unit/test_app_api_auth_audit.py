"""Tests for writing failed AppAPI authentication of ExApp requests to the audit log."""

from base64 import b64encode
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nc_py_api import AsyncNextcloudApp
from nc_py_api.ex_app import AppAPIAuthMiddleware

ENV = {
    "APP_ID": "test_app",
    "APP_VERSION": "1.0.0",
    "APP_SECRET": "right_secret",
    "NEXTCLOUD_URL": "http://nextcloud.invalid",
}


def _headers(app_id: str = "test_app", secret: str = "right_secret", user: str = "admin") -> dict[str, str]:
    return {
        "EX-APP-ID": app_id,
        "EX-APP-VERSION": "1.0.0",
        "AUTHORIZATION-APP-API": b64encode(f"{user}:{secret}".encode()).decode(),
    }


@pytest.fixture
def client(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    app = FastAPI()
    app.add_middleware(AppAPIAuthMiddleware)

    @app.get("/action")
    async def action():
        return {"ok": True}

    with mock.patch.object(AsyncNextcloudApp, "audit_log", new_callable=mock.AsyncMock) as audit_log:
        yield TestClient(app), audit_log


@pytest.mark.parametrize(
    ("headers", "reason", "user_id"),
    [
        (_headers(secret="wrong_secret"), "invalid_secret", "admin"),
        (_headers(app_id="other_app"), "wrong_app_id", ""),
        ({}, "missing_headers", ""),
        ({**_headers(), "AUTHORIZATION-APP-API": "abc"}, "malformed_header", ""),
        ({**_headers(), "AUTHORIZATION-APP-API": b64encode(b"\xff\xfe:s").decode()}, "malformed_header", ""),
    ],
)
def test_failed_authentication_is_audited(client, headers, reason, user_id):
    test_client, audit_log = client
    response = test_client.get("/action", headers=headers)
    assert response.status_code == 401
    audit_log.assert_awaited_once_with(
        "test_app.app_api_auth.failed",
        "Failed AppAPI authentication of a request to the ExApp: %s",
        {"reason": reason, "userId": user_id, "remoteAddress": "testclient", "path": "/action"},
    )
    assert "wrong_secret" not in str(audit_log.await_args)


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
