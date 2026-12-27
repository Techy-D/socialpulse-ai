-- 0027: only workspace owners and admins can read audit logs directly.
-- Matches GET /api/v1/workspaces/{workspace_id}/audit-logs.
begin;

drop policy if exists audit_member_select on public.audit_logs;
drop policy if exists audit_admin_select on public.audit_logs;

create policy audit_admin_select on public.audit_logs
  for select to authenticated using (
    exists (
      select 1 from public.workspace_members m
      where m.workspace_id = audit_logs.workspace_id
        and m.user_id = auth.uid()
        and m.role in ('owner', 'admin')
    )
  );

commit;
