"""Tests for writing to the admin audit log, which exists for ExApps only since Nextcloud 36."""

from unittest import mock

import pytest

from nc_py_api import AsyncNextcloudApp, NextcloudApp

ENV = {
    "APP_ID": "test_app",
    "APP_VERSION": "1.0.0",
    "APP_SECRET": "secret",
    "NEXTCLOUD_URL": "http://nextcloud.invalid",
}
ENTRY = ("test_app.item.created", "Item %s was created", {"item": "a"})


def _version(major: int) -> dict:
    return {"major": major, "minor": 0, "micro": 0, "string": f"{major}.0.0", "extended_support": False}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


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
    assert ocs.await_count == (1 if sent else 0)
