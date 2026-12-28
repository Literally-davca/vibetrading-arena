"""Per-arena blacklist + tracked ticker provenance.

Revision ID: 0009_blacklist_tracked
Revises: 0008_routing_strategy_scanner

Patch 3 replaces the whitelist model with tracked tickers + blacklist.
Existing ``whitelist_instruments`` rows become the initial tracked set
(nothing is lost); this revision only adds provenance columns to them,
the new ``blacklist_instruments`` table, and ``source`` on the T212
catalog cache (starter seed vs real sync).

Idempotent like 0008: 0001 builds the schema with
Base.metadata.create_all(), so on a fresh database the table/columns
already exist. On PostgreSQL env.py runs the upgrade in one transaction,
so a failure rolls the DDL back with the version stamp; no manual
database step is needed after redeploy. Revision id is 22 chars, within
the VARCHAR(32) alembic_version limit.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_blacklist_tracked"
down_revision = "0008_routing_strategy_scanner"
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


_ADDED_COLUMNS: list[tuple[str, str]] = [
    ("t212_instruments_cache", "source"),
    ("whitelist_instruments", "created_at"),
    ("whitelist_instruments", "add_reason"),
    ("whitelist_instruments", "added_by"),
]


def upgrade() -> None:
    bind = op.get_bind()
    _add_columns(
        bind,
        "whitelist_instruments",
        [
            sa.Column("added_by", sa.String(16), nullable=False, server_default="user"),
            sa.Column("add_reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        ],
    )
    _add_columns(
        bind,
        "t212_instruments_cache",
        [
            sa.Column("source", sa.String(16), nullable=False, server_default="starter"),
        ],
    )
    inspector = sa.inspect(bind)
    if "blacklist_instruments" not in inspector.get_table_names():
        op.create_table(
            "blacklist_instruments",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "season_id",
                sa.String(36),
                sa.ForeignKey("arena_seasons.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column("t212_ticker", sa.String(64), nullable=False),
            sa.Column("yf_ticker", sa.String(64), nullable=False, server_default="", index=True),
            sa.Column("display_name", sa.String(128), nullable=False, server_default=""),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("added_by", sa.String(16), nullable=False, server_default="user"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint(
                "season_id", "t212_ticker", name="uq_season_blacklist_t212"
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "blacklist_instruments" in inspector.get_table_names():
        op.drop_table("blacklist_instruments")
    for table, column in _ADDED_COLUMNS:
        if column in _columns(bind, table):
            op.drop_column(table, column)
