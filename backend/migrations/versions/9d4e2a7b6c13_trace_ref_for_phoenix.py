"""trace ref for Phoenix, and an index to find a proposal's trace

Revision ID: 9d4e2a7b6c13
Revises: 7c3d9e1f2a55
Create Date: 2026-12-14 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "9d4e2a7b6c13"
down_revision: Union[str, Sequence[str], None] = "7c3d9e1f2a55"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_traces", sa.Column("trace_ref", sa.String(length=32), nullable=True))
    op.create_index("ix_traces_proposal", "agent_traces", ["proposal_id"])


def downgrade() -> None:
    op.drop_index("ix_traces_proposal", table_name="agent_traces")
    op.drop_column("agent_traces", "trace_ref")
