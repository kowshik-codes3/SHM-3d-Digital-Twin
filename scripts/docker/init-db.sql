-- Initialize test database and TimescaleDB extensions
CREATE DATABASE shm_digital_twin_test;

\c shm_digital_twin;
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

\c shm_digital_twin_test;
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;
