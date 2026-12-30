# Support Ticketing Platform

An internal ticketing application for Databricks Apps. Users can create and browse tickets, filter by status and priority, discuss tickets in message threads, and update or delete tickets. All operational data is stored in Lakebase Postgres.

**Deployed app:** `ticketing-system`  
**Source branch:** `feature_platform_system`

## Features

- Create tickets with a title, status, and priority.
- Filter the ticket list by `open`, `in_progress`, or `resolved`.
- Update ticket status and priority from the detail panel.
- Post messages to ticket conversations.
- View total, open, in-progress, and resolved ticket counts.
- Delete tickets after an explicit confirmation dialog; messages are deleted with the ticket.
- Field-level input validation and descriptive JSON error messages.
- Responsive interface with status/priority badges and a fixed-width ticket table that keeps long email addresses and titles from breaking the layout.

## Application layout

| File | Purpose |
| --- | --- |
| `app.py` | Flask routes, validation, statistics, and Lakebase data access. |
| `templates/index.html` | Single-page UI and client-side rendering. |
| `lakebase.py` | Lakebase Postgres connection and query helpers. |
| `setup_secrets.py` | One-time secret setup script. |
| `app.yaml` | Databricks Apps launch command and environment variables. |
| `requirements.txt` | Python dependencies installed during deployment. |

## Data schema

The application creates the following tables automatically and seeds three sample tickets into an empty database.

### tickets

| Column | Type | Values / notes |
| --- | --- | --- |
| `ticket_id` | SERIAL | Primary key. |
| `title` | TEXT | Required; maximum 200 characters. |
| `status` | TEXT | `open`, `in_progress`, or `resolved`; defaults to `open`. |
| `priority` | TEXT | `low`, `medium`, `high`, or `urgent`; defaults to `medium`. |
| `created_by` | TEXT | User email or identity; maximum 200 characters. |
| `created_at` | TIMESTAMPTZ | Defaults to `now()`. |

### ticket_messages

| Column | Type | Values / notes |
| --- | --- | --- |
| `message_id` | SERIAL | Primary key. |
| `ticket_id` | INTEGER | References `tickets.ticket_id` and cascades on delete. |
| `message_text` | TEXT | Required; maximum 2,000 characters. |
| `author` | TEXT | User email or identity; maximum 200 characters. |
| `created_at` | TIMESTAMPTZ | Defaults to `now()`. |

## API

| Method and path | Description |
| --- | --- |
| `GET /healthz` | Health check. |
| `GET /` | Single-page application. |
| `GET /stats` | Ticket totals by status and priority. |
| `GET /tickets` | List tickets, newest first, with message counts. Accepts an optional `?status=` filter. |
| `POST /tickets` | Create a ticket. Body: `title`, optional `status`, `priority`, and `created_by`. |
| `GET /tickets/<id>` | Return one ticket and its messages. |
| `PATCH /tickets/<id>/status` | Update ticket status. |
| `PATCH /tickets/<id>/priority` | Update ticket priority. |
| `DELETE /tickets/<id>` | Delete a ticket and its messages. |
| `POST /tickets/<id>/messages` | Add a message to a ticket. Body: `message_text`, optional `author`. |

Invalid JSON, unsupported statuses or priorities, empty or oversized fields, and unknown ticket IDs return structured errors with HTTP 400 or 404 responses.

## Setup

1. Store the Lakebase Postgres connection URL as a Databricks secret in scope `database`, key `lakebase-url`.
2. Run `setup_secrets.py` once to create the secret scope/key and grant the `users` group read access. It never stores the entered value in source control.
3. Ensure the app's service principal has `READ` permission on the secret. The deployed `ticketing-system` app currently has this resource configured.

Use a connection URL of the form:

`postgresql://role:password@host:5432/databricks_postgres?sslmode=require`

Never commit the actual URL or password.

## Run locally

Install dependencies, then run the application:

```bash
pip install -r requirements.txt
python app.py
```

By default, the application listens on port 8000. Local runs fall back to the Databricks SDK's current user API when the `X-Forwarded-Email` header is not present.

## Deploy

The app launches with `python app.py` using the settings in `app.yaml`. Deploy the workspace source with:

```bash
databricks apps deploy ticketing-system \
  --source-code-path /Workspace/Users/aks.m9860@gmail.com/ticketing-platform-databricks-apps
```

Deployment requires the app compute to be ACTIVE. Check status with `databricks apps get ticketing-system --output JSON` and inspect runtime logs with `databricks apps logs ticketing-system --tail-lines 100`.
