"""sign in with Metabase: users are Metabase users; Metabase decides access (no assignments, no local passwords)

Revision ID: b2f6c8d1e4a7
Revises: 9d4e2a7b6c13
Create Date: 2026-12-15 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b2f6c8d1e4a7"
down_revision: Union[str, Sequence[str], None] = "9d4e2a7b6c13"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_table("user_dashboards")
    with op.batch_alter_table("users") as t:
        t.add_column(sa.Column("metabase_user_id", sa.Integer(), nullable=True))
        t.create_unique_constraint("uq_users_metabase_user_id", ["metabase_user_id"])
        t.alter_column("username", type_=sa.String(length=255), existing_nullable=False)
        t.drop_column("password_hash")


def downgrade() -> None:
    with op.batch_alter_table("users") as t:
        t.add_column(sa.Column("password_hash", sa.Text(), nullable=False, server_default="!"))
        t.alter_column("username", type_=sa.String(length=100), existing_nullable=False)
        t.drop_constraint("uq_users_metabase_user_id", type_="unique")
        t.drop_column("metabase_user_id")
    op.create_table(
        "user_dashboards",
        sa.Column("user_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("metabase_dashboard_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "metabase_dashboard_id"),
    )
