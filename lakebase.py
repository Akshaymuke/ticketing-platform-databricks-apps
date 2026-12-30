"""
Lakebase (Databricks-managed Postgres) connection helpers for the ticketing app.

The connection URL is stored as a Databricks secret (default scope "database",
key "lakebase-url"):

    postgresql://role:password@host:5432/databricks_postgres?sslmode=require
"""

import base64
import os
from contextlib import contextmanager

import psycopg2
from databricks.sdk import WorkspaceClient
from psycopg2.extras import RealDictCursor

_w = WorkspaceClient()

_LAKEBASE_SCOPE = os.environ.get("LAKEBASE_SECRET_SCOPE", "database")
_LAKEBASE_KEY = os.environ.get("LAKEBASE_SECRET_KEY", "lakebase-url")


def _lakebase_url() -> str:
    """Fetch and decode the Lakebase connection URL from the secret scope."""
    secret = _w.secrets.get_secret(scope=_LAKEBASE_SCOPE, key=_LAKEBASE_KEY)
    return base64.b64decode(secret.value).decode("utf-8")


@contextmanager
def get_connection():
    """Yield a psycopg2 connection whose rows behave like dicts."""
    conn = psycopg2.connect(_lakebase_url(), cursor_factory=RealDictCursor)
    try:
        yield conn
    finally:
        conn.close()


def run_query(sql: str, params: tuple | None = None) -> list[dict]:
    """Run a statement and return its rows (SELECTs and INSERT ... RETURNING).

    The commit() is a no-op for pure reads but persists RETURNING writes.
    """
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = [dict(row) for row in cur.fetchall()]
        conn.commit()
        return rows


def run_write(sql: str, params: tuple | None = None) -> int:
    """Run an INSERT/UPDATE/DELETE (or DDL) and return the affected row count."""
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        conn.commit()
        return cur.rowcount
