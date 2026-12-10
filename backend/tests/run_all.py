"""Run every test file, each in its own fresh Python process, and report. Exit code 1 if any fails.

    python tests/run_all.py          all tests (no Metabase, Gemini or Postgres needed)
    python tests/run_all.py --pg     also run the database tests on Postgres (assistant_app_test)

Each file runs on its own because several of them replace the Metabase client with their own fake.
(Later, the tests move to pytest with one shared fake; then this file goes away.)
"""

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    pg = "--pg" in sys.argv
    files = sorted(HERE.glob("test_*.py"))
    failed, started = [], time.time()
    for f in files:
        args = [sys.executable, str(f)] + (["--pg"] if pg and f.name == "test_store_history.py" else [])
        t0 = time.time()
        r = subprocess.run(args, cwd=HERE.parent, capture_output=True, text=True)
        ok = r.returncode == 0
        print(f"{'PASS' if ok else 'FAIL'}  {f.name:<28} {time.time() - t0:5.1f}s")
        if not ok:
            failed.append(f.name)
            print("      " + "\n      ".join((r.stdout + r.stderr).strip().splitlines()[-15:]))
    print(f"\n{len(files) - len(failed)}/{len(files)} test files passed in {time.time() - started:.0f}s")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
