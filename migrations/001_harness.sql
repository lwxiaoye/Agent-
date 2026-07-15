CREATE TABLE IF NOT EXISTS cases (
    case_id UUID PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    customer_ref TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'new',
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_cases_case_tenant UNIQUE (case_id, tenant_id)
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_cases_case_tenant'
          AND conrelid = 'cases'::regclass
          AND contype = 'u'
    ) THEN
        ALTER TABLE cases ADD CONSTRAINT uq_cases_case_tenant UNIQUE (case_id, tenant_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS case_events (
    event_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_case_events_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS messages (
    message_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_messages_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS model_runs (
    model_run_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    request JSONB NOT NULL DEFAULT '{}'::jsonb,
    response JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_model_runs_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS tool_runs (
    tool_run_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL,
    arguments JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB,
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (idempotency_key IS NULL OR idempotency_key <> ''),
    CONSTRAINT fk_tool_runs_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    status TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    decision JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_approvals_identity_constraint UNIQUE (approval_id, case_id, tenant_id),
    CONSTRAINT fk_approvals_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_identity
    ON approvals (approval_id, case_id, tenant_id);

CREATE TABLE IF NOT EXISTS approval_confirmations (
    confirmation_id UUID PRIMARY KEY,
    proposal_id UUID NOT NULL,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_approval_confirmations_proposal UNIQUE (proposal_id),
    CONSTRAINT fk_approval_confirmations_proposal
        FOREIGN KEY (proposal_id, case_id, tenant_id)
        REFERENCES approvals (approval_id, case_id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_approval_confirmations_case_tenant
        FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS audit_entries (
    audit_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    action TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_audit_entries_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id UUID PRIMARY KEY,
    case_id UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    queue_name TEXT NOT NULL,
    status TEXT NOT NULL,
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_handoffs_case_tenant FOREIGN KEY (case_id, tenant_id)
        REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_case_events_case_tenant' AND conrelid = 'case_events'::regclass AND contype = 'f') THEN
        ALTER TABLE case_events ADD CONSTRAINT fk_case_events_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_messages_case_tenant' AND conrelid = 'messages'::regclass AND contype = 'f') THEN
        ALTER TABLE messages ADD CONSTRAINT fk_messages_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_model_runs_case_tenant' AND conrelid = 'model_runs'::regclass AND contype = 'f') THEN
        ALTER TABLE model_runs ADD CONSTRAINT fk_model_runs_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_tool_runs_case_tenant' AND conrelid = 'tool_runs'::regclass AND contype = 'f') THEN
        ALTER TABLE tool_runs ADD CONSTRAINT fk_tool_runs_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_approvals_case_tenant' AND conrelid = 'approvals'::regclass AND contype = 'f') THEN
        ALTER TABLE approvals ADD CONSTRAINT fk_approvals_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_approvals_identity_constraint' AND conrelid = 'approvals'::regclass AND contype = 'u') THEN
        ALTER TABLE approvals ADD CONSTRAINT uq_approvals_identity_constraint UNIQUE (approval_id, case_id, tenant_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_approval_confirmations_proposal' AND conrelid = 'approval_confirmations'::regclass AND contype = 'u') THEN
        ALTER TABLE approval_confirmations ADD CONSTRAINT uq_approval_confirmations_proposal UNIQUE (proposal_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_approval_confirmations_proposal' AND conrelid = 'approval_confirmations'::regclass AND contype = 'f') THEN
        ALTER TABLE approval_confirmations ADD CONSTRAINT fk_approval_confirmations_proposal
            FOREIGN KEY (proposal_id, case_id, tenant_id) REFERENCES approvals (approval_id, case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_approval_confirmations_case_tenant' AND conrelid = 'approval_confirmations'::regclass AND contype = 'f') THEN
        ALTER TABLE approval_confirmations ADD CONSTRAINT fk_approval_confirmations_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_audit_entries_case_tenant' AND conrelid = 'audit_entries'::regclass AND contype = 'f') THEN
        ALTER TABLE audit_entries ADD CONSTRAINT fk_audit_entries_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_handoffs_case_tenant' AND conrelid = 'handoffs'::regclass AND contype = 'f') THEN
        ALTER TABLE handoffs ADD CONSTRAINT fk_handoffs_case_tenant
            FOREIGN KEY (case_id, tenant_id) REFERENCES cases (case_id, tenant_id) ON DELETE RESTRICT;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_cases_tenant_state
    ON cases (tenant_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_case_events_case_sequence
    ON case_events (case_id, sequence);
CREATE INDEX IF NOT EXISTS ix_case_events_tenant_case_created
    ON case_events (tenant_id, case_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_runs_idempotency_key
    ON tool_runs (idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_tool_runs_tenant_case
    ON tool_runs (tenant_id, case_id, created_at);
CREATE INDEX IF NOT EXISTS ix_approvals_tenant_case
    ON approvals (tenant_id, case_id, created_at);
CREATE INDEX IF NOT EXISTS ix_approval_confirmations_tenant_case
    ON approval_confirmations (tenant_id, case_id, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_entries_tenant_case
    ON audit_entries (tenant_id, case_id, created_at);
