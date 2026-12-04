from supabase import Client, create_client

from app.core.config import settings


def get_supabase_client() -> Client:
    """Return the backend Supabase client using server-side settings.

    The service-role key must remain in the backend environment only. Never
    return it from an API endpoint or send it to the frontend.
    """
    supabase_url = settings.supabase_url.strip()
    service_role_key = settings.supabase_service_role_key.strip()

    if not supabase_url or not service_role_key:
        raise RuntimeError(
            "Supabase configuration is missing. Set SUPABASE_URL and "
            "SUPABASE_SERVICE_ROLE_KEY in the backend environment."
        )

    return create_client(supabase_url, service_role_key)
