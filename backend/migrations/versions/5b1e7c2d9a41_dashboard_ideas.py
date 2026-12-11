"""dashboard ideas (saved business ideas per dashboard)

Revision ID: 5b1e7c2d9a41
Revises: 02f7d7dcd37e
Create Date: 2026-12-11 18:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "5b1e7c2d9a41"
down_revision: Union[str, Sequence[str], None] = "02f7d7dcd37e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dashboard_ideas",
        sa.Column("metabase_dashboard_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("ideas", sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("metabase_dashboard_id"),
    )


def downgrade() -> None:
    op.drop_table("dashboard_ideas")
