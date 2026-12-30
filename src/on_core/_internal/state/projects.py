"""Core-owned project directory registry stored in ``projects.json``.

Frontends display and consume this list instead of maintaining their own copy
in UI preferences. Writes use ``strict_utf8=False`` (matching ``session.json``)
so real Linux directory paths containing non-UTF-8 bytes round-trip losslessly.
"""

from __future__ import annotations

from pathlib import Path

from ..primitives.persistence import (
    load_json_mapping,
    normalize_project_path,
    write_json,
)


def _dedupe_normalized(raw_items: object) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    seen: list[str] = []
    for item in raw_items:
        try:
            key = normalize_project_path(item)
        except ValueError:
            continue
        if key not in seen:
            seen.append(key)
    return seen


def load_projects(path: Path) -> tuple[str, ...]:
    """Return tracked project paths in order; missing/corrupt files return ``()``."""
    data, error = load_json_mapping(path)
    if error is not None or data is None:
        return ()
    return tuple(_dedupe_normalized(data.get("projects")))


def _load_for_update(path: Path) -> list[str]:
    data, error = load_json_mapping(path)
    if error is not None:
        raise ValueError(
            f"Could not save over {path.name}: existing file cannot be parsed ({error}). "
            "Fix or remove it before saving."
        )
    if data is None:
        return []
    return _dedupe_normalized(data.get("projects"))


def add_project(path: Path, workspace: str | Path) -> tuple[str, ...]:
    """Idempotently register ``workspace`` in ``projects.json`` and return the list."""
    key = normalize_project_path(workspace)
    items = _load_for_update(path)
    if key in items:
        return tuple(items)
    items.append(key)
    write_json(path, {"projects": items}, mode="replace", strict_utf8=False)
    return tuple(items)


def remove_project(path: Path, workspace: str | Path) -> tuple[str, ...]:
    """Idempotently unregister ``workspace`` from ``projects.json`` and return the list."""
    key = normalize_project_path(workspace)
    items = _load_for_update(path)
    if key not in items:
        return tuple(items)
    updated = [item for item in items if item != key]
    write_json(path, {"projects": updated}, mode="replace", strict_utf8=False)
    return tuple(updated)
