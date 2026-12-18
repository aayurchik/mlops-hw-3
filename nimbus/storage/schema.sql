CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS domain;
CREATE SCHEMA IF NOT EXISTS agent;

CREATE TABLE IF NOT EXISTS domain.accounts (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    plan TEXT NOT NULL,
    region TEXT NOT NULL,
    storage_used_gib NUMERIC NOT NULL,
    storage_limit_gib NUMERIC NOT NULL);

CREATE TABLE IF NOT EXISTS domain.identities (
    user_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES domain.accounts(tenant_id),
    role TEXT NOT NULL CHECK (role IN ('user', 'operator')),
    UNIQUE (user_id, tenant_id));

CREATE TABLE IF NOT EXISTS domain.service_statuses (
    service_id TEXT NOT NULL,
    region TEXT NOT NULL,
    status TEXT NOT NULL,
    incident_id TEXT,
    description TEXT NOT NULL,
    PRIMARY KEY (service_id, region));

CREATE TABLE IF NOT EXISTS domain.tickets (
    ticket_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    idempotency_key TEXT UNIQUE,
    payload_hash TEXT,
    is_seed BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (user_id, tenant_id)
        REFERENCES domain.identities(user_id, tenant_id));

CREATE TABLE IF NOT EXISTS agent.documents (
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    scope TEXT NOT NULL,
    tenant_id TEXT,
    status TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    PRIMARY KEY (document_id, version));

CREATE TABLE IF NOT EXISTS agent.chunks (
    chunk_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    embedding VECTOR(1024) NOT NULL,
    FOREIGN KEY (document_id, version)
        REFERENCES agent.documents(document_id, version)
        ON DELETE CASCADE);

CREATE INDEX IF NOT EXISTS idx_chunks_document
    ON agent.chunks(document_id, version);


CREATE TABLE IF NOT EXISTS agent.dialogs (
    dialog_id UUID PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (dialog_id, user_id));

CREATE TABLE IF NOT EXISTS agent.requests (
    request_id UUID PRIMARY KEY,
    dialog_id UUID NOT NULL,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'completed', 'failed', 'cancelled')),
    config_version TEXT NOT NULL,
    error_code TEXT,
    ttft_ms DOUBLE PRECISION,
    total_ms DOUBLE PRECISION,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    FOREIGN KEY (dialog_id, user_id)
        REFERENCES agent.dialogs(dialog_id, user_id)
        ON DELETE CASCADE);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_request
    ON agent.requests(dialog_id)
    WHERE status IN ('pending', 'running');

CREATE TABLE IF NOT EXISTS agent.messages (
    message_id BIGSERIAL PRIMARY KEY,
    dialog_id UUID NOT NULL
        REFERENCES agent.dialogs(dialog_id)
        ON DELETE CASCADE,
    request_id UUID NOT NULL
        REFERENCES agent.requests(request_id)
        ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (request_id, role));

CREATE INDEX IF NOT EXISTS idx_messages_dialog
    ON agent.messages(dialog_id, message_id);

CREATE TABLE IF NOT EXISTS agent.memories (
    memory_id UUID PRIMARY KEY,
    user_id TEXT NOT NULL,
    fact TEXT NOT NULL,
    embedding VECTOR(1024) NOT NULL,
    embedding_model TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ);

CREATE INDEX IF NOT EXISTS idx_active_memories
    ON agent.memories(user_id)
    WHERE deleted_at IS NULL;


CREATE TABLE IF NOT EXISTS agent.proposals (
    proposal_id UUID PRIMARY KEY,
    dialog_id UUID NOT NULL,
    user_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'confirmed', 'executed', 'cancelled', 'expired')),
    ticket_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (dialog_id, user_id)
        REFERENCES agent.dialogs(dialog_id, user_id)
        ON DELETE CASCADE);

CREATE TABLE IF NOT EXISTS agent.traces (
    event_id BIGSERIAL PRIMARY KEY,
    request_id UUID NOT NULL
        REFERENCES agent.requests(request_id)
        ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());

CREATE INDEX IF NOT EXISTS idx_traces_request
    ON agent.traces(request_id, event_id);

alter table agent.memories
    add column if not exists memory_key text;

create unique index if not exists idx_active_memory_key
    on agent.memories (user_id, memory_key)
    where deleted_at is null and memory_key is not null;