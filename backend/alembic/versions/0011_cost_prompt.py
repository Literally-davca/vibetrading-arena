"""Model-run costs + prompt proposals (patch 6).

Revision ID: 0011_cost_prompt
Revises: 0010_final_evaluation

Idempotent like 0008-0010: 0001 builds the schema with
Base.metadata.create_all(), so on a fresh database the columns/table
already exist. Revision id is 16 chars, within VARCHAR(32).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_cost_prompt"
down_revision = "0010_final_evaluation"
branch_labels = None
depends_on = None


def _columns(bind, table):
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    # agent_runs.advisor (impartial advisor record, patch 6)
    if "agent_runs" in inspector.get_table_names():
        run_cols = {c["name"] for c in inspector.get_columns("agent_runs")}
        if "advisor" not in run_cols:
            op.add_column(
                "agent_runs", sa.Column("advisor", sa.JSON(), nullable=True)
            )
    inspector = sa.inspect(bind)
    tables = inspector.get_table_names()

    cols = _columns(bind, "quota_usage_log")
    if cols is not None:
        additions = [
            ("season_id", sa.Column("season_id", sa.String(36), nullable=True)),
            ("call_kind", sa.Column("call_kind", sa.String(32), nullable=False, server_default="")),
            ("run_kind", sa.Column("run_kind", sa.String(16), nullable=False, server_default="live")),
            ("prompt_tokens", sa.Column("prompt_tokens", sa.Integer(), nullable=True)),
            ("completion_tokens", sa.Column("completion_tokens", sa.Integer(), nullable=True)),
            ("total_tokens", sa.Column("total_tokens", sa.Integer(), nullable=True)),
            ("cost_usd", sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True)),
            ("cost_czk", sa.Column("cost_czk", sa.Numeric(18, 6), nullable=True)),
            ("fx_usd_czk", sa.Column("fx_usd_czk", sa.Numeric(18, 6), nullable=True)),
            ("cost_source", sa.Column("cost_source", sa.String(32), nullable=False, server_default="unknown")),
            ("cost_note", sa.Column("cost_note", sa.Text(), nullable=False, server_default="")),
        ]
        for name, column in additions:
            if name not in cols:
                op.add_column("quota_usage_log", column)
        if "season_id" not in cols:
            # FK added separately so existing rows (NULL) stay valid.
            try:
                op.create_foreign_key(
                    "fk_quota_usage_season", "quota_usage_log", "arena_seasons",
                    ["season_id"], ["id"], ondelete="SET NULL",
                )
            except Exception:
                pass
            op.create_index(
                "ix_quota_usage_log_season_id", "quota_usage_log", ["season_id"]
            )

    cols = _columns(bind, "prompt_versions")
    if cols is not None:
        if "source" not in cols:
            op.add_column(
                "prompt_versions",
                sa.Column("source", sa.String(32), nullable=False, server_default="user"),
            )
        if "parent_version_tag" not in cols:
            op.add_column(
                "prompt_versions",
                sa.Column("parent_version_tag", sa.String(64), nullable=False, server_default=""),
            )

    if "prompt_proposals" not in tables:
        op.create_table(
            "prompt_proposals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("season_id", sa.String(36), sa.ForeignKey("arena_seasons.id", ondelete="CASCADE"), nullable=True),
            sa.Column("parent_version_tag", sa.String(64), nullable=False, server_default=""),
            sa.Column("title", sa.String(200), nullable=False, server_default=""),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("suggested_change", sa.Text(), nullable=False, server_default=""),
            sa.Column("proposed_system_prompt", sa.Text(), nullable=False, server_default=""),
            sa.Column("source", sa.String(32), nullable=False, server_default="agent_run"),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("resulting_version_tag", sa.String(64), nullable=False, server_default=""),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_prompt_proposals_user_id", "prompt_proposals", ["user_id"])
        op.create_index("ix_prompt_proposals_season_id", "prompt_proposals", ["season_id"])
        op.create_index("ix_prompt_proposals_status", "prompt_proposals", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "prompt_proposals" in inspector.get_table_names():
        op.drop_table("prompt_proposals")
    # Added columns are left in place (data-preserving downgrade, as in
    # earlier revisions of this project).
