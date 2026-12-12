
-- ============================================================
-- SocialPulse AI
-- Migration 0010: Approval State Machine
--
-- Extends the existing drafts lifecycle.
-- Reuses approvals and audit_logs.
-- Every successful transition is atomic and audited.
-- ============================================================

BEGIN;

-- ------------------------------------------------------------
-- 1. Migrate the legacy review status
-- ------------------------------------------------------------

ALTER TABLE public.drafts
    DROP CONSTRAINT IF EXISTS drafts_status_check;

UPDATE public.drafts
SET status = 'awaiting_approval',
    updated_at = now()
WHERE status = 'review';

-- ------------------------------------------------------------
-- 2. Define the canonical lifecycle statuses
-- ------------------------------------------------------------

ALTER TABLE public.drafts
    ADD CONSTRAINT drafts_status_check
    CHECK (
        status IN (
            'draft',
            'awaiting_approval',
            'approved',
            'scheduled',
            'publishing',
            'published',
            'failed',
            'rejected',
            'rescheduled',
            'discarded'
        )
    );

-- ------------------------------------------------------------
-- 3. Atomic status transition function
-- ------------------------------------------------------------

CREATE OR REPLACE FUNCTION public.transition_draft_status(
    p_workspace_id uuid,
    p_draft_id uuid,
    p_to_status text,
    p_actor_id uuid,
    p_comment text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $function$

DECLARE
    v_draft RECORD;
    v_role text;
    v_from_status text;
    v_approval_id uuid;
    v_now timestamptz := now();

BEGIN

    -- Validate requested status.
    IF p_to_status IS NULL OR p_to_status NOT IN (
        'draft',
        'awaiting_approval',
        'approved',
        'scheduled',
        'publishing',
        'published',
        'failed',
        'rejected',
        'rescheduled',
        'discarded'
    ) THEN
        RAISE EXCEPTION 'Invalid draft status'
            USING ERRCODE = 'P0001';
    END IF;

    -- Identify the actor.
    -- NULL actor is reserved for trusted backend workers.
    IF p_actor_id IS NULL THEN
        v_role := 'system';
    ELSE
        SELECT role
        INTO v_role
        FROM public.workspace_members
        WHERE workspace_id = p_workspace_id
          AND user_id = p_actor_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'Workspace membership required'
                USING ERRCODE = '42501';
        END IF;
    END IF;

    -- Lock the draft so concurrent transitions cannot race.
    SELECT id, workspace_id, status, created_by
    INTO v_draft
    FROM public.drafts
    WHERE id = p_draft_id
      AND workspace_id = p_workspace_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Draft not found'
            USING ERRCODE = 'P0002';
    END IF;

    v_from_status := v_draft.status;

    IF v_from_status = p_to_status THEN
        RAISE EXCEPTION 'Draft is already in the requested status'
            USING ERRCODE = 'P0001';
    END IF;

    -- --------------------------------------------------------
    -- 4. Allowed transition graph
    -- --------------------------------------------------------

    IF NOT (
        (v_from_status = 'draft'
            AND p_to_status IN ('awaiting_approval', 'discarded'))

        OR (v_from_status = 'awaiting_approval'
            AND p_to_status IN (
                'approved', 'rejected', 'rescheduled', 'discarded'
            ))

        OR (v_from_status = 'approved'
            AND p_to_status IN ('scheduled', 'discarded'))

        OR (v_from_status = 'scheduled'
            AND p_to_status IN (
                'publishing', 'rescheduled', 'discarded'
            ))

        OR (v_from_status = 'publishing'
            AND p_to_status IN ('published', 'failed'))

        OR (v_from_status = 'failed'
            AND p_to_status IN ('scheduled', 'discarded'))

        OR (v_from_status = 'rejected'
            AND p_to_status IN ('draft', 'discarded'))

        OR (v_from_status = 'rescheduled'
            AND p_to_status IN ('awaiting_approval', 'discarded'))
    ) THEN
        RAISE EXCEPTION 'Transition from % to % is not allowed',
            v_from_status, p_to_status
            USING ERRCODE = 'P0001';
    END IF;

    -- --------------------------------------------------------
    -- 5. Authorization policy
    -- --------------------------------------------------------

    IF v_role = 'system' THEN

        -- Trusted backend workers handle publishing lifecycle.
        IF p_to_status NOT IN (
            'scheduled', 'publishing', 'published', 'failed'
        ) THEN
            RAISE EXCEPTION 'System actor cannot perform this transition'
                USING ERRCODE = '42501';
        END IF;

    ELSIF v_role = 'member' THEN

        -- Members may submit their own drafts for approval
        -- and return their rejected drafts to editing.
        IF NOT (
            (
                v_from_status = 'draft'
                AND p_to_status = 'awaiting_approval'
                AND v_draft.created_by = p_actor_id
            )
            OR
            (
                v_from_status = 'rejected'
                AND p_to_status = 'draft'
                AND v_draft.created_by = p_actor_id
            )
        ) THEN
            RAISE EXCEPTION 'Insufficient permission for this transition'
                USING ERRCODE = '42501';
        END IF;

    ELSIF v_role NOT IN ('owner', 'admin') THEN

        RAISE EXCEPTION 'Unsupported workspace role'
            USING ERRCODE = '42501';

    END IF;

    -- --------------------------------------------------------
    -- 6. Approval request creation and decision handling
    -- --------------------------------------------------------

    IF p_to_status = 'awaiting_approval' THEN

        -- Close any stale pending request before creating a new one.
        UPDATE public.approvals
        SET decision = 'dropped',
            decided_by = p_actor_id,
            decided_at = v_now,
            comment = 'Superseded by a new approval request'
        WHERE draft_id = p_draft_id
          AND workspace_id = p_workspace_id
          AND decision = 'pending';

        INSERT INTO public.approvals (
            workspace_id,
            draft_id,
            requested_by,
            decision,
            comment
        )
        VALUES (
            p_workspace_id,
            p_draft_id,
            p_actor_id,
            'pending',
            p_comment
        )
        RETURNING id INTO v_approval_id;

    ELSIF v_from_status = 'awaiting_approval'
        AND p_to_status IN ('approved', 'rejected', 'rescheduled') THEN

        UPDATE public.approvals
        SET decision = p_to_status,
            decided_by = p_actor_id,
            decided_at = v_now,
            comment = p_comment
        WHERE id = (
            SELECT id
            FROM public.approvals
            WHERE draft_id = p_draft_id
              AND workspace_id = p_workspace_id
              AND decision = 'pending'
            ORDER BY created_at DESC
            LIMIT 1
            FOR UPDATE
        )
        RETURNING id INTO v_approval_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'No pending approval request exists'
                USING ERRCODE = 'P0001';
        END IF;

        -- Prevent self-approval.
        IF p_to_status = 'approved'
           AND EXISTS (
                SELECT 1
                FROM public.approvals
                WHERE id = v_approval_id
                  AND requested_by = p_actor_id
           ) THEN
            RAISE EXCEPTION 'Users cannot approve their own requests'
                USING ERRCODE = '42501';
        END IF;

    ELSIF p_to_status = 'discarded' THEN

        -- Close a pending approval request if one exists.
        UPDATE public.approvals
        SET decision = 'dropped',
            decided_by = p_actor_id,
            decided_at = v_now,
            comment = COALESCE(
                p_comment,
                'Draft discarded'
            )
        WHERE id = (
            SELECT id
            FROM public.approvals
            WHERE draft_id = p_draft_id
              AND workspace_id = p_workspace_id
              AND decision = 'pending'
            ORDER BY created_at DESC
            LIMIT 1
            FOR UPDATE
        )
        RETURNING id INTO v_approval_id;

    END IF;

    -- --------------------------------------------------------
    -- 7. Update draft status
    -- --------------------------------------------------------

    UPDATE public.drafts
    SET status = p_to_status,
        updated_at = v_now
    WHERE id = p_draft_id
      AND workspace_id = p_workspace_id;

    -- --------------------------------------------------------
    -- 8. Write mandatory audit entry
    -- --------------------------------------------------------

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
        'draft.status_changed',
        'draft',
        p_draft_id,
        jsonb_build_object(
            'from_status', v_from_status,
            'to_status', p_to_status,
            'actor_role', v_role,
            'approval_id', v_approval_id,
            'comment', p_comment
        )
    );

    -- --------------------------------------------------------
    -- 9. Return transition result
    -- --------------------------------------------------------

    RETURN jsonb_build_object(
        'draft_id', p_draft_id,
        'workspace_id', p_workspace_id,
        'from_status', v_from_status,
        'to_status', p_to_status,
        'actor_role', v_role,
        'approval_id', v_approval_id,
        'updated_at', v_now
    );

END;

$function$;

-- ------------------------------------------------------------
-- 10. Restrict RPC access
-- ------------------------------------------------------------

REVOKE ALL ON FUNCTION public.transition_draft_status(
    uuid, uuid, text, uuid, text
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.transition_draft_status(
    uuid, uuid, text, uuid, text
) TO service_role;

COMMIT;
