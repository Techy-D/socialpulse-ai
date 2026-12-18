-- Day 5: persist intent independently from sentiment.
BEGIN;

CREATE TABLE public.feedback_intent_results (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    feedback_id uuid NOT NULL REFERENCES public.feedback(id) ON DELETE CASCADE,
    intent_label text NOT NULL CHECK (
        intent_label IN ('question', 'complaint', 'suggestion', 'purchase_intent', 'praise', 'neutral')
    ),
    model_name text NOT NULL,
    classified_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT feedback_intent_results_feedback_id_key UNIQUE (feedback_id)
);

ALTER TABLE public.feedback_intent_results ENABLE ROW LEVEL SECURITY;

CREATE POLICY feedback_intent_results_member_select
    ON public.feedback_intent_results
    FOR SELECT TO authenticated
    USING (
        EXISTS (
            SELECT 1
            FROM public.feedback AS f
            WHERE f.id = feedback_intent_results.feedback_id
              AND public.is_member(f.workspace_id)
        )
    );

REVOKE ALL ON public.feedback_intent_results FROM anon, authenticated;
GRANT SELECT ON public.feedback_intent_results TO authenticated;
GRANT ALL ON public.feedback_intent_results TO service_role;

COMMIT;
