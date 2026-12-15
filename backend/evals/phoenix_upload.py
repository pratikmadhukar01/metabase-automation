"""Eval runs as Phoenix experiments: the cases are one dataset, every run is one experiment, compared side by side.

run_evals.py uploads each new run itself when PHOENIX_URL is set in .env. To upload a saved run (no Gemini calls):
    python evals/phoenix_upload.py evals/results/<file>.json

Each case's run gets these scores in Phoenix: pass (1 / 0, with the reasons), failure_type, cost_usd, seconds,
model_calls. A run made with tracing on also links to its trace (every Gemini call and tool step).
The experiment's metadata holds the model, prompt version, total score and behaviour scores (evals/report.py).
"""

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import report  # noqa: E402

from app.core import pricing  # noqa: E402

DATASET = "assistant-evals"


def case_hash(case: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(case, sort_keys=True).encode()).hexdigest()[:12]


def _example(case: dict[str, Any]) -> dict[str, Any]:
    return {
        "input": {"message": case["message"], "history": case.get("history") or [], "patch": case.get("patch")},
        "output": {"expect": case.get("expect_any") or case.get("expect") or {}, "ideal": case.get("ideal")},
        "metadata": {"case_id": case["id"], "category": case["category"], "hash": case_hash(case)},
    }


def sync_dataset(client: Any, cases: list[dict[str, Any]]) -> tuple[Any, dict[str, str]]:
    """The cases in Phoenix, kept up to date: new cases and changed ones are added as a new version of the dataset
    (Phoenix keeps the old versions, so older experiments still show what they ran on). Returns the dataset and
    case id -> example id, for the current version of each case."""
    try:
        ds = client.datasets.get_dataset(dataset=DATASET)
    except Exception:  # not there yet
        ds = client.datasets.create_dataset(
            name=DATASET,
            examples=[_example(c) for c in cases],
            dataset_description="Golden eval cases of the dashboard assistant (backend/evals/cases.json)",
        )
    have = {e["metadata"].get("case_id"): e for e in ds.examples}
    stale = [c for c in cases if (have.get(c["id"]) or {}).get("metadata", {}).get("hash") != case_hash(c)]
    if stale:
        ds = client.datasets.add_examples_to_dataset(dataset=ds, examples=[_example(c) for c in stale])
        have = {}
        for e in ds.examples:  # newest example of each case wins
            have[e["metadata"].get("case_id")] = e
    return ds, {cid: e["id"] for cid, e in have.items() if cid}


def _started(data: dict[str, Any], file: Path | None) -> datetime:
    if data.get("started_at"):
        return datetime.fromtimestamp(data["started_at"], timezone.utc)
    if file is not None:  # older files: the start time is in the name (20261214_152708_...)
        try:
            return datetime.strptime(file.name[:15], "%Y%m%d_%H%M%S").astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def upload(data: dict[str, Any], cases: list[dict[str, Any]], url: str | None = None, file: Path | None = None) -> str:
    """Send one eval run (the JSON run_evals.py saves) as a Phoenix experiment. Returns its address."""
    from phoenix.client import Client

    url = (url or os.environ.get("PHOENIX_URL") or "").rstrip("/")
    if not url:
        raise SystemExit("PHOENIX_URL is not set in .env")
    if not data.get("results"):
        raise SystemExit("This eval run has no results to upload.")
    client = Client(base_url=url)
    ds, examples = sync_dataset(client, cases)
    model, context = data.get("model"), data.get("context")
    behaviour = data.get("behaviour") or report.behaviour(data["results"], cases)
    started = _started(data, file)
    exp = client.experiments.create(
        dataset_id=ds.id,
        experiment_name=f"{model} {data.get('prompt_version') or context} {started.astimezone():%Y-%m-%d %H:%M}",
        experiment_description=f"{data.get('score')}/{data.get('runs')} runs passed"
        + (f" ({len(data['results'])} of {len(cases)} cases)" if len(data["results"]) < len(cases) else ""),
        experiment_metadata={
            "model": model,
            "context": context,
            "prompt_version": data.get("prompt_version"),
            "score": data.get("score"),
            "runs": data.get("runs"),
            "cost_usd": round((data.get("summary") or {}).get("ALL", {}).get("cost", 0), 4),
            "file": file.name if file else None,
            **behaviour,
        },
        repetitions=max(len(r["runs"]) for r in data["results"]),
    )
    clock, skipped = started, []
    for r in data["results"]:
        example = examples.get(r["id"])
        if example is None:  # a case that is no longer in cases.json
            skipped.append(r["id"])
            continue
        for i, run in enumerate(r["runs"]):
            seconds = float(run.get("seconds") or 0)
            begin = datetime.fromtimestamp(run["started_at"], timezone.utc) if run.get("started_at") else clock
            end = begin + timedelta(seconds=seconds)
            clock = end
            usage = run.get("usage") or {}
            saved = client.experiments.log_run(
                experiment_id=exp["id"],
                dataset_example_id=example,
                output={
                    "reply": run.get("reply"),
                    "tools": [s.get("tool") for s in run.get("steps") or []],
                    "proposal": run.get("proposal"),
                },
                start_time=begin,
                end_time=end,
                repetition_number=i + 1,
                trace_id=run.get("trace_ref"),
                error="; ".join(run.get("why") or [])[:2000] if run.get("error") else None,
            )
            kind = report.failure_type(run)
            cost = pricing.cost_usd(
                model,
                usage.get("input_tokens", 0),
                usage.get("output_tokens", 0),
                usage.get("cached_tokens", 0),
                started.timestamp(),
            )
            for name, score, label, why in (
                (
                    "pass",
                    1.0 if run.get("pass") else 0.0,
                    "pass" if run.get("pass") else "fail",
                    "; ".join(run.get("why") or []),
                ),
                ("failure_type", None, kind or "none", None),
                ("cost_usd", cost, None, None),
                ("seconds", seconds, None, None),
                ("model_calls", float(usage.get("model_calls") or 0), None, None),
            ):
                if score is None and label is None:
                    continue
                client.experiments.log_evaluation(
                    experiment_run_id=saved["id"],
                    name=name,
                    score=score,
                    label=label,
                    explanation=(why or None) and why[:2000],
                )
    if skipped:
        print(f"Not in cases.json any more, left out: {', '.join(skipped)}")
    return client.experiments.get_experiment_url(dataset_id=ds.id, experiment_id=exp["id"])


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(HERE.parent / ".env")
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    for name in sys.argv[1:]:
        file = Path(name)
        t0 = time.time()
        link = upload(json.loads(file.read_text(encoding="utf-8")), cases, file=file)
        print(f"{file.name}: uploaded in {time.time() - t0:.0f}s -> {link}")


if __name__ == "__main__":
    main()
