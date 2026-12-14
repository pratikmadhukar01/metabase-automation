"""trace cost, feedback, prompt version and route

Revision ID: 7c3d9e1f2a55
Revises: 5b1e7c2d9a41
Create Date: 2026-12-14 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "7c3d9e1f2a55"
down_revision: Union[str, Sequence[str], None] = "5b1e7c2d9a41"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_traces", sa.Column("kind", sa.String(length=10), nullable=True))
    op.add_column("agent_traces", sa.Column("prompt_version", sa.String(length=40), nullable=True))
    op.add_column("agent_traces", sa.Column("route", sa.String(length=20), nullable=True))
    op.add_column("agent_traces", sa.Column("cost_usd", sa.Float(), nullable=True))
    op.add_column("agent_traces", sa.Column("feedback", sa.SmallInteger(), nullable=True))
    op.add_column("agent_traces", sa.Column("feedback_note", sa.Text(), nullable=True))


def downgrade() -> None:
    for col in ("feedback_note", "feedback", "cost_usd", "route", "prompt_version", "kind"):
        op.drop_column("agent_traces", col)
