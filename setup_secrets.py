"""
One-time setup script for the ticketing app: creates the Databricks secret
scope (if needed), stores the Lakebase Postgres connection URL, and grants
the "users" group read access. Run locally with the Databricks CLI
configured or from a notebook; never commit the resulting secret value.

Usage:
    python setup_secrets.py
"""
import os
import getpass

from databricks.sdk import WorkspaceClient
from databricks.sdk.service import workspace

w = WorkspaceClient()

scope = os.environ.get("LAKEBASE_SECRET_SCOPE", "database")
key = os.environ.get("LAKEBASE_SECRET_KEY", "lakebase-url")

try:
    w.secrets.create_scope(scope=scope)
except Exception as exc:
    # Keep the script re-runnable when the scope already exists.
    if "already exists" not in str(exc).lower():
        raise

w.secrets.put_secret(
    scope=scope,
    key=key,
    string_value=getpass.getpass("Paste your Lakebase Postgres connection URL: "),
)

w.secrets.put_acl(
    scope=scope,
    principal="users",
    permission=workspace.AclPermission.READ,
)

print(f"Stored secret '{key}' in scope '{scope}' and granted 'users' READ access.")
