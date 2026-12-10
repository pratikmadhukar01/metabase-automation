"""All settings come from environment variables (.env). Nothing secret is written in code."""
import os

from dotenv import load_dotenv

load_dotenv()


def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        raise SystemExit(f"Missing {name} in .env (see .env.example)")
    return value


METABASE_URL = env("METABASE_URL", "http://localhost:3000").rstrip("/")
# the app's own database. Postgres in real use, e.g. postgresql+psycopg://user:pass@localhost:5432/assistant_app
# Without it, a local SQLite file is used (fine for trying things out, not for real users).
DATABASE_URL = env("DATABASE_URL") or env("DB_PATH", "app_local.db")
DRAFT_TTL_MIN = int(env("DRAFT_TTL_MIN", "60"))     # preview drafts older than this are deleted
DEV_MODE = env("DEV_MODE", "0") == "1"              # enables the no-Gemini test endpoint
