"""Season final evaluation table (early finish / period end).

Revision ID: 0010_final_evaluation
Revises: 0009_blacklist_tracked

Idempotent like 0008/0009: 0001 builds the schema with
Base.metadata.create_all(), so on a fresh database the table already
exists. Revision id is 21 chars, within the VARCHAR(32) limit.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_final_evaluation"
down_revision = "0009_blacklist_tracked"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "season_final_evaluations" in inspector.get_table_names():
        return
    json_type = postgresql.JSONB() if bind.dialect.name == "postgresql" else sa.JSON()
    op.create_table(
        "season_final_evaluations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "season_id",
            sa.String(36),
            sa.ForeignKey("arena_seasons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trigger", sa.String(16), nullable=False, server_default="early"),
        sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("metrics", json_type, nullable=False, server_default="{}"),
        sa.Column("report", json_type, nullable=False, server_default="{}"),
        sa.Column("provider", sa.String(32), nullable=False, server_default=""),
        sa.Column("model_used", sa.String(128), nullable=False, server_default=""),
        sa.Column("model_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("season_id", name="uq_final_eval_season"),
    )
    op.create_index(
        "ix_season_final_evaluations_season_id",
        "season_final_evaluations",
        ["season_id"],
    )
    op.create_index(
        "ix_season_final_evaluations_user_id",
        "season_final_evaluations",
        ["user_id"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "season_final_evaluations" in inspector.get_table_names():
        op.drop_table("season_final_evaluations")
