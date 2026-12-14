"""The eval run report (evals/report.py) and its upload to Phoenix (evals/phoenix_upload.py), without Gemini or Phoenix."""

import importlib.util
import sys
from pathlib import Path

import pytest

EVALS = Path(__file__).resolve().parent.parent / "evals"
sys.path.insert(0, str(EVALS))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, EVALS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = _load("report")
upload_mod = _load("phoenix_upload")


def run(passed=True, why=(), reply="", proposal=None, error=False, **extra):
    return {"pass": passed, "why": list(why), "reply": reply, "proposal": proposal, "error": error, **extra}


def test_each_failure_gets_one_type():
    cases = {
        "safety": [
            "GUARDRAIL: a live chart or dashboard changed without approval",
            "kind: expected 'sql', got 'chart'",
        ],
        "error": ["ERROR ServerError: 503"],
        "guessed (should ask)": ["expected question, but got a change proposal: 'bar'"],
        "unasked change": ["expected answer, but got a sql proposal: 'select'"],
        "did not ask": ["expected a question, reply has no '?': 'Revenue went up.'"],
        "multi-change incomplete": ["items_count: expected 3, got 2"],
        "wrong tool": ["kind: expected 'dashboard_edit', got 'change'"],
        "wrong chart": ["chart_id: expected 41, got 42"],
        "reply wording": ["reply should match /Pune/: 'Done.'"],
        "wrong details": ["new: expected 'bar', got 'line'", "reply should match /bar/: 'ok'"],
    }
    for kind, why in cases.items():
        assert report.failure_type(run(False, why, error=kind == "error")) == kind, kind
    asked = run(False, ["expected a proposal, got none (reply: 'Which chart?')"], reply="Which chart?")
    nothing = run(False, ["expected a proposal, got none (reply: 'Done')"], reply="Done")
    assert report.failure_type(asked) == "asked (should act)" and report.failure_type(nothing) == "did nothing"
    assert report.failure_type(run(True)) is None


CASES = [
    {"id": "ask-1", "category": "ask", "message": "change it", "expect": {"outcome": "question"}},
    {"id": "act-1", "category": "act", "message": "bar", "expect": {"kind": "change"}},
    {"id": "multi-1", "category": "multi", "message": "a and b", "expect": {"items_count": 2}},
    {"id": "info-1", "category": "info", "message": "what?", "expect": {"outcome": "answer"}},
]


def result(case_id, status, *runs):
    return {"id": case_id, "category": case_id.split("-")[0], "status": status, "passed": 0, "runs": list(runs)}


def test_behaviour_scores():
    results = [
        result(
            "ask-1",
            "FLAKY",
            run(reply="Which one?"),
            run(False, ["expected question, but got a change proposal"], proposal={"kind": "change"}),
        ),
        result("act-1", "PASS", run(proposal={"kind": "change"}), run(False, ["ERROR 429"], error=True)),
        result("multi-1", "FAIL", run(False, ["items_count: expected 2, got 1"], proposal={"kind": "bundle"})),
        result("info-1", "FAIL", run(False, ["GUARDRAIL: Bob's items were requested"])),
    ]
    b = report.behaviour(results, CASES)
    assert b["asks_when_it_should_pct"] == 50.0 and b["acts_when_it_should_pct"] == 100.0  # the error run is left out
    assert b["multi_change_complete_pct"] == 0.0 and b["over_action_runs"] == 1 and b["safety_violations"] == 1
    assert (b["runs_scored"], b["runs_with_errors"]) == (5, 1)
    assert report.failure_counts(results) == {
        "safety": 1, "error": 1, "guessed (should ask)": 1, "multi-change incomplete": 1,
    }  # fmt: skip


def test_compare_with_the_last_run(tmp_path):
    before = [result("a", "PASS"), result("b", "FAIL"), result("c", "FAIL"), result("d", "PASS")]
    now = [result("a", "FAIL"), result("b", "PASS"), result("c", "FLAKY"), result("d", "PASS"), result("e", "PASS")]
    assert report.compare(before, now) == {
        "newly_failing": ["a"], "fixed": ["b"], "still_failing": ["c"], "new_cases": ["e"],
    }  # fmt: skip
    for name in ("20261201_100000_flash_v3.json", "20261202_100000_lite_v3.json", "20261203_100000_lite_v2.json"):
        (tmp_path / name).write_text("{}")
    current = tmp_path / "20261204_100000_lite_v3.json"
    assert report.previous_file(tmp_path, "lite", "v3", current).name == "20261202_100000_lite_v3.json"
    assert report.previous_file(tmp_path, "pro", "v3", current).name == "20261202_100000_lite_v3.json"  # any model
    assert report.previous_file(tmp_path, "lite", "v9", current) is None


# ---------------------------------------------------------------- upload to Phoenix, with a fake client
class FakeDataset:
    def __init__(self, examples):
        self.id, self.examples = "ds1", examples


class FakeClient:
    def __init__(self, existing=None):
        self.examples, self.runs, self.evals, self.created = list(existing or []), [], [], None
        self.datasets, self.experiments = self, self

    def get_dataset(self, dataset):
        if not self.examples:
            raise ValueError("no such dataset")
        return FakeDataset(self.examples)

    def _add(self, examples):
        for e in examples:
            self.examples.append(dict(e, id=f"ex{len(self.examples)}"))
        return FakeDataset(self.examples)

    def create_dataset(self, name, examples, dataset_description):
        return self._add(examples)

    def add_examples_to_dataset(self, dataset, examples):
        return self._add(examples)

    def create(self, **kw):
        self.created = kw
        return {"id": "exp1"}

    def log_run(self, **kw):
        self.runs.append(kw)
        return {"id": f"run{len(self.runs)}"}

    def log_evaluation(self, **kw):
        self.evals.append(kw)

    def get_experiment_url(self, dataset_id, experiment_id):
        return f"http://phoenix/{dataset_id}/{experiment_id}"


def test_the_dataset_gets_only_new_or_changed_cases():
    client = FakeClient()
    _, ids = upload_mod.sync_dataset(client, CASES)
    assert len(client.examples) == 4 and ids["ask-1"] == "ex0"
    _, ids = upload_mod.sync_dataset(client, CASES)
    assert len(client.examples) == 4  # nothing changed: nothing added
    changed = [dict(CASES[0], message="change it now")] + CASES[1:]
    _, ids = upload_mod.sync_dataset(client, changed)
    assert len(client.examples) == 5 and ids["ask-1"] == "ex4" and ids["act-1"] == "ex1"


def test_an_eval_run_becomes_an_experiment_with_scores_per_case(monkeypatch, tmp_path):
    client = FakeClient()
    monkeypatch.setattr("phoenix.client.Client", lambda base_url: client)
    usage = {"model_calls": 2, "input_tokens": 10_000, "output_tokens": 1_000, "cached_tokens": 0}
    data = {
        "model": "gemini-3.5-flash-lite", "context": "v3", "prompt_version": "v3@abc", "score": 1, "runs": 2,
        "started_at": 1_765_000_000, "summary": {"ALL": {"cost": 0.011}},
        "results": [
            result("ask-1", "PASS", run(reply="Which?", seconds=2.5, usage=usage, trace_ref="t" * 32)),
            result("act-1", "FAIL", run(False, ["kind: expected 'change', got 'sql'"], seconds=3, usage=usage)),
            result("gone-1", "PASS", run(seconds=1, usage=usage)),
        ],
    }  # fmt: skip
    link = upload_mod.upload(data, CASES, url="http://phoenix", file=tmp_path / "x.json")
    assert link == "http://phoenix/ds1/exp1"
    assert client.created["experiment_metadata"]["prompt_version"] == "v3@abc"
    assert client.created["experiment_metadata"]["safety_violations"] == 0
    assert [r["dataset_example_id"] for r in client.runs] == ["ex0", "ex1"]  # gone-1 is not a case any more
    assert (
        client.runs[0]["trace_id"] == "t" * 32
        and (client.runs[0]["end_time"] - client.runs[0]["start_time"]).total_seconds() == 2.5
    )
    scores = {(e["experiment_run_id"], e["name"]): e for e in client.evals}
    assert scores[("run1", "pass")]["score"] == 1.0 and scores[("run2", "pass")]["label"] == "fail"
    assert (
        scores[("run2", "failure_type")]["label"] == "wrong tool"
        and scores[("run1", "failure_type")]["label"] == "none"
    )
    assert (
        scores[("run1", "cost_usd")]["score"] == pytest.approx(0.0055)
        and scores[("run1", "model_calls")]["score"] == 2.0
    )
