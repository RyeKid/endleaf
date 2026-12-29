#!/usr/bin/env python3
"""Pluggable domain provider registry for endleaf.

Instead of hardcoding vertical databases into core scripts, users can register
lightweight Python provider modules in `agent_os.json`:

    "providers": [
      {
        "name": "habits",
        "module": "plugins/my_habits_provider.py",
        "enabled": true,
        "options": {"db_path": "data/habits.db"}
      }
    ]

Each provider module may implement any subset of the optional hooks:
  - `get_watched_dbs(root: Path, options: dict) -> dict[str, str]`
  - `collect_live_facts(root: Path, today: dt.date, options: dict) -> list[str]`
  - `run_doctor_checks(root: Path, today: dt.date, options: dict) -> tuple[list[str], list[str]]`
      (returns `(errors, warnings)`)
  - `run_backup(root: Path, options: dict) -> str | None`
"""

from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

from _core import ROOT, load_config


def _load_module_from_path(name: str, file_path: Path) -> ModuleType | None:
    if not file_path.exists():
        return None
    spec = importlib.util.spec_from_file_location(f"endleaf_provider_{name}", str(file_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def iter_enabled_providers(root: Path = ROOT) -> list[tuple[str, ModuleType, dict[str, Any]]]:
    cfg = load_config(root)
    raw_list = cfg.get("providers") or []
    loaded: list[tuple[str, ModuleType, dict[str, Any]]] = []
    if not isinstance(raw_list, list):
        return loaded

    for item in raw_list:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        name = str(item.get("name") or "").strip()
        rel_mod = str(item.get("module") or "").strip()
        if not name or not rel_mod:
            continue
        mod_path = (root / rel_mod).resolve()
        try:
            mod_path.relative_to(root.resolve())
        except ValueError:
            continue
        try:
            mod = _load_module_from_path(name, mod_path)
            if mod is not None:
                loaded.append((name, mod, dict(item.get("options") or {})))
        except Exception:
            continue
    return loaded


def get_all_watched_dbs(root: Path = ROOT) -> dict[str, str]:
    watched: dict[str, str] = {}
    for _, mod, opts in iter_enabled_providers(root):
        fn = getattr(mod, "get_watched_dbs", None)
        if callable(fn):
            try:
                res = fn(root, opts)
                if isinstance(res, dict):
                    for k, v in res.items():
                        watched[str(k)] = str(v)
            except Exception:
                pass
    return watched


def collect_all_live_facts(root: Path = ROOT, today: dt.date | None = None) -> list[str]:
    today = today or dt.date.today()
    facts: list[str] = []
    for _, mod, opts in iter_enabled_providers(root):
        fn = getattr(mod, "collect_live_facts", None)
        if callable(fn):
            try:
                res = fn(root, today, opts)
                if isinstance(res, list):
                    facts.extend(str(x) for x in res if str(x).strip())
            except Exception:
                pass
    return facts


def run_all_doctor_checks(root: Path = ROOT, today: dt.date | None = None) -> tuple[list[str], list[str]]:
    today = today or dt.date.today()
    errors: list[str] = []
    warnings: list[str] = []
    for name, mod, opts in iter_enabled_providers(root):
        fn = getattr(mod, "run_doctor_checks", None)
        if callable(fn):
            try:
                e_list, w_list = fn(root, today, opts)
                errors.extend(f"[Provider:{name}] {e}" for e in (e_list or []))
                warnings.extend(f"[Provider:{name}] {w}" for w in (w_list or []))
            except Exception as exc:
                warnings.append(f"[Provider:{name}] doctor hook raised: {exc}")
    return errors, warnings


def run_all_backups(root: Path = ROOT) -> list[str]:
    messages: list[str] = []
    for name, mod, opts in iter_enabled_providers(root):
        fn = getattr(mod, "run_backup", None)
        if callable(fn):
            try:
                msg = fn(root, opts)
                if msg:
                    messages.append(f"[{name}] {msg}")
            except Exception as exc:
                messages.append(f"[{name}] backup failed: {exc}")
    return messages
