from typing import Any


def classify_database_error(error: Exception) -> dict[str, Any]:
    """
    Classify common PostgreSQL/Supabase database errors.
    """
    message = str(error)
    error_code = getattr(error, "code", None)

    error_types = {
        "23503": (
            "foreign_key_violation",
            "A referenced record does not exist.",
        ),
        "23505": (
            "unique_violation",
            "A record with the same unique value already exists.",
        ),
        "23502": (
            "not_null_violation",
            "A required database field is missing.",
        ),
        "23514": (
            "check_violation",
            "A database check constraint was not satisfied.",
        ),
        "22P02": (
            "invalid_text_representation",
            "A supplied value has an invalid data type or format.",
        ),
    }

    if error_code in error_types:
        error_type, description = error_types[error_code]
    else:
        error_type = "database_error"
        description = "The database operation failed."

    return {
        "type": error_type,
        "description": description,
        "code": error_code,
        "message": message,
    }
