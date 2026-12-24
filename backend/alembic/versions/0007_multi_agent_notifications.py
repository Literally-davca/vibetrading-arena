"""Multi-agent provider preference + notification preferences.

Revision ID: 0007_multi_agent_notifications
Revises: 0006_loss_budget_risk_appetite

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database these columns/table already exist.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_multi_agent_notifications"
down_revision = "0006_loss_budget_risk_appetite"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    columns = _columns(bind, "arena_seasons")
    if columns:
        if "preferred_provider" not in columns:
            op.add_column(
                "arena_seasons",
                sa.Column(
                    "preferred_provider",
                    sa.String(32),
                    nullable=False,
                    server_default="auto",
                ),
            )
        if "preferred_model" not in columns:
            op.add_column(
                "arena_seasons",
                sa.Column(
                    "preferred_model",
                    sa.String(128),
                    nullable=False,
                    server_default="",
                ),
            )
    inspector = sa.inspect(bind)
    if "notification_preferences" not in inspector.get_table_names():
        op.create_table(
            "notification_preferences",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
                index=True,
            ),
            sa.Column("channels", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("events", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "notification_preferences" in inspector.get_table_names():
        op.drop_table("notification_preferences")
    existing = _columns(bind, "arena_seasons")
    for column in ("preferred_model", "preferred_provider"):
        if column in existing:
            op.drop_column("arena_seasons", column)
