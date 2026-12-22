"""Shared error type for the HTTP/API layer."""


class ApiError(Exception):
    """An error that maps directly onto an HTTP JSON error response."""

    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.headers = dict(headers or {})
