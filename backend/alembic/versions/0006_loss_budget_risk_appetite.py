"""Season loss budget + risk appetite.

Revision ID: 0006_loss_budget_risk_appetite
Revises: 0005_wakeup_focus_agent_events

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database these columns already exist. Existing seasons keep
loss_budget_czk NULL, which the app reads as the default budget of 20 % of
the season budget; risk_appetite defaults to 'auto' (derived from the loss budget).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_loss_budget_risk_appetite"
down_revision = "0005_wakeup_focus_agent_events"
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
    if not columns:
        return
    if "loss_budget_czk" not in columns:
        op.add_column(
            "arena_seasons",
            sa.Column("loss_budget_czk", sa.Numeric(18, 6), nullable=True),
        )
    if "risk_appetite" not in columns:
        op.add_column(
            "arena_seasons",
            sa.Column(
                "risk_appetite",
                sa.String(32),
                nullable=False,
                server_default="auto",
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind, "arena_seasons")
    for column in ("risk_appetite", "loss_budget_czk"):
        if column in existing:
            op.drop_column("arena_seasons", column)
