"""Initialize CI PostgreSQL/TimescaleDB databases and Stage 8 roles (shm_admin, shm_app)."""

from __future__ import annotations

import os
import sys
import psycopg2
from psycopg2 import sql


def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def main() -> int:
    host = os.environ.get("PGHOST", "127.0.0.1")
    port = int(os.environ.get("PGPORT", "5433"))
    admin_user = os.environ.get("POSTGRES_USER", "shm_admin")
    admin_pass = _require_env("POSTGRES_PASSWORD")
    app_user = os.environ.get("DATABASE_APP_USER", "shm_app")
    app_pass = _require_env("DATABASE_APP_PASSWORD")

    conn = psycopg2.connect(host=host, port=port, dbname="shm_digital_twin", user=admin_user, password=admin_pass)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'shm_digital_twin_test'")
            if cur.fetchone() is None:
                cur.execute("CREATE DATABASE shm_digital_twin_test OWNER shm_admin")

            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_user,))
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS").format(
                        sql.Identifier(app_user)
                    ),
                    (app_pass,),
                )
            else:
                cur.execute(
                    sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS").format(
                        sql.Identifier(app_user)
                    ),
                    (app_pass,),
                )
    finally:
        conn.close()

    for dbname in ("shm_digital_twin", "shm_digital_twin_test"):
        c_db = psycopg2.connect(host=host, port=port, dbname=dbname, user=admin_user, password=admin_pass)
        c_db.autocommit = True
        try:
            with c_db.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;")
                cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb';")
                ver = cur.fetchone()
                print(f"[CI DB] {dbname}: timescaledb={ver[0] if ver else 'MISSING'}")
        finally:
            c_db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
