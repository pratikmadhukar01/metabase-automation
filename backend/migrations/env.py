"""Alembic: applies database migrations. The database address comes from .env (DATABASE_URL), never from this file.

alembic upgrade head                                  bring the database up to date
alembic revision --autogenerate -m "what changed"     after editing app/db/tables.py, write a new migration
"""

import sys
from pathlib import Path

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core import config  # noqa: E402
from app.db import tables as db  # noqa: E402
from app.db.store import make_engine  # noqa: E402

target_metadata = db.metadata


def url():
    return context.config.attributes.get("url") or config.DATABASE_URL


def run_migrations_offline():
    context.configure(
        url=url() if "://" in url() else f"sqlite:///{url()}",
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    engine = make_engine(url())
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=engine.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
