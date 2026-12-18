"""preferences (dashboard memory and user memory)

Revision ID: c4a8e2f6b913
Revises: b2f6c8d1e4a7
Create Date: 2026-12-18 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c4a8e2f6b913"
down_revision: Union[str, Sequence[str], None] = "b2f6c8d1e4a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        "preferences",
        sa.Column("id", ID, autoincrement=True, nullable=False),
        sa.Column("scope", sa.String(length=10), nullable=False),
        sa.Column("target", ID, nullable=False),
        sa.Column("metabase_dashboard_id", sa.Integer(), nullable=True),
        sa.Column("user_id", ID, nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("value", JSON, nullable=False),
        sa.Column("source", sa.String(length=12), nullable=False),
        sa.Column("seen", sa.Integer(), server_default="1", nullable=False),
        sa.Column("from_change", sa.String(length=32), nullable=True),
        sa.Column("changes", JSON, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ux_preferences_scope_target_key", "preferences", ["scope", "target", "key"], unique=True)


def downgrade() -> None:
    op.drop_index("ux_preferences_scope_target_key", table_name="preferences")
    op.drop_table("preferences")
