"""Model routing table + strategy/scanner/trailing columns.

Revision ID: 0008_routing_strategy_scanner
Revises: 0007_multi_agent_notifications

Adds ``user_model_routing`` (per-action provider/model assignment) and the
columns the strategy/scanner/trailing work builds on:
arena_seasons.strategy/scanner_*/trailing_*, virtual_positions.strategy/
highest_price, trade_theses.strategy, market_cache.volume/avg_volume/
price_history_json. Defaults keep today's behaviour (balanced, scanner and
trailing on).

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database these columns/table already exist. Safe to re-run after a
failed attempt: every column/table is checked before it is added, and on
PostgreSQL env.py runs the whole upgrade in one transaction, so a failure
rolls the DDL back with the version stamp.

Revision id stays within 32 chars: alembic_version.version_num is
VARCHAR(32) on PostgreSQL, a longer id fails the version UPDATE and the
backend never starts (regression test: tests/test_alembic_revisions.py).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_routing_strategy_scanner"
down_revision = "0007_multi_agent_notifications"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _add_columns(bind, table: str, columns: list[sa.Column]) -> None:
    existing = _columns(bind, table)
    if not existing:
        return
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


# (table, column) pairs added by this revision, in downgrade order.
_ADDED_COLUMNS: list[tuple[str, str]] = [
    ("market_cache", "price_history_json"),
    ("market_cache", "avg_volume"),
    ("market_cache", "volume"),
    ("trade_theses", "strategy"),
    ("virtual_positions", "highest_price"),
    ("virtual_positions", "strategy"),
    ("arena_seasons", "trailing_activation_pct"),
    ("arena_seasons", "trailing_pct"),
    ("arena_seasons", "trailing_enabled"),
    ("arena_seasons", "scanner_cooldown_minutes"),
    ("arena_seasons", "scanner_threshold_pct"),
    ("arena_seasons", "scanner_enabled"),
    ("arena_seasons", "strategy"),
]


def upgrade() -> None:
    bind = op.get_bind()
    _add_columns(
        bind,
        "arena_seasons",
        [
            sa.Column("strategy", sa.String(32), nullable=False, server_default="balanced"),
            sa.Column("scanner_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "scanner_threshold_pct", sa.Numeric(8, 4), nullable=False, server_default="2.0"
            ),
            sa.Column(
                "scanner_cooldown_minutes", sa.Integer(), nullable=False, server_default="60"
            ),
            sa.Column("trailing_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("trailing_pct", sa.Numeric(8, 4), nullable=False, server_default="5.0"),
            sa.Column(
                "trailing_activation_pct", sa.Numeric(8, 4), nullable=False, server_default="3.0"
            ),
        ],
    )
    _add_columns(
        bind,
        "virtual_positions",
        [
            sa.Column("strategy", sa.String(32), nullable=False, server_default="balanced"),
            sa.Column("highest_price", sa.Numeric(18, 6), nullable=True),
        ],
    )
    _add_columns(
        bind,
        "trade_theses",
        [
            sa.Column("strategy", sa.String(32), nullable=False, server_default="balanced"),
        ],
    )
    _add_columns(
        bind,
        "market_cache",
        [
            sa.Column("volume", sa.Numeric(18, 2), nullable=True),
            sa.Column("avg_volume", sa.Numeric(18, 2), nullable=True),
            sa.Column("price_history_json", sa.JSON(), nullable=False, server_default="[]"),
        ],
    )
    inspector = sa.inspect(bind)
    if "user_model_routing" not in inspector.get_table_names():
        op.create_table(
            "user_model_routing",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
                index=True,
            ),
            sa.Column("assignments", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("global_fallback", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_model_routing" in inspector.get_table_names():
        op.drop_table("user_model_routing")
    for table, column in _ADDED_COLUMNS:
        if column in _columns(bind, table):
            op.drop_column(table, column)
