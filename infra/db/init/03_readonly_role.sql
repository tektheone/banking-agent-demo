-- Read-only login used by the MCP servers. The MCP tools never write, and this
-- role makes that a database guarantee rather than a code convention.
-- The password is a local-demo value, not a secret.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'bank_reader') THEN
        CREATE ROLE bank_reader LOGIN PASSWORD 'bank_reader_local_only';
    END IF;
END
$$;

ALTER ROLE bank_reader SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA public TO bank_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO bank_reader;
