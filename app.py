"""
Internal support ticketing platform (Databricks App).

Users can create support tickets, post messages on them, and update ticket
status. All operational data is stored in Lakebase (Databricks-managed
Postgres).

Schema (created automatically on first request):

    tickets
        ticket_id   SERIAL PRIMARY KEY
        title       TEXT NOT NULL
        status      TEXT ('open' | 'in_progress' | 'resolved')
        priority    TEXT ('low' | 'medium' | 'high' | 'urgent')
        created_by  TEXT NOT NULL
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()

    ticket_messages
        message_id   SERIAL PRIMARY KEY
        ticket_id    INTEGER NOT NULL REFERENCES tickets (ticket_id)
        message_text TEXT NOT NULL
        author       TEXT NOT NULL
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()

Sample data (3 tickets, 2+ messages each, mixed statuses) is seeded the first
time the app runs against an empty database.

Setup:
    Store the Lakebase Postgres connection URL as a Databricks secret
    (default scope "database", key "lakebase-url"):
        postgresql://role:password@host:5432/databricks_postgres?sslmode=require

Run locally:
    python app.py
Deploy as a Databricks App (see app.yaml).
"""

import logging
import os

from databricks.sdk import WorkspaceClient
from flask import Flask, jsonify, render_template, request

from lakebase import get_connection, run_query, run_write

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ticketing-app")

app = Flask(__name__)
_w = WorkspaceClient()

ALLOWED_STATUSES = ("open", "in_progress", "resolved")
ALLOWED_PRIORITIES = ("low", "medium", "high", "urgent")


# ---------------------------------------------------------------------------
# Schema + sample data
# ---------------------------------------------------------------------------

SEED_TICKETS = [
    # (title, status, priority, created_by)
    ("Login page returns 500 error for some users", "open", "high", "alice@example.com"),
    ("Cannot export the monthly usage report to CSV", "in_progress", "medium", "bob@example.com"),
    ("Need additional seats for the analytics team", "resolved", "low", "carol@example.com"),
]

SEED_MESSAGES = [
    # (ticket number, message_text, author)
    (1, "The login page started returning 500 errors around 9:00 UTC this morning.", "alice@example.com"),
    (1, "Investigating now - early signs point to an expired auth certificate.", "helpdesk@example.com"),
    (2, "The 'Export CSV' button downloads an empty file for December.", "bob@example.com"),
    (2, "We can reproduce it; a fix is currently in progress.", "helpdesk@example.com"),
    (3, "Could you raise our workspace seat limit from 10 to 15?", "carol@example.com"),
    (3, "Done - the extra seats are active on your workspace.", "helpdesk@example.com"),
    (3, "Confirmed, all 15 seats are available. Thanks for the quick help!", "carol@example.com"),
]


def ensure_schema():
    """Create the tickets tables if they don't exist yet, then seed samples."""
    run_write(
        """
        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id  SERIAL PRIMARY KEY,
            title      TEXT NOT NULL,
            status     TEXT NOT NULL DEFAULT 'open'
                       CHECK (status IN ('open', 'in_progress', 'resolved')),
            created_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    run_write(
        "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS priority TEXT DEFAULT 'medium'"
    )
    # The foreign key guarantees every message references a real ticket.
    run_write(
        """
        CREATE TABLE IF NOT EXISTS ticket_messages (
            message_id   SERIAL PRIMARY KEY,
            ticket_id    INTEGER NOT NULL
                         REFERENCES tickets (ticket_id) ON DELETE CASCADE,
            message_text TEXT NOT NULL,
            author       TEXT NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    run_write(
        "CREATE INDEX IF NOT EXISTS idx_ticket_messages_ticket_id "
        "ON ticket_messages (ticket_id)"
    )
    _seed_sample_data()


def _seed_sample_data():
    """Insert the required sample data, but only into an empty tickets table."""
    if run_query("SELECT 1 AS present FROM tickets LIMIT 1"):
        return  # already has data
    with get_connection() as conn, conn.cursor() as cur:
        for title, status, priority, created_by in SEED_TICKETS:
            cur.execute(
                "INSERT INTO tickets (title, status, priority, created_by) VALUES (%s, %s, %s, %s)",
                (title, status, priority, created_by),
            )
        for ticket_no, message_text, author in SEED_MESSAGES:
            cur.execute(
                """
                INSERT INTO ticket_messages (ticket_id, message_text, author)
                VALUES (%s, %s, %s)
                """,
                (ticket_no, message_text, author),
            )
        conn.commit()
    logger.info("Seeded sample tickets and messages into Lakebase")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _current_user_email() -> str:
    """Resolve the current user's email.

    Databricks Apps inject the logged-in user's identity via the
    X-Forwarded-Email header on every request. Fall back to the Databricks
    SDK's current_user API for local development where that header isn't set.
    """
    header_email = request.headers.get("X-Forwarded-Email")
    if header_email:
        return header_email
    return _w.current_user.me().user_name


@app.errorhandler(Exception)
def handle_exception(err):
    """Ensure all unhandled errors return JSON (not an HTML error page)."""
    logger.exception("Unhandled exception while processing request")
    status_code = getattr(err, "code", 500)
    if not isinstance(status_code, int):
        status_code = 500
    return jsonify({"error": str(err)}), status_code


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    """Single-page UI: create tickets, browse them, read/post messages."""
    return render_template("index.html")


@app.route("/stats")
def ticket_stats():
    """Return ticket totals by status and priority for the dashboard."""
    ensure_schema()
    stats = run_query(
        """
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE status = 'open') AS open,
               COUNT(*) FILTER (WHERE status = 'in_progress') AS in_progress,
               COUNT(*) FILTER (WHERE status = 'resolved') AS resolved,
               COUNT(*) FILTER (WHERE priority = 'low') AS low,
               COUNT(*) FILTER (WHERE priority = 'medium') AS medium,
               COUNT(*) FILTER (WHERE priority = 'high') AS high,
               COUNT(*) FILTER (WHERE priority = 'urgent') AS urgent
        FROM tickets
        """
    )[0]
    return jsonify(stats)


@app.route("/tickets", methods=["GET"])
def list_tickets():
    """List tickets, newest first, with message counts and optional status filter."""
    ensure_schema()
    status = request.args.get("status", "")
    if status and status not in ALLOWED_STATUSES:
        return jsonify({
            "error": f"Unknown status filter. Use one of: {', '.join(ALLOWED_STATUSES)}.",
            "field": "status",
        }), 400
    params = ()
    status_clause = ""
    if status:
        status_clause = "WHERE t.status = %s"
        params = (status,)
    rows = run_query(
        f"""
        SELECT t.ticket_id, t.title, t.status, t.priority, t.created_by, t.created_at,
               COUNT(m.message_id) AS message_count
        FROM tickets t
        LEFT JOIN ticket_messages m ON m.ticket_id = t.ticket_id
        {status_clause}
        GROUP BY t.ticket_id
        ORDER BY t.created_at DESC, t.ticket_id DESC
        """,
        params,
    )
    return jsonify(rows)


@app.route("/tickets", methods=["POST"])
def create_ticket():
    """Create a new ticket. Body: {"title": str, "status": str?, "created_by": str?}."""
    ensure_schema()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({
            "error": "Request body must be valid JSON with a title field.",
            "field": "title",
        }), 400
    payload = payload or {}
    title = (payload.get("title") or "").strip()
    status = (payload.get("status") or "open").strip()
    priority = (payload.get("priority") or "medium").strip()
    created_by = (payload.get("created_by") or _current_user_email()).strip()

    if not title or len(title) > 200:
        return jsonify({
            "error": "Title is required and must be 200 characters or fewer.",
            "field": "title",
        }), 400
    if status not in ALLOWED_STATUSES:
        return jsonify({
            "error": f"Status must be one of: {', '.join(ALLOWED_STATUSES)}.",
            "field": "status",
        }), 400
    if priority not in ALLOWED_PRIORITIES:
        return jsonify({
            "error": f"Priority must be one of: {', '.join(ALLOWED_PRIORITIES)}.",
            "field": "priority",
        }), 400
    if len(created_by) > 200:
        return jsonify({
            "error": "Created by must be 200 characters or fewer.",
            "field": "created_by",
        }), 400

    ticket = run_query(
        """
        INSERT INTO tickets (title, status, priority, created_by)
        VALUES (%s, %s, %s, %s)
        RETURNING ticket_id, title, status, priority, created_by, created_at
        """,
        (title, status, priority, created_by),
    )[0]
    return jsonify(ticket), 201


@app.route("/tickets/<int:ticket_id>", methods=["GET"])
def get_ticket(ticket_id):
    """Return one ticket together with its messages, oldest first."""
    ensure_schema()
    tickets = run_query(
        """
        SELECT ticket_id, title, status, priority, created_by, created_at
        FROM tickets WHERE ticket_id = %s
        """,
        (ticket_id,),
    )
    if not tickets:
        return jsonify({"error": f"ticket {ticket_id} not found"}), 404

    messages = run_query(
        """
        SELECT message_id, ticket_id, message_text, author, created_at
        FROM ticket_messages
        WHERE ticket_id = %s
        ORDER BY created_at ASC, message_id ASC
        """,
        (ticket_id,),
    )
    ticket = tickets[0]
    ticket["messages"] = messages
    return jsonify(ticket)


@app.route("/tickets/<int:ticket_id>/priority", methods=["PATCH"])
def update_ticket_priority(ticket_id):
    """Update a ticket priority. Body: {"priority": "low" | "medium" | "high" | "urgent"}."""
    ensure_schema()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({
            "error": "Request body must be valid JSON with a priority field.",
            "field": "priority",
        }), 400
    priority = (payload.get("priority") or "").strip()
    if priority not in ALLOWED_PRIORITIES:
        return jsonify({
            "error": f"Priority must be one of: {', '.join(ALLOWED_PRIORITIES)}.",
            "field": "priority",
        }), 400
    updated = run_write(
        "UPDATE tickets SET priority = %s WHERE ticket_id = %s",
        (priority, ticket_id),
    )
    if not updated:
        return jsonify({"error": f"Ticket {ticket_id} was not found."}), 404
    return jsonify({"ticket_id": ticket_id, "priority": priority})


@app.route("/tickets/<int:ticket_id>", methods=["DELETE"])
def delete_ticket(ticket_id):
    """Delete a ticket and its messages; the UI asks for confirmation first."""
    ensure_schema()
    deleted = run_write("DELETE FROM tickets WHERE ticket_id = %s", (ticket_id,))
    if not deleted:
        return jsonify({"error": f"Ticket {ticket_id} was not found."}), 404
    return "", 204


@app.route("/tickets/<int:ticket_id>/messages", methods=["POST"])
def add_message(ticket_id):
    """Add a message to a ticket. Body: {"message_text": str, "author": str?}."""
    ensure_schema()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({
            "error": "Request body must be valid JSON with a message_text field.",
            "field": "message_text",
        }), 400
    payload = payload or {}
    message_text = (payload.get("message_text") or "").strip()
    author = (payload.get("author") or _current_user_email()).strip()

    if not message_text or len(message_text) > 2000:
        return jsonify({
            "error": "Message is required and must be 2000 characters or fewer.",
            "field": "message_text",
        }), 400
    if len(author) > 200:
        return jsonify({
            "error": "Author must be 200 characters or fewer.",
            "field": "author",
        }), 400

    # The FK would reject it anyway; check first for a friendly 404.
    if not run_query("SELECT 1 AS present FROM tickets WHERE ticket_id = %s", (ticket_id,)):
        return jsonify({"error": f"ticket {ticket_id} not found"}), 404

    message = run_query(
        """
        INSERT INTO ticket_messages (ticket_id, message_text, author)
        VALUES (%s, %s, %s)
        RETURNING message_id, ticket_id, message_text, author, created_at
        """,
        (ticket_id, message_text, author),
    )[0]
    return jsonify(message), 201


@app.route("/tickets/<int:ticket_id>/status", methods=["PATCH"])
def update_ticket_status(ticket_id):
    """Update a ticket's status. Body: {"status": "open" | "in_progress" | "resolved"}."""
    ensure_schema()
    payload = request.get_json(silent=True) or {}
    status = (payload.get("status") or "").strip()
    if status not in ALLOWED_STATUSES:
        return jsonify({
            "error": f"Status must be one of: {', '.join(ALLOWED_STATUSES)}.",
            "field": "status",
        }), 400

    updated = run_write(
        "UPDATE tickets SET status = %s WHERE ticket_id = %s",
        (status, ticket_id),
    )
    if not updated:
        return jsonify({"error": f"ticket {ticket_id} not found"}), 404

    ticket = run_query(
        """
        SELECT ticket_id, title, status, priority, created_by, created_at
        FROM tickets WHERE ticket_id = %s
        """,
        (ticket_id,),
    )[0]
    return jsonify(ticket)


if __name__ == "__main__":
    ensure_schema()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))

