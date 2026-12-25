"""Alembic revision ids must fit alembic_version.version_num VARCHAR(32).

Regression: 0008 shipped as ``0008_model_routing_strategy_scanner``
(34 chars). On PostgreSQL the version-stamp UPDATE failed with
"value too long for type character varying(32)", the backend never
started and nginx served 502. SQLite does not enforce VARCHAR length,
so only a static check catches this class of failure.
"""

from __future__ import annotations

import ast
from pathlib import Path

VERSIONS_DIR = Path(__file__).resolve().parent.parent / "alembic" / "versions"

# Alembic creates alembic_version.version_num as VARCHAR(32) by default.
MAX_REVISION_LENGTH = 32


def _revisions() -> dict[str, str | None]:
    """Map revision id -> down_revision, parsed without importing modules."""
    revisions: dict[str, str | None] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        values: dict[str, str | None] = {}
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                values[target.id] = ast.literal_eval(node.value)
        assert "revision" in values, f"{path.name}: no revision assignment"
        revision = values["revision"]
        assert isinstance(revision, str) and revision, f"{path.name}: bad revision"
        # File name mirrors the revision id by convention in this repo.
        assert path.stem == revision, f"{path.name}: file name != revision {revision!r}"
        assert revision not in revisions, f"duplicate revision {revision!r}"
        revisions[revision] = values.get("down_revision")
    return revisions


def test_all_revision_ids_fit_alembic_version_column() -> None:
    for revision in _revisions():
        assert len(revision) <= MAX_REVISION_LENGTH, (
            f"revision {revision!r} is {len(revision)} chars; "
            f"alembic_version.version_num is VARCHAR({MAX_REVISION_LENGTH}) "
            "on PostgreSQL and the version UPDATE would fail at startup"
        )


def test_revision_chain_is_single_and_complete() -> None:
    revisions = _revisions()
    assert revisions, "no migrations found"

    roots = [rev for rev, down in revisions.items() if down is None]
    assert len(roots) == 1, f"expected one root revision, got {roots}"

    for revision, down in revisions.items():
        if down is not None:
            assert down in revisions, f"{revision}: unknown down_revision {down!r}"

    # Exactly one head, and walking down from it visits every revision.
    referenced = {down for down in revisions.values() if down is not None}
    heads = [rev for rev in revisions if rev not in referenced]
    assert len(heads) == 1, f"expected one head revision, got {heads}"

    seen: list[str] = []
    current: str | None = heads[0]
    while current is not None:
        assert current not in seen, f"cycle in revision chain at {current}"
        seen.append(current)
        current = revisions[current]
    assert set(seen) == set(revisions), "revision chain does not cover all migrations"
