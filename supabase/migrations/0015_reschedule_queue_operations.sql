-- ============================================================
-- SocialPulse AI
-- Migration 0015: Reschedule and Drop Queue Operations
--
-- Rescheduling preserves existing approval.
-- Dropping uses the existing atomic draft transition RPC.
-- Every successful operation is audited.
-- ============================================================

BEGIN;

-- ------------------------------------------------------------
-- 1. Reschedule an existing scheduled post
-- ------------------------------------------------------------

CREATE OR REPLACE FUNCTION public.reschedule_schedule(
    p_workspace_id uuid,
    p_schedule_id uuid,
    p_scheduled_at timestamptz,
    p_actor_id uuid
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $function$
DECLARE
    v_schedule RECORD;
    v_draft RECORD;
    v_role text;
    v_old_time timestamptz;
BEGIN
    IF p_scheduled_at IS NULL OR p_scheduled_at <= now() THEN
        RAISE EXCEPTION 'New scheduled time must be in the future'
            USING ERRCODE = 'P0001';
    END IF;

    SELECT role INTO v_role
    FROM public.workspace_members
    WHERE workspace_id = p_workspace_id
      AND user_id = p_actor_id;

    IF NOT FOUND OR v_role NOT IN ('owner', 'admin') THEN
        RAISE EXCEPTION 'Insufficient permission to reschedule'
            USING ERRCODE = '42501';
    END IF;

    -- Lock draft first, matching the existing lifecycle RPC.
    SELECT d.id, d.status
    INTO v_draft
    FROM public.drafts d
    JOIN public.schedules s
      ON s.draft_id = d.id
     AND s.workspace_id = d.workspace_id
    WHERE s.id = p_schedule_id
      AND s.workspace_id = p_workspace_id
    FOR UPDATE OF d;

    IF v_draft.status <> 'scheduled' THEN
        RAISE EXCEPTION 'Only scheduled drafts can be rescheduled'
            USING ERRCODE = 'P0001';
    END IF;

    SELECT id, draft_id, scheduled_at, published_at
    INTO v_schedule
    FROM public.schedules
    WHERE id = p_schedule_id
    AND workspace_id = p_workspace_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Schedule not found'
            USING ERRCODE = 'P0002';
    END IF;

    IF v_schedule.published_at IS NOT NULL THEN
        RAISE EXCEPTION 'Published schedules cannot be rescheduled'
            USING ERRCODE = 'P0001';
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Schedule not found'
            USING ERRCODE = 'P0002';
    END IF;

    v_old_time := v_schedule.scheduled_at;

    UPDATE public.schedules
    SET scheduled_at = p_scheduled_at
    WHERE id = p_schedule_id
      AND workspace_id = p_workspace_id;

    INSERT INTO public.audit_logs (
        workspace_id,
        actor_id,
        action,
        entity_type,
        entity_id,
        details
    )
    VALUES (
        p_workspace_id,
        p_actor_id,
        'schedule.rescheduled',
        'schedule',
        p_schedule_id,
        jsonb_build_object(
            'draft_id', v_schedule.draft_id,
            'previous_scheduled_at', v_old_time,
            'new_scheduled_at', p_scheduled_at,
            'approval_preserved', true
        )
    );

    RETURN jsonb_build_object(
        'schedule_id', p_schedule_id,
        'draft_id', v_schedule.draft_id,
        'workspace_id', p_workspace_id,
        'previous_scheduled_at', v_old_time,
        'scheduled_at', p_scheduled_at,
        'draft_status', v_draft.status
    );
END;
$function$;


-- ------------------------------------------------------------
-- 2. Drop a scheduled post
-- ------------------------------------------------------------

CREATE OR REPLACE FUNCTION public.drop_scheduled_post(
    p_workspace_id uuid,
    p_schedule_id uuid,
    p_actor_id uuid,
    p_comment text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $function$
DECLARE
    v_draft_id uuid;
    v_draft_status text;
    v_transition_result jsonb;
BEGIN
    -- Lock the draft first, matching the lifecycle RPC.
    SELECT d.id, d.status
    INTO v_draft_id, v_draft_status
    FROM public.drafts d
    JOIN public.schedules s
        ON s.draft_id = d.id
        AND s.workspace_id = d.workspace_id
    WHERE s.id = p_schedule_id
        AND s.workspace_id = p_workspace_id
        AND s.published_at IS NULL
    FOR UPDATE OF d;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Schedule not found or already published'
            USING ERRCODE = 'P0002';
    END IF;

    IF v_draft_status <> 'scheduled' THEN
        RAISE EXCEPTION 'Only scheduled drafts can be dropped'
            USING ERRCODE = 'P0001';
    END IF;

    -- Reuse the existing lifecycle authorization, transition,
    -- approval handling, and audit behaviour.
    v_transition_result := public.transition_draft_status(
        p_workspace_id,
        v_draft_id,
        'discarded',
        p_actor_id,
        COALESCE(p_comment, 'Scheduled post dropped')
    );

    -- Remove all schedule rows for this now-discarded draft.
    DELETE FROM public.schedules
    WHERE workspace_id = p_workspace_id
      AND draft_id = v_draft_id;

    RETURN jsonb_build_object(
        'draft_id', v_draft_id,
        'workspace_id', p_workspace_id,
        'status', 'discarded',
        'transition', v_transition_result
    );
END;
$function$;


-- ------------------------------------------------------------
-- 3. Restrict execution to the backend service role
-- ------------------------------------------------------------

REVOKE ALL ON FUNCTION public.reschedule_schedule(
    uuid, uuid, timestamptz, uuid
) FROM PUBLIC, anon, authenticated;

REVOKE ALL ON FUNCTION public.drop_scheduled_post(
    uuid, uuid, uuid, text
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.reschedule_schedule(
    uuid, uuid, timestamptz, uuid
) TO service_role;

GRANT EXECUTE ON FUNCTION public.drop_scheduled_post(
    uuid, uuid, uuid, text
) TO service_role;

COMMIT;