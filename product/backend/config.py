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
DB_PATH = env("DB_PATH", "app.db")
DRAFT_TTL_MIN = int(env("DRAFT_TTL_MIN", "60"))     # preview drafts older than this are deleted
DEV_MODE = env("DEV_MODE", "0") == "1"              # enables the no-Gemini test endpoint
