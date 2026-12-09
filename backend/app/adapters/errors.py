"""Errors shared by platform adapters."""


class AdapterError(RuntimeError):
    """An adapter call failed or the platform returned an unusable response."""


class UnsupportedOperationError(AdapterError):
    """The adapter cannot perform this operation with its current authorization."""


class AdapterAuthError(AdapterError):
    """The platform rejected the access token (expired or invalid).

    This is the only error for which refreshing the access token and retrying
    can help. Callers must not attempt a refresh for any other AdapterError.
    """


class AdapterPermissionError(AdapterError):
    """The token is valid but the platform forbids this request.

    A new access token will not fix this, so it is deliberately not a subclass
    of AdapterAuthError. Typical causes are missing scopes or an account or
    project that lacks access.
    """


class AdapterRateLimitError(AdapterError):
    """The platform rate limit or quota was exceeded."""
