from typing import Any


def classify_database_error(error: Exception) -> dict[str, Any]:
    """Convert common Postgres/Supabase errors into safe, actionable categories."""
    code = getattr(error, "code", None)
    if code is None and getattr(error, "json", None):
        try:
            payload = error.json()
            if isinstance(payload, dict):
                code = payload.get("code")
        except (ValueError, TypeError, AttributeError):
            code = None

    known = {
        "23503": ("foreign_key_violation", "A referenced parent record does not exist."),
        "23505": ("unique_violation", "A record with the same unique value already exists."),
        "23502": ("not_null_violation", "A required database field is missing."),
        "23514": ("check_violation", "A database check constraint was not satisfied."),
        "22P02": ("invalid_text_representation", "A supplied value has an invalid type or format."),
        "42501": (
            "permission_denied",
            "The database role does not have permission for this operation.",
        ),
    }
    error_type, description = known.get(
        str(code),
        ("database_error", "The database operation failed; inspect the local error details."),
    )
    return {
        "type": error_type,
        "description": description,
        "code": code,
        "message": str(error),
    }
