-- Minimal score refresh queue for resumable batch processing
CREATE TABLE IF NOT EXISTS score_refresh_queue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    symbol text NOT NULL UNIQUE,
    priority integer NOT NULL DEFAULT 5,
    status text NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    last_attempt_at timestamptz,
    last_success_at timestamptz,
    next_retry_at timestamptz,
    failure_reason text,
    locked_by text,
    locked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_score_refresh_queue_status_priority
    ON score_refresh_queue (status, priority, next_retry_at);

CREATE INDEX IF NOT EXISTS idx_score_refresh_queue_symbol
    ON score_refresh_queue (symbol);

-- Grant access to service_role
GRANT SELECT, INSERT, UPDATE, DELETE ON public.score_refresh_queue TO service_role;

-- Enable RLS and create policy for service_role
ALTER TABLE public.score_refresh_queue ENABLE ROW LEVEL SECURITY;

CREATE POLICY service_role_all ON public.score_refresh_queue
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);
