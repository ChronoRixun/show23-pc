# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""The one exception type that becomes an HTTP error response."""

from __future__ import annotations


class ApiError(Exception):
    """A refusal with an HTTP status and a machine-readable code.

    ``code`` is a stable lower-case identifier a launcher can switch on;
    ``message`` is a short English sentence for logs and developers.  Extra
    keyword arguments (for example ``field="build"``) are copied into the
    error object of the response.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        **extra: object,
    ) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.extra = extra

    def body(self) -> dict[str, object]:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}
