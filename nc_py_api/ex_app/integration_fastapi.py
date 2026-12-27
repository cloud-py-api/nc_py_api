"""FastAPI directly related stuff."""

import asyncio
import builtins
import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import time
import typing
import warnings
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from traceback import format_exc
from urllib.parse import urlparse

import niquests
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    staticfiles,
    status,
)
from fastapi.responses import JSONResponse, PlainTextResponse
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from starlette.requests import HTTPConnection, Request
from starlette.types import ASGIApp, Receive, Scope, Send

from .._exceptions import AppAPIAuthError, ModelFetchError
from .._misc import get_username_secret_from_headers
from ..nextcloud import AsyncNextcloudApp, NextcloudApp
from ..talk_bot import TalkBotMessage
from .defs import LogLvl
from .misc import persistent_storage

LOGGER = logging.getLogger(__name__)

AUDIT_THROTTLE_SECONDS = 60
"""Minimum time between two audit log entries for the same reason of failed AppAPI authentication."""
AUDIT_TIMEOUT_SECONDS = 8
"""Timeout for writing an audit log entry, below the 10 seconds that Docker gives a container to stop."""
AUDIT_REJECTED_PAUSE_SECONDS = 3600
"""Pause after Nextcloud rejects this ExApp or is too old, as each try with a wrong secret counts as a failed login."""
AUDIT_VALUE_MAX_LENGTH = 256
"""Length the values that the unauthenticated client sends are cut to in the audit log entry."""

MODEL_FETCH_RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
"""Statuses for which downloading a model file is retried; model hosters answer ``429`` when rate-limiting."""

MODEL_FETCH_RETRIES = 5
"""How many additional attempts a model file download gets, see ``max_retries`` in ``fetch_models_task``."""

MODEL_FETCH_MAX_DELAY = 60.0
"""Upper bound in seconds for a single wait between attempts, also when the server asks for longer."""


def _nc_app_internal(request: HTTPConnection) -> NextcloudApp:
    """Internal sync NextcloudApp factory (no deprecation warning)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        nextcloud_app = NextcloudApp(**__nc_app(request))
    __request_sign_check_if_needed(request, nextcloud_app)
    return nextcloud_app


def nc_app(request: HTTPConnection) -> NextcloudApp:
    """Authentication handler for requests from Nextcloud to the application."""
    warnings.warn(
        "nc_app (sync) is deprecated and will be removed in v0.31.0. Use anc_app instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    nextcloud_app = NextcloudApp(**__nc_app(request))
    __request_sign_check_if_needed(request, nextcloud_app)
    return nextcloud_app


def anc_app(request: HTTPConnection) -> AsyncNextcloudApp:
    """Async Authentication handler for requests from Nextcloud to the application."""
    nextcloud_app = AsyncNextcloudApp(**__nc_app(request))
    __request_sign_check_if_needed(request, nextcloud_app)
    return nextcloud_app


def talk_bot_msg(request: Request) -> TalkBotMessage:
    """Authentication handler for bot requests from Nextcloud Talk to the application."""
    warnings.warn(
        "talk_bot_msg (sync) is deprecated and will be removed in v0.31.0. Use atalk_bot_msg instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    return TalkBotMessage(json.loads(asyncio.run(request.body())))


async def atalk_bot_msg(request: Request) -> TalkBotMessage:
    """Async Authentication handler for bot requests from Nextcloud Talk to the application."""
    return TalkBotMessage(json.loads(await request.body()))


def set_handlers(
    fast_api_app: FastAPI,
    enabled_handler: typing.Callable[[bool, AsyncNextcloudApp | NextcloudApp], typing.Awaitable[str] | str],
    default_heartbeat: bool = True,
    default_init: bool = True,
    models_to_fetch: dict[str, dict] | None = None,
    map_app_static: bool = True,
    trigger_handler: typing.Callable[[str], typing.Awaitable[None] | None] | None = None,
):
    """Defines handlers for the application.

    :param fast_api_app: FastAPI() call return value.
    :param enabled_handler: ``Required``, callback which will be called for `enabling`/`disabling` app event.
    :param default_heartbeat: Set to ``False`` to disable the default `heartbeat` route handler.
    :param default_init: Set to ``False`` to disable the default `init` route handler.

        .. note:: When this parameter is ``False``, the provision of ``models_to_fetch`` is not allowed.

    :param models_to_fetch: Dictionary describing which models should be downloaded during `init` of the form:
        .. code-block:: python
            {
                "model_url_1": {
                    "save_path": "path_or_filename_to_save_the_model_to",
                    "max_retries": 5,
                },
                "huggingface_model_name_1": {
                    "max_workers": 4,
                    "cache_dir": "path_to_cache_dir",
                    "revision": "revision_to_fetch",
                    ...
                },
                ...
            }


        .. note:: ``huggingface_hub`` package should be present for automatic models fetching.
                  All model options are optional and can be left empty.
                  ``max_retries`` applies to direct links only and covers the statuses hosters use
                  for throttling, e.g. ``429``; set it to ``0`` to fail on the first one.

    :param map_app_static: Should be folders ``js``, ``css``, ``l10n``, ``img`` automatically mounted in FastAPI or not.

        .. note:: First, presence of these directories in the current working dir is checked, then one directory higher.

    :param trigger_handler: callback that is called for task processing `trigger` events with the id of the provider.
    """
    if models_to_fetch is not None and default_init is False:
        raise ValueError("`models_to_fetch` can be defined only with `default_init`=True.")

    if asyncio.iscoroutinefunction(enabled_handler):

        @fast_api_app.put("/enabled")
        async def enabled_callback(enabled: bool, nc: typing.Annotated[AsyncNextcloudApp, Depends(anc_app)]):
            return JSONResponse(content={"error": await enabled_handler(enabled, nc)})

    else:
        warnings.warn(
            "Passing a sync enabled_handler to set_handlers is deprecated and will be removed in v0.31.0. "
            "Use an async enabled_handler instead.",
            DeprecationWarning,
            stacklevel=2,
        )

        @fast_api_app.put("/enabled")
        def enabled_callback(enabled: bool, nc: typing.Annotated[NextcloudApp, Depends(nc_app)]):
            return JSONResponse(content={"error": enabled_handler(enabled, nc)})

    if default_heartbeat:

        @fast_api_app.get("/heartbeat")
        async def heartbeat_callback():
            return JSONResponse(content={"status": "ok"})

    if default_init:

        @fast_api_app.post("/init")
        async def init_callback(
            b_tasks: BackgroundTasks, nc: typing.Annotated[NextcloudApp, Depends(_nc_app_internal)]
        ):
            b_tasks.add_task(fetch_models_task, nc, models_to_fetch if models_to_fetch else {}, 0)
            return JSONResponse(content={})

    if map_app_static:
        __map_app_static_folders(fast_api_app)

    if trigger_handler:
        if asyncio.iscoroutinefunction(trigger_handler):

            @fast_api_app.post("/trigger")
            async def trigger_callback(providerId: str):  # pylint: disable=invalid-name
                await trigger_handler(providerId)
                return JSONResponse(content={})

        else:
            warnings.warn(
                "Passing a sync trigger_handler to set_handlers is deprecated and will be removed in v0.31.0. "
                "Use an async trigger_handler instead.",
                DeprecationWarning,
                stacklevel=2,
            )

            @fast_api_app.post("/trigger")
            def trigger_callback(providerId: str):  # pylint: disable=invalid-name
                trigger_handler(providerId)
                return JSONResponse(content={})


def __map_app_static_folders(fast_api_app: FastAPI):
    """Function to mount all necessary static folders to FastAPI."""
    for mnt_dir in ("js", "l10n", "css", "img"):
        mnt_dir_path = os.path.join(os.getcwd(), mnt_dir)
        if not os.path.exists(mnt_dir_path):
            mnt_dir_path = os.path.join(os.path.dirname(os.getcwd()), mnt_dir)
        if os.path.exists(mnt_dir_path):
            fast_api_app.mount(f"/{mnt_dir}", staticfiles.StaticFiles(directory=mnt_dir_path), name=mnt_dir)


def fetch_models_task(nc: NextcloudApp, models: dict[str, dict], progress_init_start_value: int) -> None:
    """Use for cases when you want to define custom `/init` but still need to easy download models.

    :param nc: NextcloudApp instance.
    :param models: Dictionary describing which models should be downloaded of the form:
        .. code-block:: python
            {
                "model_url_1": {
                    "save_path": "path_or_filename_to_save_the_model_to",
                    "max_retries": 5,
                },
                "huggingface_model_name_1": {
                    "max_workers": 4,
                    "cache_dir": "path_to_cache_dir",
                    "revision": "revision_to_fetch",
                    ...
                },
                ...
            }

        .. note:: ``huggingface_hub`` package should be present for automatic models fetching.
                  All model options are optional and can be left empty.
                  ``max_retries`` applies to direct links only and covers the statuses hosters use
                  for throttling, e.g. ``429``; set it to ``0`` to fail on the first one.

    :param progress_init_start_value: Integer value defining from which percent the progress should start.

    :raises ModelFetchError: in case of a model download error.
    :raises NextcloudException: in case of a network error reaching the Nextcloud server.
    """
    if models:
        current_progress = progress_init_start_value
        percent_for_each = min(int((100 - progress_init_start_value) / len(models)), 99)
        for model in models:
            try:
                if model.startswith(("http://", "https://")):
                    models[model]["path"] = __fetch_model_as_file(
                        current_progress, percent_for_each, nc, model, models[model]
                    )
                else:
                    models[model]["path"] = __fetch_model_as_snapshot(
                        current_progress, percent_for_each, nc, model, models[model]
                    )
                current_progress += percent_for_each
            except BaseException as e:  # noqa pylint: disable=broad-exception-caught
                nc.set_init_status(current_progress, f"Downloading of '{model}' failed: {e}: {format_exc()}")
                raise ModelFetchError(f"Downloading of '{model}' failed.") from e
    nc.set_init_status(100)


def __retry_delay(response, attempt: int) -> float:
    """Seconds to wait before the next attempt, following ``Retry-After`` when the server sends a usable one."""
    retry_after = str(response.headers.get("Retry-After", "")).strip()
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(retry_after) - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError):
                delay = -1.0
        if delay >= 0:
            return min(delay, MODEL_FETCH_MAX_DELAY)
    return min(2.0**attempt, MODEL_FETCH_MAX_DELAY)


def __request_model_file(model_path: str, nc: NextcloudApp, max_retries: int):
    """Requests the model, retrying the statuses hosters use to throttle. Returns the last response either way."""
    response = niquests.get(model_path, stream=True)
    for attempt in range(max_retries):
        if response.ok or response.status_code not in MODEL_FETCH_RETRY_STATUSES:
            return response
        delay = __retry_delay(response, attempt)
        # the body of a throttled answer is never read, so the connection has to be released by hand;
        # only transport errors are ignored here, a wrong call should still surface
        with contextlib.suppress(OSError):
            response.close()
        nc.log(
            LogLvl.WARNING,
            f"Downloading of '{model_path}' returned {response.status_code},"
            f" retrying in {delay:.0f}s ({attempt + 1}/{max_retries}).",
        )
        time.sleep(delay)
        response = niquests.get(model_path, stream=True)
    return response


def __already_downloaded(result_path: str, linked_etag: str, total_size: int) -> bool:
    """Whether the file on disk is the one the server offers, so downloading it again can be skipped."""
    try:
        existing_size = os.path.getsize(result_path)
    except OSError:
        return False
    if not linked_etag or not total_size or total_size != existing_size:
        return False
    sha256_hash = hashlib.sha256()
    with builtins.open(result_path, "rb") as file:
        for byte_block in iter(lambda: file.read(4096), b""):
            sha256_hash.update(byte_block)
    return f'"{sha256_hash.hexdigest()}"' == linked_etag


def __fetch_model_as_file(
    current_progress: int, progress_for_task: int, nc: NextcloudApp, model_path: str, download_options: dict
) -> str:
    result_path = download_options.pop("save_path", urlparse(model_path).path.split("/")[-1])
    max_retries = int(download_options.pop("max_retries", MODEL_FETCH_RETRIES))
    tmp_path = result_path + ".tmp"
    try:
        with (
            FileLock(result_path + ".lock", timeout=7200),
            __request_model_file(model_path, nc, max_retries) as response,
        ):
            if not response.ok:
                raise ModelFetchError(
                    f"Downloading of '{model_path}' failed, returned ({response.status_code}) {response.text}"
                )
            downloaded_size = 0
            linked_etag = ""
            for redirect_resp in response.history:
                linked_etag = redirect_resp.headers.get("X-Linked-ETag", "")
                if linked_etag:
                    break
            if not linked_etag:
                linked_etag = response.headers.get("X-Linked-ETag", response.headers.get("ETag", ""))
            total_size = int(response.headers.get("Content-Length", 0))
            if __already_downloaded(result_path, linked_etag, total_size):
                nc.set_init_status(min(current_progress + progress_for_task, 99))
                return result_path

            try:
                with builtins.open(tmp_path, "wb") as file:
                    last_progress = current_progress
                    for chunk in response.iter_raw(-1):
                        downloaded_size += file.write(chunk)
                        if total_size:
                            new_progress = min(
                                current_progress + int(progress_for_task * downloaded_size / total_size), 99
                            )
                            if new_progress != last_progress:
                                nc.set_init_status(new_progress)
                                last_progress = new_progress
                os.replace(tmp_path, result_path)
            except BaseException:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
    except FileLockTimeout as exc:
        raise ModelFetchError(
            f"Timed out waiting for lock on '{result_path}' after 7200s — another process may be stuck downloading"
        ) from exc

    return result_path


def __fetch_model_as_snapshot(
    current_progress: int, progress_for_task, nc: NextcloudApp, model_name: str, download_options: dict
) -> str:
    from huggingface_hub import snapshot_download  # noqa isort:skip pylint: disable=C0415 disable=E0401
    from tqdm import tqdm  # noqa isort:skip pylint: disable=C0415 disable=E0401

    class TqdmProgress(tqdm):
        def __init__(self, *args, **kwargs):
            # huggingface may provide a name, but tqdm rejects a "name"
            # argument, so it needs to be removed
            kwargs.pop("name", None)
            super().__init__(*args, **kwargs)

        def display(self, msg=None, pos=None):
            if self.total:
                nc.set_init_status(min(current_progress + int(progress_for_task * self.n / self.total), 99))
            return super().display(msg, pos)

    workers = download_options.pop("max_workers", 2)
    cache = download_options.pop("cache_dir", persistent_storage())
    return snapshot_download(
        model_name, tqdm_class=TqdmProgress, **download_options, max_workers=workers, cache_dir=cache
    )


def __nc_app(request: HTTPConnection) -> dict:
    user = get_username_secret_from_headers(
        {"AUTHORIZATION-APP-API": request.headers.get("AUTHORIZATION-APP-API", "")}
    )[0]
    request_id = request.headers.get("AA-REQUEST-ID", None)
    return {"user": user, "headers": {"AA-REQUEST-ID": request_id} if request_id else {}}


def __request_sign_check_if_needed(request: HTTPConnection, nextcloud_app: NextcloudApp | AsyncNextcloudApp) -> None:
    if not [i for i in getattr(request.app, "user_middleware", []) if i.cls == AppAPIAuthMiddleware]:
        _request_sign_check(request, nextcloud_app)


def _request_sign_check(request: HTTPConnection, nextcloud_app: NextcloudApp | AsyncNextcloudApp) -> str:
    try:
        return nextcloud_app._session.sign_check(request)  # noqa pylint: disable=protected-access
    except ValueError as e:
        LOGGER.warning("%s", e)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED) from None


class AppAPIAuthMiddleware:
    """Pure ASGI AppAPIAuth Middleware.

    Requests that fail the authentication are written to the admin audit log of Nextcloud
    as ``<app_id>.app_api_auth.failed``, with Nextcloud 36 or newer, at most one entry per reason a minute
    in each process, so that unauthenticated requests cannot fill the audit log. Each entry carries in
    ``suppressed`` the number of failures with the same reason that are not in the log since the previous one.
    """

    _disable_for: list[str]
    _last_audit: dict[str, float]
    _suppressed: dict[str, int]
    _audit_paused_until: float

    def __init__(
        self,
        app: ASGIApp,
        disable_for: list[str] | None = None,
    ) -> None:
        self.app = app
        disable_for = [] if disable_for is None else [i.lstrip("/") for i in disable_for]
        self._disable_for = [i for i in disable_for if i != "heartbeat"] + ["heartbeat"]
        self._last_audit = {}
        self._suppressed = {}
        self._audit_paused_until = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Method that will be called by Starlette for each event."""
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        conn = HTTPConnection(scope)
        url_path = conn.url.path.lstrip("/")
        if not any(fnmatch.fnmatch(url_path, i) for i in self._disable_for):
            try:
                scope["username"] = AsyncNextcloudApp()._session.sign_check(  # noqa pylint: disable=protected-access
                    conn
                )
                # Nextcloud signs with the secret it accepts, and does so when it enables this ExApp
                self._audit_paused_until = 0.0
            except AppAPIAuthError as e:
                LOGGER.warning("%s", e)
                # Counted first and taken off once it is in the audit log, so that no error can lose it
                self._suppressed[e.reason] = self._suppressed.get(e.reason, 0) + 1
                audit = None
                now = time.monotonic()
                if (
                    now >= self._audit_paused_until
                    and now - self._last_audit.get(e.reason, -AUDIT_THROTTLE_SECONDS) >= AUDIT_THROTTLE_SECONDS
                ):
                    self._last_audit[e.reason] = now
                    # Runs beside the 401, so that neither Nextcloud nor the client can hold back the other
                    audit = asyncio.create_task(self._audit(conn, e))
                try:
                    response = self._on_error(status.HTTP_401_UNAUTHORIZED, "Unauthorized")
                    await response(scope, receive, send)
                finally:
                    if audit:
                        await audit
                return

        await self.app(scope, receive, send)

    async def _audit(self, conn: HTTPConnection, error: AppAPIAuthError) -> None:
        count = self._suppressed[error.reason]
        try:
            pause = not await _audit_auth_failure(conn, error, count - 1)
            if not pause:
                self._suppressed[error.reason] -= count
        except Exception as e:  # noqa pylint: disable=broad-exception-caught
            LOGGER.warning("Failed to write to the audit log: %s %s", type(e).__name__, e)
            pause = getattr(e, "status_code", None) == status.HTTP_401_UNAUTHORIZED
        if pause:
            self._audit_paused_until = time.monotonic() + AUDIT_REJECTED_PAUSE_SECONDS

    @staticmethod
    def _on_error(status_code: int = 400, content: str = "") -> PlainTextResponse:
        return PlainTextResponse(content, status_code=status_code)


async def _audit_auth_failure(conn: HTTPConnection, error: AppAPIAuthError, suppressed: int) -> bool:
    """Returns False if Nextcloud is older than 36, which has no audit log endpoint."""
    nc = AsyncNextcloudApp()
    async with asyncio.timeout(AUDIT_TIMEOUT_SECONDS):
        if (await nc.srv_version)["major"] < 36:
            return False
        await nc.audit_log(
            f"{nc.app_cfg.app_name}.app_api_auth.failed",
            "Failed AppAPI authentication of a request: {reason}",
            {
                "reason": error.reason,
                # Sent by the unauthenticated client, so cut to a sane length
                "userId": error.user_id[:AUDIT_VALUE_MAX_LENGTH],
                "remoteAddress": conn.client.host[:AUDIT_VALUE_MAX_LENGTH] if conn.client else "",
                "path": conn.url.path[:AUDIT_VALUE_MAX_LENGTH],
                # Failures with this reason skipped by the throttle since the previous entry
                "suppressed": suppressed,
            },
        )
    return True
