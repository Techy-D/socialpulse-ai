import io
import logging

import pytest

from app.core import log_redaction
from app.core.log_redaction import REDACTED, install_log_redaction, redact

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
GOOGLE_KEY = "AIza" + "A" * 35


@pytest.fixture
def capture():
    install_log_redaction()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter("%(message)s %(access_token)s", defaults={"access_token": ""})
    )
    logger = logging.getLogger("redaction-test")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield logger, stream
    logger.removeHandler(handler)


@pytest.mark.parametrize(
    "text,secret",
    [
        ("Authorization: Bearer abcdefgh12345678", "abcdefgh12345678"),
        (f"token is {JWT}", JWT),
        (f"GET https://x.test/search?q=a&key={GOOGLE_KEY}", GOOGLE_KEY),
        ("GET /api/v1/youtube/oauth/callback?code=4/abc123&state=xyz789", "4/abc123"),
        ('{"refresh_token": "1//plainvalue"}', "1//plainvalue"),
        ("client_secret=hunter2hunter2", "hunter2hunter2"),
        ("broker rediss://default:s3cretpw@host:6379/0", "s3cretpw"),
    ],
)
def test_redact_masks_secret(text, secret):
    cleaned = redact(text)
    assert secret not in cleaned
    assert REDACTED in cleaned
    assert redact(cleaned) == cleaned


def test_redact_keeps_harmless_text():
    text = "completion_tokens=12 total_tokens: 40 code 42501 /posts?limit=5"
    assert redact(text) == text


def test_configured_secret_is_masked(monkeypatch):
    monkeypatch.setattr(log_redaction.settings, "resend_api_key", "opaque-value-123")
    assert "opaque-value-123" not in redact("failed with opaque-value-123")


def test_message_args_and_extra_are_redacted(capture):
    logger, stream = capture
    logger.info(
        "token=%s url %s",
        "rawsecretvalue",
        f"https://x.test/?key={GOOGLE_KEY}",
        extra={"access_token": "rawsecretvalue2"},
    )
    output = stream.getvalue()
    assert "rawsecretvalue" not in output
    assert GOOGLE_KEY not in output


def test_traceback_is_redacted(capture):
    logger, stream = capture
    try:
        raise RuntimeError(f"request failed for Bearer {JWT}")
    except RuntimeError:
        logger.exception("boom")
    assert JWT not in stream.getvalue()
    assert "RuntimeError" in stream.getvalue()


def test_access_log_argument_shape_is_preserved():
    install_log_redaction()
    args = ("127.0.0.1:1", "GET", "/cb?code=abc123&state=zz", "1.1", 200)
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access", logging.INFO, "f", 1, '%s - "%s %s HTTP/%s" %d', args, None
    )
    assert len(record.args) == 5
    assert record.args[4] == 200
    assert "abc123" not in record.getMessage()
