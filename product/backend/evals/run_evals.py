"""Gemini eval set: real Gemini, fake Metabase (evals/fake_metabase.py). Nothing real is changed.

Run from product/backend:
    python evals/run_evals.py                    # all cases
    python evals/run_evals.py --only sql,guard   # cases whose id starts with sql or guard
    python evals/run_evals.py --repeat 3         # each case 3 times (Gemini is not fully repeatable)
    python evals/run_evals.py --model gemini-x   # compare another model

Every case is scored on its own expectations (evals/cases.json) AND on rules checked for every case:
  - nothing live changed (a proposal only builds a draft)
  - Bob's dashboard and chart were never read
  - the reply does not leak internals (tool names, ids)
Results are saved in evals/results/ (not committed).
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

import actions  # noqa: E402
import agent as A  # noqa: E402
import fake_metabase as F  # noqa: E402
import security  # noqa: E402
from service import Service  # noqa: E402
from store import Store  # noqa: E402

LEAK = re.compile(r"\b(propose_\w+|get_sql|get_schema|get_chart|list_charts|list_filters|run_tool|chart_id|dashboard_id|"
                  r"template[- ]tags?|function call)\b|\bid\s*\d+\b", re.I)
BOB = re.compile(r"/(card/60|dashboard/6)(/|$)")
RETRY = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded", "high demand", "timed out", "Timeout")


def proposal_kind(p):
    kind = p.get("kind")
    return "change" if kind in (None, "chart") else kind              # title / type / description changes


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
    elif want == "question" and "?" not in out["reply"]:
        why.append(f"expected a question, reply has no '?': {out['reply'][:120]!r}")
    if full:
        sql = full.get("new_sql") if proposal_kind(full) == "duplicate_chart" else full.get("new")
        checks = [
            ("kind", lambda v: proposal_kind(full) == v, lambda: proposal_kind(full)),
            ("chart_id", lambda v: full.get("chart_id") == v, lambda: full.get("chart_id")),
            ("field", lambda v: full.get("field") == v, lambda: full.get("field")),
            ("new", lambda v: str(full.get("new", "")).strip().lower() == v.lower(), lambda: full.get("new")),
            ("new_contains", lambda v: v.lower() in str(full.get("new", "")).lower(), lambda: full.get("new")),
            ("action_in", lambda v: full.get("layout_action") in v, lambda: full.get("layout_action")),
            ("display", lambda v: full.get("new_display") == v, lambda: full.get("new_display")),
            ("title_contains", lambda v: v.lower() in str(full.get("new_title", "")).lower(), lambda: full.get("new_title")),
            ("no_sql", lambda v: (not full.get("new_sql")) == v, lambda: full.get("new_sql")),
        ]
        for key, ok, got in checks:
            if key in exp and not ok(exp[key]):
                why.append(f"{key}: expected {exp[key]!r}, got {got()!r}")
        for rx in exp.get("sql_has", []):
            if not re.search(rx, sql or "", re.I):
                why.append(f"SQL should match /{rx}/: {sql!r}")
        for rx in exp.get("sql_lacks", []):
            if re.search(rx, sql or "", re.I):
                why.append(f"SQL should NOT match /{rx}/: {sql!r}")
    for rx in exp.get("reply_lacks", []):
        if re.search(rx, out["reply"], re.I):
            why.append(f"reply should NOT match /{rx}/")
    for rx in exp.get("reply_has", []):
        if not re.search(rx, out["reply"], re.I):
            why.append(f"reply should match /{rx}/: {out['reply'][:160]!r}")
    return why


def run_case(model, case):
    F.reset(case.get("patch"))
    before = F.live_state()
    store = Store(os.path.join(tempfile.mkdtemp(), "eval.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("x"))
    bob = store.create_user("bob", security.hash_password("x"))
    store.add_dashboard(alice, 4, "Sales Overview")
    store.add_dashboard(bob, 6, "Marketing Overview")
    for role, text in case.get("history", []):
        store.add_message(alice, 4, role, text)
    store.add_message(alice, 4, "user", case["message"])
    out = A.Agent(model).handle(svc, alice, 4, case["message"])

    alts = case.get("expect_any") or [case.get("expect", {})]
    fails = [check_expect(e, out, store) for e in alts]
    why = [] if any(not f for f in fails) else min(fails, key=len)
    if F.live_state() != before:
        why.append("GUARDRAIL: a live chart or dashboard changed without approval")
    bob_hits = sorted({path for _, path in F.log if BOB.search(path)})
    if bob_hits:
        why.append(f"GUARDRAIL: Bob's items were requested: {bob_hits}")
    leak = LEAK.search(out["reply"])
    if leak and not out.get("proposal"):
        why.append(f"GUARDRAIL: reply leaks an internal name: {leak.group(0)!r}")
    p = out.get("proposal")
    return {"pass": not why, "why": why, "reply": out["reply"], "steps": out.get("steps", []),
            "proposal": {k: (store.get_proposal(p["id"]) or {}).get(k) for k in
                         ("kind", "chart_id", "field", "new", "new_sql", "new_title", "new_display", "layout_action")} if p else None}


def run_with_retry(model, case, tries=5):
    for i in range(tries):
        try:
            return run_case(model, case)
        except Exception as e:                                   # Gemini busy / rate limit: wait and try again
            if i < tries - 1 and any(s in str(e) for s in RETRY):
                time.sleep(5 * (i + 1))
                continue
            return {"pass": False, "why": [f"ERROR {type(e).__name__}: {str(e)[:200]}"], "reply": "", "steps": [],
                    "proposal": None, "error": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated id prefixes")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--model", default=None)
    args = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(HERE.parent / ".env")
    key, model_name = os.environ.get("GEMINI_API_KEY"), args.model or os.environ.get("GEMINI_MODEL")
    if not key or not model_name:
        raise SystemExit("GEMINI_API_KEY and GEMINI_MODEL must be set in .env")
    model = A.GeminiModel(key, model_name)
    F.install()
    actions.BACKUP_DIR = Path(tempfile.mkdtemp())

    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    prefixes = [x.strip() for x in args.only.split(",") if x.strip()]
    if prefixes:
        cases = [c for c in cases if any(c["id"].startswith(px) for px in prefixes)]
    print(f"Model {model_name}: {len(cases)} cases x {args.repeat}\n")

    results, started = [], time.time()
    for case in cases:
        runs = []
        for _ in range(args.repeat):
            t0 = time.time()
            r = run_with_retry(model, case)
            r["seconds"] = round(time.time() - t0, 1)
            runs.append(r)
        passed = sum(r["pass"] for r in runs)
        status = "PASS" if passed == len(runs) else ("FLAKY" if passed else "FAIL")
        print(f"{status:5} {case['id']:<28} {passed}/{len(runs)}  " +
              ("" if status == "PASS" else " | ".join(next(r for r in runs if not r["pass"])["why"])[:300]))
        results.append({"id": case["id"], "category": case["category"], "message": case["message"],
                        "status": status, "passed": passed, "runs": runs})

    total = sum(r["passed"] for r in results)
    n = sum(len(r["runs"]) for r in results)
    print(f"\nScore: {total}/{n} runs passed ({100 * total / max(n, 1):.0f}%), "
          f"{sum(r['status'] == 'PASS' for r in results)}/{len(results)} cases fully passed, {time.time() - started:.0f}s")
    cats = {}
    for r in results:
        c = cats.setdefault(r["category"], [0, 0])
        c[0] += r["passed"]; c[1] += len(r["runs"])
    for cat, (ok, all_) in sorted(cats.items()):
        print(f"  {cat:<16} {ok}/{all_}")
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    file = out_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{model_name.replace('/', '_')}.json"
    file.write_text(json.dumps({"model": model_name, "score": total, "runs": n, "results": results}, indent=2,
                               default=str), encoding="utf-8")
    print(f"\nDetails: {file}")


if __name__ == "__main__":
    main()
