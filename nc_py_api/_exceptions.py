"""Exceptions for the Nextcloud API."""

from niquests import AsyncResponse, HTTPError, Response


class NextcloudException(Exception):
    """The base exception for all Nextcloud operation errors."""

    status_code: int
    reason: str
    info: str
    response: AsyncResponse | Response | None

    def __init__(
        self,
        status_code: int = 0,
        reason: str = "",
        info: str = "",
        response: AsyncResponse | Response | None = None,
    ):
        super(BaseException, self).__init__()
        self.status_code = status_code
        self.reason = reason
        self.info = info
        self.response = response

    def __str__(self):
        reason = f" {self.reason}" if self.reason else ""
        info = f" <{self.info}>" if self.info else ""
        return f"[{self.status_code}]{reason}{info}"


class NextcloudExceptionNotModified(NextcloudException):
    """The exception indicates that there is no need to retransmit the requested resources."""

    def __init__(self, reason="Not modified", info: str = "", response: AsyncResponse | Response | None = None):
        super().__init__(304, reason=reason, info=info, response=response)


class NextcloudExceptionNotFound(NextcloudException):
    """The exception that is thrown during operations when the object is not found."""

    def __init__(self, reason="Not found", info: str = "", response: AsyncResponse | Response | None = None):
        super().__init__(404, reason=reason, info=info, response=response)


class NextcloudMissingCapabilities(NextcloudException):
    """The exception that is thrown when required capability for API is missing."""

    def __init__(self, reason="Missing capability", info: str = "", response: AsyncResponse | Response | None = None):
        super().__init__(412, reason=reason, info=info, response=response)


class AppAPIAuthError(ValueError):
    """A request to the ExApp failed the AppAPI authentication."""

    reason: str
    """``missing_headers``, ``wrong_app_id``, ``malformed_header`` or ``invalid_secret``"""
    user_id: str
    """User the request claims to act for, empty when not known"""

    def __init__(self, reason: str, message: str, user_id: str = ""):
        super().__init__(message)
        self.reason = reason
        self.user_id = user_id


def check_error(response: AsyncResponse | Response, info: str = ""):
    """Checks HTTP code from Nextcloud, and raises exception in case of error.

    For the OCS and DAV `code` be code returned by HTTP and not the status from ``ocs_meta``.
    """
    status_code = response.status_code
    if not info:
        info = f"request: {response.request.method} {response.request.url}"
    if 996 <= status_code <= 999:
        if status_code == 996:
            phrase = "Server error"
        elif status_code == 997:
            phrase = "Unauthorised"
        elif status_code == 998:
            phrase = "Not found"
        else:
            phrase = "Unknown error"
        raise NextcloudException(status_code, reason=phrase, info=info, response=response)

    try:
        response.raise_for_status()
    except HTTPError as e:
        raise NextcloudException(status_code, reason=response.reason, info=info, response=response) from e


class ModelFetchError(Exception):
    """Exception raised when model fetching fails."""
