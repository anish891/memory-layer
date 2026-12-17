-- What a key may do, and until when.
--   access: read (search, list, explain, export nothing), write (also add, confirm,
--   reject, documents, imports, connectors, events), or erase (also forget, revert,
--   delete documents, disconnect connectors). Keys made before this keep everything
--   they could do: erase.
--   expires_at: after it the key is refused, as a revoked one is. NULL: no expiry.
ALTER TABLE api_keys
    ADD COLUMN access text NOT NULL DEFAULT 'erase'
        CHECK (access IN ('read', 'write', 'erase')),
    ADD COLUMN expires_at timestamptz;
