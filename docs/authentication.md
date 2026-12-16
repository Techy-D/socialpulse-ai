# SocialPulse AI — Authentication and Workspace Security

## 1. Overview

SocialPulse AI uses Supabase Authentication to verify user identity and protect backend API endpoints.

The backend implements two separate security checks:

1. Authentication — verifies that the request contains a valid Supabase access token.
2. Workspace authorization — verifies that the authenticated user belongs to the requested workspace.

These checks prevent unauthenticated users and users outside a workspace from accessing protected workspace data.

## 2. Implementation Files

| File | Responsibility |
|---|---|
| `backend/app/core/auth.py` | Authentication and workspace membership verification |
| `backend/app/core/config.py` | Supabase credentials and application configuration |
| `backend/app/db/supabase_client.py` | Creates the backend Supabase client |
| `backend/app/api/v1/router.py` | Registers API endpoints |
| `backend/app/api/v1/supabase.py` | Provides an authenticated Supabase connectivity endpoint |

## 3. Authentication Flow

The `get_current_user` dependency in `backend/app/core/auth.py` handles user authentication.

The authentication process is:

1. The client sends an HTTP request with a Bearer access token.
2. FastAPI extracts the token using `HTTPBearer`.
3. The backend sends a request to the Supabase Auth user endpoint.
4. Supabase validates the token.
5. If valid, the backend receives the authenticated user information.
6. If invalid or expired, the request is rejected.

The authentication request uses:

`GET /auth/v1/user`

The backend sends:
- Supabase anon key in the `apikey` header.
- User access token in the `Authorization` header.

The authenticated user information is then available to protected endpoints through FastAPI dependency injection.

## 4. Workspace Authorization

Authentication alone does not grant access to every workspace.

The project implements workspace membership verification through:

- `verify_workspace_membership()`
- `require_workspace()`

These functions are defined in:

`backend/app/core/auth.py`

### 4.1 Membership verification

The backend checks the `workspace_members` table using both:

- `workspace_id`
- `user_id`

The query selects the user's membership role and limits the result to one matching record.

The check uses the Supabase service-role key because it must perform the membership lookup independently of normal Row Level Security restrictions.

### 4.2 Protected workspace routes

Routes that access workspace-specific data must use the `require_workspace` dependency.

Example:

```python
from typing import Annotated
from uuid import UUID

from fastapi import Depends

from app.core.auth import require_workspace


async def example_endpoint(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
):
    return {"workspace_id": str(workspace_id)}
```

The dependency:
1. Obtains the authenticated user.
2. Checks membership in the requested workspace.
3. Rejects users without membership.
4. Returns the validated workspace UUID when access is authorized.

Every route accessing workspace data must enforce this check.

## 5. Authentication and Authorization Error Responses

The backend distinguishes authentication failures from authorization failures and service availability problems.

| HTTP Status | Condition | Meaning |
|---|---|---|
| 401 | Missing access token | Authentication credentials were not supplied |
| 401 | Invalid or expired token | Supabase rejected the access token |
| 403 | No workspace membership | User is authenticated but not authorized for that workspace |
| 500 | Missing authentication configuration | Required Supabase authentication configuration is unavailable |
| 503 | Supabase authentication unavailable | The backend cannot contact the authentication service |
| 503 | Membership verification unavailable | Workspace access could not be determined |

A membership verification failure is not treated as a missing membership.

This distinction prevents a temporary Supabase outage from being incorrectly interpreted as an authorization denial.

## 6. Supabase Configuration

Configuration is centralized in:

`backend/app/core/config.py`

The following environment variables are used:

| Variable | Purpose |
|---|---|
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_ANON_KEY` | Used for user-token authentication |
| `SUPABASE_SERVICE_ROLE_KEY` | Used for privileged backend database and membership operations |

Other application settings are also managed through the centralized Pydantic settings configuration.

The backend loads environment variables from `.env`.

Never commit `.env` or expose secret credentials in frontend code.

## 7. Supabase Client and Service-Role Security

The backend client is created by:

`backend/app/db/supabase_client.py`

The `get_supabase_client()` function uses:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`

The service-role key is privileged and bypasses normal Row Level Security checks.

Therefore:

1. It must remain exclusively on the backend.
2. It must never be returned in API responses.
3. It must never be exposed to frontend applications.
4. Backend routes must independently verify user authentication and workspace membership before accessing workspace-specific data.
5. Database operations must remain scoped to the authorized workspace.

The service-role key must only be used in trusted server-side operations.

## 8. Supabase Connectivity Endpoint

The project provides an authenticated connection-check endpoint:

`GET /api/v1/supabase/connection`

The endpoint:

1. Requires an authenticated user.
2. Creates the backend Supabase client.
3. Checks database connectivity by querying the `workspaces` table.
4. Returns a connection status without exposing credentials.

Successful response:

```json
{
  "status": "connected",
  "service": "supabase",
  "database": "reachable"
}
```

If the connection fails, the endpoint returns HTTP 503.

## 9. Security Principles

The authentication implementation follows these principles:

1. Validate user identity through Supabase Auth.
2. Separate authentication from workspace authorization.
3. Verify workspace membership before accessing workspace data.
4. Use the service-role key only in trusted backend operations.
5. Never expose privileged credentials to the frontend.
6. Treat membership verification failures as service availability errors.
7. Keep workspace data access scoped to the authorized workspace.

## 10. Current Limitations and Considerations

- The implementation verifies workspace membership, but does not itself implement a complete role-based permission system for owners, administrators, and members.
- The service-role key bypasses RLS, so application-level workspace checks are essential.
- RLS policy configuration must be reviewed separately with the database owner.
- Authentication and membership verification depend on Supabase availability.

## 11. Summary

The authentication and workspace security implementation provides a two-stage access-control mechanism.

Supabase Auth verifies the user's identity, while workspace membership verification determines whether the user can access a particular workspace.

This separation provides the foundation for secure multi-workspace access throughout SocialPulse AI.
