class LLMTokenLimitError(Exception):
    """Base class for failures caused by the per-request completion-token limit.

    Attributes hold only counts and identifiers, never prompts or generated content.
    """

    def __init__(
        self,
        message: str,
        *,
        task: str,
        limit: int,
        provider: str,
        model: str,
        completion_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.task = task
        self.limit = limit
        self.provider = provider
        self.model = model
        self.completion_tokens = completion_tokens


class TokenBudgetExceededError(LLMTokenLimitError):
    """The provider reported more completion tokens than the configured limit."""

    def __init__(
        self,
        *,
        task: str,
        limit: int,
        completion_tokens: int,
        provider: str,
        model: str,
    ) -> None:
        super().__init__(
            f"Completion token budget exceeded for task '{task}': "
            f"{completion_tokens} used, limit is {limit}",
            task=task,
            limit=limit,
            provider=provider,
            model=model,
            completion_tokens=completion_tokens,
        )


class OutputTruncatedError(LLMTokenLimitError):
    """Generation stopped because it reached the completion-token limit.

    The output is incomplete and must not be used. ``completion_tokens`` is
    ``None`` when the provider reported no usage.
    """

    def __init__(
        self,
        *,
        task: str,
        limit: int,
        provider: str,
        model: str,
        completion_tokens: int | None = None,
    ) -> None:
        super().__init__(
            f"Generation for task '{task}' stopped at the completion token limit "
            f"({limit}); the output is incomplete",
            task=task,
            limit=limit,
            provider=provider,
            model=model,
            completion_tokens=completion_tokens,
        )
