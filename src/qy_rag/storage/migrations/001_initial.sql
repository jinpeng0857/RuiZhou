CREATE TABLE qy_rag.document_versions (
    id BIGSERIAL PRIMARY KEY,
    doc_id TEXT NOT NULL,
    source_sha256 CHAR(64) NOT NULL,
    source_path TEXT NOT NULL,
    business_version TEXT,
    applicable_models JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (doc_id, source_sha256)
);
CREATE INDEX document_versions_business_version ON qy_rag.document_versions (business_version);
CREATE UNIQUE INDEX one_active_document_version ON qy_rag.document_versions (doc_id) WHERE is_active;

CREATE TABLE qy_rag.processing_runs (
    run_id UUID PRIMARY KEY,
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    stage TEXT NOT NULL,
    code_version TEXT NOT NULL,
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    parser_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'partial')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    error_type TEXT,
    error_message TEXT,
    result JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX processing_runs_doc_stage ON qy_rag.processing_runs (document_version_id, stage, started_at DESC);

CREATE TABLE qy_rag.pipeline_tasks (
    task_id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES qy_rag.processing_runs(run_id),
    doc_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, doc_id, stage)
);
CREATE INDEX pipeline_tasks_retry ON qy_rag.pipeline_tasks (status, stage, updated_at);

CREATE TABLE qy_rag.artifacts (
    artifact_id BIGSERIAL PRIMARY KEY,
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    run_id UUID NOT NULL REFERENCES qy_rag.processing_runs(run_id),
    stage TEXT NOT NULL,
    artifact_type TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, artifact_path)
);
CREATE INDEX artifacts_doc_stage ON qy_rag.artifacts (document_version_id, stage, created_at DESC);

CREATE TABLE qy_rag.artifact_lineage (
    source_artifact_id BIGINT NOT NULL REFERENCES qy_rag.artifacts(artifact_id),
    derived_artifact_id BIGINT NOT NULL REFERENCES qy_rag.artifacts(artifact_id),
    relationship TEXT NOT NULL DEFAULT 'derived_from',
    PRIMARY KEY (source_artifact_id, derived_artifact_id, relationship)
);

CREATE TABLE qy_rag.assets (
    asset_id BIGSERIAL PRIMARY KEY,
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    doc_id TEXT NOT NULL,
    asset_ref TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    sha256 CHAR(64),
    page_no INTEGER,
    bbox JSONB,
    caption TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_version_id, asset_ref)
);

CREATE TABLE qy_rag.chunks (
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('parent', 'child')),
    run_id UUID NOT NULL REFERENCES qy_rag.processing_runs(run_id),
    parent_id TEXT,
    content TEXT NOT NULL,
    content_sha256 CHAR(64) NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending',
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (document_version_id, doc_id, chunk_id, role)
);
CREATE INDEX chunks_current_doc ON qy_rag.chunks (doc_id, role, chunk_id) WHERE is_current;
CREATE INDEX chunks_parent_lookup ON qy_rag.chunks (document_version_id, doc_id, parent_id) WHERE role = 'child' AND is_current;

CREATE TABLE qy_rag.chunk_versions (
    version_id BIGSERIAL PRIMARY KEY,
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('parent', 'child')),
    run_id UUID NOT NULL REFERENCES qy_rag.processing_runs(run_id),
    parent_id TEXT,
    content TEXT NOT NULL,
    content_sha256 CHAR(64) NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, document_version_id, doc_id, chunk_id, role)
);

CREATE TABLE qy_rag.chunk_asset_refs (
    document_version_id BIGINT NOT NULL,
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    role TEXT NOT NULL,
    asset_ref TEXT NOT NULL,
    PRIMARY KEY (document_version_id, doc_id, chunk_id, role, asset_ref),
    FOREIGN KEY (document_version_id, doc_id, chunk_id, role)
        REFERENCES qy_rag.chunks(document_version_id, doc_id, chunk_id, role) ON DELETE CASCADE
);

CREATE TABLE qy_rag.qdrant_sync (
    collection_name TEXT NOT NULL,
    point_id TEXT NOT NULL,
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'indexed', 'failed', 'deleted', 'skipped', 'unverified')),
    legacy_status TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_name, point_id)
);
CREATE INDEX qdrant_sync_retry ON qy_rag.qdrant_sync (collection_name, status, operation, updated_at);

CREATE TABLE qy_rag.ingestion_failures (
    document_version_id BIGINT NOT NULL REFERENCES qy_rag.document_versions(id),
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    processing_stage TEXT NOT NULL,
    failure_reason TEXT NOT NULL,
    error_type TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 1,
    last_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status TEXT NOT NULL DEFAULT 'failed' CHECK (status IN ('failed', 'resolved')),
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (document_version_id, doc_id, chunk_id, processing_stage)
);
CREATE INDEX ingestion_failures_retry ON qy_rag.ingestion_failures (status, processing_stage, last_attempt_at);
