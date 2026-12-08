CREATE TABLE qy_rag.index_publications (
    collection_name TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    source_sha256 CHAR(64) NOT NULL,
    index_generation TEXT CHECK (index_generation <> ''),
    run_id UUID REFERENCES qy_rag.processing_runs (run_id),
    published_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_name, doc_id),
    FOREIGN KEY (doc_id, source_sha256) REFERENCES qy_rag.document_versions (doc_id, source_sha256)
);
