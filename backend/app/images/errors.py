"""Errors raised while generating an image. ``message`` is safe to show to a user."""

from __future__ import annotations


class ImageGenerationError(Exception):
    """Generation failed.

    code        stable machine-readable reason (see the contract in docs/contracts/agents.md)
    retryable   the same provider may succeed if called again
    retry_after seconds the provider asked us to wait, if it said so
    attempts    what was tried (filled in when every provider failed)
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
        attempts: tuple = (),
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after
        self.attempts = attempts
