"""Wakeup focus/catch-up state and agent-run event timeline.

Revision ID: 0005_wakeup_focus_agent_events
Revises: 0004_agent_runs

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database these columns already exist.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_wakeup_focus_agent_events"
down_revision = "0004_agent_runs"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    json_type = sa.dialects.postgresql.JSONB() if bind.dialect.name == "postgresql" else sa.JSON()

    wakeup_columns = _columns(bind, "scheduled_wakeups")
    if wakeup_columns:
        if "focus" not in wakeup_columns:
            op.add_column(
                "scheduled_wakeups",
                sa.Column("focus", sa.Text(), nullable=False, server_default=""),
            )
        if "last_attempt_at" not in wakeup_columns:
            op.add_column(
                "scheduled_wakeups",
                sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "executed_at" not in wakeup_columns:
            op.add_column(
                "scheduled_wakeups",
                sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
            )

    run_columns = _columns(bind, "agent_runs")
    if run_columns:
        if "focus" not in run_columns:
            op.add_column(
                "agent_runs",
                sa.Column("focus", sa.Text(), nullable=False, server_default=""),
            )
        if "events" not in run_columns:
            op.add_column(
                "agent_runs",
                sa.Column("events", json_type, nullable=False, server_default="[]"),
            )
        if "started_at" not in run_columns:
            op.add_column(
                "agent_runs",
                sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "finished_at" not in run_columns:
            op.add_column(
                "agent_runs",
                sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "duration_ms" not in run_columns:
            op.add_column(
                "agent_runs",
                sa.Column("duration_ms", sa.Integer(), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    for table, columns in (
        ("agent_runs", ("duration_ms", "finished_at", "started_at", "events", "focus")),
        ("scheduled_wakeups", ("executed_at", "last_attempt_at", "focus")),
    ):
        existing = _columns(bind, table)
        for column in columns:
            if column in existing:
                op.drop_column(table, column)
