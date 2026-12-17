-- A database as memory_layer v0.10.0 left it (29 migrations), filled by
-- tests/fixtures/upgrade/make_fixture.py with that release's own code. Loaded by
-- tests/db/test_upgrade.py, which upgrades it with today's migrations.
-- pg_dump 16 --inserts --no-owner --no-privileges; its \restrict lines removed.
-- The one API key's secret was random and never kept: its hash opens nothing.

--
-- PostgreSQL database dump
--


-- Dumped from database version 16.16 (Debian 16.16-1.pgdg12+1)
-- Dumped by pg_dump version 16.16 (Debian 16.16-1.pgdg12+1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: vector; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;


--
-- Name: EXTENSION vector; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION vector IS 'vector data type and ivfflat and hnsw access methods';


--
-- Name: audit_log_reject_change(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_log_reject_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (% rejected)', TG_OP;
END;
$$;


--
-- Name: memory_layer_lower_array(text[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.memory_layer_lower_array(text[]) RETURNS text[]
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    RETURN ARRAY(SELECT lower(x.x) AS lower FROM unnest($1) x(x));


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: api_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.api_keys (
    id text NOT NULL,
    name text NOT NULL,
    secret_hash character(64) NOT NULL,
    role text NOT NULL,
    user_prefix text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_used_at timestamp with time zone,
    revoked_at timestamp with time zone,
    deny_sensitivity text[] DEFAULT '{}'::text[] NOT NULL,
    CONSTRAINT api_keys_agents_have_a_prefix CHECK (((role = 'agent'::text) = ((user_prefix IS NOT NULL) AND (length(user_prefix) > 0)))),
    CONSTRAINT api_keys_role_check CHECK ((role = ANY (ARRAY['admin'::text, 'agent'::text])))
);


--
-- Name: audit_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_log (
    seq bigint NOT NULL,
    memory_id uuid,
    action text NOT NULL,
    actor text NOT NULL,
    reason text,
    payload_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    prev_hash character(64) NOT NULL,
    hash character(64) NOT NULL,
    user_id text,
    CONSTRAINT audit_log_action_check CHECK (((action = ANY (ARRAY['ADD'::text, 'UPDATE'::text, 'SUPERSEDE'::text, 'CONFLICT'::text, 'ACCESS'::text, 'FORGET'::text, 'CONFIRM'::text, 'REJECT'::text, 'EXPIRE'::text, 'KEY_CREATE'::text, 'KEY_REVOKE'::text, 'QUARANTINE'::text, 'REVERT'::text, 'RESTORE'::text, 'PROFILE'::text, 'REFLECT'::text, 'SCREEN'::text, 'IMPORT'::text, 'DOC_ADD'::text, 'DOC_VERSION'::text, 'DOC_DELETE'::text, 'DOC_REVERT'::text, 'CONNECTOR_CREATE'::text, 'CONNECTOR_UPDATE'::text, 'CONNECTOR_DISCONNECT'::text, 'SYNC_RUN'::text])) OR (action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'::text))),
    CONSTRAINT audit_log_seq_check CHECK ((seq >= 1))
);


--
-- Name: chunks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chunks (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    document_version_id uuid NOT NULL,
    document_id uuid NOT NULL,
    user_id text,
    agent_id text,
    session_id text,
    ordinal integer NOT NULL,
    text text,
    heading text,
    char_start integer NOT NULL,
    char_end integer NOT NULL,
    embedding public.vector(384),
    trust text DEFAULT 'external'::text NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    sensitivity text[] DEFAULT '{}'::text[] NOT NULL,
    valid_from timestamp with time zone DEFAULT now() NOT NULL,
    valid_to timestamp with time zone,
    expires_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    forgotten_at timestamp with time zone,
    text_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, COALESCE(text, ''::text))) STORED,
    facts_extracted_at timestamp with time zone,
    CONSTRAINT chunks_char_start_check CHECK ((char_start >= 0)),
    CONSTRAINT chunks_forgotten_at_matches_status CHECK (((status = 'forgotten'::text) = (forgotten_at IS NOT NULL))),
    CONSTRAINT chunks_forgotten_means_purged CHECK (((status <> 'forgotten'::text) OR ((text IS NULL) AND (heading IS NULL) AND (embedding IS NULL) AND (sensitivity = '{}'::text[])))),
    CONSTRAINT chunks_has_scope CHECK (((user_id IS NOT NULL) OR (agent_id IS NOT NULL) OR (session_id IS NOT NULL))),
    CONSTRAINT chunks_ordinal_check CHECK ((ordinal >= 0)),
    CONSTRAINT chunks_span CHECK ((char_end >= char_start)),
    CONSTRAINT chunks_status_check CHECK ((status = ANY (ARRAY['active'::text, 'superseded'::text, 'quarantined'::text, 'deleted'::text, 'reverted'::text, 'forgotten'::text]))),
    CONSTRAINT chunks_text_present_unless_forgotten CHECK (((status = 'forgotten'::text) OR (text IS NOT NULL))),
    CONSTRAINT chunks_trust_check CHECK ((trust = ANY (ARRAY['user'::text, 'agent'::text, 'external'::text, 'app'::text, 'derived'::text]))),
    CONSTRAINT chunks_valid_window CHECK (((valid_to IS NULL) OR (valid_to >= valid_from)))
);


--
-- Name: connectors; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.connectors (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    type text NOT NULL,
    name text NOT NULL,
    user_id text,
    agent_id text,
    session_id text,
    status text DEFAULT 'active'::text NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    disconnected_at timestamp with time zone,
    last_sync_at timestamp with time zone,
    last_sync jsonb,
    CONSTRAINT connectors_disconnected_at_matches_status CHECK (((status = 'disconnected'::text) = (disconnected_at IS NOT NULL))),
    CONSTRAINT connectors_has_scope CHECK (((user_id IS NOT NULL) OR (agent_id IS NOT NULL) OR (session_id IS NOT NULL))),
    CONSTRAINT connectors_name_check CHECK (((length(name) >= 1) AND (length(name) <= 200))),
    CONSTRAINT connectors_status_check CHECK ((status = ANY (ARRAY['active'::text, 'paused'::text, 'disconnected'::text]))),
    CONSTRAINT connectors_type_check CHECK ((type ~ '^[a-z][a-z0-9_-]{0,39}$'::text))
);


--
-- Name: document_versions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.document_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    document_id uuid NOT NULL,
    version integer NOT NULL,
    content_hash character(64),
    text text,
    mime_type text,
    byte_size bigint,
    source_revision text,
    fetched_at timestamp with time zone,
    extractor text NOT NULL,
    extractor_version text NOT NULL,
    status text DEFAULT 'current'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    superseded_at timestamp with time zone,
    forgotten_at timestamp with time zone,
    sources_checked_at timestamp with time zone,
    CONSTRAINT document_versions_byte_size_check CHECK (((byte_size IS NULL) OR (byte_size >= 0))),
    CONSTRAINT document_versions_content_unless_forgotten CHECK (((status = 'forgotten'::text) OR ((text IS NOT NULL) AND (content_hash IS NOT NULL)))),
    CONSTRAINT document_versions_forgotten_at_matches_status CHECK (((status = 'forgotten'::text) = (forgotten_at IS NOT NULL))),
    CONSTRAINT document_versions_forgotten_means_purged CHECK (((status <> 'forgotten'::text) OR ((text IS NULL) AND (content_hash IS NULL)))),
    CONSTRAINT document_versions_status_check CHECK ((status = ANY (ARRAY['current'::text, 'superseded'::text, 'deleted'::text, 'reverted'::text, 'forgotten'::text]))),
    CONSTRAINT document_versions_version_check CHECK ((version >= 1))
);


--
-- Name: documents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.documents (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id text,
    agent_id text,
    session_id text,
    source_type text NOT NULL,
    connector_id uuid,
    external_id text,
    title text,
    trust text DEFAULT 'external'::text NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    expires_at timestamp with time zone,
    forgotten_at timestamp with time zone,
    CONSTRAINT documents_forgotten_at_matches_status CHECK (((status = 'forgotten'::text) = (forgotten_at IS NOT NULL))),
    CONSTRAINT documents_forgotten_means_purged CHECK (((status <> 'forgotten'::text) OR ((title IS NULL) AND (external_id IS NULL) AND (metadata = '{}'::jsonb)))),
    CONSTRAINT documents_has_scope CHECK (((user_id IS NOT NULL) OR (agent_id IS NOT NULL) OR (session_id IS NOT NULL))),
    CONSTRAINT documents_source_type_check CHECK ((source_type = ANY (ARRAY['text'::text, 'upload'::text, 'url'::text, 'gdrive'::text, 'webhook'::text]))),
    CONSTRAINT documents_status_check CHECK ((status = ANY (ARRAY['active'::text, 'deleted'::text, 'reverted'::text, 'forgotten'::text]))),
    CONSTRAINT documents_trust_check CHECK ((trust = ANY (ARRAY['user'::text, 'agent'::text, 'external'::text, 'app'::text, 'derived'::text])))
);


--
-- Name: imports; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.imports (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id text NOT NULL,
    source_id text NOT NULL,
    kind text NOT NULL,
    version text NOT NULL,
    message_ids text[] NOT NULL,
    facts_extracted integer DEFAULT 0 NOT NULL,
    imported_at timestamp with time zone DEFAULT now() NOT NULL,
    reverted_at timestamp with time zone
);


--
-- Name: memories; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.memories (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id text,
    agent_id text,
    session_id text,
    text text,
    entities text[] DEFAULT '{}'::text[] NOT NULL,
    embedding public.vector(384),
    confidence real NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    valid_from timestamp with time zone DEFAULT now() NOT NULL,
    valid_to timestamp with time zone,
    last_accessed_at timestamp with time zone,
    access_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    previous_version_id uuid,
    forgotten_at timestamp with time zone,
    kind text DEFAULT 'fact'::text NOT NULL,
    item_state text,
    due_date date,
    owed_by text,
    closed_at timestamp with time zone,
    closed_note text,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    expires_at timestamp with time zone,
    text_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, COALESCE(text, ''::text))) STORED,
    entities_lower text[] GENERATED ALWAYS AS (public.memory_layer_lower_array(entities)) STORED,
    trust text DEFAULT 'user'::text NOT NULL,
    reconcile boolean DEFAULT true NOT NULL,
    sensitivity text[] DEFAULT '{}'::text[] NOT NULL,
    valid_until timestamp with time zone,
    source_changed_at timestamp with time zone,
    CONSTRAINT memories_closed_items_say_when CHECK (((item_state = 'closed'::text) = (closed_at IS NOT NULL))),
    CONSTRAINT memories_confidence_check CHECK (((confidence >= (0)::double precision) AND (confidence <= (1)::double precision))),
    CONSTRAINT memories_forgotten_at_matches_status CHECK (((status = 'forgotten'::text) = (forgotten_at IS NOT NULL))),
    CONSTRAINT memories_forgotten_means_purged CHECK (((status <> 'forgotten'::text) OR ((text IS NULL) AND (embedding IS NULL) AND (entities = '{}'::text[]) AND (owed_by IS NULL) AND (closed_note IS NULL) AND (metadata = '{}'::jsonb) AND (sensitivity = '{}'::text[])))),
    CONSTRAINT memories_has_scope CHECK (((user_id IS NOT NULL) OR (agent_id IS NOT NULL) OR (session_id IS NOT NULL))),
    CONSTRAINT memories_item_state_check CHECK ((item_state = ANY (ARRAY['open'::text, 'closed'::text]))),
    CONSTRAINT memories_kind_check CHECK (((length(kind) >= 1) AND (length(kind) <= 40))),
    CONSTRAINT memories_status_check CHECK ((status = ANY (ARRAY['active'::text, 'superseded'::text, 'conflicted'::text, 'forgotten'::text, 'unconfirmed'::text, 'rejected'::text, 'quarantined'::text, 'reverted'::text]))),
    CONSTRAINT memories_text_present_unless_forgotten CHECK (((status = 'forgotten'::text) OR (text IS NOT NULL))),
    CONSTRAINT memories_trust_check CHECK ((trust = ANY (ARRAY['user'::text, 'agent'::text, 'external'::text, 'app'::text, 'derived'::text]))),
    CONSTRAINT memories_valid_window CHECK (((valid_to IS NULL) OR (valid_to >= valid_from))),
    CONSTRAINT memories_version_check CHECK ((version >= 1))
)
WITH (fillfactor='85');


--
-- Name: profiles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.profiles (
    user_id text NOT NULL,
    version integer NOT NULL,
    lines jsonb NOT NULL,
    model text NOT NULL,
    prompt_version text NOT NULL,
    memories_read integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT profiles_version_check CHECK ((version >= 1))
);


--
-- Name: provenance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.provenance (
    id bigint NOT NULL,
    memory_id uuid NOT NULL,
    source_message_id text NOT NULL,
    source_excerpt text,
    extractor_model text NOT NULL,
    prompt_version text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    relation text,
    relation_reason text,
    extra jsonb DEFAULT '{}'::jsonb NOT NULL,
    trust text,
    reverted_at timestamp with time zone,
    chunk_id uuid,
    CONSTRAINT provenance_chunk_source CHECK (((chunk_id IS NULL) OR (source_message_id = ('chunk:'::text || (chunk_id)::text)))),
    CONSTRAINT provenance_relation_check CHECK ((relation = ANY (ARRAY['NEW'::text, 'DUPLICATE'::text, 'REFINES'::text, 'CONTRADICTS'::text, 'CONFIRMS'::text, 'DERIVED'::text]))),
    CONSTRAINT provenance_trust_check CHECK (((trust IS NULL) OR (trust = ANY (ARRAY['user'::text, 'agent'::text, 'external'::text, 'app'::text, 'derived'::text]))))
);


--
-- Name: provenance_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.provenance ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.provenance_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: schema_migrations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schema_migrations (
    name text NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: turns; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.turns (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id text,
    agent_id text,
    session_id text,
    message_id text NOT NULL,
    role text NOT NULL,
    content text,
    said_at text,
    embedding public.vector(384),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    forgotten_at timestamp with time zone,
    content_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, COALESCE(content, ''::text))) STORED,
    source text DEFAULT 'user'::text NOT NULL,
    reverted_at timestamp with time zone,
    sensitivity text[] DEFAULT '{}'::text[] NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT turns_forgotten_means_purged CHECK ((((forgotten_at IS NULL) = (content IS NOT NULL)) AND ((forgotten_at IS NULL) OR ((embedding IS NULL) AND (sensitivity = '{}'::text[]))))),
    CONSTRAINT turns_has_scope CHECK (((user_id IS NOT NULL) OR (agent_id IS NOT NULL) OR (session_id IS NOT NULL))),
    CONSTRAINT turns_source_check CHECK ((source = ANY (ARRAY['user'::text, 'agent'::text, 'external'::text, 'app'::text])))
);


--
-- Name: turns_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.turns ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.turns_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Data for Name: api_keys; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.api_keys VALUES
	('f37a835b95f2', 'fixture-agent', 'c79bcd64df643bb92fa3072d87cea7418d409220e114debfc649c3f4fa285ba2', 'agent', 'acme:', '2026-12-12 19:04:42.946444+00', NULL, NULL, '{}');


--
-- Data for Name: audit_log; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.audit_log VALUES
	(1, 'b8e7135a-6e11-4936-b668-dde8bf2b327f', 'ADD', 'fixture', 'new fact', '{"status": "active", "relation": "NEW", "confidence": 0.9, "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "m1"}', '2026-12-12 19:04:42.896926+00', '0000000000000000000000000000000000000000000000000000000000000000', 'af15fc3573d3dc4a903fa2c19c393383c91975f3579fdd24757cec20154a2cda', 'acme:asha'),
	(2, 'd9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'ADD', 'fixture', 'new fact', '{"status": "active", "relation": "NEW", "confidence": 0.9, "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "m2"}', '2026-12-12 19:04:42.902706+00', 'af15fc3573d3dc4a903fa2c19c393383c91975f3579fdd24757cec20154a2cda', '218feb706ff641e1a8bd35fd4c375e6ba8e837791886b83cf7188ce3f88a4994', 'acme:asha'),
	(3, 'a0a83875-44fb-4a09-a7d8-b48866cd1680', 'ADD', 'fixture', 'new fact', '{"status": "active", "relation": "NEW", "confidence": 0.9, "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "m3"}', '2026-12-12 19:04:42.907502+00', '218feb706ff641e1a8bd35fd4c375e6ba8e837791886b83cf7188ce3f88a4994', '61fc0ba903bd34e21b9640675149466be69023e87ddf20783f64e6e1f0f6a2bd', 'acme:asha'),
	(4, '261cb11c-dd97-4674-a59a-3a778082f321', 'ADD', 'fixture', 'contradicts existing memory', '{"update": true, "confidence": 0.9, "contradicts": "b8e7135a-6e11-4936-b668-dde8bf2b327f", "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "m4"}', '2026-12-12 19:04:42.912254+00', '61fc0ba903bd34e21b9640675149466be69023e87ddf20783f64e6e1f0f6a2bd', 'c98e4b3b37d285e02702d48c2d7323cdae96cd642459fe1e3e9b73a65ab44da8', 'acme:asha'),
	(5, 'b8e7135a-6e11-4936-b668-dde8bf2b327f', 'SUPERSEDE', 'fixture', 'contradicted by newer fact', '{"superseded_by": "261cb11c-dd97-4674-a59a-3a778082f321", "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "m4"}', '2026-12-12 19:04:42.913278+00', 'c98e4b3b37d285e02702d48c2d7323cdae96cd642459fe1e3e9b73a65ab44da8', '83ccf2da1df55802d30d4f8423b36a7632caaa5856876554804fe524aa9960df', 'acme:asha'),
	(6, '6062052a-850e-4f4f-ba97-3462cb995f34', 'ADD', 'fixture', 'new fact', '{"status": "active", "relation": "NEW", "confidence": 0.9, "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "r1"}', '2026-12-12 19:04:42.917572+00', '83ccf2da1df55802d30d4f8423b36a7632caaa5856876554804fe524aa9960df', 'f5dd816af5bdb49d86f36574c82c911e06a5b57af634750bce411a09ddae068b', 'acme:ravi'),
	(7, '51f10b52-592a-4da6-8be6-0111000b8624', 'ADD', 'fixture', 'new fact', '{"status": "active", "relation": "NEW", "confidence": 0.9, "prompt_version": "extract-v5/classify-v3", "extractor_model": "scripted-test-model", "source_message_id": "r2"}', '2026-12-12 19:04:42.922472+00', 'f5dd816af5bdb49d86f36574c82c911e06a5b57af634750bce411a09ddae068b', '3dbdeb1da497d64d7589407cd67be7cb0bd26803a72c8147cd9d98b0273b5c3d', 'acme:ravi'),
	(8, '261cb11c-dd97-4674-a59a-3a778082f321', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 1, "graph": 0.0, "score": 0.479064, "cosine": 0.223607, "entity": 0.0, "keyword": 1.0, "recency": 0.384412, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.926393+00', '3dbdeb1da497d64d7589407cd67be7cb0bd26803a72c8147cd9d98b0273b5c3d', '86d5f840aa5ce10a69c9d7ad6cf6464c96e66eacaee0bbab896f762b58c5f83e', 'acme:asha'),
	(9, 'd9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 2, "graph": 0.0, "score": 0.259021, "cosine": 0.223607, "entity": 0.0, "keyword": 0.119828, "recency": 0.384412, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.92641+00', '86d5f840aa5ce10a69c9d7ad6cf6464c96e66eacaee0bbab896f762b58c5f83e', 'af2fc1c995aedd0c698a8acc85cc1c940035339a7e8a00816320e7916004017f', 'acme:asha'),
	(10, 'a0a83875-44fb-4a09-a7d8-b48866cd1680', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 3, "graph": 0.0, "score": 0.259021, "cosine": 0.223607, "entity": 0.0, "keyword": 0.119828, "recency": 0.384412, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.926419+00', 'af2fc1c995aedd0c698a8acc85cc1c940035339a7e8a00816320e7916004017f', 'a92179f70c0a6bd7b2df24645f418530589b69ad0fee2cbc4fbfaa2054684c75', 'acme:asha'),
	(11, 'd9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 1, "graph": 0.0, "score": 0.665, "cosine": 0.5, "entity": 0.0, "keyword": 1.0, "recency": 1.0, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.930384+00', 'a92179f70c0a6bd7b2df24645f418530589b69ad0fee2cbc4fbfaa2054684c75', '8814c6c47621006717a914310e2e3d5f3bb3648bf9812eaa6c50ea288d28d9ab', 'acme:asha'),
	(12, '261cb11c-dd97-4674-a59a-3a778082f321', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 2, "graph": 0.0, "score": 0.19, "cosine": 0.0, "entity": 0.0, "keyword": 0.0, "recency": 1.0, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.930409+00', '8814c6c47621006717a914310e2e3d5f3bb3648bf9812eaa6c50ea288d28d9ab', '44d6c690be5f91b820caa35bfebddcdf36d471258d3176273abd48ed8805c5c5', 'acme:asha'),
	(13, 'a0a83875-44fb-4a09-a7d8-b48866cd1680', 'ACCESS', 'fixture', 'returned by search', '{"k": 5, "rank": 3, "graph": 0.0, "score": 0.19, "cosine": 0.0, "entity": 0.0, "keyword": 0.0, "recency": 1.0, "confidence": 0.9, "include_history": false}', '2026-12-12 19:04:42.93042+00', '44d6c690be5f91b820caa35bfebddcdf36d471258d3176273abd48ed8805c5c5', '6150dd36afe6b26f6616cf300be3a0f61e20e272aa2317d7209f49eeef020499', 'acme:asha'),
	(14, NULL, 'ACCESS', 'fixture', 'turns returned by search', '{"turn_ids": ["30f5e046-aa12-4a47-99dd-c27267022bcf", "4b952fc7-c215-4fd5-972f-e4fe4389c840"]}', '2026-12-12 19:04:42.930427+00', '6150dd36afe6b26f6616cf300be3a0f61e20e272aa2317d7209f49eeef020499', '2eae760caeaeceaf4cd632939e4e25c6bca251f68c415c50283813219bff9293', 'acme:asha'),
	(15, '261cb11c-dd97-4674-a59a-3a778082f321', 'ACCESS', 'fixture', 'returned by listing', '{"k": 10, "rank": 1, "listed": true, "include_history": false}', '2026-12-12 19:04:42.932522+00', '2eae760caeaeceaf4cd632939e4e25c6bca251f68c415c50283813219bff9293', '80a8e630ef27c0b8e9e1869abdc9090dc924b64f25c99fa085f0e93d602fa89a', 'acme:asha'),
	(16, 'a0a83875-44fb-4a09-a7d8-b48866cd1680', 'ACCESS', 'fixture', 'returned by listing', '{"k": 10, "rank": 2, "listed": true, "include_history": false}', '2026-12-12 19:04:42.932539+00', '80a8e630ef27c0b8e9e1869abdc9090dc924b64f25c99fa085f0e93d602fa89a', '20d9ff6302792ce080c2cafc127fe1d53c89ee5eabeb097a0c1fe9dc12943879', 'acme:asha'),
	(17, 'd9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'ACCESS', 'fixture', 'returned by listing', '{"k": 10, "rank": 3, "listed": true, "include_history": false}', '2026-12-12 19:04:42.932548+00', '20d9ff6302792ce080c2cafc127fe1d53c89ee5eabeb097a0c1fe9dc12943879', '78e27bb9ff0b665964495776b8dcad87215f444c54a0f0d4cb7f7392ffa08f66', 'acme:asha'),
	(18, NULL, 'DOC_ADD', 'fixture', 'document added', '{"trust": "external", "chunks": 2, "version": 1, "byte_size": 66, "mime_type": "text/plain", "version_id": "2a2b6e8d-a54a-4e53-b35c-d9c84359e8f2", "document_id": "31920732-eab0-4e11-a520-1cb159343237", "source_type": "text", "values_removed": {}, "chunks_quarantined": 0, "replaced_version_id": null}', '2026-12-12 19:04:42.937899+00', '78e27bb9ff0b665964495776b8dcad87215f444c54a0f0d4cb7f7392ffa08f66', '21d4e9bc2c21d1786da7a428ee6ed85e3578a9db3fd400becf4bee5d5578fe00', 'acme:asha'),
	(19, NULL, 'IMPORT', 'fixture', 'email import', '{"kind": "email", "messages": 1, "import_id": "682cdc76-8206-4556-aa50-5fca61bcd221", "memory_ids": [], "facts_extracted": 1}', '2026-12-12 19:04:42.94406+00', '21d4e9bc2c21d1786da7a428ee6ed85e3578a9db3fd400becf4bee5d5578fe00', 'b08c4b6ccf590b14e7f209028c0eb718bfa10cff7ed0e3e031bdca25588c5990', 'acme:asha'),
	(20, NULL, 'CONNECTOR_CREATE', 'fixture', 'connector created', '{"type": "gmail", "connector_id": "e6d2a515-e070-4449-b21d-1c06839442eb"}', '2026-12-12 19:04:42.945922+00', 'b08c4b6ccf590b14e7f209028c0eb718bfa10cff7ed0e3e031bdca25588c5990', '5ee5c2f01c73a5fdec4c8b0032fd1900820caa07a35166588648f6e5943a0fa9', 'acme:asha'),
	(21, NULL, 'KEY_CREATE', 'fixture', 'api key created', '{"name": "fixture-agent", "role": "agent", "key_id": "f37a835b95f2", "user_prefix": "acme:", "deny_sensitivity": []}', '2026-12-12 19:04:42.948272+00', '5ee5c2f01c73a5fdec4c8b0032fd1900820caa07a35166588648f6e5943a0fa9', 'bfa5b1c01ab4e4473589b4d7c156cdbcacf35e1672ffbda7477c14dc9c030a8d', NULL),
	(22, '51f10b52-592a-4da6-8be6-0111000b8624', 'FORGET', 'fixture', 'fixture: erasure request', '{"receipt_id": "8dad9902-7ace-46b2-beb3-43e799aa4b1e"}', '2026-12-12 19:04:42.952557+00', 'bfa5b1c01ab4e4473589b4d7c156cdbcacf35e1672ffbda7477c14dc9c030a8d', '598467e9a24e614eccfac2af744e8affc57b456a591f539a16c69fe64e0bb7c7', 'acme:ravi'),
	(23, '6062052a-850e-4f4f-ba97-3462cb995f34', 'FORGET', 'fixture', 'fixture: erasure request', '{"receipt_id": "8dad9902-7ace-46b2-beb3-43e799aa4b1e"}', '2026-12-12 19:04:42.952574+00', '598467e9a24e614eccfac2af744e8affc57b456a591f539a16c69fe64e0bb7c7', 'c30eb06b6854895f4c6ef6879e310905772d437d205b21024601518e2193c475', 'acme:ravi'),
	(24, NULL, 'FORGET', 'fixture', 'fixture: erasure request', '{"graph": "none", "user_id": "acme:ravi", "receipt_id": "8dad9902-7ace-46b2-beb3-43e799aa4b1e", "profile_deleted": false, "turns_forgotten": 2, "chunks_forgotten": 0, "memories_forgotten": 2, "documents_forgotten": 0, "connectors_disconnected": 0}', '2026-12-12 19:04:42.95258+00', 'c30eb06b6854895f4c6ef6879e310905772d437d205b21024601518e2193c475', '732ab71cad3f3c6a0799d63c325ac24815a944a052a9b82bb67f9bef5c6b1e93', 'acme:ravi');


--
-- Data for Name: chunks; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.chunks VALUES
	('151e330e-4bbe-4600-b7bc-aefc58794765', '2a2b6e8d-a54a-4e53-b35c-d9c84359e8f2', '31920732-eab0-4e11-a520-1cb159343237', 'acme:asha', NULL, NULL, 0, 'Refunds take 14 days.', 'Refunds', 10, 31, '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.33333334,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.33333334,0,0,0,0,0,0,0,0.6666667,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.33333334,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.33333334,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.33333334,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 'external', 'active', '{}', '2026-12-12 19:04:42.933393+00', NULL, NULL, '2026-12-12 19:04:42.933393+00', NULL, DEFAULT, NULL),
	('6be6fa0b-cb92-4c1c-bc15-c6688d13681a', '2a2b6e8d-a54a-4e53-b35c-d9c84359e8f2', '31920732-eab0-4e11-a520-1cb159343237', 'acme:asha', NULL, NULL, 1, 'Orders ship in 2 days.', 'Shipping', 44, 66, '[0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.35355338,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 'external', 'active', '{}', '2026-12-12 19:04:42.933393+00', NULL, NULL, '2026-12-12 19:04:42.933393+00', NULL, DEFAULT, NULL);


--
-- Data for Name: connectors; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.connectors VALUES
	('e6d2a515-e070-4449-b21d-1c06839442eb', 'gmail', 'Asha''s inbox', 'acme:asha', NULL, NULL, 'active', 'fixture', '2026-12-12 19:04:42.944087+00', '2026-12-12 19:04:42.944087+00', NULL, NULL, NULL);


--
-- Data for Name: document_versions; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.document_versions VALUES
	('2a2b6e8d-a54a-4e53-b35c-d9c84359e8f2', '31920732-eab0-4e11-a520-1cb159343237', 1, '95551939d73f736b76c6da5d885af9f9105751741e405ca5f81c63075d083355', '# Refunds
Refunds take 14 days.

# Shipping
Orders ship in 2 days.', 'text/plain', 66, NULL, NULL, 'text', '1', 'current', '2026-12-12 19:04:42.933393+00', NULL, NULL, '2026-12-12 19:04:42.938304+00');


--
-- Data for Name: documents; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.documents VALUES
	('31920732-eab0-4e11-a520-1cb159343237', 'acme:asha', NULL, NULL, 'text', NULL, 'kb:policy', 'Acme policy', 'external', 'active', '{}', '2026-12-12 19:04:42.933393+00', '2026-12-12 19:04:42.933393+00', NULL, NULL, NULL);


--
-- Data for Name: imports; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.imports VALUES
	('682cdc76-8206-4556-aa50-5fca61bcd221', 'acme:asha', 'gmail:thread-1', 'email', '1', '{gmail:thread-1#e1}', 1, '2026-12-12 19:04:42.941746+00', NULL);


--
-- Data for Name: memories; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.memories VALUES
	('b8e7135a-6e11-4936-b668-dde8bf2b327f', 'acme:asha', NULL, NULL, 'User lives in Pune.', '{}', '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 0.9, 'superseded', '2026-11-01 10:00:00+00', '2026-11-01 10:00:00+00', NULL, 0, '2026-12-12 19:04:42.893347+00', 1, NULL, NULL, 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL),
	('d9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'acme:asha', NULL, NULL, 'User likes masala chai.', '{}', '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 0.9, 'active', '2026-11-01 10:00:00+00', NULL, '2026-12-12 19:04:42.928526+00', 2, '2026-12-12 19:04:42.899651+00', 1, NULL, NULL, 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL),
	('51f10b52-592a-4da6-8be6-0111000b8624', 'acme:ravi', NULL, NULL, NULL, '{}', NULL, 0.9, 'forgotten', '2026-11-01 10:00:00+00', '2026-12-12 19:04:42.948248+00', NULL, 0, '2026-12-12 19:04:42.919755+00', 1, NULL, '2026-12-12 19:04:42.948248+00', 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL),
	('261cb11c-dd97-4674-a59a-3a778082f321', 'acme:asha', NULL, NULL, 'User lives in Mumbai.', '{}', '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 0.9, 'active', '2026-11-01 10:00:00+00', NULL, '2026-12-12 19:04:42.928526+00', 2, '2026-12-12 19:04:42.909373+00', 2, 'b8e7135a-6e11-4936-b668-dde8bf2b327f', NULL, 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL),
	('a0a83875-44fb-4a09-a7d8-b48866cd1680', 'acme:asha', NULL, NULL, 'User works at Acme.', '{}', '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.5,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', 0.9, 'active', '2026-11-01 10:00:00+00', NULL, '2026-12-12 19:04:42.928526+00', 2, '2026-12-12 19:04:42.904795+00', 1, NULL, NULL, 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL),
	('6062052a-850e-4f4f-ba97-3462cb995f34', 'acme:ravi', NULL, NULL, NULL, '{}', NULL, 0.9, 'forgotten', '2026-11-01 10:00:00+00', '2026-12-12 19:04:42.948248+00', NULL, 0, '2026-12-12 19:04:42.91488+00', 1, NULL, '2026-12-12 19:04:42.948248+00', 'fact', NULL, NULL, NULL, NULL, NULL, '{}', NULL, DEFAULT, DEFAULT, 'user', true, '{}', NULL, NULL);


--
-- Data for Name: profiles; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: provenance; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.provenance OVERRIDING SYSTEM VALUE VALUES
	(1, 'b8e7135a-6e11-4936-b668-dde8bf2b327f', 'm1', 'I live in Pune.', 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.893347+00', 'NEW', 'No similar memories.', '{}', 'user', NULL, NULL),
	(2, 'd9d48f4a-721a-40bc-b9e7-35055ba10f6a', 'm2', 'I like masala chai.', 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.899651+00', 'NEW', 'unrelated', '{}', 'user', NULL, NULL),
	(3, 'a0a83875-44fb-4a09-a7d8-b48866cd1680', 'm3', 'I work at Acme as a designer.', 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.904795+00', 'NEW', 'unrelated', '{}', 'user', NULL, NULL),
	(4, '261cb11c-dd97-4674-a59a-3a778082f321', 'm4', 'I moved to Mumbai last week.', 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.909373+00', 'CONTRADICTS', 'moved', '{}', 'user', NULL, NULL),
	(5, '6062052a-850e-4f4f-ba97-3462cb995f34', 'r1', NULL, 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.91488+00', 'NEW', NULL, '{}', 'user', NULL, NULL),
	(6, '51f10b52-592a-4da6-8be6-0111000b8624', 'r2', NULL, 'scripted-test-model', 'extract-v5/classify-v3', '2026-12-12 19:04:42.919755+00', 'NEW', NULL, '{}', 'user', NULL, NULL);


--
-- Data for Name: schema_migrations; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.schema_migrations VALUES
	('0001_initial.sql', '2026-12-12 19:04:42.778776+00'),
	('0002_provenance_relation.sql', '2026-12-12 19:04:42.778776+00'),
	('0003_forget.sql', '2026-12-12 19:04:42.778776+00'),
	('0004_callers.sql', '2026-12-12 19:04:42.778776+00'),
	('0005_memory_kinds.sql', '2026-12-12 19:04:42.778776+00'),
	('0006_unconfirmed.sql', '2026-12-12 19:04:42.778776+00'),
	('0007_original_language.sql', '2026-12-12 19:04:42.778776+00'),
	('0008_kinds_metadata_expiry.sql', '2026-12-12 19:04:42.778776+00'),
	('0009_audit_events.sql', '2026-12-12 19:04:42.778776+00'),
	('0010_api_keys.sql', '2026-12-12 19:04:42.778776+00'),
	('0011_turns.sql', '2026-12-12 19:04:42.778776+00'),
	('0012_keyword_search.sql', '2026-12-12 19:04:42.778776+00'),
	('0013_trust_and_quarantine.sql', '2026-12-12 19:04:42.778776+00'),
	('0014_profiles.sql', '2026-12-12 19:04:42.778776+00'),
	('0015_unreconciled.sql', '2026-12-12 19:04:42.778776+00'),
	('0016_previous_version_index.sql', '2026-12-12 19:04:42.778776+00'),
	('0017_index_tuning.sql', '2026-12-12 19:04:42.778776+00'),
	('0018_caller_user_ids.sql', '2026-12-12 19:04:42.778776+00'),
	('0019_sensitivity.sql', '2026-12-12 19:04:42.778776+00'),
	('0020_screening_gaps.sql', '2026-12-12 19:04:42.778776+00'),
	('0021_turn_order.sql', '2026-12-12 19:04:42.778776+00'),
	('0022_remove_voice.sql', '2026-12-12 19:04:42.778776+00'),
	('0023_imports.sql', '2026-12-12 19:04:42.778776+00'),
	('0024_valid_until.sql', '2026-12-12 19:04:42.778776+00'),
	('0025_documents.sql', '2026-12-12 19:04:42.778776+00'),
	('0026_document_versions_current.sql', '2026-12-12 19:04:42.778776+00'),
	('0027_chunk_extraction.sql', '2026-12-12 19:04:42.778776+00'),
	('0028_document_cascades.sql', '2026-12-12 19:04:42.778776+00'),
	('0029_connectors.sql', '2026-12-12 19:04:42.778776+00');


--
-- Data for Name: turns; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.turns OVERRIDING SYSTEM VALUE VALUES
	('4b952fc7-c215-4fd5-972f-e4fe4389c840', 'acme:asha', NULL, NULL, 'm1', 'user', 'I live in Pune.', '2026-11-01 10:00', '[0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', '2026-12-12 19:04:42.889235+00', NULL, DEFAULT, 'user', NULL, '{}', 1),
	('30f5e046-aa12-4a47-99dd-c27267022bcf', 'acme:asha', NULL, NULL, 'm2', 'user', 'I like masala chai.', '2026-11-01 10:00', '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.31622776,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', '2026-12-12 19:04:42.897454+00', NULL, DEFAULT, 'user', NULL, '{}', 2),
	('686fba1f-f156-47af-bab6-10344e556f5b', 'acme:asha', NULL, NULL, 'm3', 'user', 'I work at Acme as a designer.', '2026-11-01 10:00', '[0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.2773501,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', '2026-12-12 19:04:42.903177+00', NULL, DEFAULT, 'user', NULL, '{}', 3),
	('9bfda8b1-9d1e-4533-935f-387ed8c59857', 'acme:asha', NULL, NULL, 'm4', 'user', 'I moved to Mumbai last week.', '2026-11-01 10:00', '[0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0.28867513,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.28867513,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', '2026-12-12 19:04:42.908098+00', NULL, DEFAULT, 'user', NULL, '{}', 4),
	('057c8256-1371-4af9-8305-6861c71f2038', 'acme:ravi', NULL, NULL, 'r1', 'user', NULL, '2026-11-01 10:00', NULL, '2026-12-12 19:04:42.913388+00', '2026-12-12 19:04:42.948248+00', DEFAULT, 'user', NULL, '{}', 5),
	('6671c436-40de-40c7-887f-42240cded2f6', 'acme:asha', NULL, NULL, 'gmail:thread-1#e1', 'user', 'Please send the blue kettle.', NULL, '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.40824828,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.40824828,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.40824828,0,0,0,0,0,0.40824828,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.40824828,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0.40824828,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]', '2026-12-12 19:04:42.940972+00', NULL, DEFAULT, 'user', NULL, '{}', 7),
	('32a62a03-f125-43ff-9c25-ae05c0688b38', 'acme:ravi', NULL, NULL, 'r2', 'user', NULL, '2026-11-01 10:00', NULL, '2026-12-12 19:04:42.917918+00', '2026-12-12 19:04:42.948248+00', DEFAULT, 'user', NULL, '{}', 6);


--
-- Name: provenance_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.provenance_id_seq', 6, true);


--
-- Name: turns_seq_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.turns_seq_seq', 7, true);


--
-- Name: api_keys api_keys_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_keys
    ADD CONSTRAINT api_keys_name_key UNIQUE (name);


--
-- Name: api_keys api_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_keys
    ADD CONSTRAINT api_keys_pkey PRIMARY KEY (id);


--
-- Name: audit_log audit_log_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_hash_key UNIQUE (hash);


--
-- Name: audit_log audit_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_pkey PRIMARY KEY (seq);


--
-- Name: chunks chunks_ordinal; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chunks
    ADD CONSTRAINT chunks_ordinal UNIQUE (document_version_id, ordinal);


--
-- Name: chunks chunks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chunks
    ADD CONSTRAINT chunks_pkey PRIMARY KEY (id);


--
-- Name: connectors connectors_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connectors
    ADD CONSTRAINT connectors_pkey PRIMARY KEY (id);


--
-- Name: document_versions document_versions_number; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_versions
    ADD CONSTRAINT document_versions_number UNIQUE (document_id, version);


--
-- Name: document_versions document_versions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_versions
    ADD CONSTRAINT document_versions_pkey PRIMARY KEY (id);


--
-- Name: documents documents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.documents
    ADD CONSTRAINT documents_pkey PRIMARY KEY (id);


--
-- Name: imports imports_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imports
    ADD CONSTRAINT imports_pkey PRIMARY KEY (id);


--
-- Name: memories memories_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memories
    ADD CONSTRAINT memories_pkey PRIMARY KEY (id);


--
-- Name: profiles profiles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.profiles
    ADD CONSTRAINT profiles_pkey PRIMARY KEY (user_id);


--
-- Name: provenance provenance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provenance
    ADD CONSTRAINT provenance_pkey PRIMARY KEY (id);


--
-- Name: schema_migrations schema_migrations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schema_migrations
    ADD CONSTRAINT schema_migrations_pkey PRIMARY KEY (name);


--
-- Name: turns turns_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.turns
    ADD CONSTRAINT turns_pkey PRIMARY KEY (id);


--
-- Name: audit_log_document_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_log_document_idx ON public.audit_log USING btree (((payload_json ->> 'document_id'::text))) WHERE (payload_json ? 'document_id'::text);


--
-- Name: audit_log_memory_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_log_memory_idx ON public.audit_log USING btree (memory_id);


--
-- Name: audit_log_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_log_user_idx ON public.audit_log USING btree (user_id, seq) WHERE (user_id IS NOT NULL);


--
-- Name: chunks_agent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_agent_idx ON public.chunks USING btree (agent_id, status) WHERE (forgotten_at IS NULL);


--
-- Name: chunks_document_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_document_idx ON public.chunks USING btree (document_id);


--
-- Name: chunks_expires_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_expires_idx ON public.chunks USING btree (expires_at) WHERE ((expires_at IS NOT NULL) AND (forgotten_at IS NULL));


--
-- Name: chunks_session_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_session_idx ON public.chunks USING btree (session_id, status) WHERE (forgotten_at IS NULL);


--
-- Name: chunks_text_tsv_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_text_tsv_idx ON public.chunks USING gin (text_tsv);


--
-- Name: chunks_to_extract_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_to_extract_idx ON public.chunks USING btree (document_version_id) WHERE ((facts_extracted_at IS NULL) AND (status = 'active'::text));


--
-- Name: chunks_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_user_idx ON public.chunks USING btree (user_id, status) WHERE (forgotten_at IS NULL);


--
-- Name: chunks_version_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX chunks_version_idx ON public.chunks USING btree (document_version_id);


--
-- Name: connectors_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX connectors_user_idx ON public.connectors USING btree (user_id, status);


--
-- Name: document_versions_hash_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX document_versions_hash_idx ON public.document_versions USING btree (document_id, content_hash) WHERE (content_hash IS NOT NULL);


--
-- Name: document_versions_one_current_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX document_versions_one_current_idx ON public.document_versions USING btree (document_id) WHERE (status = 'current'::text);


--
-- Name: documents_connector_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX documents_connector_idx ON public.documents USING btree (connector_id) WHERE (connector_id IS NOT NULL);


--
-- Name: documents_expires_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX documents_expires_idx ON public.documents USING btree (expires_at) WHERE ((expires_at IS NOT NULL) AND (status <> 'forgotten'::text));


--
-- Name: documents_external_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX documents_external_idx ON public.documents USING btree (user_id, agent_id, session_id, external_id) NULLS NOT DISTINCT WHERE (external_id IS NOT NULL);


--
-- Name: documents_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX documents_user_idx ON public.documents USING btree (user_id, status);


--
-- Name: imports_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX imports_user_idx ON public.imports USING btree (user_id, kind, imported_at DESC);


--
-- Name: imports_version_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX imports_version_idx ON public.imports USING btree (user_id, source_id, version) WHERE (reverted_at IS NULL);


--
-- Name: memories_agent_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_agent_status_idx ON public.memories USING btree (agent_id, status);


--
-- Name: memories_entities_lower_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_entities_lower_idx ON public.memories USING gin (entities_lower);


--
-- Name: memories_expires_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_expires_idx ON public.memories USING btree (expires_at) WHERE ((expires_at IS NOT NULL) AND (status <> 'forgotten'::text));


--
-- Name: memories_metadata_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_metadata_idx ON public.memories USING gin (metadata);


--
-- Name: memories_open_items_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_open_items_idx ON public.memories USING btree (user_id, kind) WHERE (item_state = 'open'::text);


--
-- Name: memories_previous_version_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_previous_version_idx ON public.memories USING btree (previous_version_id) WHERE (previous_version_id IS NOT NULL);


--
-- Name: memories_sensitivity_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_sensitivity_idx ON public.memories USING gin (sensitivity) WHERE (sensitivity <> '{}'::text[]);


--
-- Name: memories_session_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_session_status_idx ON public.memories USING btree (session_id, status) WHERE (session_id IS NOT NULL);


--
-- Name: memories_source_changed_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_source_changed_idx ON public.memories USING btree (user_id) WHERE (source_changed_at IS NOT NULL);


--
-- Name: memories_text_tsv_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_text_tsv_idx ON public.memories USING gin (text_tsv);


--
-- Name: memories_user_kind_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_user_kind_status_idx ON public.memories USING btree (user_id, kind, status);


--
-- Name: memories_user_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX memories_user_status_idx ON public.memories USING btree (user_id, status);


--
-- Name: provenance_chunk_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX provenance_chunk_idx ON public.provenance USING btree (chunk_id) WHERE (chunk_id IS NOT NULL);


--
-- Name: provenance_memory_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX provenance_memory_idx ON public.provenance USING btree (memory_id);


--
-- Name: provenance_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX provenance_source_idx ON public.provenance USING btree (source_message_id);


--
-- Name: turns_agent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX turns_agent_idx ON public.turns USING btree (agent_id) WHERE (forgotten_at IS NULL);


--
-- Name: turns_content_tsv_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX turns_content_tsv_idx ON public.turns USING gin (content_tsv);


--
-- Name: turns_session_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX turns_session_idx ON public.turns USING btree (session_id) WHERE ((forgotten_at IS NULL) AND (session_id IS NOT NULL));


--
-- Name: turns_user_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX turns_user_idx ON public.turns USING btree (user_id) WHERE (forgotten_at IS NULL);


--
-- Name: turns_user_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX turns_user_seq_idx ON public.turns USING btree (user_id, seq) WHERE (forgotten_at IS NULL);


--
-- Name: audit_log audit_log_append_only; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_append_only BEFORE DELETE OR UPDATE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.audit_log_reject_change();


--
-- Name: audit_log audit_log_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log FOR EACH STATEMENT EXECUTE FUNCTION public.audit_log_reject_change();


--
-- Name: chunks chunks_document_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chunks
    ADD CONSTRAINT chunks_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id);


--
-- Name: chunks chunks_document_version_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chunks
    ADD CONSTRAINT chunks_document_version_id_fkey FOREIGN KEY (document_version_id) REFERENCES public.document_versions(id);


--
-- Name: document_versions document_versions_document_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_versions
    ADD CONSTRAINT document_versions_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id);


--
-- Name: documents documents_connector_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.documents
    ADD CONSTRAINT documents_connector_fk FOREIGN KEY (connector_id) REFERENCES public.connectors(id);


--
-- Name: memories memories_previous_version_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memories
    ADD CONSTRAINT memories_previous_version_id_fkey FOREIGN KEY (previous_version_id) REFERENCES public.memories(id);


--
-- Name: provenance provenance_chunk_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provenance
    ADD CONSTRAINT provenance_chunk_id_fkey FOREIGN KEY (chunk_id) REFERENCES public.chunks(id);


--
-- Name: provenance provenance_memory_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provenance
    ADD CONSTRAINT provenance_memory_id_fkey FOREIGN KEY (memory_id) REFERENCES public.memories(id);


--
-- PostgreSQL database dump complete
--


