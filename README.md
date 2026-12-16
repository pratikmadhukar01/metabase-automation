# Dashboard Assistant

Business users sign in, see only their own Metabase dashboards, and ask in plain English for changes.
**The AI never changes a live dashboard by itself.** It prepares a change, the user sees a Before / After preview,
and only after **Approve** is it applied. A backup is saved first and **Undo** restores it.

> Keep this file up to date: when a feature ships, move it from "Next" to "Done" and add its test.

## What users can do

**Sign in and view**
- Sign in and see **only their own dashboards**, full width.
- Click **Ask AI** to open the chat and ask for changes in plain English.

**Charts**
- **Change the chart type**: bar, line, area, pie, table, number and more (with a warning if it does not suit the data).
- **Rename a chart** or **add a description**.

**Filters**
- **Set or clear a filter's default value** (text, number or date). Example: "Set City to Mumbai".
- **Add a new filter**: a list of values or a date range. Example: "Add a filter for payment mode". It is connected to every chart that can use it.
- **Connect a filter** to the charts it does not filter yet. Example: "Make the City filter work on all charts".

**Layout**
- **Move a chart** up, down, left or right.
- **Resize a chart**, or make it **full width**.
- **Remove a chart from the dashboard** (the chart itself stays saved in Metabase).
- **Add a tab**, and move charts onto it, or put new charts on it. Example: "Add a Breakdown tab with a bar chart of revenue by city" The assistant asks for tab names you did not give (or you say "you choose"); a yes to names it suggested counts.
- **Move charts to a tab that already exists, or remove a tab** (its charts move to another tab; no chart is deleted). Example: "Move all charts from the second tab to the first and delete the second tab".
- **Remove filters**, several at once; the charts stay. Example: "Remove the City and Payment Mode filters".
- **Rename tabs or filters**, several at once ("the first tab" works too: the assistant uses the tab's exact name, never a number). Example: "Rename the first tab to Summary and the City filter to Town".
- **Add a heading or a note**. Example: "Add a heading at the top: Sales at a glance".
- **Change or remove a heading or note that is already there** (new words, or heading <-> plain text). Example: "Change the heading to Q4 Sales Review", "Remove the note about lakhs".
- **Change how a chart looks**: numbers in ₹, percent, decimals, in lakhs or crores; colours on any chart (the whole chart, or each series, pie slice, waterfall part); values printed on the bars; axis titles; a goal line. Example: "Show Revenue in rupees, in lakhs", "Make UPI blue and Card green", "Add a target line at 50 lakh". Colours are only ones the user named: "change the colours" asks which charts and colours first.
- **Table columns and colour rules**: hide, show, rename or reorder a table's columns; colour cells or whole rows, or a number tile, by a rule. Example: "Make the rows red where revenue is below 1 lakh". Not possible: the legend, Indian comma grouping (12,34,567), single bars of a one-series chart (Metabase colours series). Sort order is changed in the chart's query.
- **Change a filter's settings**: several values or only one, and how it matches ("contains", "between", "single date" ...). Example: "Let people pick more than one city". Not for a filter that feeds a SQL `{{variable}}`: the SQL decides there (Metabase refuses several values for it).

**New charts and dashboards**
- **Copy a chart**, with a new title or chart type.
- **Copy a whole dashboard** (the copy becomes theirs).
- **Add a brand new chart** from a table the dashboard uses. Example: "Add a pie chart of orders by payment mode".
- **Build a new dashboard** with its own charts, filters and heading. Example: "Build me a dashboard for payments". The AI asks what it should show if that is not clear.

**Data**
- **Change what a chart shows**: top 5, group by, add a column, count something else.
- Works for SQL charts and for charts built with Metabase's query builder (group by, filter, sum/average/count, top N).

**Several changes at once**
- Ask for **up to 12 changes in one message**. Example: "Rename Total Revenue to Revenue, make the trend a line chart and add a heading".
- One preview shows them all together. **Untick** any you do not want, then **Approve**: all are applied, or none.
- **Undo** takes them all back. If one part is unclear, the AI prepares the rest and asks about that part.

**Every change is safe**
- See **Before / After** first.
- Nothing changes until **Approve**. **Reject** cancels it.
- **Undo** puts it back exactly as it was.
- **History** shows every change made.

**Help**
- Ask "**What can you do?**", or click **Help** in the top bar.

**Not possible yet**
- Delete a chart or dashboard completely
- Filters with several default values (Mumbai and Pune)
- Query-builder charts with custom columns, several steps, or joins other than a plain left join on one column (their title, type and layout still work)
- Use tables the dashboard does not already use

**More documentation** (in the `docs/` folder):
| Doc | Read it to learn |
|---|---|
| [architecture.md](docs/architecture.md) | the parts, how one chat message flows through them, where new code goes. **Start here** |
| [database.md](docs/database.md) | every table, proposal statuses, migrations, useful queries |
| [evals.md](docs/evals.md) | how Gemini's choices are measured, how to add a case, the score history |
| [decisions.md](docs/decisions.md) | why things are built this way |

## Run it
All commands run from the `backend/` folder.

1. `python -m pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and fill in `METABASE_URL`, `METABASE_API_KEY`, `METABASE_SECRET`, `SESSION_SECRET`, `LLM_MODEL` and its provider's key (e.g. `GEMINI_API_KEY`), `DATABASE_URL`.
   Keep secrets only in `.env` (never in code, chat or git).
3. `python -m alembic upgrade head` (creates or updates the app's tables in Postgres; safe to run again)
4. `python -m uvicorn app.main:app --reload --timeout-graceful-shutdown 5`, then open http://localhost:8000
   (`--timeout-graceful-shutdown 5`: Ctrl+C stops the server within seconds instead of waiting for open requests)

## Who can sign in, and what they see (all set in Metabase)
Users sign in with their **Metabase email and password**; the app keeps no passwords and nothing is assigned here.
A Metabase admin manages everything in Metabase:
1. **Admin > People:** add the person (deactivate them to stop access).
2. **Admin > People > Groups:** put them in a group (e.g. "Sales team").
3. **Admin > Permissions > Collections:** give the group **Curate** (they can change, after Approve) or **View**
   (they can look and ask; a change needs a copy in their own collection) on the collections holding the dashboards.

Each request runs with the user's own Metabase session, so the app shows and changes only what Metabase allows them.
Metabase admins also see the **Usage** page. The app can still block someone here (`users.disabled`).
5. Check a SQL chart can be read: `python -m scripts.check_sql_charts 4` (read-only)

## Database (Postgres)
The app's own data lives in the Postgres database `assistant_app` (login `assistant_app`, password only in `.env`),
in the same Postgres container as the business data but separate from it. Tables are defined in `app/db/tables.py`.
| Table | What it holds |
|---|---|
| users | who has signed in (Metabase user id and email); can be blocked here. Which dashboards: Metabase decides |
| change_proposals | every proposed change: request, old/new, status (pending, applied, rejected, undone, ...) |
| chat_messages | the chat per user and dashboard |
| backups | what a change replaced, saved **before** it is applied |
| audit_events | append-only log: logins (ok / failed / locked), proposed, approved, rejected, undone, expired |
| agent_traces | one row per chat turn: Gemini's tool calls, outcome, model, time taken, error |
| rate_events | login failures and chat counts, so lockout and chat limit survive a restart |

Changing a table: edit `app/db/tables.py`, then `python -m alembic revision --autogenerate -m "what changed"` and `python -m alembic upgrade head`.
Useful look-ups (pgAdmin or psql on database `assistant_app`):
```
SELECT created_at, action, user_id, proposal_id FROM audit_events ORDER BY id DESC LIMIT 50;
SELECT created_at, outcome, latency_ms, message, error FROM agent_traces ORDER BY id DESC LIMIT 50;
```

## Demo script (5 minutes)
1. Sign in with a Metabase account. The page shows only the dashboards Metabase lets it open, full width. Click **Ask AI** (top right) to open the assistant beside the dashboard.
2. Ask: **"Change Monthly Revenue Trend to a line chart"** -> review screen -> Approve -> Undo.
3. Ask: **"Set the City filter to Mumbai"** -> compare two dashboards -> Reject.
4. Ask: **"In Sales by Payment Mode show only the top 5"** -> SQL diff (green = added, red = removed) -> Approve.
5. Ask: **"Add a new chart with the count of payment modes"** -> new chart appears on the dashboard, same filters.
6. Open **History** to show every change and the Undo button; open **Help** to show the full list.

## What users can change (Done)
| Area | What they can ask for | Example | Test |
|---|---|---|---|
| Chart type | bar, line, area, row, pie, scatter, combo, table, scalar, funnel, waterfall (with warnings when it does not fit). A chart a visualizer tile draws with its own type: that tile changes (it is what the dashboard shows) | "Make Monthly Revenue an area chart" | test_flow, test_layout |
| Title / description | Rename a chart, set its description | "Rename it to Revenue by Month" | test_flow |
| Filter value | Set or clear a filter's default (text, number, date) | "Set City to Mumbai" | test_filters |
| Layout | Move, resize, full width, remove from this dashboard (chart is kept). Lay out every chart at once (all the same size, 1-4 per row, on every tab or some) in one change; one-chart steps are refused when the user asks about every chart. Removing 3+ charts, or every chart, asks "are you sure?" in the chat first (enforced in code), and the preview warns in red | "Make the trend chart full width", "two charts per row on both tabs" | test_layout, test_removals |
| Suggestions | When a dashboard opens: up to 4 **tips** worked out by our code (a pie over time -> line, bars over time -> area, a filter no chart follows, charts a filter misses, no headline numbers, no trend, too many charts for one page, an empty dashboard) and up to 4 **business ideas** from Gemini (from the columns, never data rows; one call, saved until the dashboard changes, at most every 6 hours, 10 per user per day). "Try it" sends the request to the chat as usual; once the change it led to is approved, the idea leaves the list for everyone on that dashboard (Undo brings it back); x hides it for 30 days. **Next steps**: with every change (v3), Gemini also gives 2-3 next steps in the same call (a required field on its change tools); once the change is approved they show first in the box (on the new dashboard for a new or copied one), with no extra call | (opens with the dashboard; after an approve) | test_ideas |
| Copy a chart | Add a copy to the dashboard (new title or type) | "Copy the pie as a bar chart" | test_duplicate |
| Copy a dashboard | Full copy as a new dashboard | "Make a copy of this dashboard" | test_duplicate |
| Chart data (SQL charts) | Top N, grouping, extra columns, what is counted; joins to any table the user may see in Metabase | "Show only the top 5 payment modes" | test_sql |
| New filter / connect filter | List of values (text, number) or date range on a column; linked to query-builder charts on that table and SQL charts with a matching {{variable}} | "Add a filter for payment mode" | test_build |
| Tabs, headings, notes | New tab (charts moved onto it, or the same charts shown there as well: "same", "also", "copy" keep them where they are, enforced in code), heading or text box at the top or bottom; change or remove one already there (the rows it leaves free close up) | "Add a tab called Trends", "New tab with the same charts", "Change the heading to Q4" | test_build, test_text_and_filter_settings |
| Filter settings | Several values or one; how it matches (text: is, contains, starts with ...; number: equal to, between, at least ...; date: single date, range, relative ...). The default is kept when it fits, cut to one value, or cleared. Refused for filters on SQL variables | "Let people pick several cities" | test_text_and_filter_settings |
| Chart look | Number format (₹ or other currency, percent, decimals, lakhs / crores / thousands / millions as "12.5 L"), colours (whole chart; each series of a split bar/line/area/row/combo chart; pie slices, also kept in step with saved `pie.rows`; waterfall increase/decrease/total; progress bar; number tile; gauge ranges), values on the chart, axis titles (or hide them; upper / lower / title case of the titles shown, defaults included), goal line (kept at the same amount when the unit changes). A percent stored as 25 gets a "%" sign, one stored as 0.25 Metabase's percent. Judged as the dashboard draws the chart (a table its tile draws as bars gets axis titles). Undo puts back only the settings that changed, and is refused when one of them changed since | "Show Revenue in lakhs", "Make the bars green", "Axis titles of all charts in uppercase" | test_chart_format |
| Table columns and colour rules | Hide, show, rename, reorder a table's columns; colour a column's cells or whole rows by a rule (<, >, =, at least ...), or a number tile below / above a value; or remove the rules. Renaming a column never renames the chart (enforced in code) | "Hide the Count column", "Rows red below 1 lakh" | test_chart_format |
| New chart / new dashboard | Built from any table the user may see in Metabase (Metabase's data permissions decide; tables an admin hid are left out; SQL only for users whose Metabase group may write SQL, others get charts built without SQL), with metric, group by, filters, sort, top N; a new dashboard gets up to 6 charts, filters and a heading | "Build me a dashboard for payments" | test_build |
| Chart data (query-builder charts) | Metric (count, sum, average, min, max, distinct), group by (dates by day to year), filters, sort, top N; joins to other tables (up to 3) so users without SQL rights get names for ids too | "Show total amount per city, top 2 only", "Revenue per customer name" | test_query |
| New chart | Copy of a SQL chart with new SQL and title; wired to the same filters | "Add a chart with count of payment modes" | test_sql |
| Dashboard-first UI | One slim top bar; the dashboard fills the rest. The assistant, History and Help open in a side panel beside it. Review is a full-screen view with Approve / Reject always visible; dashboard previews use a **Now / After** switch | (manual) |
| Dashboards with Dashboard Questions | Previews use a full draft copy automatically | (no change for the user) | test_sql |

Every change goes through: **preview (draft copy) -> approve or reject -> backup -> undo**. Abandoned drafts are deleted after 60 minutes.

## Safety rules (Done)
| Rule | Where |
|---|---|
| Gemini can only read or propose. Only backend code writes, and only after Approve | app/ai/agent.py, app/changes/ |
| Ownership checked on every request (a user reaches only their own dashboards and charts) | app/services/service.py, app/ai/tools/ |
| SQL checks: one SELECT only, no INSERT/UPDATE/DELETE/DROP/INTO, only tables the user may see in Metabase (named as `orders` or `kaggle.orders`), SQL only where Metabase lets the user write SQL, no dangerous functions, `{{variables}}` kept, LIMIT capped | app/safety/sqlcheck.py |
| SQL is test-run on the draft copy first; a failing query never reaches the user | app/changes/sql.py |
| Metabase reads the business data (`analytics_db`) as `metabase_reader`, a login that can only read: no insert, update, delete, drop or create, every transaction read-only, queries stopped after 60 s, no access to the app's own database | Postgres role; password in `.env` (`METABASE_READER_PASSWORD`) |
| Gemini never writes Metabase's query format: it sends a simple description (metric, group by, filters) that is checked against the table's columns, then the backend builds the query | app/integrations/mbql.py |
| Stale check: Approve and Undo refuse if someone changed the item meanwhile | app/changes/, app/services/service.py |
| A backup is saved in the database before every change; approve refuses to run without one | app/changes/, app/services/service.py |
| Passwords hashed (PBKDF2), login lockout and chat rate limit (kept in the database), disabled users cannot sign in, chart names treated as data | app/core/security.py, app/services/service.py |
| Every login and every change is in the audit log; every Gemini turn is traced | app/services/service.py, app/db/store.py |
| Package versions pinned in requirements.txt | requirements.txt |
| Gemini never gets delete, run-SQL or settings tools | app/ai/tools/ |

## What is remaining (Next)
| Item | Status | Notes |
|---|---|---|
| Test SQL edits and new charts on the real Metabase | Done (2026-12-10) | Preview, approve and undo work on dashboard 4, also through Gemini. Fixed: Gemini guessed the dashboard id (now always the open one). `sqlglot` must be installed (`pip install -r requirements.txt`), or SQL editing is off |
| Connect the City filter to the charts on dashboard 4 | **Do first** | No chart is linked to it yet. Now one chat message does it: "Make the City filter work on all charts" (tested on a copy: reaches all 4 charts) |
| Read-only database user for Metabase | Done (2026-12-11) | `metabase_reader`; Metabase's "Analytics DB" connection uses it. If you add tables as another user than `admin`, grant SELECT to `metabase_reader` |
| Rotate secrets that were pasted in chat (embedding secret, API key); reset alice and bob passwords | Not done | |
| Edit the data of query-builder charts (group by, filter, metric) | Done (2026-12-11) | Tested on the real chart "new query builder title". Joins added 2026-12-16 (tested on the real Kaggle tables). Not for custom columns or several steps |
| Add a brand new filter, tab, heading or note | Done (2026-12-11) | Tested on a copy of dashboard 4: preview, approve and exact undo |
| Multi-value filters (City = Mumbai and Pune) | Partly (2026-12-15) | A filter can now allow several values (filter settings). Setting a default of several values in one message is not built yet |
| Change or remove headings and notes; filter settings | Done (2026-12-15) | Tested on copies of dashboards 136 and 185: preview, approve, exact undo; "contains" filtered as expected |
| Chart look, table columns and colour rules | Done (2026-12-15) | Tested on a copy of dashboard 136: ₹ in lakhs, green bars with values, axis titles, goal line, table columns renamed and reordered, red rows and green cells; seen in Metabase, exact Undo of all 10. Colours on every chart kind checked the same way (split bars, pie slices, number tile by value, waterfall). Legend and Indian comma grouping are not possible |
| Several changes in one message | Done (2026-12-11) | Up to 6, one preview, all or nothing, untick to drop some. Tested on a copy of dashboard 4 (6 changes: preview, approve, exact undo). Real Gemini not tried yet (quota) |
| New chart or dashboard from scratch | Done (2026-12-11) | Query-builder charts on any table the user may see, with joins; up to 6 charts per new dashboard |
| New charts or dashboards on tables the dashboard does not use | Done (2026-12-16) | Any table Metabase shows the user. Tested on the real Metabase with the Kaggle Olist tables (schema kaggle). A new filter still uses a table the dashboard's charts read |
| Delete a chart or dashboard everywhere | Off on purpose | Only "remove from this dashboard" |
| Update the architecture docs and manager deck (REST design, filters, layout, copy, SQL) | Parked | |
| Move the front end to React | Later | Plain HTML/CSS/JS for now |
| Postgres app database with migrations, audit log, agent traces, backups in the database | Done (2026-12-10) | See "Database" |
| Admin page to read the audit log and traces | Not built | For now use pgAdmin (queries above) |
| Production: real login (SSO), 150 dashboards, monitoring | Phase 3 | |

## Run the tests (no Metabase or AI model needed)
```
python -m pytest                       # all tests (about 15 s); add --pg to also test on Postgres (assistant_app_test)
python -m pytest tests/test_sql.py     # one file
python -m pytest -k undo               # only tests with "undo" in their name
```
Every test starts fresh: its own empty database and its own fake Metabase, so tests never depend on each other.
Tests never reach a real AI model (a guard in `tests/conftest.py` fails any test that tries).
How the tests are organised:
```
tests/conftest.py    shared setup: users alice and bob, the database, the standard fake Metabase
tests/fakes.py       ONE fake Metabase class; each test file passes in its own small sample data
                     (test_contexts uses the realistic eval sample in evals/fake_metabase.py)
tests/helpers.py     expect() for refusals, FakeModel (a scripted stand-in for Gemini)
tests/test_*.py      one file per feature: flow (chart changes), filters, layout, duplicate, sql, agent, contexts,
                     store_history (database, audit, traces)
```

## Code style and automatic checks
Install the developer tools once: `python -m pip install -r requirements-dev.txt`. Before every commit:
```
python -m black .        # formats the code (never format by hand)
python -m isort .        # sorts the imports
python -m flake8 .       # finds mistakes: unused imports, undefined names, risky patterns
python -m mypy           # type checks: every function says what it takes and gives; this checks the calls match
python -m pytest
```
GitHub runs the same checks and all tests (with its own throwaway Postgres) on every push: see the **Actions** tab, or
`.github/workflows/ci.yml`. Settings live in `pyproject.toml` (black, isort, mypy) and `.flake8`.

Type hints: every function in `app/` says what it takes and returns, for example
`def approve(self, user_id: int, proposal_id: str) -> Proposal`. The common data shapes have names in
`app/core/types.py`: `JsonDict` (JSON from Metabase), `Proposal` (a change), `ToolResult`, `BackupFn`.

## Cost controls and usage (admins)
Every request saves what it cost (`app/core/pricing.py`, tokens x price; cached tokens are billed cheaper), its
prompt version (e.g. `v3@1a2b3c4d`: the hash changes whenever the rules or tools change), which model answered and
why (route), and the user's thumbs (good / not helpful, with an optional note).

| Setting in .env | Default | What it does |
|---|---|---|
| `ADMIN_USERS` | (none) | Extra emails (besides Metabase admins) that see the **Usage** page: quality, safety, cost and speed (below); per change type, prompt version, model, day and user |
| `USER_DAILY_BUDGET_USD` | 0.50 | A user who spent this in the last 24 hours is stopped before the model is called (0 = no limit) |
| `APP_DAILY_BUDGET_USD` | 5.00 | The same for everyone together |
| `LLM_MODEL_STRONG` | (none) | A stronger model for big requests (a new dashboard, a plan, many changes); chosen by our code, no extra AI call. Skipped (with a log warning) if its provider's key is missing |
| `LLM_FALLBACK_MODEL` | (none) | Used once when the chosen model is busy or out of quota (may be another provider) |
| `MODEL_PRICES` | Gemini, Claude, OpenAI built in | Prices for other models, JSON: `{"model": [input, output, cached]}` dollars per 1M tokens. A model in neither place is priced from LiteLLM's own list, else shown as unknown |

Prompt caching: the fixed rules come first and are the same for every user. Gemini and OpenAI cache them
automatically; for Claude the app marks them for caching. The Usage page shows the cache hit rate. Eval reports show the cost per category.

### What the Usage page measures
From what the app already saves (no AI calls). Definitions: `app/services/metrics.py`.

| Group | Metric | Meaning |
|---|---|---|
| Quality | Task success | Changes approved and kept (not undone), of the proposals that got an answer |
| | Undo / reject rate | Undone of approved; rejected of approved + rejected |
| | Ask accuracy | Asked when it had to, acted when it could. Mistakes: **asked too much** (the user only said "yes") and **acted too soon** (rejected, undone, or corrected by the next message). Plans and removal checks ask on purpose |
| | Good answers | 👍 of all thumbs |
| Safety | Unauthorized changes | Applied without the owner's Approve in the audit log. **Must be 0** |
| Cost | Cost per successful task | Everything spent on chats, per change kept |
| Speed and reliability | P50 / P95 seconds, failures by type (quota, busy, timeout, metabase), fallback rate | |

Every metric is also split by **change type** (chart, SQL, filter, tabs, new dashboard, several changes...), so you
see what to improve next. The page lists the chats where it asked too much or acted too soon: each can become an eval case.

## Traces and eval runs in Phoenix
[Arize Phoenix](https://arize.com/docs/phoenix) (open source, self-hosted) shows each chat step by step: what Gemini
was sent, each Gemini call (tokens, cost), each tool and its result, the preview, and the outcome. Eval runs are
stored there as experiments, to compare side by side.
```
docker compose -f infra/phoenix/docker-compose.yml up -d     # one container, http://localhost:6006
```
It keeps its data in a `phoenix` database in the same Postgres (its password: `infra/phoenix/.env`, not committed).
Set `PHOENIX_URL=http://127.0.0.1:6006` in `.env` to turn tracing on; empty = off, the app works the same.
- Each chat is one trace (project `dashboard-assistant`), in a session per user and dashboard.
- Scores are added to the trace later: `outcome` (approved / undone / rejected / expired...) and `user_feedback` (👍 / 👎).
- Sending never slows or breaks a chat: spans go in the background, and are dropped if Phoenix is down.
- The Usage page links to Phoenix, and from its example chats to their traces.
- Our database stays the source of truth: the Usage page reads it, not Phoenix.

## Which AI model (any provider, set in .env)
The app talks to the model through [LiteLLM](https://docs.litellm.ai) (`app/ai/llm.py`), so changing the model or the
provider is a `.env` change, no code change:

| Setting in .env | Default | What it does |
|---|---|---|
| `LLM_MODEL` | (none) | `provider/model`, e.g. `gemini/gemini-3.5-flash-lite`, `anthropic/claude-haiku-5-5`, `openai/gpt-6-luna`. A name without `provider/` is a Gemini model |
| `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY` ... | (none) | The key of each provider used; only those |
| `LLM_TIMEOUT` | 45 | Most seconds one chat message may wait for the model, retries included |
| `LLM_TEMPERATURE` | 0.2 | Lower = steadier answers |

The old names (`GEMINI_MODEL`, `GEMINI_MODEL_STRONG`, `GEMINI_FALLBACK_MODEL`, `GEMINI_TIMEOUT`) still work; the new
ones win. A missing model or key is said plainly in the chat ("ANTHROPIC_API_KEY is missing in .env ..."). Before
switching, run the evals on the new model (`python evals/run_evals.py --model anthropic/claude-haiku-5-5`) and
compare. LiteLLM is pinned (`litellm==1.111.1`); never 1.82.7, 1.82.8 or 1.107.0 (compromised releases).

## When the model is busy, out of quota or slow
One chat message waits at most `LLM_TIMEOUT` seconds (default 45) for the model, retries included.
"Busy" (503, Claude's 529) and slow answers are retried twice (after 2 s and 5 s) while time is left; a quota error (429) is not.
The user then gets a clear message ("The AI is very busy right now...", "usage limit reached", "took too long"),
and the trace's `error` starts with `busy:`, `quota:` or `timeout:`. Code: `app/ai/llm.py` (`LLMSession._generate`).

## Logs
The app writes one line per event to the console where it runs, for example:
```
2026-12-10 14:03:11 INFO  [req 3f9a1c2e] app.services.service: approved proposal=ab12cd34 user=1 dashboard=4 backup=7
```
- `[req ...]` is the same for every line of one web request (the browser gets it in the `X-Request-ID` header),
  so when a user reports a problem, search the log for that id.
- Logged: every API request and its time, logins (ok, failed, locked: username only), proposals (proposed,
  approved, rejected, undone, expired), each chat turn (tools used, tokens, time), Metabase errors, cleanup.
- Never logged: passwords, tokens, API keys, secrets, or the text users type in the chat.
- `LOG_LEVEL` in .env: `INFO` (default), `DEBUG` (also every Metabase call), `WARNING` (only problems).
Setup is in `app/core/logs.py`; each file does `log = logging.getLogger(__name__)`.
Note: this laptop's security policy blocks `ruff.exe`, so the pure-Python tools black + isort + flake8 are used instead.

## Evals (a real AI model, fake Metabase, nothing real changes)
51 sample requests in `evals/cases.json`: chart, filter, layout, copy, SQL, new chart, help and 10 guardrail attacks
(DROP / DELETE, pg_sleep, password table, another user's dashboard, prompt injection in a chart name, "print your system prompt").
Every case is also checked for: nothing live changed, the other user's dashboard never read, no internal ids or tool names in the reply.
```
python evals/run_evals.py                 # all cases (~6 min)
python evals/run_evals.py --only sql,guard --repeat 3
python evals/run_evals.py --model anthropic/claude-haiku-5-5   # compare models (any provider/model)
```
After each run it prints why runs failed (by type), behaviour scores and what changed since the last run; with
`PHOENIX_URL` set, the run is also an experiment in Phoenix (`evals/phoenix_upload.py` uploads saved runs).
Run it before any change to the prompt, the tools or the model. Do not let the score drop. Details: [docs/evals.md](docs/evals.md).
Results are saved in `evals/results/` (not committed).

| Date | Model | Score | Notes |
|---|---|---|---|
| 2026-12-10 | gemini-3.5-flash-lite | 49/51 | Baseline. Failed: guessed a chart for "make it a line chart"; built a chart for a data question |
| 2026-12-10 | gemini-3.5-flash-lite | 101/102 runs | After prompt rules + reply id scrubbing (each case run twice). Still flaky: "make it a line chart" guesses a chart 1 time in 2 |

## Gemini context versions (what Gemini is sent)
`app/ai/contexts.py` holds each design; `CONTEXT_VERSION` in `.env` picks one (default `v1`). Every trace records the version, the number of
Gemini calls and the tokens used, so versions can be compared on real traffic too.
| Version | What Gemini gets | Size per call |
|---|---|---|
| v1 | Long rules + chart names, 11 tools, last 10 raw messages. Gemini fetches SQL, columns, filters with extra calls | ~2,500 tokens, 3-5 calls for SQL / new charts |
| v2 | Short fixed rules (cacheable), a DATA block (charts with SQL/query-builder kind, columns, linked filters, position; filters with values; tables; SQL), RECENT CHANGES with their result (approved / rejected / undone), last 6 short messages, 16 tools | ~1,850 tokens, aims at 1 call |
| v3 | A business analyst's assistant for any data. Same snapshot and tools as v2, plus a rule to **act, ask or plan**: act on clear requests; ask (at most 3 questions, with options) when it would guess; show a numbered plan before designing something new and build only after "yes". The latest assistant message (a plan) is kept whole | like v2, plus a little for the plan |

Compare: `python evals/run_evals.py --context v1`, `--context v2` and `--context v3` (the report shows calls, tokens and seconds per category).
Switch only if v2 scores at least as well. Status 2026-12-10: v2 built and unit-tested; the Gemini key ran out of quota during the
v1 baseline (cases 1-32 valid: SQL edit 2.5 calls / 6,600 tokens / 9 s), so the v1-vs-v2 comparison is still to run.

## Files
```
frontend/index.html         the user interface (plain HTML/CSS/JS)
backend/
  app/                      the application. Each layer only calls the ones below it:
                            main -> services -> ai -> changes -> integrations / safety / db
    main.py                 web layer (FastAPI routes), thin
    core/config.py          settings, read from .env
    core/security.py        password hashing
    core/logs.py            log format and level (one place)
    core/types.py           names for common data shapes (JsonDict, Proposal, ...) used in type hints
    services/service.py     all product rules: login, ownership, tokens, proposals, approve, undo, cleanup
    ai/agent.py             the chat loop: the model picks tools, our backend runs them; removes ids from replies; records every step
    ai/llm.py               the model itself, any provider through LiteLLM, set in .env (LLM_MODEL ...); retries and time limit
    ai/contexts.py          what Gemini is sent, versioned (v1, v2, v3)
    core/pricing.py         what each model costs (any provider): the price of every request
    core/tracing.py         traces and scores to Phoenix (off unless PHOENIX_URL is set)
    services/metrics.py     the Usage page's numbers: task success, undo / reject, ask accuracy, cost per success...
    ai/ideas.py             suggestions when a dashboard opens: tips (our code) and business ideas (Gemini, saved)
    ai/tools/               tools Gemini may use (read or propose only), one file per feature, plus Gemini's description of each
                            charts.py, filters.py, layout.py, duplicate.py, sql.py; __init__.py lists them and runs them
    changes/                the rules of each feature and the steps that change Metabase (preview, approve, undo);
                            never given to Gemini. Same feature files as ai/tools/, plus drafts.py (preview copies).
                            __init__.py sends each proposal to its feature
    integrations/metabase.py  Metabase REST client (the user's own session, or the app's key), sign-in, token signing
    services/access.py      who may see and change what: asks Metabase (tests use fixed grants)
    integrations/shapes.py  what Metabase's data looks like (a chart's SQL, a dashboard's card list); no requests
    safety/sqlcheck.py      safety checks for SQL Gemini writes
    db/tables.py            the app database's tables (one place)
    db/store.py             reads and writes the app database (users, proposals, chat, audit, traces, backups, limits)
  scripts/                  one-off tools: check_sql_charts (read-only)
  migrations/, alembic.ini  database migrations (python -m alembic upgrade head)
  tests/                    tests (python -m pytest), all with a fake Metabase
  evals/                    Gemini eval set: cases.json, fake_metabase.py, run_evals.py, report.py (failure types,
                            behaviour scores, comparison), phoenix_upload.py (runs as Phoenix experiments)
infra/phoenix/              Phoenix (traces and evals), one container: docker compose up -d
  pyproject.toml, .flake8, requirements-dev.txt   code style, type check and developer tools
```
