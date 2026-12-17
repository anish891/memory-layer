-- The highest trust a key's writes may claim (audit SEC-006). Trust is otherwise taken
-- from what the caller says: role "user" is the person's own words. A key that relays
-- text it doesn't vouch for (a bot reading email, a tool runner) can be capped at
-- "agent" or "external", as the MCP tools are by MEMORY_LAYER_MCP_TRUST. NULL: no cap,
-- as every key before this.
ALTER TABLE api_keys
    ADD COLUMN trust_ceiling text CHECK (trust_ceiling IN ('user', 'agent', 'external'));
