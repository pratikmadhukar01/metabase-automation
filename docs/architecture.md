# Architecture: how the Dashboard Assistant is built

Read this first if you are new to the code. It explains the parts, how a request flows through them,
and where to put new code. For setup and commands, see [backend/README.md](../backend/README.md).

## The idea in one paragraph

Business users sign in and see only their own Metabase dashboards. They ask in plain English for a change
("make Monthly Revenue a line chart"). Gemini (the AI) works out what they mean and **proposes** a change.
It never changes anything itself. Our backend builds a **draft copy** in Metabase with the change applied, and the
user sees what will change, in the chat. Only when they click **Approve** does the backend change the real chart, after
saving a **backup**. **Undo** puts the backup back.

## The parts

```
  Browser (frontend/index.html)            Metabase (port 3000)
  plain HTML/CSS/JS, Metabase embed  <-->  dashboards and charts; the embed shows them
          |  JSON over HTTP (/api/...)          ^
          v                                     |  REST API (only integrations/metabase.py)
  +------------------------------- backend/app ----------------------------------+
  |  main.py           web layer: routes, login session, request log              |
  |     |                                                                         |
  |  services/         product rules: login, ownership, proposals, approve, undo  |
  |     |                                                                         |
  |  ai/               Gemini: agent loop, what it is sent (contexts), its tools   |
  |     |                (tools only READ or PROPOSE; they never change Metabase)  |
  |  changes/          each feature's preview / approve / undo (the only writers)  |
  |     |                                                                         |
  |  integrations/  safety/  db/    Metabase client, SQL checks, our database     |
  +------------------------------------------------------------------------------+
          |                                     |
          v                                     v
  Gemini API (Google)                  Postgres: database assistant_app
                                       (users, proposals, chat, backups, audit, traces)
```

**Layer rule:** each layer only calls the layers below it:
`main -> services -> ai -> changes -> integrations / safety / db`.
So the web code never talks to Metabase directly, and Gemini's tools cannot reach the code that writes.

| Folder | Job | Must not |
|---|---|---|
| `app/main.py` | Turn HTTP requests into service calls; sessions; error responses; request log | Hold product rules |
| `app/services/` | Every product rule in plain Python: who owns what, limits, proposal life cycle | Know about HTTP |
| `app/ai/` | Ask Gemini, run the tools it picks, clean its reply | Write to Metabase |
| `app/changes/` | For each feature: build the preview, apply on Approve (after a backup), Undo | Talk to Gemini |
| `app/integrations/` | `metabase.py`: every Metabase API call. `shapes.py`: reading Metabase's JSON. `mbql.py`: query-builder queries to and from plain terms | Contain product rules |
| `app/safety/` | `sqlcheck.py`: is SQL from Gemini safe to run | Call Metabase |
| `app/db/` | `tables.py`: what our tables look like. `store.py`: all reads and writes | Contain product rules |
| `app/core/` | Settings (`config.py`), passwords (`security.py`), logging (`logs.py`), type names (`types.py`) | Import other app code |

## One chat message, start to finish

Example: alice, on dashboard 4, types "Change Monthly Revenue Trend to a line chart".

1. **Browser** sends `POST /api/dashboards/4/chat`.
2. **main.py** checks she is logged in and calls `service.chat(...)`.
3. **service.py** checks that she owns dashboard 4, the message length and her chat limit (30 per 10 minutes).
   It saves her message, then calls the agent.
4. **ai/agent.py** builds the context (`ai/contexts.py`): the rules, the dashboard's charts and recent chat.
   It sends this to Gemini together with the list of tools Gemini may use.
5. **Gemini** replies, for example: "call `propose_change(chart_id=41, field="display", new_value="line")`".
   It may first call read tools, such as `list_charts` or `get_sql`. The agent runs them and sends the results back,
   at most 6 rounds.
6. **ai/tools/charts.py** checks the request: the chart is on her dashboard, `line` is an allowed type, and it
   really is a change. It records a *proposal*, but changes nothing in Metabase.
7. **service.py** closes any older pending proposal on this dashboard, then calls `changes.preview(p)`.
8. **changes/charts.py** copies the chart in Metabase (a draft), sets the draft to `line`, and returns the draft id.
   The live chart is untouched.
9. The proposal is saved (status `pending`) with an audit row and a log line. The agent's steps, tokens and time
   are saved as a trace.
10. **Browser** shows the reply and a card listing the change, with **Approve** and **Reject**. (The full-screen
    Before / After review screen was removed on 2026-12-11: the user did not need it. The draft is still made, so a
    new query is test-run and the change is checked before it can be approved.)

If Gemini only answers (for example "which chart shows revenue?"), or asks a clarifying question, steps 6-9 are
skipped. If it asks for several changes at once, step 6 runs for each, and steps 7-9 make one **bundle**: one draft
copy of the whole dashboard with every change (see the table below, and decision 19). If anything fails, the user gets a plain message, and the real error goes to the log and the trace.

## Approve, Reject, Undo

| Click | What happens (`services/service.py` -> `changes/`) |
|---|---|
| **Approve** | Re-read the live item from Metabase. If someone changed it since the proposal: stop ("stale"). Otherwise save a **backup** in our database, apply the change to the live item, delete the draft. Status becomes `applied` |
| **Reject** | Delete the draft. Status becomes `rejected` |
| **Undo** | Check the live item still looks exactly as our change left it (otherwise refuse, so newer edits are not overwritten). Put the backup back. Status becomes `undone` |
| (nobody decides) | A background job deletes drafts older than 60 minutes. Status becomes `expired` |

Every step writes an audit row (`audit_events`) and a log line.

## The features, and where each one lives

Each feature has two files with the same name: the **tool** Gemini calls to propose it, in `ai/tools/`, and the
**change** code that previews, applies and undoes it, in `changes/`.

| Feature (`kind`) | Gemini's tool (`ai/tools/`) | Preview, approve, undo (`changes/`) | Preview shows |
|---|---|---|---|
| chart type, title, description (`chart`) | `charts.py` | `charts.py` | a draft copy of the chart |
| filter default value (`filter`) | `filters.py` | `filters.py` | a draft copy of the whole dashboard |
| move / resize / remove (`layout`) | `layout.py` | `layout.py` | a draft copy of the whole dashboard |
| copy a chart, new chart (`duplicate_chart`) | `duplicate.py` | `duplicate.py` | a draft copy of the dashboard with the new chart |
| copy a dashboard (`duplicate_dashboard`) | `duplicate.py` | `duplicate.py` | the copy itself (on Approve it becomes the user's) |
| SQL of a SQL chart (`sql`) | `sql.py` | `sql.py` (undo uses `charts.py`) | a draft chart with the new SQL, test-run first |
| data of a query-builder chart (`query`) | `query.py` | `query.py` (undo uses `charts.py`) | a draft chart with the new query, test-run first |
| new filter, connect filter, tab, heading/text (`dashboard_edit`) | `build.py` | `dashboard.py` | a draft copy of the dashboard with the change |
| new chart from scratch (`new_chart`) | `build.py` | `build.py` (undo uses `duplicate.py`) | the new chart, test-run, on a draft copy of the dashboard |
| new dashboard from scratch (`new_dashboard`) | `build.py` | `build.py` (undo uses `duplicate.py`) | the new dashboard itself (on Approve it becomes the user's) |
| several changes from one message (`bundle`) | any of the above, up to 6 | `bundle.py` (runs each feature's own approve and undo, in order) | a full draft copy of the dashboard with all of them; changes can be unticked |

`changes/__init__.py` sends each proposal to its feature, and `changes/drafts.py` deletes draft copies.

## Safety, in layers

1. **Gemini cannot write.** Its tools only read or propose. There is no delete, run-SQL or settings tool.
2. **Ownership on every call.** The service checks the dashboard, and every tool checks the chart.
   Gemini is only ever shown the dashboard that is open.
3. **SQL checks** (`safety/sqlcheck.py`): one SELECT only, only tables already used on the dashboard, no dangerous
   functions, `{{variables}}` kept, LIMIT capped. Then the SQL is **test-run on the draft** before the user sees it.
   Query-builder changes are checked column by column (`integrations/mbql.py`) and test-run the same way.
   Behind that, Metabase reads the business data as `metabase_reader`, a database login that can only read.
4. **The human approves.** Nothing live changes without a click on Approve.
5. **Backup and stale checks** make Approve and Undo safe even if someone else edited the dashboard meanwhile.
6. **Limits and records:** login lockout, chat limit, an audit log of every change, a trace of every Gemini turn,
   and logs that never contain passwords or chat text.

## Adding a new feature (the usual steps)

1. **Rules and Metabase steps:** add `changes/<feature>.py` with `preview_...`, `approve_...` (save a backup first)
   and `undo_...`, then register them in `changes/__init__.py`.
2. **Gemini's tool:** add `ai/tools/<feature>.py` with a `propose_...` function that validates and records a
   proposal, plus its `DECLARATIONS` (what Gemini is told). Register it in `ai/tools/__init__.py`.
3. **Service:** if the web page or the dev endpoint needs it, add a `propose_...` method in `services/service.py`.
4. **Tests:** add `tests/test_<feature>.py` (a fake Metabase, no Gemini). Add eval cases to `evals/cases.json`.
5. **Docs:** update the "What users can change" table in the README.

## Testing in three levels

| Level | Command | Uses |
|---|---|---|
| Unit and flow tests | `python -m pytest` (`--pg` adds Postgres) | fake Metabase, fake Gemini, a fresh database per test |
| Evals | `python evals/run_evals.py` | **real** Gemini, fake Metabase: does Gemini pick the right change? See [evals.md](evals.md) |
| Manual | the demo script in the README | real Metabase and Gemini |

GitHub runs style checks, mypy and all tests on every push (`.github/workflows/ci.yml`).

See also: [database.md](database.md) for our tables, and [decisions.md](decisions.md) for why things are built this way.
