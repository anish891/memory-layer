-- Documents: files, web pages, Drive files and pushed text an application gives
-- memory_layer to read. A document has immutable versions; a version is cut into chunks
-- that search returns next to memories and turns; facts learned from a chunk cite it in
-- provenance. Message-shaped sources (email threads, chat exports) stay with imports
-- (0023): their parts are conversation turns, not chunks of a document.
--
-- Everything that says what a document said is personal data for forget: titles,
-- external ids (a URL can name a person), version text and its hash, chunk text and
-- headings. Forgetting keeps the rows as tombstones (ids, scope, times, links) and the
-- constraints below refuse a forgotten row that still holds any of it.

CREATE TABLE documents (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       text,
    agent_id      text,
    session_id    text,
    source_type   text NOT NULL
                  CHECK (source_type IN ('text', 'upload', 'url', 'gdrive', 'webhook')),
    -- The connector that created it. No foreign key yet: connectors arrive later.
    connector_id  uuid,
    -- The source's own identity (a canonical URL, a Drive file id): what makes a
    -- second ingest of the same thing a new version rather than a new document.
    external_id   text,
    title         text,
    trust         text NOT NULL DEFAULT 'external'
                  CHECK (trust IN ('user', 'agent', 'external', 'app', 'derived')),
    status        text NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'deleted', 'reverted', 'forgotten')),
    metadata      jsonb NOT NULL DEFAULT '{}',
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    deleted_at    timestamptz,
    expires_at    timestamptz,
    forgotten_at  timestamptz,

    CONSTRAINT documents_has_scope CHECK (
        user_id IS NOT NULL OR agent_id IS NOT NULL OR session_id IS NOT NULL
    ),
    CONSTRAINT documents_forgotten_at_matches_status
        CHECK ((status = 'forgotten') = (forgotten_at IS NOT NULL)),
    CONSTRAINT documents_forgotten_means_purged CHECK (
        status <> 'forgotten'
        OR (title IS NULL AND external_id IS NULL AND metadata = '{}')
    )
);

-- One live document per source identity in a scope. A forgotten one has no
-- external_id, so the same source can be ingested again afterwards.
CREATE UNIQUE INDEX documents_external_idx
    ON documents (user_id, agent_id, session_id, external_id) NULLS NOT DISTINCT
    WHERE external_id IS NOT NULL;
CREATE INDEX documents_user_idx ON documents (user_id, status);
CREATE INDEX documents_connector_idx ON documents (connector_id) WHERE connector_id IS NOT NULL;
CREATE INDEX documents_expires_idx ON documents (expires_at)
    WHERE expires_at IS NOT NULL AND status <> 'forgotten';

CREATE TABLE document_versions (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id       uuid NOT NULL REFERENCES documents (id),
    version           integer NOT NULL CHECK (version >= 1),
    -- sha256 of the normalised text. Erased on forget: it is a fingerprint anyone who
    -- guesses the text could confirm.
    content_hash      char(64),
    text              text,
    mime_type         text,
    byte_size         bigint CHECK (byte_size IS NULL OR byte_size >= 0),
    source_revision   text,           -- the source's etag or revision id, as given
    fetched_at        timestamptz,
    extractor         text NOT NULL,  -- what turned the bytes into text
    extractor_version text NOT NULL,
    status            text NOT NULL DEFAULT 'current'
                      CHECK (status IN ('current', 'superseded', 'deleted', 'reverted',
                                        'forgotten')),
    created_at        timestamptz NOT NULL DEFAULT now(),
    superseded_at     timestamptz,
    forgotten_at      timestamptz,

    CONSTRAINT document_versions_number UNIQUE (document_id, version),
    CONSTRAINT document_versions_forgotten_at_matches_status
        CHECK ((status = 'forgotten') = (forgotten_at IS NOT NULL)),
    CONSTRAINT document_versions_forgotten_means_purged
        CHECK (status <> 'forgotten' OR (text IS NULL AND content_hash IS NULL)),
    CONSTRAINT document_versions_content_unless_forgotten
        CHECK (status = 'forgotten' OR (text IS NOT NULL AND content_hash IS NOT NULL))
);

-- The same content is one version, never two.
CREATE UNIQUE INDEX document_versions_content_idx
    ON document_versions (document_id, content_hash) WHERE content_hash IS NOT NULL;

CREATE TABLE chunks (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_version_id uuid NOT NULL REFERENCES document_versions (id),
    document_id         uuid NOT NULL REFERENCES documents (id),
    -- The document's scope and trust, copied so search ranks a scope's chunks exactly,
    -- as it does memories and turns.
    user_id             text,
    agent_id            text,
    session_id          text,
    ordinal             integer NOT NULL CHECK (ordinal >= 0),
    text                text,
    heading             text,           -- the section it sits under, if any
    char_start          integer NOT NULL CHECK (char_start >= 0),
    char_end            integer NOT NULL,
    embedding           vector(384),
    trust               text NOT NULL DEFAULT 'external'
                        CHECK (trust IN ('user', 'agent', 'external', 'app', 'derived')),
    status              text NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'superseded', 'quarantined', 'deleted',
                                          'reverted', 'forgotten')),
    sensitivity         text[] NOT NULL DEFAULT '{}',
    -- When its version was current: search with as_of returns the chunks of then.
    valid_from          timestamptz NOT NULL DEFAULT now(),
    valid_to            timestamptz,
    expires_at          timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    forgotten_at        timestamptz,
    text_tsv            tsvector
                        GENERATED ALWAYS AS (to_tsvector('english', coalesce(text, ''))) STORED,

    CONSTRAINT chunks_has_scope CHECK (
        user_id IS NOT NULL OR agent_id IS NOT NULL OR session_id IS NOT NULL
    ),
    CONSTRAINT chunks_span CHECK (char_end >= char_start),
    CONSTRAINT chunks_valid_window CHECK (valid_to IS NULL OR valid_to >= valid_from),
    CONSTRAINT chunks_ordinal UNIQUE (document_version_id, ordinal),
    CONSTRAINT chunks_forgotten_at_matches_status
        CHECK ((status = 'forgotten') = (forgotten_at IS NOT NULL)),
    CONSTRAINT chunks_forgotten_means_purged CHECK (
        status <> 'forgotten'
        OR (text IS NULL AND heading IS NULL AND embedding IS NULL AND sensitivity = '{}')
    ),
    CONSTRAINT chunks_text_present_unless_forgotten
        CHECK (status = 'forgotten' OR text IS NOT NULL)
);

CREATE INDEX chunks_user_idx ON chunks (user_id, status) WHERE forgotten_at IS NULL;
CREATE INDEX chunks_agent_idx ON chunks (agent_id, status) WHERE forgotten_at IS NULL;
CREATE INDEX chunks_session_idx ON chunks (session_id, status) WHERE forgotten_at IS NULL;
CREATE INDEX chunks_version_idx ON chunks (document_version_id);
CREATE INDEX chunks_document_idx ON chunks (document_id);
CREATE INDEX chunks_text_tsv_idx ON chunks USING gin (text_tsv);
CREATE INDEX chunks_expires_idx ON chunks (expires_at)
    WHERE expires_at IS NOT NULL AND forgotten_at IS NULL;

-- A fact learned from a chunk cites it. Its source_message_id is 'chunk:<id>', so the
-- revert machinery, which follows source ids, undoes a document by its chunks.
ALTER TABLE provenance ADD COLUMN chunk_id uuid REFERENCES chunks (id);
ALTER TABLE provenance ADD CONSTRAINT provenance_chunk_source
    CHECK (chunk_id IS NULL OR source_message_id = 'chunk:' || chunk_id::text);
CREATE INDEX provenance_chunk_idx ON provenance (chunk_id) WHERE chunk_id IS NOT NULL;

-- Document and connector actions. Entries hold ids and counts only.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN',
               'IMPORT', 'DOC_ADD', 'DOC_VERSION', 'DOC_DELETE', 'DOC_REVERT',
               'CONNECTOR_CREATE', 'CONNECTOR_UPDATE', 'CONNECTOR_DISCONNECT', 'SYNC_RUN')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);
