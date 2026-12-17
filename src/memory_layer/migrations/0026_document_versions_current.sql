-- A new version is made when the content differs from the latest version, so content
-- that goes A -> B -> A has three versions. 0025's unique (document_id, content_hash)
-- would refuse the third; what must hold instead is one current version per document.
DROP INDEX document_versions_content_idx;
CREATE UNIQUE INDEX document_versions_one_current_idx
    ON document_versions (document_id) WHERE status = 'current';
CREATE INDEX document_versions_hash_idx
    ON document_versions (document_id, content_hash) WHERE content_hash IS NOT NULL;

-- GET /documents/{id} lists the audit entries that name a document (ids only).
CREATE INDEX audit_log_document_idx ON audit_log ((payload_json ->> 'document_id'))
    WHERE payload_json ? 'document_id';
