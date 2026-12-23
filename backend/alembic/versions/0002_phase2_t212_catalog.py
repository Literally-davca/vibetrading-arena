"""Add T212InstrumentCache table for Phase 2 catalog & ticker mapping.

Revision ID: 0002_phase2_t212_catalog
Revises: 0001_initial_schema
Create Date: 2026-12-23
"""

from __future__ import annotations

from alembic import op
from app.db.models import T212InstrumentCache

revision = "0002_phase2_t212_catalog"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    T212InstrumentCache.__table__.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    T212InstrumentCache.__table__.drop(bind=bind, checkfirst=True)
