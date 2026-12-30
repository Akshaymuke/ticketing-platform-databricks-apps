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
from flask import Flask, jsonify, render_template_string, request

from lakebase import get_connection, run_query, run_write

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ticketing-app")

app = Flask(__name__)
_w = WorkspaceClient()

ALLOWED_STATUSES = ("open", "in_progress", "resolved")


# ---------------------------------------------------------------------------
# Schema + sample data
# ---------------------------------------------------------------------------

SEED_TICKETS = [
    # (title, status, created_by)
    ("Login page returns 500 error for some users", "open", "alice@example.com"),
    ("Cannot export the monthly usage report to CSV", "in_progress", "bob@example.com"),
    ("Need additional seats for the analytics team", "resolved", "carol@example.com"),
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
        for title, status, created_by in SEED_TICKETS:
            cur.execute(
                "INSERT INTO tickets (title, status, created_by) VALUES (%s, %s, %s)",
                (title, status, created_by),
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
    return render_template_string(INDEX_HTML)


@app.route("/tickets", methods=["GET"])
def list_tickets():
    """List all tickets, newest first, with their message counts."""
    ensure_schema()
    rows = run_query(
        """
        SELECT t.ticket_id, t.title, t.status, t.created_by, t.created_at,
               COUNT(m.message_id) AS message_count
        FROM tickets t
        LEFT JOIN ticket_messages m ON m.ticket_id = t.ticket_id
        GROUP BY t.ticket_id
        ORDER BY t.created_at DESC, t.ticket_id DESC
        """
    )
    return jsonify(rows)


@app.route("/tickets", methods=["POST"])
def create_ticket():
    """Create a new ticket. Body: {"title": str, "status": str?, "created_by": str?}."""
    ensure_schema()
    payload = request.get_json(silent=True) or {}
    title = (payload.get("title") or "").strip()
    status = (payload.get("status") or "open").strip()
    created_by = (payload.get("created_by") or _current_user_email()).strip()

    if not title:
        return jsonify({"error": "title is required"}), 400
    if status not in ALLOWED_STATUSES:
        return jsonify(
            {"error": f"status must be one of: {', '.join(ALLOWED_STATUSES)}"}
        ), 400

    ticket = run_query(
        """
        INSERT INTO tickets (title, status, created_by)
        VALUES (%s, %s, %s)
        RETURNING ticket_id, title, status, created_by, created_at
        """,
        (title, status, created_by),
    )[0]
    return jsonify(ticket), 201


@app.route("/tickets/<int:ticket_id>", methods=["GET"])
def get_ticket(ticket_id):
    """Return one ticket together with its messages, oldest first."""
    ensure_schema()
    tickets = run_query(
        """
        SELECT ticket_id, title, status, created_by, created_at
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


@app.route("/tickets/<int:ticket_id>/messages", methods=["POST"])
def add_message(ticket_id):
    """Add a message to a ticket. Body: {"message_text": str, "author": str?}."""
    ensure_schema()
    payload = request.get_json(silent=True) or {}
    message_text = (payload.get("message_text") or "").strip()
    author = (payload.get("author") or _current_user_email()).strip()

    if not message_text:
        return jsonify({"error": "message_text is required"}), 400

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
        return jsonify(
            {"error": f"status must be one of: {', '.join(ALLOWED_STATUSES)}"}
        ), 400

    updated = run_write(
        "UPDATE tickets SET status = %s WHERE ticket_id = %s",
        (status, ticket_id),
    )
    if not updated:
        return jsonify({"error": f"ticket {ticket_id} not found"}), 404

    ticket = run_query(
        """
        SELECT ticket_id, title, status, created_by, created_at
        FROM tickets WHERE ticket_id = %s
        """,
        (ticket_id,),
    )[0]
    return jsonify(ticket)


if __name__ == "__main__":
    ensure_schema()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))


# ---------------------------------------------------------------------------
# UI (single page, no templates folder needed)
# ---------------------------------------------------------------------------

INDEX_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Internal Support Tickets</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; background: #f4f6f8; color: #1a1a2e; }
  header { background: #11134c; color: #fff; padding: 16px 32px; }
  h1 { margin: 0; font-size: 20px; }
  h3 { margin: 0 0 8px 0; }
  main { display: grid; grid-template-columns: 1fr 1fr; gap: 24px;
         padding: 24px 32px; max-width: 1200px; margin: 0 auto; }
  .card { background: #fff; border: 1px solid #dde1e6; border-radius: 10px; padding: 18px; }
  h2 { font-size: 14px; margin-top: 0; text-transform: uppercase;
       letter-spacing: .04em; color: #555; }
  input, select, textarea, button { font: inherit; padding: 8px;
       border: 1px solid #c9ced6; border-radius: 6px; }
  textarea { width: 100%; box-sizing: border-box; }
  button { background: #11134c; color: #fff; border: none; cursor: pointer; padding: 8px 16px; }
  button:hover { background: #2a2d8f; }
  table { width: 100%; border-collapse: collapse; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid #eceff3; font-size: 14px; }
  tr.clickable:hover { background: #f6f8ff; cursor: pointer; }
  tr.selected { background: #eef1ff; }
  .badge { padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .open { background: #ffe4c4; color: #8a4b00; }
  .in_progress { background: #d6e9ff; color: #0b4f9e; }
  .resolved { background: #d4f2dc; color: #146c2e; }
  .msg { border-bottom: 1px solid #eceff3; padding: 10px 0; }
  .msg-meta { font-size: 12px; color: #777; }
  form { display: flex; flex-direction: column; gap: 10px; }
  label { font-size: 13px; color: #444; display: flex; flex-direction: column; gap: 4px; }
  .muted { color: #888; font-size: 13px; }
</style>
</head>
<body>
<header><h1>Internal Support Tickets</h1></header>
<main>
  <section>
    <div class="card">
      <h2>New ticket</h2>
      <form id="new-ticket">
        <label>Title
          <input id="title" required placeholder="Short description of the problem">
        </label>
        <label>Status
          <select id="status">
            <option value="open">open</option>
            <option value="in_progress">in_progress</option>
            <option value="resolved">resolved</option>
          </select>
        </label>
        <button>Create ticket</button>
      </form>
    </div>
    <div class="card" style="margin-top:18px">
      <h2>Tickets (<span id="count"></span>)</h2>
      <table id="tickets">
        <thead>
          <tr><th>#</th><th>Title</th><th>Status</th><th>Created by</th><th>Msgs</th></tr>
        </thead>
        <tbody></tbody>
      </table>
      <p class="muted" id="no-tickets" hidden>No tickets yet.</p>
    </div>
  </section>
  <section>
    <div class="card">
      <h2>Ticket detail</h2>
      <p class="muted" id="no-selection">Select a ticket to view its messages.</p>
      <div id="detail" hidden>
        <h3 id="d-title"></h3>
        <p><span class="badge" id="d-status"></span>
           <span class="muted" id="d-meta"></span></p>
        <label>Set status
          <select id="d-status-select">
            <option value="open">open</option>
            <option value="in_progress">in_progress</option>
            <option value="resolved">resolved</option>
          </select>
        </label>
        <div id="messages" style="margin:18px 0"></div>
        <form id="new-message">
          <label>Add message
            <textarea id="message-text" rows="3" required placeholder="Write a reply..."></textarea>
          </label>
          <button>Post message</button>
        </form>
      </div>
    </div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g,
    (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':"&quot;","'":'&#39;'}[c]));
let currentId = null;

async function api(path, opts) {
  const resp = await fetch(path, opts);
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.error || resp.statusText);
  }
  return resp.json();
}

async function loadTickets() {
  const tickets = await api('/tickets');
  const tbody = document.querySelector('#tickets tbody');
  tbody.innerHTML = '';
  $('no-tickets').hidden = tickets.length > 0;
  $('count').textContent = tickets.length;
  for (const t of tickets) {
    const tr = document.createElement('tr');
    tr.className = 'clickable' + (t.ticket_id === currentId ? ' selected' : '');
    tr.innerHTML =
      `<td>${t.ticket_id}</td>` +
      `<td>${esc(t.title)}</td>` +
      `<td><span class="badge ${t.status}">${t.status}</span></td>` +
      `<td>${esc(t.created_by)}</td>` +
      `<td>${t.message_count}</td>`;
    tr.onclick = () => loadTicket(t.ticket_id);
    tbody.appendChild(tr);
  }
}

async function loadTicket(id) {
  currentId = id;
  const t = await api('/tickets/' + id);
  $('no-selection').hidden = true;
  $('detail').hidden = false;
  $('d-title').textContent = '#' + t.ticket_id + ' ' + t.title;
  $('d-status').textContent = t.status;
  $('d-status').className = 'badge ' + t.status;
  $('d-meta').textContent = 'created by ' + t.created_by;
  $('d-status-select').value = t.status;
  const box = $('messages');
  box.innerHTML = '';
  for (const m of t.messages) {
    const div = document.createElement('div');
    div.className = 'msg';
    div.innerHTML =
      `<div class="msg-meta">${esc(m.author)} · ${new Date(m.created_at).toLocaleString()}</div>` +
      `<div>${esc(m.message_text)}</div>`;
    box.appendChild(div);
  }
  await loadTickets();
}

$('new-ticket').onsubmit = async (e) => {
  e.preventDefault();
  await api('/tickets', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: $('title').value, status: $('status').value})
  });
  $('title').value = '';
  await loadTickets();
};

$('new-message').onsubmit = async (e) => {
  e.preventDefault();
  if (currentId == null) return;
  await api('/tickets/' + currentId + '/messages', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({message_text: $('message-text').value})
  });
  $('message-text').value = '';
  await loadTicket(currentId);
};

$('d-status-select').onchange = async (e) => {
  if (currentId == null) return;
  await api('/tickets/' + currentId + '/status', {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({status: e.target.value})
  });
  await loadTicket(currentId);
};

loadTickets().catch((err) => alert(err.message));
</script>
</body>
</html>
"""
