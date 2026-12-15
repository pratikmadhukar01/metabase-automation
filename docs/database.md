# Database: the app's own data

Metabase keeps the dashboards and charts. **Our** database keeps everything else: who may sign in, which dashboards
they own, every proposed change, the chat, backups, the audit log and the Gemini traces.

| | Real use | Tests and quick tries |
|---|---|---|
| Database | Postgres 16, database `assistant_app` (in the `bi_postgres` Docker container, separate from the business data) | SQLite (a temporary file per test) |
| Connection | `DATABASE_URL` in `backend/.env` (holds the password: never commit it) | made by the tests |
| Tables created by | migrations: `python -m alembic upgrade head` | automatically |

Tests also run against Postgres (database `assistant_app_test`) with `python -m pytest --pg`.

## Where things are in the code

- `backend/app/db/tables.py`: **the one place** that defines every table and column.
- `backend/app/db/store.py`: **the one place** that reads and writes them. No other file writes SQL for our database.
- `backend/migrations/versions/`: the history of table changes (Alembic). Never edit an old migration; add a new one.

## The tables

### users
Everyone who has signed in (with their Metabase account). No passwords are kept.
| Column | Meaning |
|---|---|
| id | number |
| username | their Metabase email (unique) |
| metabase_user_id | their Metabase user id (unique); the row is found by it, so a changed email follows |
| disabled | true = blocked here even though Metabase would let them in |
| created_at | when |

Which dashboards a user may see or change is **not** stored here: Metabase's collection permissions decide, asked
with the user's own session on every request (the old `user_dashboards` table was dropped).

### change_proposals
One row per proposed change, from "proposed" to its end.
| Column | Meaning |
|---|---|
| id | short random id, e.g. `ab12cd34` |
| user_id, metabase_dashboard_id, chart_id | who, where, which chart |
| kind | `chart`, `sql`, `filter`, `layout`, `duplicate_chart`, `duplicate_dashboard` |
| field | what changes: `display`, `name`, `description`, `filter`, `layout`, `duplicate`, `sql` |
| request_text | what the user typed |
| details | JSON: old and new value, chart name, warnings, and what each feature needs to apply it (new SQL, layout action, ...) |
| before_state | JSON: what Undo puts back (also kept in `backups`) |
| draft_id | the Metabase draft copy used for the preview |
| status | see below |
| created_at, decided_at | when proposed, when decided |

**Status values:**
```
pending ──Approve──> applied ──Undo──> undone
   │  ├──Reject──────> rejected
   │  ├──a newer request on the same dashboard──> superseded
   │  ├──nobody decides for 60 minutes──> expired
   └──Approve finds the item was changed meanwhile──> stale
```

### chat_messages
The chat per user and dashboard (`role` = `user` or `assistant`), so a page reload keeps the conversation.
Gemini is sent the most recent ones.

### backups
A copy of what a change replaced, saved **before** the change is applied. `name` says what it is
(e.g. `chart_41`, `layout_4`) and `state` is the JSON that was there. Approve refuses to run if the backup cannot be saved.

### audit_events
**Append-only** record of who did what: `login_ok`, `login_failed`, `login_locked`, `proposed`, `approved`, `rejected`,
`undone`, `superseded`, `expired`, `stale`. The app never updates or deletes these rows.
`user_id` is empty for a failed login with an unknown username. `details` has extra facts (username, backup id, request text).

### agent_traces
One row per chat turn: the user's message, Gemini's reply, every tool it called (`steps`), the `outcome`
(`proposal`, `answer` or `error`), the model, the time taken, the context version and the tokens used.
Used for debugging ("why did it do that?") and to compare models or prompt designs on real traffic.

### rate_events
Login failures and chat messages, counted per time window. They live in the database, so the limits survive a restart:
5 failed logins per username per minute, then locked for that minute; 30 chat messages per user per 10 minutes.
Rows older than a day are deleted by the cleanup job.

## What this data contains (privacy)

- Passwords: none (Metabase checks them). Secrets and API keys: never stored here.
- Chat text and request text **are** stored (chat_messages, change_proposals, agent_traces), so treat database
  backups as confidential. They are never written to the log files.
- No business data rows from Metabase are stored: only chart settings, SQL text and column names.

## Changing a table

1. Edit `backend/app/db/tables.py`.
2. `python -m alembic revision --autogenerate -m "what changed"`, then read the new file in `migrations/versions/`.
3. `python -m alembic upgrade head` to apply it to your database.
4. If `store.py` reads or writes the new column, update it and add a test (`tests/test_store_history.py`).
5. `python -m alembic check` should then say "No new upgrade operations detected".

Migrations so far:
| Migration | What |
|---|---|
| `40844408bbca` initial tables | all tables above |
| `02f7d7dcd37e` trace token counts | `agent_traces`: context_version, model_calls, input / output / cached tokens |

## Useful look-ups (pgAdmin on port 5050, or psql, database `assistant_app`)

```sql
-- latest activity
SELECT created_at, action, user_id, proposal_id FROM audit_events ORDER BY id DESC LIMIT 50;

-- latest Gemini turns, slowest and failed ones first to look at
SELECT created_at, outcome, latency_ms, input_tokens, output_tokens, error FROM agent_traces ORDER BY id DESC LIMIT 50;

-- changes still waiting for a decision
SELECT id, user_id, metabase_dashboard_id, kind, created_at FROM change_proposals WHERE status = 'pending';

-- failed logins in the last day
SELECT created_at, details->>'username' AS username FROM audit_events
WHERE action = 'login_failed' AND created_at > now() - interval '1 day' ORDER BY id DESC;
```
