CREATE TABLE qy_rag.embedding_checkpoints (
    collection_name TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    embedding_hash CHAR(64) NOT NULL,
    dense_size INTEGER NOT NULL CHECK (dense_size > 0),
    dense_vector BYTEA NOT NULL,
    sparse_indices_json JSONB,
    sparse_values BYTEA,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_name, doc_id, chunk_id, embedding_hash)
);

CREATE INDEX idx_embedding_checkpoints_lookup
    ON qy_rag.embedding_checkpoints (collection_name, doc_id, chunk_id);
