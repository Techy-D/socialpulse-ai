
BEGIN;

-- 1. Give new pending approvals a default 24-hour deadline.
-- Existing explicit deadlines are preserved.
CREATE OR REPLACE FUNCTION public.set_approval_deadline()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.decision = 'pending' AND NEW.deadline_at IS NULL THEN
        NEW.deadline_at := now() + interval '24 hours';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS approvals_set_deadline
ON public.approvals;

CREATE TRIGGER approvals_set_deadline
BEFORE INSERT ON public.approvals
FOR EACH ROW
EXECUTE FUNCTION public.set_approval_deadline();


-- 2. Add a stable key to prevent duplicate expiry notifications.
ALTER TABLE public.notifications
ADD COLUMN IF NOT EXISTS dedupe_key text;

CREATE UNIQUE INDEX IF NOT EXISTS notifications_dedupe_key_unique
ON public.notifications (dedupe_key)
WHERE dedupe_key IS NOT NULL;


-- 3. Index overdue pending approvals.
CREATE INDEX IF NOT EXISTS approvals_pending_deadline_idx
ON public.approvals (deadline_at)
WHERE decision = 'pending' AND deadline_at IS NOT NULL;


-- 4. Atomically expire overdue approvals and create one notification.
CREATE OR REPLACE FUNCTION public.expire_overdue_approvals(
    p_limit integer DEFAULT 100
)
RETURNS TABLE (
    notification_id uuid,
    workspace_id uuid,
    user_id uuid,
    draft_id uuid,
    title text,
    body text,
    actions jsonb
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_candidate record;
    v_draft record;
    v_approval record;
    v_notification_id uuid;
    v_count integer := 0;
BEGIN
    IF p_limit < 1 OR p_limit > 500 THEN
        RAISE EXCEPTION 'p_limit must be between 1 and 500';
    END IF;

    FOR v_candidate IN
        SELECT a.id, a.draft_id, a.workspace_id
        FROM public.approvals a
        WHERE a.decision = 'pending'
          AND a.deadline_at IS NOT NULL
          AND a.deadline_at <= now()
        ORDER BY a.deadline_at ASC
        LIMIT p_limit
    LOOP
        EXIT WHEN v_count >= p_limit;

        -- Lock the draft first, matching transition_draft_status.
        SELECT d.id, d.workspace_id, d.status
        INTO v_draft
        FROM public.drafts d
        WHERE d.id = v_candidate.draft_id
          AND d.workspace_id = v_candidate.workspace_id
        FOR UPDATE;

        IF NOT FOUND OR v_draft.status <> 'awaiting_approval' THEN
            CONTINUE;
        END IF;

        -- Lock and re-check the approval after obtaining the draft lock.
        SELECT a.*
        INTO v_approval
        FROM public.approvals a
        WHERE a.id = v_candidate.id
          AND a.draft_id = v_candidate.draft_id
          AND a.workspace_id = v_candidate.workspace_id
        FOR UPDATE;

        IF NOT FOUND
           OR v_approval.decision <> 'pending'
           OR v_approval.deadline_at IS NULL
           OR v_approval.deadline_at > now()
           OR v_approval.requested_by IS NULL THEN
            CONTINUE;
        END IF;

        UPDATE public.approvals
        SET decision = 'expired',
            decided_at = now(),
            comment = 'Approval deadline expired'
        WHERE id = v_approval.id
          AND decision = 'pending';

        IF NOT FOUND THEN
            CONTINUE;
        END IF;

        INSERT INTO public.notifications (
            workspace_id,
            user_id,
            type,
            title,
            body,
            actions,
            entity_type,
            entity_id,
            dedupe_key
        )
        VALUES (
            v_approval.workspace_id,
            v_approval.requested_by,
            'approval_expired',
            'Approval request expired',
            'The approval deadline passed. You can reschedule the draft or discard it.',
            jsonb_build_array(
                jsonb_build_object(
                    'label', 'Reschedule',
                    'to_status', 'rescheduled',
                    'draft_id', v_approval.draft_id
                ),
                jsonb_build_object(
                    'label', 'Discard',
                    'to_status', 'discarded',
                    'draft_id', v_approval.draft_id
                )
            ),
            'draft',
            v_approval.draft_id,
            'approval-expired:' || v_approval.id::text
        )
        ON CONFLICT (dedupe_key)
        WHERE dedupe_key IS NOT NULL
        DO NOTHING
        RETURNING id INTO v_notification_id;

        IF v_notification_id IS NOT NULL THEN
            notification_id := v_notification_id;
            workspace_id := v_approval.workspace_id;
            user_id := v_approval.requested_by;
            draft_id := v_approval.draft_id;
            title := 'Approval request expired';
            body := 'The approval deadline passed. You can reschedule the draft or discard it.';
            actions := jsonb_build_array(
                jsonb_build_object(
                    'label', 'Reschedule',
                    'to_status', 'rescheduled',
                    'draft_id', v_approval.draft_id
                ),
                jsonb_build_object(
                    'label', 'Discard',
                    'to_status', 'discarded',
                    'draft_id', v_approval.draft_id
                )
            );

            RETURN NEXT;
        END IF;

        v_count := v_count + 1;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION public.expire_overdue_approvals(integer)
FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.expire_overdue_approvals(integer)
TO service_role;

COMMIT;
