import logging
import re
import traceback

from app.core.config import settings

REDACTED = "[REDACTED]"

_SECRET_SETTINGS = (
    "supabase_anon_key",
    "supabase_service_role_key",
    "token_encryption_key",
    "google_oauth_client_secret",
    "youtube_api_key",
    "resend_api_key",
    "gemini_api_key",
    "groq_api_key",
    "openrouter_api_key",
    "hf_api_token",
    "azure_openai_api_key",
)

_SENSITIVE_NAMES = (
    "access_token|refresh_token|id_token|client_secret|code_verifier|api_key|apikey|"
    "authorization|password|token"
)

_PATTERNS = (
    # Authorization header values.
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    # JWTs (Supabase user and service tokens).
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), REDACTED),
    # Well-known key and token prefixes.
    (
        re.compile(
            r"\b(?:AIza[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z_-]+|gsk_[0-9A-Za-z]{16,}|"
            r"sk-[0-9A-Za-z_-]{16,}|hf_[0-9A-Za-z]{16,}|re_[0-9A-Za-z_]{16,})"
        ),
        REDACTED,
    ),
    # Query-string values that are only sensitive inside a URL.
    (re.compile(r"(?i)([?&](?:key|code|state)=)[^&\s\"']+"), rf"\1{REDACTED}"),
    # name=value, name: value and "name": "value".
    (
        re.compile(
            rf"(?i)(\b(?:{_SENSITIVE_NAMES})\b[\"']?\s*[=:]\s*[\"']?)"
            r"(?!Bearer\b|\[REDACTED\]|%)[^\s&,\"'}]+"
        ),
        rf"\1{REDACTED}",
    ),
    # Passwords inside connection URLs, such as rediss://user:password@host.
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]*:)[^@\s/]+@"), rf"\1{REDACTED}@"),
)

_SENSITIVE_KEY = re.compile(rf"(?i)^(?:{_SENSITIVE_NAMES})$")

_STANDARD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}


def redact(text: str) -> str:
    """Return ``text`` with secrets replaced. Safe to apply more than once."""
    for name in _SECRET_SETTINGS:
        value = getattr(settings, name, "")
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _clean(value, depth: int = 0):
    """Redact a log argument, keeping its type unless something had to change."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth < 4:
        if isinstance(value, dict):
            return {
                key: REDACTED
                if isinstance(key, str) and _SENSITIVE_KEY.match(key)
                else _clean(item, depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            items = [_clean(item, depth + 1) for item in value]
            return tuple(items) if isinstance(value, tuple) else items
    text = str(value)
    cleaned = redact(text)
    return value if cleaned == text else cleaned


def _redact_record(record: logging.LogRecord) -> None:
    # Arguments first: some formatters (uvicorn access) unpack record.args.
    if record.args:
        record.args = _clean(record.args)

    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a broken format string must not leak its arguments
        message = f"{record.msg} {record.args}"
        record.args = ()
        record.msg = message

    cleaned = redact(message)
    if cleaned != message:
        record.msg = cleaned
        record.args = ()

    if record.exc_info:
        record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip())
        record.exc_info = None
    elif record.exc_text:
        record.exc_text = redact(record.exc_text)

    if record.stack_info:
        record.stack_info = redact(record.stack_info)

    for key in set(record.__dict__) - _STANDARD_ATTRS:
        value = record.__dict__[key]
        record.__dict__[key] = REDACTED if _SENSITIVE_KEY.match(key) else _clean(value)


def install_log_redaction() -> None:
    """Redact all records from all loggers. Calling it again does nothing.

    ``Logger.makeRecord`` is wrapped (not a filter) so that handlers added later,
    by uvicorn or Celery, and ``extra=`` fields are covered too.
    """
    original = logging.Logger.makeRecord
    if getattr(original, "_redacts", False):
        return

    def make_record(self, *args, **kwargs):
        record = original(self, *args, **kwargs)
        _redact_record(record)
        return record

    make_record._redacts = True
    logging.Logger.makeRecord = make_record
