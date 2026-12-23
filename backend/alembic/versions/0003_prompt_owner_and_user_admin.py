"""Per-user prompt versions + User.is_admin.

Revision ID: 0003_prompt_owner_and_user_admin
Revises: 0002_phase2_t212_catalog
Create Date: 2026-12-23

- prompt_versions.user_id (nullable FK -> users.id, ON DELETE CASCADE);
  NULL = system seed (e.g. "v1"), readable by everyone.
- The global UNIQUE(version_tag) is replaced by
  UNIQUE(user_id, version_tag) so different users may reuse a tag.
- users.is_admin (boolean, default false).

Idempotent: 0001 builds the schema with Base.metadata.create_all(), so on a
fresh database the current models already contain these columns/constraints
and this migration must become a no-op there.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_prompt_owner_and_user_admin"
down_revision = "0002_phase2_t212_catalog"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _rebuild_prompt_versions_sqlite(bind, *, with_user_id: bool) -> None:
    """SQLite cannot drop an unnamed UNIQUE; rebuild the table instead."""
    existing = _columns(bind, "prompt_versions")
    if with_user_id:
        ddl = """
        CREATE TABLE prompt_versions_new (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            user_id VARCHAR(36) REFERENCES users (id) ON DELETE CASCADE,
            version_tag VARCHAR(64) NOT NULL,
            system_prompt TEXT NOT NULL,
            bootstrap_prompt TEXT NOT NULL,
            devil_advocate_prompt TEXT NOT NULL,
            is_active BOOLEAN,
            created_at DATETIME,
            CONSTRAINT uq_prompt_user_tag UNIQUE (user_id, version_tag)
        )
        """
        cols = [
            "id", "user_id", "version_tag", "system_prompt",
            "bootstrap_prompt", "devil_advocate_prompt", "is_active", "created_at",
        ]
    else:
        ddl = """
        CREATE TABLE prompt_versions_new (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            version_tag VARCHAR(64) NOT NULL UNIQUE,
            system_prompt TEXT NOT NULL,
            bootstrap_prompt TEXT NOT NULL,
            devil_advocate_prompt TEXT NOT NULL,
            is_active BOOLEAN,
            created_at DATETIME
        )
        """
        cols = [
            "id", "version_tag", "system_prompt",
            "bootstrap_prompt", "devil_advocate_prompt", "is_active", "created_at",
        ]
    common = [c for c in cols if c in existing]
    collist = ", ".join(common)
    bind.execute(sa.text(ddl))
    bind.execute(
        sa.text(
            f"INSERT INTO prompt_versions_new ({collist}) "
            f"SELECT {collist} FROM prompt_versions"
        )
    )
    bind.execute(sa.text("DROP TABLE prompt_versions"))
    bind.execute(sa.text("ALTER TABLE prompt_versions_new RENAME TO prompt_versions"))
    bind.execute(
        sa.text("CREATE INDEX ix_prompt_versions_version_tag ON prompt_versions (version_tag)")
    )
    if with_user_id:
        bind.execute(
            sa.text("CREATE INDEX ix_prompt_versions_user_id ON prompt_versions (user_id)")
        )


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if "is_admin" not in _columns(bind, "users"):
        op.add_column(
            "users",
            sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    if dialect == "sqlite":
        sql = bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type='table' AND name='prompt_versions'")
        ).scalar() or ""
        if "uq_prompt_user_tag" not in sql:
            # Rebuild directly: SQLite cannot ALTER in a FK column, and the
            # rebuild adds user_id (NULL = system seed for existing rows).
            _rebuild_prompt_versions_sqlite(bind, with_user_id=True)
        return

    # PostgreSQL (and other dialects with named constraints)
    if "user_id" not in _columns(bind, "prompt_versions"):
        op.add_column(
            "prompt_versions",
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
            ),
        )
        op.create_index("ix_prompt_versions_user_id", "prompt_versions", ["user_id"])

    uniques = sa.inspect(bind).get_unique_constraints("prompt_versions")
    for uq in uniques:
        if uq["column_names"] == ["version_tag"] and uq.get("name"):
            op.drop_constraint(uq["name"], "prompt_versions", type_="unique")
    if not any(uq.get("name") == "uq_prompt_user_tag" for uq in uniques):
        op.create_unique_constraint(
            "uq_prompt_user_tag", "prompt_versions", ["user_id", "version_tag"]
        )


def downgrade() -> None:
    # NOTE: fails if two users (or a user and the system seed) share a tag,
    # because the old schema had a global UNIQUE(version_tag).
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _rebuild_prompt_versions_sqlite(bind, with_user_id=False)
    else:
        uniques = sa.inspect(bind).get_unique_constraints("prompt_versions")
        if any(uq.get("name") == "uq_prompt_user_tag" for uq in uniques):
            op.drop_constraint("uq_prompt_user_tag", "prompt_versions", type_="unique")
        if not any(uq["column_names"] == ["version_tag"] for uq in uniques):
            op.create_unique_constraint(
                "uq_prompt_version_tag", "prompt_versions", ["version_tag"]
            )
        if "user_id" in _columns(bind, "prompt_versions"):
            op.drop_index("ix_prompt_versions_user_id", table_name="prompt_versions")
            op.drop_column("prompt_versions", "user_id")
    if "is_admin" in _columns(bind, "users"):
        op.drop_column("users", "is_admin")
