"""Manual check: save a fake token for one account, then read it back.

Run from the backend/ folder (so .env is found):
    python scripts/try_token_store.py <SOCIAL_ACCOUNT_UUID>

It never prints the token itself.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.token_store import get_tokens_for_adapter, save_tokens

FAKE_ACCESS = "my-fake-access-token"
FAKE_REFRESH = "my-fake-refresh-token"


async def main(account_id: str) -> None:
    await save_tokens(account_id, FAKE_ACCESS, FAKE_REFRESH, None)
    print("saved (encrypted)")
    tokens = await get_tokens_for_adapter(account_id)
    print("access matches:", tokens["access"] == FAKE_ACCESS)
    print("refresh matches:", tokens["refresh"] == FAKE_REFRESH)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python scripts/try_token_store.py <SOCIAL_ACCOUNT_UUID>")
    asyncio.run(main(sys.argv[1]))
