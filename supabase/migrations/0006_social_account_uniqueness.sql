BEGIN;

CREATE UNIQUE INDEX IF NOT EXISTS
    social_accounts_workspace_platform_account_uidx
ON public.social_accounts (
    workspace_id,
    platform,
    platform_account_id
);

COMMIT;
