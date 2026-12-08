CREATE TABLE tribunal_holds (
    hold_id text PRIMARY KEY,
    evaluation_id text NOT NULL UNIQUE,
    user_id text NOT NULL,
    fast_path jsonb NOT NULL,
    state text NOT NULL DEFAULT 'PENDING' CHECK (
        state IN ('PENDING', 'AWAITING_NOMINEE', 'CANCELLED_BY_PAYER', 'EXPIRED')
    )
);

CREATE TABLE tribunal_investigations (
    hold_id text PRIMARY KEY REFERENCES tribunal_holds (hold_id),
    investigation_id text NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('COMPLETED', 'FALLBACK', 'ESCALATED')),
    final_risk double precision NOT NULL CHECK (final_risk BETWEEN 0 AND 1),
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE tribunal_tool_calls (
    call_id text PRIMARY KEY,
    investigation_id text NOT NULL REFERENCES tribunal_investigations (investigation_id),
    agent text NOT NULL,
    tool text NOT NULL,
    result_hash text NOT NULL
);

CREATE TABLE tribunal_outbox (
    hold_id text NOT NULL REFERENCES tribunal_holds (hold_id),
    event_type text NOT NULL CHECK (event_type IN ('INVESTIGATE', 'NOTIFY_NOMINEE', 'ESCALATE')),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    dispatched_at timestamptz,
    PRIMARY KEY (hold_id, event_type)
);
