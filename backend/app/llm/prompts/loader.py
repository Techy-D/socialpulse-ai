
from pathlib import Path

PROMPT_DIR = Path(__file__).parent


def load_prompt(
    name: str,
    *,
    version: str = "v1",
    **variables: str,
) -> str:
    """Load a versioned prompt template and replace its variables."""

    prompt_path = PROMPT_DIR / version / f"{name}.txt"

    if not prompt_path.is_file():
        raise FileNotFoundError(f"Prompt template not found: {prompt_path}")

    template = prompt_path.read_text(encoding="utf-8")

    try:
        return template.format(**variables)
    except KeyError as exc:
        raise ValueError(
            f"Missing prompt variable: {exc.args[0]}"
        ) from exc


def build_prompt_messages(
    name: str,
    user_message: str,
    *,
    version: str = "v1",
    **variables: str,
) -> list[dict[str, str]]:
    """Build standard chat messages using a versioned system prompt."""

    system_prompt = load_prompt(
        name,
        version=version,
        **variables,
    )

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
