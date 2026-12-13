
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
        'draft', 'awaiting_approval', 'approved', 'scheduled',
        'publishing', 'published', 'failed', 'rejected',
        'rescheduled', 'discarded'
    ) THEN
        RAISE EXCEPTION 'Invalid draft status'
            USING ERRCODE = 'P0001';
    END IF;

    -- Identify actor.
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

    -- Lock draft first. This matches the expiry RPC lock order.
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

    -- Allowed transition graph.
    IF NOT (
        (v_from_status = 'draft'
            AND p_to_status IN ('awaiting_approval', 'discarded'))
        OR
        (v_from_status = 'awaiting_approval'
            AND p_to_status IN (
                'approved', 'rejected', 'rescheduled', 'discarded'
            ))
        OR
        (v_from_status = 'approved'
            AND p_to_status IN ('scheduled', 'discarded'))
        OR
        (v_from_status = 'scheduled'
            AND p_to_status IN (
                'publishing', 'rescheduled', 'discarded'
            ))
        OR
        (v_from_status = 'publishing'
            AND p_to_status IN ('published', 'failed'))
        OR
        (v_from_status = 'failed'
            AND p_to_status IN ('scheduled', 'discarded'))
        OR
        (v_from_status = 'rejected'
            AND p_to_status IN ('draft', 'discarded'))
        OR
        (v_from_status = 'rescheduled'
            AND p_to_status IN ('awaiting_approval', 'discarded'))
    ) THEN
        RAISE EXCEPTION 'Transition from % to % is not allowed',
            v_from_status, p_to_status
            USING ERRCODE = 'P0001';
    END IF;

    -- Authorization.
    IF v_role = 'system' THEN
        IF p_to_status NOT IN (
            'scheduled', 'publishing', 'published', 'failed'
        ) THEN
            RAISE EXCEPTION 'System actor cannot perform this transition'
                USING ERRCODE = '42501';
        END IF;

    ELSIF v_role = 'member' THEN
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
            OR
            (
                v_from_status = 'awaiting_approval'
                AND p_to_status IN ('rescheduled', 'discarded')
                AND (
                    v_draft.created_by = p_actor_id
                    OR EXISTS (
                        SELECT 1
                        FROM public.approvals a
                        WHERE a.draft_id = p_draft_id
                          AND a.workspace_id = p_workspace_id
                          AND a.requested_by = p_actor_id
                          AND a.decision IN ('pending', 'expired')
                    )
                )
            )
        ) THEN
            RAISE EXCEPTION 'Insufficient permission for this transition'
                USING ERRCODE = '42501';
        END IF;

    ELSIF v_role NOT IN ('owner', 'admin') THEN
        RAISE EXCEPTION 'Unsupported workspace role'
            USING ERRCODE = '42501';
    END IF;

    -- Create new approval request.
    IF p_to_status = 'awaiting_approval' THEN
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

    -- Handle approval decisions and rescheduling.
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
            -- An expired request may be rescheduled, but it stays expired.
            IF p_to_status = 'rescheduled' THEN
                SELECT id
                INTO v_approval_id
                FROM public.approvals
                WHERE draft_id = p_draft_id
                  AND workspace_id = p_workspace_id
                  AND decision = 'expired'
                ORDER BY created_at DESC
                LIMIT 1
                FOR UPDATE;
            END IF;

            IF v_approval_id IS NULL THEN
                RAISE EXCEPTION 'No eligible approval request exists'
                    USING ERRCODE = 'P0001';
            END IF;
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
        -- Drop a pending request if one exists.
        -- Expired requests are deliberately left unchanged.
        UPDATE public.approvals
        SET decision = 'dropped',
            decided_by = p_actor_id,
            decided_at = v_now,
            comment = COALESCE(p_comment, 'Draft discarded')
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

    -- Update draft status.
    UPDATE public.drafts
    SET status = p_to_status,
        updated_at = v_now
    WHERE id = p_draft_id
      AND workspace_id = p_workspace_id;

    -- Mandatory audit entry.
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

REVOKE ALL ON FUNCTION public.transition_draft_status(
    uuid, uuid, text, uuid, text
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.transition_draft_status(
    uuid, uuid, text, uuid, text
) TO service_role;
