import os

from supabase import Client, create_client


def get_supabase_client() -> Client:
    """
    Create a Supabase client using environment variables.
    Credentials are required only when this function is called.
    """
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

    if not supabase_url or not supabase_key:
        raise RuntimeError(
            "Supabase credentials are missing. " "Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )

    return create_client(supabase_url, supabase_key)
