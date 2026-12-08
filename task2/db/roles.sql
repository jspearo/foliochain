-- Task 2 roles. Runs once on a fresh volume, after schema.sql, as the admin role foliochain_admin (the image's
-- POSTGRES_USER, the owner of every table). No password is set here: stack.ps1 (and the DB check) set both
-- passwords after start as SCRAM verifiers over docker exec stdin, so no plaintext password is ever stored.
-- Until then foliochain_reader has no password at all and cannot log in over TCP (pg_hba.conf requires SCRAM).

-- Nobody but the admin may connect to, or create temporary tables in, any database by default.
REVOKE ALL ON DATABASE foliochain FROM PUBLIC;
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
REVOKE ALL ON DATABASE template1 FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
-- Large objects are stored data that needs no table or schema privilege: nobody but the admin may create, write,
-- truncate or remove one in this database (lo_import is the admin's only already).
REVOKE EXECUTE ON FUNCTION
    pg_catalog.lo_creat(integer),
    pg_catalog.lo_create(oid),
    pg_catalog.lo_from_bytea(oid, bytea),
    pg_catalog.lo_put(oid, bigint, bytea),
    pg_catalog.lowrite(integer, bytea),
    pg_catalog.lo_truncate(integer, integer),
    pg_catalog.lo_truncate64(integer, bigint),
    pg_catalog.lo_unlink(oid)
FROM PUBLIC;

-- Read-only role for the agents: its privileges alone keep it read-only, the read-only default is only a guard.
CREATE ROLE foliochain_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE foliochain_reader SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE foliochain TO foliochain_reader;
GRANT USAGE ON SCHEMA public TO foliochain_reader;
GRANT SELECT ON suppliers, expected_suppliers, documents TO foliochain_reader;
GRANT SELECT ON month_totals, vat_by_rate, missing_expected_suppliers TO foliochain_reader;
