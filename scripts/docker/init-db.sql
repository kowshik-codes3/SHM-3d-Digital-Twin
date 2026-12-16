-- Initialize test database, TimescaleDB extensions, and non-superuser runtime role
CREATE DATABASE shm_digital_twin_test;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shm_app') THEN
        CREATE ROLE shm_app LOGIN PASSWORD 'shm_app_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    END IF;
END $$;

\c shm_digital_twin;
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

\c shm_digital_twin_test;
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;
