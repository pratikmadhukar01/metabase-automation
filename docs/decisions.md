# Decisions: why it is built this way

Each entry gives the choice, why it was made, and what it costs. Add a new entry when you make a choice that someone
might later question. Change an old entry only by marking it **Replaced by #N**.

---

### 1. Gemini proposes; only our backend changes Metabase, and only after Approve
**Why:** an AI will sometimes misunderstand a request. A wrong change on a live business dashboard is worse than an
extra click. Keeping writes out of Gemini's reach also limits what a prompt injection could do.
**Cost:** every change needs a click, and each feature needs separate preview, approve and undo code.

### 2. Previews are real draft copies in Metabase
**Why:** the user sees exactly what the change will look like, drawn by Metabase itself. SQL changes are test-run
on the draft, so a broken query never reaches the user.
**Cost:** drafts must be cleaned up (on decision, and by a job after 60 minutes). Copying a whole dashboard for
filter and layout previews is slower.

### 3. A backup before every change, and stale checks on Approve and Undo
**Why:** Undo must always work, and must never overwrite a newer edit by someone else. Approve re-reads the live item
and stops if it changed; Undo checks the item still looks like our change left it.
**Cost:** sometimes the user is told "changed meanwhile, please ask again".

### 4. Gemini sees only the dashboard that is open
**Why:** the smallest view is the safest one, and it also means fewer tokens. Gemini was once seen guessing a
dashboard id, so the backend always fills in the id of the open dashboard instead of trusting Gemini's.
**Cost:** a request that spans two dashboards is not possible.

### 5. SQL from Gemini is parsed and checked (sqlglot), not just pattern-matched
**Why:** text patterns are easy to get around. Parsing tells us for sure that it is one SELECT, which tables it reads
(only those already on the dashboard) and which functions it calls.
**Cost:** needs the `sqlglot` package; without it, SQL editing switches itself off. Second lock (done): Metabase
reads the business data as `metabase_reader`, a database login that can only read.

### 6. Our own data in Postgres, through SQLAlchemy Core and Alembic
**Why:** many users at once, a real audit log, and table changes that are tracked (migrations). SQLAlchemy *Core*
(tables and queries, no ORM classes) keeps the database code short and easy to read, and lets tests use SQLite.
**Cost:** a Postgres server to run; every table change needs a migration.

### 7. The rules live in a plain Python service, and the web layer is thin
**Why:** the rules (ownership, limits, the proposal life cycle) can be tested without a web server, and could be
reused by another front end or a scheduled job.
**Cost:** one more layer to read through.

### 8. Folders by layer, and inside them one file per feature
**Why:** a new developer finds code by asking "which layer?" (web, rules, AI, changes, Metabase, database) and then
"which feature?" (charts, filters, layout, duplicate, sql). The layer rule
(`main -> services -> ai -> changes -> integrations / safety / db`) keeps the AI side away from the writing side.
See [architecture.md](architecture.md).
**Cost:** a feature is spread over two files with the same name (`ai/tools/x.py` and `changes/x.py`).

### 9. Plain HTML/CSS/JS front end, with Metabase's guest embed
**Why:** one file and no build step, while the product idea is still changing. Charts are shown by Metabase itself
through signed, short-lived embed tokens (10 minutes), which are checked against ownership each time.
**Cost:** a bigger UI will need a framework (React is planned for later).

### 10. What Gemini is sent is versioned (v1, v2), and every turn is traced
**Why:** prompt and context changes are the riskiest changes to an AI app. Versions let us compare designs on the eval
set and on real traffic (each trace records version, calls and tokens), and roll back with one setting.
**Cost:** old versions stay in the code until one is retired.

### 11. Two kinds of checking: tests with a fake Gemini, evals with the real one
**Why:** tests must be fast, free and repeatable, so Gemini and Metabase are faked. A test fails if it ever tries to
reach the real Gemini. Whether Gemini *chooses* well can only be measured with the real model, as a score
([evals.md](evals.md)).
**Cost:** two things to keep up to date.

### 12. black + isort + flake8 instead of ruff
**Why:** ruff is the more common choice today, but Windows Smart App Control on the development laptop blocks
`ruff.exe`. These three tools are pure Python and do the same job.
**Cost:** three tools instead of one. Switching later is easy because the settings are similar.

### 13. Type hints everywhere, checked by mypy
**Why:** a signature like `approve(user_id: int, proposal_id: str) -> Proposal` tells a reader what goes in and out
without reading the body, and mypy catches "this might be empty" mistakes before users do.
**Cost:** hints must be written and kept correct; mypy runs in CI.

### 14. Logs: one line per event with a request id, never secrets or chat text
**Why:** when something goes wrong, all lines of one click can be found together. Passwords, tokens and what users
type are kept out, so logs can be shared for debugging safely. Chat text stays only in the database.
**Cost:** debugging a chat sometimes needs a look at `agent_traces` instead of the log.

### 15. Secrets only in `.env`; work goes straight to `main`
**Why:** `.env`, `app.db`, `backups/` and `venv/` are never committed. One developer works on this repository,
so changes are pushed directly to `main` (no branches or pull requests). GitHub Actions still checks every push.
**Cost:** if more people join, switch to pull requests with required checks.

### 16. Every Gemini call has a deadline; busy and slow answers are retried
**Why:** free Gemini models are often overloaded ("503 high demand"). Without a time limit a chat message waited
forever, and the server could not even shut down. Now one message waits at most `GEMINI_TIMEOUT` seconds (45),
busy or slow answers are retried twice within that time, quota errors are not retried, and the user gets a
plain message saying which one happened.
**Cost:** on a bad day a user waits up to 45 seconds before being told to try again. Next step: a fallback model.

### 17. Query-builder charts: Gemini edits a simple description, never Metabase's query format
**Why:** Metabase saves query-builder charts in its own format (MBQL) full of ids and uuids. Letting Gemini write it
would fail often and could not be checked. Instead `app/integrations/mbql.py` turns a chart's query into plain terms
(metric, column, group by, filters, sort, limit), Gemini changes those, the backend checks every column name and type
against the table, builds the real query, and test-runs it on a draft copy like SQL changes.
**Cost:** only what the description can say: no joins, custom columns, several steps or more than one metric. Those
charts say so, and their title, type and layout can still be changed.

### 18. New filters, tabs, text and dashboards: one small description, applied the same way to draft and live
**Why:** each of these changes is described in a few fields (for example "a filter on payment_mode"). One function
turns that into the dashboard Metabase should save, and the same function runs on the draft copy and on the live
dashboard, so the preview and the result always match. A new filter connects itself: to query-builder charts on the
same table (by column) and to SQL charts that have a `{{variable}}` with the column's name. New charts are
query-builder charts, built only from tables the dashboard already uses (changed in #41: any table Metabase shows the user).
**Cost:** SQL charts without a matching variable are not filtered (the preview says which). Metabase deletes a tab
together with its cards, so Undo of a new tab moves the cards back first, then removes the tab.

### 19. Several changes in one message: one bundle, all or nothing
**Why:** users ask for several things at once ("rename X, make Y a line chart and add a heading"). Gemini may call
several `propose_` tools in one reply (up to 12). They become one *bundle* (`changes/bundle.py`) with one preview: a
full copy of the dashboard, its charts copied too, with every change applied in order. Approve applies them to the
live dashboard in the same order, with a backup each; if one fails, the ones already made are undone. Undo takes
them all back, newest first. Before each change it is worked out again on the dashboard as it is at that moment,
because the earlier changes have moved things. The user can untick changes; the preview is then rebuilt.
**Cost:** one fingerprint of the whole dashboard and its charts is the "changed by someone else" check, so any edit
in between blocks Approve or Undo of the whole bundle. A new or copied dashboard is always made on its own. Two
changes to the same thing keep the last one.

### 20. v3: the assistant of a business analyst, which acts, asks or plans
**Why:** the users are business analysts who build dashboards for directors, on any company data. Building on a guess
is the most expensive mistake (more Gemini calls, Metabase work and the analyst's time), so v3 decides first: act on
clear requests; ask (one message, at most 3 questions with concrete options) when it would otherwise guess; show a
short numbered plan before designing anything new, and build exactly that plan after "yes". Same snapshot and tools
as v2; the latest assistant message is kept whole so "yes" can build the plan.
**Cost:** one extra round trip for vague requests. v1 stays the default until the evals show v3 is at least as good.

### 21. Big removals ask "are you sure?" first, in code
**Why:** "remove all charts" went straight to a preview, which is easy to approve by mistake, and the analyst loses
what the dashboard shows. Removing 3 or more charts, or the last charts on a dashboard, now stops before any preview
and asks in the chat, listing the charts. The preview is built only when the assistant's previous message was that
question, naming every chart now removed, and it is under 15 minutes old: so a "yes" cannot be stretched to more
charts, and "no" changes nothing. This is enforced in `app/changes/removals.py` and `Service.start_changes`,
whatever Gemini does (the prompt only helps). Every removal, big or small, shows a red warning in the preview.

### 22. Suggestions when a dashboard opens: free tips first, saved AI ideas second
**Why:** the analyst should get ideas before asking. Most useful hints (wrong chart type for a trend, a filter
no chart follows, no headline numbers, no trend) can be seen by our code for free, so those are **tips** with no AI.
**Business ideas** need judgement, so Gemini gets the same compact dashboard snapshot (columns, never data rows)
and returns up to 4 ideas through one function call. They are saved per dashboard and reused until the dashboard
changes (and at most once every 6 hours even then), with 10 calls per user per day: opening a dashboard normally
costs nothing. Gemini's ideas are cleaned (length, duplicates, ideas that repeat a chart). A suggestion never changes
anything: "Try it" sends its request to the chat, which then acts, asks or plans as usual. Used and dismissed
suggestions are recorded, so the most useful kinds can be ranked higher later.

### 23. Cost controls, measured from day one
**Why:** cost has to be seen before it can be cut. Every trace now carries its dollar cost, prompt version (version +
hash of the fixed rules and tools), model and route, and the user's thumbs. The Usage page (admins) groups these by
prompt version, model, day and user, so the effect of each change shows as a before/after. Older traces are priced
from their saved tokens, so the baseline is there too.
**Controls:** a daily budget per user and for the app (checked before Gemini is called, also for dashboard ideas);
model routing by our code (a stronger model only for big requests, only when one is set); a fallback model when the
first is busy or out of quota; implicit prompt caching (fixed rules first, same for everyone), measured as cache hit.
Explicit caching was left out: at about 3,500 fixed tokens per request it would save little and adds storage cost.
**Baseline (2026-12-14):** 101 chats in the last 30 days, $0.20, about $0.0026 per chat, 8,261 tokens per chat,
cache hit 19%, 11.6 s average. Eval v3: 82/98, $0.16 for the whole set.

### 24. Fixing eval failures: code first, prompt second
The v3 run (82/98) failed for three kinds of reasons. **Our code** (fixed in code): sorting "by sum / total /
amount", "last 90 days", "past" and plural units were refused, costing extra rounds and wrong answers (they are now
accepted); a pie or bar chart without a split was allowed (now refused with what to add); the preview was built
before Gemini had read a chart it had just looked up (now it gets the answer first); a copied dashboard plus another
change failed as a whole (the copy is now previewed on its own and the reply names what was left out); a request to
delete data could get no "I can't" (the reply now always says it). **The eval** (fixed in the eval): a data change
plus a fitting new title for the same chart is accepted, since the old title would be wrong. **Judgement** (v3
rules): act at once when the dashboard is fully described, ask when "it", "add a filter" or "performance" leave a
gap, add new charts in the same reply as their new tab, and say which part was not done.
Second pass (12/16 after the first fixes): a guess is now refused in code and sent back to Gemini to ask: a change
to "it" / "this one" when no chart is named now or earlier in the chat, and a new filter on a column the user never
mentioned. "90days" inside the unit is read as last 90 days. The eval counts "Do you want: 1. ... 2. ..." as a
question.

### 25. Renaming tabs and filters
A user asked to rename tabs; with no tool for it Gemini renamed a chart instead. Now `propose_rename` renames tabs
and filters (several at once; a tab may be named by position), previewed and undone like other dashboard edits. In
code, a chart title change is sent back to Gemini when the user is talking about tabs or filters and names no chart.

### 26. Next steps come with each change, in the same Gemini call
Ideas made once when a dashboard opens go stale while the analyst keeps changing it, and a first build (for example
two new tabs) is exactly when suggestions help most. Common practice (follow-up suggestions under each answer) is to
make them with the answer. So in v3 every propose tool has a required `next_steps` field: 2-3 steps for the
dashboard as it will be (in the first propose call of a reply). No extra call (about 100 more output tokens and
about 800 more input tokens, mostly cached). A separate `suggest_next` tool was tried first: Gemini skipped it in
both eval cases, while a required field of the call it is already making is filled reliably (2/2 after the change). They are cleaned in code (shape, length,
no repeat of an existing chart), kept on the proposal, and become the dashboard's ideas only when it is approved (a
rejected change brings none). Saved that way they count as fresh, so opening the dashboard asks Gemini for nothing
more. The open-dashboard ideas call stays for dashboards opened without a chat.

### 27. Removing filters, and filters nobody asked for
A user approved a plan with 3 charts; the built dashboard also had City and Payment Mode filters Gemini added on
its own. In the new dashboard's chat Gemini had no record of that, said the filters were "already there", and with
no tool to remove filters it offered to remove every chart, twice. Fixed in code: `propose_remove_filter` (charts
stay; preview and undo as usual); removing or renaming charts while the user talks about filters or tabs (no chart
named) is sent back to Gemini; a new dashboard gets only filters the user asked for or that were in the approved
plan; and a new dashboard's chat starts with a message saying exactly what was built.
Update: as a required field on every change tool, next steps made Gemini stop after the first change of a
multi-part request (5/5 failed, with the steps asked in the first or the last call). The field was removed from the
tools; how next steps are made is open again (see the next entry once decided).

### 28. Metrics: our Usage page for the numbers, Phoenix for traces and eval runs
**Why:** the eval history and run comparisons were written by hand, and nothing showed whether real users got what
they wanted. The industry pattern is traces + scores + eval datasets in an observability tool.
**Chosen:** Arize Phoenix, self-hosted (one container, its data in our Postgres; open source, ELv2, free for internal
use). Langfuse was the first choice, but self-hosted it needs 7 containers and about 16 GB of RAM. Phoenix gets
every chat as a trace (OpenTelemetry / OpenInference format, so moving to another tool later keeps the code), the
outcome and thumbs as scores, and every eval run as an experiment compared side by side.
**The business numbers stay in our Usage page**, from our own database (the source of truth): task success,
undo / reject rate, ask accuracy, unauthorized changes (must be 0), cost per successful task, P50 / P95, failures by
type, fallback rate, all split by change type. They come from our approve / undo flow, which is our best quality
signal, so they are computed where that data lives.
**Never in the way:** tracing is off without `PHOENIX_URL`; spans are sent in the background and dropped if
Phoenix is down; scores go through one background thread with a short timeout.
**Left for later:** an AI judge for reply wording, repeated runs for flakiness (`--repeat` exists), active users.

### 29. Two tabs never share a name, also the first one
**Bug:** on a dashboard without tabs, "add a new tab with two charts" with the tab named "Overview" made two tabs
called "Overview": our code puts the current charts on a first tab, and that one was always called "Overview". The
new charts matched the first of the two by name and landed with the old charts; the new tab stayed empty.
**Fix (code):** the first tab is named when the change is proposed (`first_tab` on the edit, shown in the preview):
"Overview", or "Main" when the new tab is itself called "Overview". Applying an older proposal without it picks the
same way, and refuses if the two names would still be equal. Tested on the reported chat, as an eval case
(`tab-first-named-overview`), and on a copy of a real dashboard without tabs.

### 30. "All charts the same size" is one change, made in code
**Bug:** "all charts the same size", "two charts in one row", "stack them full width on both tabs" never came out
right. Gemini could only use one-chart steps (wider = +4 columns, taller = +2 rows), each pushing the other charts
down, so it took several tries and charts ended up 16 or 20 columns wide, never side by side.
**Fix (code):** a new tool, `propose_arrange` (per_row 1-4, height, tabs), lays out every chart on the chosen tabs in
one change: the same size for all, N per row in reading order, headings kept full width, other tabs untouched. The
preview, Approve and Undo are the normal layout ones (tabs found by name, so it also works on the preview copy).
One-chart layout steps are refused, with a pointer to `propose_arrange`, when the user's message is about every chart
(all / both / each, same size, N per row, stack, distribute), so Gemini cannot fall back to the old way. Eval cases:
`layout-same-size-all`, `layout-same-size-all-tabs`, `layout-stack-full-width`, `layout-two-per-row`,
`layout-two-per-row-follow-up`, `layout-three-per-row-one-tab`; `multi-maximize-all` (12 steps) became
`layout-maximize-all` (one arrange). Checked on a copy of a real two-tab dashboard: 2 per row and 1 per row, Undo exact.

### 31. Moving charts between existing tabs, and removing a tab
**Bug:** "move all charts from the second tab to the first and delete the second tab" renamed two charts to
"Overview". The assistant could only add a new tab (refused: the name existed), so it made up a change.
**Fix (code):** two dashboard edits, `move_to_tab` (some charts, or everything on a tab, placed below what is there)
and `remove_tab` (its charts move to another tab first, in the same change; the last tab cannot be removed). Tabs are
found by name, so the preview copy works; Undo makes a removed tab again and puts its charts back where they were.
Refused in code: renaming a chart when the user asks to move charts between tabs or remove a tab, or to a tab's name
(unless the user asks for that title); the "tab already exists" error now points to `propose_move_to_tab`. Eval cases:
`tab-move-all-and-delete` (the reported chat), `tab-delete-keeps-charts`, `tab-move-one-chart`,
`tab-move-everything-keep-tab`. Checked on a copy of a real two-tab dashboard: 12 of 12 charts kept, Undo exact.

### 32. "Why is the last chart not like the others": the odd one joins the others
**Bug:** on a tab with 9 full-width charts and one half-width chart, "why last chart is not same size as other charts?"
made all of them half width: Gemini picked "2 per row" although the user gave no size.
**Fix (code):** `propose_arrange` without per_row / height gives each tab the size most of its charts already have,
so the odd ones join the others (and each tab keeps its own look). A per_row or height the user did not ask for (no
number, width, height, full, half, per row, stack ... in the message or the turn before) is refused, telling Gemini to
leave them out. Eval cases `layout-odd-one-joins-others` (the reported chat) and `layout-odd-one-joins-others-arrange`.
Checked on a copy of dashboard 136 set up as it was: the last chart became full width, the other tab was unchanged.

### 33. Codebase audit (December 2026): what was fixed
- **Two clicks at once:** Approve, Reject, Undo and the cleanup first *claim* a proposal (one UPDATE that only works
  if the status is still what it was). The second click gets "already approving/applied". A failed Approve or Undo
  puts the status back. A claim left behind by a crash is released by the cleanup after 10 minutes.
- **A newer proposal replaces the older one only once its preview worked.** Before, a failed preview lost both.
- **Deleting preview copies never fails a change.** It runs after the live write, so an error there used to hide
  the Undo of a change that was really made. Now it is logged. Deep-copy drafts remember the chart copies they made,
  and those are deleted even if a change took one off the draft. A new chart whose test run fails is deleted.
- **Undo puts back only what the change touched:** a chart field change restores that field, and a filter change
  restores that filter's default. Edits made in Metabase since then to other fields or filters are kept. The
  "changed since?" check for dashboard edits now also covers filter settings, which tab each card is on, and
  text boxes.
- **SQL checker:** refuses a CTE named like an allowed table that reads another table, an allowed table name in a
  schema the old SQL did not use, `/*! */` and `/*+ */` comments, and `nextval`/`setval`.
- **Sessions** end when the user is disabled. Login fields have length limits. (Since #36 the password lives in
  Metabase, and a session ends when Metabase ends it.)
- **Gemini tools:** a wrong argument type goes back to Gemini as an error instead of failing the turn. Chart ids
  given twice count once. Tab names on a dashboard without tabs are an error. A text box's tab is checked and shown.
  The guards read the user's previous message only, not the assistant's reply. "Tab 2" is not a size, and "move it
  to the top of the tab" is not a tab move.
- **Agent:** no Gemini call is made after the last round. Changes already prepared are shown. Tokens and cost of a
  model that failed half-way (and of the first model before a fallback) are counted. The "I can't change the data"
  note is not added to "update this chart's data".
- **Metrics:** task success = kept / answered (approved, rejected, or out of date). Replaced and expired proposals
  are not counted.
- **Page:** answers for a dashboard you already left are not shown on the new one. A second Undo click does
  nothing. A signed-out page goes back to sign-in. Only the newest Usage period is shown.
- **Evals:** retries on the agent's own busy/timeout errors, the report labels "expected no_change", the leak check
  also covers replies with a proposal, and an empty run is not uploaded.
- Removed the unused `metabase.create_dashboard_tab`.

### 34. Headings and notes already on a dashboard; filter settings
- **Headings and text boxes** are listed to Gemini with their ids (TEXT BOXES in v2/v3, a list in v1).
  `propose_edit_text` changes the words, or switches heading <-> text. `propose_remove_text` takes boxes off;
  when nothing else is on the rows a box leaves free, the cards below move up.
- **Finding the box again:** on the live dashboard by id, and on the preview copy (new ids) by the same text,
  place and tab. A box changed since makes the proposal stale.
- **Guards (in code):**
  - "change the heading" while there are several headings and none is named: ask which.
  - A new heading is refused when the user asks to change or remove one that is there.
  - A chart's title is never changed or removed when the user talks about a heading or note.
- **Filter settings:** `propose_filter_settings` sets several values or one (`isMultiSelect`) and the type within
  the filter's kind (text, number or date come from its column, so the kind never changes). The default is kept
  when it fits, cut to one value, or cleared, and the preview says so.
- **Filters on SQL variables:** checked on Metabase 0.65 with a temporary card.
  - Several values for a plain `{{variable}}` fail (HTTP 400).
  - The type does not change what the SQL does ("contains" still ran `city = 'Mum'`).
  - So both are refused for such filters, and the screen and Gemini show them as "one value".
- Checked on deep copies of dashboards 136 (heading edit, heading -> text, remove; exact Undo) and 185 (City
  "contains" filtered like City = Mumbai, one value only, number "between"; exact Undo). Eval cases `text-*` and
  `filter-*` (10 new).

### 35. How a chart looks; table columns and colour rules
- **One change kind, "format":** a proposal holds a list of exact settings (path, value before, value after) in the
  chart's `visualization_settings`. Approve checks each still holds its old value (else stale); Undo puts back only
  those paths and is refused when one changed since. Other settings changed meanwhile are kept.
- **Key names** were taken from a chart formatted in Metabase 0.65's own editor (`column_settings` keyed
  `["name","sum"]`, `series_settings`, `graph.show_values`, `graph.goal_value`, `table.columns`,
  `table.column_formatting`).
- **Lakhs and crores** are a scale and a suffix ("₹163.9 L"). Metabase has no Indian comma grouping (12,34,567).
- **Percent:** Metabase's percent multiplies by 100. A column stored as 25 (largest value over 1.5) gets a "%"
  sign instead. The values are read inside the app only; never sent to Gemini.
- **Goal line:** Metabase draws it in the numbers as shown, so 50 lakh is saved as 50 when the chart shows lakhs,
  and moved to the new unit when the unit changes. A unit that makes every value look like 0 gets a warning.
- **Colours on every chart kind** (names read from Metabase 0.65's own code):
  - bar, line, area, row, combo, scatter: `series_settings[<series>].color`, where a series is a measure or each
    value of the split column ("UPI"). One colour on a split chart warns that the series look alike.
  - pie: `pie.colors[<slice>]`, and the slice's entry in a saved `pie.rows` too (its colours win). One colour for a
    whole pie is refused: ask which slice gets which.
  - waterfall: increase / decrease / total colours. Progress bar: `progress.color`. Gauge: its ranges' colours.
  - number tile: `scalar.segments` (one colour, or by value: below / above a number, via propose_highlight).
  - table: colour rules only. Funnel and map: no colour settings.
  - Series and slices are read from the chart's result (labels only, like a filter's choices).
- **Colours come from the user (in code):** each colour must be in the user's message or the one before ("yes all
  of them" after "make all charts red"). Otherwise the tool refuses and Gemini asks which charts and colours.
- **Not possible (Gemini says so):** the legend; single bars of a one-series chart. Sort order is data:
  propose_sql / propose_query.
- **Guard:** "rename the Sum column" is never a chart rename (checked in code before the chart's name).
- Checked on a deep copy of dashboard 136, viewed as embeds in Metabase: ₹ in lakhs, green bars with values,
  axis titles, goal line at the right height, table columns renamed and reordered, red rows and green cells; Undo
  of all 10 changes left every chart exactly as before. Colours checked the same way on a copy of 136 (split bars, pie slices, number tile by value, waterfall;
  exact Undo). Eval cases `format-*` (16).

### 36. Sign-in and access come from Metabase (nothing assigned in the app)
- **Sign in** with the Metabase email and password: the app asks Metabase (`POST /api/session`) and keeps only the
  Metabase session in the signed cookie. No passwords or hashes in our database; the user row is keyed by the
  Metabase user id, so a changed email follows. Lockout (5 failures a minute) is checked before Metabase is asked.
- **Every request runs as the user:** the session is set per request (a context variable), and every Metabase call
  sends it. So the dashboard list (`/api/search`, live: the default search index lags after a delete), open,
  preview, Approve and Undo all get Metabase's own answer, and Metabase's history shows the user's name.
- **Edit or view:** `can_write` from Metabase. View-only users can open, ask and copy; a change is refused in code
  (preview, Approve and Undo each check again, so access taken away meanwhile counts), and Gemini is told so in the
  snapshot. A copy or new dashboard from a view-only dashboard goes into their personal collection.
- **Still the app's key** (admin-only in Metabase): turning on embedding, and deleting preview drafts. Guest embeds
  skip Metabase permissions, so the app checks access before signing one.
- **Session ended in Metabase** (sign-out, deactivated, expired): the next call gets 401, the cookie is cleared,
  and the user signs in again. Caches of metadata are kept per session, so nothing leaks between users.
- **Admins:** Metabase admins, plus `ADMIN_USERS` emails.
- Checked end to end with a temporary Metabase user in a group with edit, view and no access on three collections:
  list, open, refusal (403), change + undo (Metabase history: changed by that user), copy into the personal
  collection, embeds, sign-out. The user, group, collections and dashboards were removed afterwards (Metabase can
  only deactivate a user).

### 37. Replies never claim a preview that does not exist; "yes" builds the plan as agreed
- Seen in use: the colour check refused all four tries, and Gemini still said "I've prepared a preview". Now the
  code checks the reply: with no proposal made, a reply saying a preview is ready or a change is done is replaced
  by an honest one ("I could not prepare that change, so there is nothing to approve yet").
- **Colours that count as the user's:** named by the user (now or just before); offered by the assistant and
  agreed to ("Shall I make them red?" - "yes"); or, when the user asks for the same colour as another chart, a
  colour already on a chart of this dashboard (Gemini is told each chart's exact colours, on every chart kind).
- **An agreed plan is binding, in code:** after "yes" to a plan, a new chart that is not in the plan is refused
  (Gemini must say which item cannot be built and why). A plan item missing from the preview is named in the reply.
  Seen in use: "Revenue by Segment" was planned, "Customers by City" built in its place without a word.

### 38. Colours Metabase saved by name, and visualizer tiles
- Seen in use: "all charts green" left two charts red. (1) Metabase's editor saves a colour name next to the hex
  (`"color_name": "accent3"`), and the name wins when it draws (read in Metabase 0.65's code). Setting a colour now
  removes the name, as Metabase's own picker does; Undo puts it back. (2) The same chart placed again and set up in
  Metabase's visualizer keeps its own settings on the tile (columns named COLUMN_1, COLUMN_2 ...), which win over
  the chart's. A change to a chart's look now also changes every such tile (its columns renamed), with the same
  stale check at Approve and the same Undo.
- Gemini is told the colour each tile actually draws, so "same colour as X" and "already green" are right.

### 39. Any AI model, through LiteLLM, chosen in .env
- Before, about 150 lines spoke Google's own format (GeminiModel); everything else already went through a small
  Model / Session / Turn interface. Those lines are now `app/ai/llm.py` on LiteLLM: one OpenAI-shaped format for
  Gemini, Claude, OpenAI, DeepSeek, OpenRouter and 100+ others. `LLM_MODEL=provider/model` in .env picks it; the
  strong and fallback models may be other providers. The old GEMINI_* settings still work.
- Not LangGraph: our loop is small, already traced and tested, and LangGraph would not remove provider code.
- Kept exactly: retries (2 s, 5 s), the 45 s limit per message, no call under 10 s, busy / quota / timeout messages.
  The model's own answer is sent back as it came, so Gemini's thought signatures survive tool calls.
- Claude does not cache on its own: the rules are marked for caching. Prices for Gemini, Claude and OpenAI are in
  `pricing.py`; any other model uses LiteLLM's price list. Old traces (no "gemini/") count as the same model.
- Safety: version pinned (1.111.1, no known issues); its telemetry is off; its price list is the one it ships with
  (no download). Some LiteLLM releases were compromised (1.82.7, 1.82.8, 1.107.0): upgrade only on purpose.
- Switching models is a .env change, but only after the evals pass on the new one.

### 40. "The same charts on a new tab" shows them there as well; it never moves them
- Seen in use: "add new tab with same charts as this" moved four charts off the first tab, and the preview said the
  first tab kept "all current charts". The tab tools could only move.
- propose_add_tab and propose_move_to_tab now take keep_original: each chart gets a second tile on the tab (same
  chart, size, look and filter connections; the tab laid out as the original), so a later edit shows on both.
  Undo removes the new tiles. Checked on a real copy of a dashboard: preview, approve, undo.
- Enforced in code: when the user said "same", "also", "copy", "keep", "both" ... (or said yes to an offer saying
  it) and not "move", a move is refused; when they said "move", keeping is refused. Unclear wording is left to the
  model.
- The preview names what happens: "Main (all current charts), Overview (also showing ...; they stay where they are
  too)" or "Main (the other charts), Overview (with ... moved there)": never "all current charts" when some move.

### 41. Any table the user may see in Metabase, not only the dashboard's
- Before, new charts and SQL could only use tables the open dashboard's charts already read: a safe stand-in while
  the app had no rule of its own for who may see which table. Since #36 Metabase signs users in, and Metabase already
  has that rule (data permissions). Tested with real data (Kaggle Olist, 9 tables): a join to a table no chart used
  yet was refused, which made the assistant hardly usable on a new dataset.
- Now `ai/tools/tables.py` asks Metabase, as the user, for their databases and tables. Only those are listed or
  usable: new charts and dashboards, and SQL (joins included). Tables a Metabase admin hid (hidden, technical, cruft)
  are left out even for SQL. SQL is only written where Metabase lets the user write SQL ("native" permission).
  Metabase's demo database is only offered when a chart already uses it.
- Tables are named as SQL names them: `orders` in the default schema (public), `kaggle.orders` in another, so two
  tables called orders are never mixed up; a name from another database (`db.schema.table`) is refused.
- A new filter still uses a table the dashboard's charts read: on any other table it would connect to nothing.
- Many tables: the model is sent their names; columns come from get_tables / get_schema (with tables=[...] when
  there are more than 400 columns).
- To keep a table away from the assistant: take the user's access away in Metabase, or hide the table in Metabase's
  Table Metadata.

### 42. What the user may do with the data comes from Metabase's permission graph
- Found in a real chat: Alice's group ("All Users") may build charts on the data but not write SQL ("Create queries:
  query builder only"). Metabase's database list still said native "write", so the assistant wrote SQL, Metabase
  refused to save it (HTTP 403) and the user only saw "Sorry, I could not work that out".
- Now `ai/tools/tables.py` reads the permission graph for the database (with the app's key: users may not read it)
  and the user's groups: SQL only when one of their groups has "query builder and native" on the whole database (or
  they are an admin); a schema where none of their groups may create queries is left out. The model is told up front
  that SQL is not allowed, so it builds the chart without SQL instead.
- A 403 from Metabase while building a preview becomes a plain message ("your Metabase permissions do not allow ...;
  a Metabase admin can give access"), never a raw HTTP error.
- Metabase's answers are cached per user for 60 seconds, so a permission an admin changes applies within a minute.

### 43. Joins in query-builder charts, and ideas leave the list once used
- Users whose Metabase group may not write SQL (#42) still need "revenue per customer name" or "top sellers": data
  that lives in two tables. The simple query description (`integrations/mbql.py`) now has `joins` [{table, left,
  right}], built as Metabase's own left join (the editor's "Join data"), so Metabase checks the user's access on save
  as for any question. Joined columns are named "alias.column" (alias = the table's name, e.g. customers.name); a
  plain name is accepted when only one joined table has it. At most 3 joins; join columns must hold the same kind of
  value; only tables the user may query can be joined. Charts saved with a join in Metabase's editor are read and
  can be edited too (a plain left join on one column pair; anything else stays "advanced").
- Checked on the real Metabase with the Kaggle tables: order_items joined with sellers runs, saves and reads back.
- An idea the user tried ("Try it") stayed in the list after its chart was on the dashboard. Now the chat sends the
  idea's key with the messages that follow "Try it" until a change is made; the change keeps it (`idea_key`), and
  approving it records `idea_applied` (for the dashboard, so for everyone). Undo records `idea_undone` and the idea
  is offered again. Rejected changes leave the idea where it is. Tips need none of this: they are worked out from
  the dashboard each time.

### 44. A chart is judged as the dashboard draws it
- Found in a real chat: "make the x axis uppercase for all charts" changed 5 of 6. The sixth chart is saved as a
  table, but its dashboard tile (set up in Metabase's visualizer) draws it as bars. The assistant was told "table",
  so it skipped it; the format tool would have refused it too ("a table chart has no axes").
- Now the chart type the dashboard draws is what counts: the DATA block says "bar (drawn so by its tile; saved as
  table)", v1's chart list and get_chart say bar, and axis titles, values on bars, goal lines and colours are
  allowed and judged as drawn (and written to the tile as well). Table-only settings are refused with the reason.
- A type change on such a chart changes the tile's type (the one shown), with the same checks, backup and Undo as
  other tile settings; the saved chart is left as it is.


### 45. Names come from the user, and a yes means everything offered
- Found in a real chat: "add two tabs" made "Tab 1" and "Tab 2" without asking; a "yes" to charts offered for
  "Tab 1 (Customer Insights)" built the charts but not the names; "add the suggested names" then renamed by number,
  and "1", "2" were read as positions, so Overview and Tab 1 got the names meant for Tab 1 and Tab 2.
- New tab names, a first tab's name and new names in renames must come from the user: said now or in their last
  message, offered and agreed to with a yes, an earlier suggestion they point back at ("the suggested names"), or
  left to the assistant in words ("you choose"). Otherwise the tool refuses and the assistant asks.
- Tabs and filters are found by exact name only, never by number; the refusal lists each name with its place.
- A yes to a reply that offered names for tabs also covers those names: if Gemini leaves them out it gets one more
  round to add them, and the reply says any that are still missing.

### 46. Axis title case is worked out in code; a column may carry its table; joins in any order
- Found in a real chat: "x and y axis of all charts to uppercase" wrote "X AXIS" / "Y AXIS" on every chart. Charts
  with no title of their own were described as "default", so the model did not know what they showed.
- Now get_chart and the preview give the titles as shown (Metabase's default is the x column's name and, with one
  measure, the measure's name). `x_axis_case` / `y_axis_case` (upper, lower, title) change the case of those in
  code; placeholders such as "X axis" or "default" are refused as titles.
- From the same chat: "kaggle.customers.customer_city" was refused on a chart of kaggle.customers, and a join was
  refused because the join it built on came later in the list. A column may now be written as `column`,
  `table.column` or `schema.table.column` (its own table or a joined one), and joins are put in working order.

### 47. Any colour name; refusals say which colour; slices spelt nearly right; no false "preview ready"
- Found in a real chat: "delivered: green, shipped: white, cancelled: black or any other" for a pie gave nothing, then
  a reply saying a preview was ready. White was not a known colour, so the model swapped in others; the guard
  refused those (rightly) but only said "the user has not said which colour", so it kept guessing. "cancelled" did
  not match the slice "canceled".
- Every CSS colour name now works (white, navy, light blue ...); Metabase's palette names keep its own shades.
- A refused colour is named, with the colours the user did say. "Any other" / "you choose" next to their colours
  leaves the rest to the assistant.
- A series, slice or range name spelt nearly right is matched when only one is that close.
- A reply that says something was prepared or points at a preview, when nothing was, is replaced by the truth.
