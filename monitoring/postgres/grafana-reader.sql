-- Read-only login of Grafana's PostgreSQL data source, created or updated by the
-- docker-compose service `grafana-db-init` (profile `monitoring`) before Grafana starts.
-- Idempotent: the password follows GRAFANA_DB_PASSWORD in .env at every start.
--
-- Grafana: "the database user you specify should have only SELECT permissions on the
-- relevant schemas and tables. Grafana does not validate the safety of queries"
-- (https://grafana.com/docs/grafana/latest/datasources/postgres/configure/).
\set ON_ERROR_STOP on
\getenv reader_password GRAFANA_DB_PASSWORD

SELECT 'CREATE ROLE grafana_reader'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_reader') \gexec

ALTER ROLE grafana_reader
    WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
    PASSWORD :'reader_password';
-- Every session is read-only and bounded in time.
ALTER ROLE grafana_reader SET default_transaction_read_only = on;
ALTER ROLE grafana_reader SET statement_timeout = '30s';

GRANT CONNECT ON DATABASE arbitrage TO grafana_reader;
GRANT USAGE ON SCHEMA public TO grafana_reader;
-- Tables and views that exist now, and those the engine creates later (migrations,
-- daily partitions of spread_samples).
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE arbitrage IN SCHEMA public
    GRANT SELECT ON TABLES TO grafana_reader;
