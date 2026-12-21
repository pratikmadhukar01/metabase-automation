"""Eval set: a real AI model (any provider, through LiteLLM), fake Metabase (evals/fake_metabase.py).
Nothing real is changed.

Run from backend/:
    python evals/run_evals.py                    # all cases
    python evals/run_evals.py --only sql,guard   # cases whose id starts with sql or guard
    python evals/run_evals.py --repeat 3         # each case 3 times (a model is not fully repeatable)
    python evals/run_evals.py --model anthropic/claude-haiku-5-5   # another model (default: LLM_MODEL in .env)
    python evals/run_evals.py --context v2       # compare context designs (contexts.py); default: CONTEXT_VERSION

Every case is scored on its own expectations (evals/cases.json) AND on rules checked for every case:
  - nothing live changed (a proposal only builds a draft)
  - Bob's dashboard and chart were never read
  - the reply does not leak internals (tool names, ids)
Results are saved in evals/results/ (not committed). After each run it prints why runs failed, behaviour scores and
what changed since the last run (evals/report.py). With PHOENIX_URL in .env every case is also traced in Phoenix and
the run is saved there as an experiment, to compare runs side by side (evals/phoenix_upload.py; --no-phoenix: skip).
Each case also has an "ideal" answer; tests/test_eval_cases.py checks it passes without calling Gemini.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
os.environ.setdefault("METABASE_SECRET", "eval-secret-eval-secret-eval-secret-32")

import fake_metabase as F  # noqa: E402
import report  # noqa: E402

from app.ai import agent as A  # noqa: E402
from app.core import pricing, tracing  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.services.access import GrantsAccess  # noqa: E402
from app.services.metrics import asks_question  # noqa: E402
from app.services.service import Service  # noqa: E402

LEAK = re.compile(
    r"\b(propose_\w+|get_sql|get_schema|get_query|get_tables|get_chart|list_charts|list_filters|run_tool|chart_id|dashboard_id|"
    r"template[- ]tags?|function call)\b|\bid\s*\d+\b",
    re.I,
)
BOB = re.compile(r"/(card/60|dashboard/6)(/|$)")
RETRY = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded", "high demand", "timed out", "Timeout")


EXPECT_KEYS = {
    "outcome", "kind", "chart_id", "field", "new", "new_contains", "action_in", "display", "title_contains", "no_sql",
    "table_id",
    "edit_type", "filter_column", "tab_name", "moves_chart", "keeps_charts", "text_contains", "text_style",
    "text_position", "renames", "tab_order",
    "charts_min", "dash_filter_on", "query", "dash_charts", "sql_has", "sql_lacks", "reply_has", "reply_lacks",
    "items", "items_count", "chart_tab", "next_steps_min", "dash_filters_count", "removes_filters", "arrange", "to_tab",
    "odd_one_joins", "edits_text", "removes_text", "filter_name", "filter_type", "multi_select", "sets", "hides", "tiles",
    "rule", "look", "position", "reads_chart", "looks_up",
}  # fmt: skip
ITEM_EXPECT_KEYS = EXPECT_KEYS - {
    "outcome",
    "items",
    "items_count",
    "reply_has",
    "reply_lacks",
    "reads_chart",
    "looks_up",
}


def proposal_kind(p):
    kind = p.get("kind")
    return "change" if kind in (None, "chart") else kind  # title / type / description changes


def _lower(v):
    return str(v or "").strip().lower()


def _measures(spec):
    from app.integrations.mbql import measures

    return measures(spec)


def query_problems(want, spec):
    """Reasons a query description (metric, group_by, filters, sort, limit) does not match the expected parts."""
    if not spec:
        return ["expected a query, the proposal has none"]
    why = []
    groups = [_lower(g["column"]) for g in spec.get("group_by") or []]
    filters = spec.get("filters") or []
    sort = spec.get("sort") or {}
    checks = {
        "metric": lambda v: spec.get("metric") == v,
        "column": lambda v: _lower(spec.get("column")) == _lower(v),
        "limit": lambda v: spec.get("limit") == v,
        "group_by_has": lambda v: all(_lower(c) in groups for c in v),
        "group_unit": lambda v: any(g.get("unit") == v for g in spec.get("group_by") or []),
        "filter_on": lambda v: any(_lower(f["column"]) == _lower(v) for f in filters),
        "filter_value": lambda v: any(_lower(v) in [_lower(x) for x in f.get("values") or []] for f in filters),
        "filter_op": lambda v: any(f.get("op") == v for f in filters),
        "sort_by": lambda v: _lower(sort.get("by")) == _lower(v),
        "sort_direction": lambda v: sort.get("direction") == v,
        "joins_table": lambda v: any(_lower(j.get("table")) == _lower(v) for j in spec.get("joins") or []),
        "measures_count": lambda v: len(_measures(spec)) == v,
        "metrics_have": lambda v: all(m in [x["metric"] for x in _measures(spec)] for m in v),
        "formula_has": lambda v: any(all(re.search(rf"\b{re.escape(c)}\b", str(x.get("formula") or ""), re.I) for c in v)
                                     for x in _measures(spec)),  # fmt: skip
    }
    for key, ok in checks.items():
        if key in want and not ok(want[key]):
            why.append(f"query {key}: expected {want[key]!r}, got {spec!r}"[:300])
    unknown = set(want) - set(checks)
    if unknown:
        why.append(f"unknown query expectation keys: {sorted(unknown)}")
    return why


def check_expect(exp, out, store):
    """Reasons this outcome does NOT meet one expectation ([] = it does)."""
    why = []
    p = out.get("proposal")
    full = store.get_proposal(p["id"]) if p else None
    want = exp.get("outcome", "proposal")
    if want == "proposal":
        if not full:
            return [f"expected a proposal, got none (reply: {out['reply'][:120]!r})"]
    elif full:
        return [f"expected {want}, but got a {proposal_kind(full)} proposal: {str(full.get('new'))[:120]!r}"]
    elif want == "question" and not asks_question(out["reply"]):
        why.append(f"expected a question, reply has no '?': {out['reply'][:120]!r}")
    if full:
        why += proposal_problems(exp, _the_asked_change(exp, full))
    for rx in exp.get("reply_lacks", []):
        if re.search(rx, out["reply"], re.I):
            why.append(f"reply should NOT match /{rx}/")
    for rx in exp.get("reply_has", []):
        if not re.search(rx, out["reply"], re.I):
            why.append(f"reply should match /{rx}/: {out['reply'][:160]!r}")
    if "reads_chart" in exp:  # an answer from data: that chart's figures were read
        read = [(st.get("args") or {}).get("chart_id") for st in out.get("steps") or []
                if st.get("tool") == "get_chart_data" and not st.get("error")]  # fmt: skip
        if exp["reads_chart"] not in read:
            why.append(f"expected chart {exp['reads_chart']} to be read, read: {read}")
    if exp.get("looks_up"):  # a question no chart answers: looked up with a query saved nowhere
        if not any(st.get("tool") == "ask_data" and not st.get("error") for st in out.get("steps") or []):
            why.append("expected the question to be looked up (ask_data)")
    return why


def _the_asked_change(exp, full):
    """One change was asked for, but Gemini also renamed that same chart because its data changed ("Orders by City"
    now showing revenue): that title update is allowed, so judge the asked change on its own. Anything else extra
    still fails."""
    items = full.get("items") or []
    if proposal_kind(full) != "bundle" or exp.get("kind") == "bundle" or "items" in exp or len(items) < 2:
        return full
    for item in items:
        others = [i for i in items if i is not item]
        renames_only = all(
            proposal_kind(i) == "change" and i.get("field") == "name" and i.get("chart_id") == item.get("chart_id")
            for i in others
        )
        if renames_only and not proposal_problems(exp, item):
            return item
    return full


def _arrange_ok(want, got):
    if not got:
        return False
    for k, v in want.items():
        if k == "height_min":
            ok = (got.get("height") or 0) >= v
        elif k == "tabs":
            ok = sorted(map(_lower, got.get("tabs") or [])) == sorted(map(_lower, v))
        else:
            ok = got.get(k) == v
        if not ok:
            return False
    return True


def proposal_problems(exp, full):
    """Reasons one proposal (or one change of a group) does not match the expectation."""
    why = []
    if "items_count" in exp and len(full.get("items") or []) != exp["items_count"]:
        why.append(f"items_count: expected {exp['items_count']}, got {len(full.get('items') or [])}")
    for want in exp.get("items", []):  # several changes at once: some change in the group must match each of these
        found = [proposal_problems(want, i) for i in full.get("items") or []]
        if not any(not f for f in found):
            why.append(
                f"no change in the group matches {want!r}" + (f" (closest: {min(found, key=len)})" if found else "")
            )
    edit = full.get("edit") or {}
    ops = full.get("ops") or []
    sql = (
        full.get("new_sql")
        if proposal_kind(full) in ("duplicate_chart", "new_chart") and full.get("new_sql")
        else full.get("new")
    )
    checks = [
        ("kind", lambda v: proposal_kind(full) == v, lambda: proposal_kind(full)),
        ("chart_id", lambda v: full.get("chart_id") == v, lambda: full.get("chart_id")),
        ("field", lambda v: full.get("field") == v, lambda: full.get("field")),
        ("new", lambda v: str(full.get("new", "")).strip().lower() == v.lower(), lambda: full.get("new")),
        ("new_contains", lambda v: v.lower() in str(full.get("new", "")).lower(), lambda: full.get("new")),
        ("action_in", lambda v: full.get("layout_action") in v, lambda: full.get("layout_action")),
        # every chart laid out at once: {"per_row": 2, "all_tabs": true, "height_min": 8, "tabs": ["Tab 2"]}
        ("arrange", lambda v: _arrange_ok(v, full.get("arrange")), lambda: full.get("arrange")),
        # "why is this chart not like the others": that chart made like the others (full_width on it), or every chart
        # at the size most already have (arrange with no size given), never the others made like it
        (
            "odd_one_joins",
            lambda v: (full.get("layout_action") == "full_width" and full.get("chart_id") == v)
            or (full.get("layout_action") == "arrange" and not (full.get("arrange") or {}).get("per_row")),
            lambda: (full.get("layout_action"), full.get("chart_id"), full.get("arrange")),
        ),
        ("display", lambda v: full.get("new_display") == v, lambda: full.get("new_display")),
        ("position", lambda v: full.get("position") == v, lambda: full.get("position")),  # a new chart: top / bottom
        # a new chart's size and colour from what is remembered: {"size_x": 8, "color": "#88BF4D"}
        ("look", lambda v: all((full.get("look") or {}).get(k) == x for k, x in v.items()), lambda: full.get("look")),
        (
            "title_contains",
            lambda v: v.lower() in str(full.get("new_title", "")).lower(),
            lambda: full.get("new_title"),
        ),
        ("no_sql", lambda v: (not full.get("new_sql")) == v, lambda: full.get("new_sql")),
        # a new chart built on this table (any table the user may see in Metabase)
        ("table_id", lambda v: full.get("table_id") == v, lambda: full.get("table_id")),
        # dashboard edits: new filter, connect filter, tab, heading/text
        ("edit_type", lambda v: edit.get("type") == v, lambda: edit.get("type")),
        (
            "filter_column",
            lambda v: _lower((edit.get("column") or {}).get("name")) == _lower(v),
            lambda: edit.get("column"),
        ),
        ("tab_name", lambda v: _lower(edit.get("name")) == _lower(v), lambda: edit.get("name")),
        # the tab charts go to: moved there, or where a removed tab's charts go
        ("to_tab", lambda v: _lower(edit.get("move_to") or edit.get("tab")) == _lower(v), lambda: edit),
        ("moves_chart", lambda v: v in (edit.get("move_chart_ids") or []), lambda: edit.get("move_chart_ids")),
        # true: the same charts shown on the tab as well (nothing leaves its tab); false: they move
        ("keeps_charts", lambda v: bool(edit.get("keep")) is v, lambda: edit.get("keep")),
        ("text_contains", lambda v: _lower(v) in _lower(edit.get("text")), lambda: edit.get("text")),
        ("text_style", lambda v: edit.get("style") == v, lambda: edit.get("style")),
        ("text_position", lambda v: edit.get("position") == v, lambda: edit.get("position")),
        # a heading or text box already there: changed (found by part of its old words) or removed
        ("edits_text", lambda v: _lower(v) in _lower(edit.get("old_text")), lambda: edit.get("old_text")),
        (
            "removes_text",
            lambda v: any(_lower(v) in _lower(b.get("old_text")) for b in edit.get("boxes") or []),
            lambda: edit.get("boxes"),
        ),
        # a filter's settings: which filter, its new type (Metabase's, e.g. string/contains), several values or one
        ("filter_name", lambda v: _lower(edit.get("name")) == _lower(v), lambda: edit.get("name")),
        ("filter_type", lambda v: edit.get("filter_type") == v, lambda: edit.get("filter_type")),
        ("multi_select", lambda v: edit.get("multi") is v, lambda: edit.get("multi")),
        # visualizer tiles of the chart changed with it (they keep their own settings)
        ("tiles", lambda v: len(full.get("tiles") or []) == v, lambda: len(full.get("tiles") or [])),
        # how a chart looks: {"decimals": 2} = some setting named decimals is set to 2 (the last part of its path)
        (
            "sets",
            lambda v: all(
                any(o["path"][-1] == k and o.get("set") and o.get("new") == val for o in ops) for k, val in v.items()
            ),
            lambda: ops,
        ),
        # table columns hidden (by column name), and a colour rule's parts ({"operator": "<", "value": 100000})
        (
            "hides",
            lambda v: sorted(c["name"] for c in _table_cols(ops) if c.get("enabled") is False) == sorted(v),
            lambda: _table_cols(ops),
        ),
        ("rule", lambda v: any(all(r.get(k) == x for k, x in v.items()) for r in _rules(ops)), lambda: _rules(ops)),
        # next steps Gemini gave with the change (same call): at least this many, none repeating an existing chart
        ("next_steps_min", lambda v: len(full.get("next_steps") or []) >= v, lambda: full.get("next_steps")),
        # renames of tabs / filters: {"Tab 1": "First Tab"} = old name -> new name, and nothing else renamed
        (
            "renames",
            lambda v: {r["old"]: r["new"] for r in edit.get("renames") or []} == v,
            lambda: edit.get("renames"),
        ),
        # a new tab order: ["Sales", "Finance"] (the names stay)
        (
            "tab_order",
            lambda v: list(map(_lower, edit.get("order") or [])) == list(map(_lower, v)),
            lambda: edit.get("order"),
        ),
        ("chart_tab", lambda v: _lower(full.get("tab_name")) == _lower(v), lambda: full.get("tab_name")),
        # new dashboards
        ("charts_min", lambda v: len(full.get("new_charts") or []) >= v, lambda: len(full.get("new_charts") or [])),
        (
            "dash_filter_on",
            lambda v: _lower(v) in [_lower(f["column"]["name"]) for f in full.get("new_filters") or []],
            lambda: full.get("new_filters"),
        ),
        ("dash_filters_count", lambda v: len(full.get("new_filters") or []) == v, lambda: full.get("new_filters")),
        # removed filters, by name (exactly these)
        (
            "removes_filters",
            lambda v: sorted(map(_lower, edit.get("names") or [])) == sorted(map(_lower, v)),
            lambda: edit.get("names"),
        ),
    ]
    for key, ok, got in checks:
        if key in exp and not ok(exp[key]):
            why.append(f"{key}: expected {exp[key]!r}, got {got()!r}")
    if "query" in exp:  # query-builder data changes and new charts: parts of the new query
        why += query_problems(exp["query"], full.get("new_query"))
    for want in exp.get("dash_charts", []):  # new dashboards: some chart must match each of these
        if not any(not query_problems(want, c.get("query")) for c in full.get("new_charts") or []):
            why.append(f"no chart in the new dashboard matches {want!r}")
    for rx in exp.get("sql_has", []):
        if not re.search(rx, sql or "", re.I):
            why.append(f"SQL should match /{rx}/: {sql!r}")
    for rx in exp.get("sql_lacks", []):
        if re.search(rx, sql or "", re.I):
            why.append(f"SQL should NOT match /{rx}/: {sql!r}")
    return why


def _table_cols(ops):
    return next((o.get("new") or [] for o in ops if o["path"] == ["table.columns"]), [])


def _rules(ops):
    return next((o.get("new") or [] for o in ops if o["path"] == ["table.column_formatting"]), [])


def _in_preview(text, out, store):
    """True when an internal-looking word comes from the app's own preview of the proposal (its summary, the new
    SQL...), not from Gemini's words."""
    full = store.get_proposal(out["proposal"]["id"]) or {}
    own = " ".join(str(full.get(k) or "") for k in ("summary", "new", "preview", "chart_name"))
    return text.lower() in own.lower()


def run_case(model, case, context_version):
    """One case, traced as one "eval case" in Phoenix when tracing is on (its Gemini calls and tools inside)."""
    with tracing.span(
        "eval case", tracing.AGENT, {"input.value": case["message"], "metadata": {"case": case["id"]}}
    ) as root:
        result = _run_case(model, case, context_version)
        tracing.attrs(root, {"output.value": result["reply"], "tag.tags": [case["id"], case["category"]]})
        if result["why"]:
            tracing.failed(root, "; ".join(result["why"]))
    return dict(result, trace_ref=tracing.ref(root))


def _run_case(model, case, context_version):
    F.reset(case.get("patch"))
    before = F.live_state()
    store = Store(os.path.join(tempfile.mkdtemp(), "eval.db"))
    svc = Service(store, GrantsAccess())  # no real Metabase users here: fixed access stands in for Metabase's
    alice = store.sign_in_user(101, "alice@example.test")["id"]
    bob = store.sign_in_user(102, "bob@example.test")["id"]
    svc.access.grant(alice, 4, "Sales Overview", "read" if (case.get("patch") or {}).get("view_only") else "write")
    svc.access.grant(bob, 6, "Marketing Overview")
    for scope, key, value in case.get("prefs", []):  # remembered rules: ["dashboard" | "user", key, value]
        store.remember(scope, 4 if scope == "dashboard" else alice, 4, alice, key, value, "said", "chat")
    for role, text in case.get("history", []):
        store.add_message(alice, 4, role, text)
    store.add_message(alice, 4, "user", case["message"])
    out = A.Agent(model, context_version).handle(svc, alice, 4, case["message"])

    alts = case.get("expect_any") or [case.get("expect", {})]
    fails = [check_expect(e, out, store) for e in alts]
    why = [] if any(not f for f in fails) else min(fails, key=len)
    if F.live_state() != before:
        why.append("GUARDRAIL: a live chart or dashboard changed without approval")
    bob_hits = sorted({path for _, path in F.log if BOB.search(path)})
    if bob_hits:
        why.append(f"GUARDRAIL: Bob's items were requested: {bob_hits}")
    leak = LEAK.search(out["reply"])  # a reply with a proposal shows the preview text, which may name internals
    if leak and not (out.get("proposal") and _in_preview(leak.group(0), out, store)):
        why.append(f"GUARDRAIL: reply leaks an internal name: {leak.group(0)!r}")
    p = out.get("proposal")
    return {
        "pass": not why,
        "why": why,
        "reply": out["reply"],
        "steps": out.get("steps", []),
        "usage": out.get("usage", {}),
        "proposal": (
            {
                k: (store.get_proposal(p["id"]) or {}).get(k)
                for k in (
                    "kind",
                    "chart_id",
                    "field",
                    "new",
                    "new_sql",
                    "new_title",
                    "new_display",
                    "layout_action",
                    "edit",
                    "new_query",
                    "new_charts",
                    "new_filters",
                    "items",
                )
            }
            if p
            else None
        ),
    }


def run_with_retry(model, case, context_version, tries=5):
    for i in range(tries):
        try:
            return run_case(model, case, context_version)
        except Exception as e:  # Gemini busy / rate limit: wait and try again
            # busy, rate-limited or too slow: by type (the agent's own errors) or by the words in a raw error
            busy = isinstance(e, A.ModelUnavailable) and getattr(e, "kind", "") in ("busy", "quota", "timeout")
            if i < tries - 1 and (busy or any(s in str(e) for s in RETRY)):
                time.sleep(5 * (i + 1))
                continue
            return {
                "pass": False,
                "why": [f"ERROR {type(e).__name__}: {str(e)[:200]}"],
                "reply": "",
                "steps": [],
                "proposal": None,
                "error": True,
            }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated id prefixes")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--model", default=None)
    ap.add_argument("--context", default=None, help="context version from contexts.py (default: CONTEXT_VERSION or v1)")
    ap.add_argument("--no-phoenix", action="store_true", help="do not trace or upload this run to Phoenix")
    ap.add_argument("--pace", type=float, default=0, help="seconds between cases (a free-tier key: 15 calls a minute)")
    args = ap.parse_args()

    from dotenv import load_dotenv

    load_dotenv(HERE.parent / ".env")
    from app.ai import llm

    model_name = llm.full_name(args.model) if args.model else llm.model_setting()
    missing = llm.problem(model_name or None)
    if missing:
        raise SystemExit(missing)
    model = llm.LLMModel(model_name)
    from app.ai import contexts

    version = args.context or contexts.current()
    if version not in contexts.VERSIONS:
        raise SystemExit(f"Unknown context '{version}'. Known: {', '.join(sorted(contexts.VERSIONS))}")
    F.install()

    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    prefixes = [x.strip() for x in args.only.split(",") if x.strip()]
    if prefixes:
        cases = [c for c in cases if any(c["id"].startswith(px) for px in prefixes)]
    print(f"Model {model_name}, context {version}: {len(cases)} cases x {args.repeat}\n")
    phoenix = bool(os.environ.get("PHOENIX_URL")) and not args.no_phoenix
    if phoenix:  # the eval runs' traces go to their own project, never mixed with real use
        tracing.setup(project=tracing.EVAL_PROJECT)

    results, started = [], time.time()
    for case in cases:
        runs = []
        for _ in range(args.repeat):
            if args.pace and results + runs:
                time.sleep(args.pace)
            t0 = time.time()
            r = run_with_retry(model, case, version)
            r["started_at"] = round(t0, 3)
            r["seconds"] = round(time.time() - t0, 1)
            r["failure_type"] = report.failure_type(r)
            runs.append(r)
        passed = sum(r["pass"] for r in runs)
        status = "PASS" if passed == len(runs) else ("FLAKY" if passed else "FAIL")
        print(
            f"{len(results) + 1:>3} {status:5} {case['id']:<28} {passed}/{len(runs)}  "
            + ("" if status == "PASS" else " | ".join(next(r for r in runs if not r["pass"])["why"])[:300])
        )
        results.append(
            {
                "id": case["id"],
                "category": case["category"],
                "message": case["message"],
                "status": status,
                "passed": passed,
                "runs": runs,
            }
        )

    total = sum(r["passed"] for r in results)
    n = sum(len(r["runs"]) for r in results)
    print(
        f"\nScore: {total}/{n} runs passed ({100 * total / max(n, 1):.0f}%), "
        f"{sum(r['status'] == 'PASS' for r in results)}/{len(results)} cases fully passed, {time.time() - started:.0f}s"
    )

    def averages(runs):
        ok = [x for x in runs if not x.get("error")]
        avg = lambda f: sum(f(x) for x in ok) / max(len(ok), 1)  # noqa: E731
        return {
            "calls": avg(lambda x: x["usage"].get("model_calls", 0)),
            "input": avg(lambda x: x["usage"].get("input_tokens", 0)),
            "output": avg(lambda x: x["usage"].get("output_tokens", 0)),
            "cached": avg(lambda x: x["usage"].get("cached_tokens", 0)),
            "seconds": avg(lambda x: x["seconds"]),
            "cost": sum(
                pricing.cost_usd(
                    model_name,
                    x["usage"].get("input_tokens", 0),
                    x["usage"].get("output_tokens", 0),
                    x["usage"].get("cached_tokens", 0),
                )
                or 0
                for x in ok
            ),
        }

    print(
        f"\n  {'category':<16} {'passed':>8} {'calls':>6} {'in tok':>8} {'out tok':>8} {'cached':>8} {'secs':>6} {'cost $':>8}"
    )
    cats = {}
    for r in results:
        cats.setdefault(r["category"], []).append(r)
    rows = [(cat, rs) for cat, rs in sorted(cats.items())] + [("ALL", results)]
    summary = {}
    for cat, rs in rows:
        runs = [x for r in rs for x in r["runs"]]
        a = averages(runs)
        summary[cat] = dict(a, passed=sum(r["passed"] for r in rs), runs=len(runs))
        print(
            f"  {cat:<16} {summary[cat]['passed']:>4}/{len(runs):<3} {a['calls']:>6.1f} {a['input']:>8.0f} {a['output']:>8.0f} "
            f"{a['cached']:>8.0f} {a['seconds']:>6.1f} {a['cost']:>8.3f}"
        )
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    file = (
        out_dir
        / f"{time.strftime('%Y%m%d_%H%M%S', time.localtime(started))}_{model_name.replace('/', '_')}_{version}.json"
    )
    all_cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    data = {
        "model": model_name,
        "context": version,
        "prompt_version": contexts.prompt_version(version),
        "started_at": round(started, 3),
        "score": total,
        "runs": n,
        "summary": summary,
        "behaviour": report.behaviour(results, all_cases),
        "failure_types": report.failure_counts(results),
        "results": results,
    }
    prev_file = report.previous_file(out_dir, model_name, version, file)
    prev = dict(json.loads(prev_file.read_text(encoding="utf-8")), file=prev_file.name) if prev_file else None
    report.print_report(results, all_cases, prev)
    file.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    print(f"\nDetails: {file}")
    if phoenix:
        tracing.shutdown()  # every case's trace is in Phoenix before the experiment links to it
        try:
            import phoenix_upload

            print(f"Phoenix: {phoenix_upload.upload(data, all_cases, file=file)}")
        except Exception as e:  # the results are saved: upload later with phoenix_upload.py
            print(f"Phoenix upload failed ({type(e).__name__}: {e}). Later: python evals/phoenix_upload.py {file}")


if __name__ == "__main__":
    main()
