#!/usr/bin/env python3
"""Idempotent configuration & workspace migration registry for endleaf upgrades.

Each migration runs at most once per workspace (recorded under
`agent_os.json -> framework.applied_migrations`). When no `agent_os.json`
exists yet, migrations are a safe no-op until the user runs `vault.py init`.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any, Callable

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    DEFAULT_CONFIG,
    ROOT,
    _deep_merge,
    atomic_write_json,
    get_framework_version,
    load_json,
)

MigrationFn = Callable[[Path, dict[str, Any]], bool]


def _mig_0_1_0_framework_section(root: Path, cfg: dict[str, Any]) -> bool:
    """Ensure `agent_os.json` contains the `framework` tracking block."""
    changed = False
    if "framework" not in cfg or not isinstance(cfg.get("framework"), dict):
        cfg["framework"] = copy.deepcopy(DEFAULT_CONFIG["framework"])
        changed = True
    fw = cfg["framework"]
    if "upstream_repo" not in fw:
        fw["upstream_repo"] = "RyeKid/endleaf"
        changed = True
    if "applied_migrations" not in fw or not isinstance(fw.get("applied_migrations"), list):
        fw["applied_migrations"] = []
        changed = True
    return changed


MIGRATIONS: list[tuple[str, str, MigrationFn]] = [
    (
        "0.1.0-framework-section",
        "Add framework version and migration tracking block to agent_os.json",
        _mig_0_1_0_framework_section,
    ),
]


def run_migrations(root: Path = ROOT) -> list[str]:
    """Apply pending migrations idempotently to `agent_os.json` (returns applied IDs)."""
    cfg_path = root / "agent_os.json"
    if not cfg_path.exists():
        return []

    raw = load_json(cfg_path, default=None)
    if not isinstance(raw, dict):
        return []

    cfg = _deep_merge(copy.deepcopy(DEFAULT_CONFIG), copy.deepcopy(raw))
    fw = cfg.setdefault("framework", {})
    if not isinstance(fw, dict):
        fw = {}
        cfg["framework"] = fw

    applied_list = fw.get("applied_migrations")
    if not isinstance(applied_list, list):
        applied_list = []
    already = {str(x) for x in applied_list}

    dirty = raw.get("framework") is None
    newly_applied: list[str] = []
    for mig_id, _desc, fn in MIGRATIONS:
        if mig_id in already:
            continue
        if fn(root, cfg):
            dirty = True
        applied_list.append(mig_id)
        already.add(mig_id)
        newly_applied.append(mig_id)
        dirty = True

    fw["applied_migrations"] = applied_list
    installed_ver = get_framework_version(root)
    if fw.get("version") != installed_ver:
        fw["version"] = installed_ver
        dirty = True

    if dirty:
        atomic_write_json(cfg_path, cfg)
    return newly_applied
