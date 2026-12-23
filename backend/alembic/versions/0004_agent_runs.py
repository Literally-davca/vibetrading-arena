"""Agent run reasoning traces (agent_runs).

Revision ID: 0004_agent_runs
Revises: 0003_prompt_owner_and_user_admin

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database the table already exists and this migration is a no-op there.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_agent_runs"
down_revision = "0003_prompt_owner_and_user_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "agent_runs" in sa.inspect(bind).get_table_names():
        return
    json_type = sa.dialects.postgresql.JSONB() if bind.dialect.name == "postgresql" else sa.JSON()
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("season_id", sa.String(36), sa.ForeignKey("arena_seasons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("trigger_reason", sa.String(64), nullable=False, server_default="scheduled"),
        sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("deferred", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(32), nullable=False, server_default="ok"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("provider", sa.String(32), nullable=False, server_default=""),
        sa.Column("model_used", sa.String(128), nullable=False, server_default=""),
        sa.Column("prompt_version_tag", sa.String(64), nullable=False, server_default="v1"),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("input_snapshot", json_type, nullable=False, server_default="{}"),
        sa.Column("system_prompt", sa.Text(), nullable=False, server_default=""),
        sa.Column("prompt_preview", sa.Text(), nullable=False, server_default=""),
        sa.Column("raw_outputs", json_type, nullable=False, server_default="[]"),
        sa.Column("grounding_status", sa.String(32), nullable=False, server_default=""),
        sa.Column("grounding_notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("decision", json_type, nullable=True),
        sa.Column("devil_advocate", json_type, nullable=True),
        sa.Column("execution", json_type, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_runs_user_id", "agent_runs", ["user_id"])
    op.create_index("ix_agent_runs_season_id", "agent_runs", ["season_id"])
    op.create_index("ix_agent_runs_created_at", "agent_runs", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if "agent_runs" in sa.inspect(bind).get_table_names():
        op.drop_table("agent_runs")
