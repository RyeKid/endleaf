#!/usr/bin/env python3
"""Example domain provider plugin: local SQLite habit tracker.

Demonstrates how to attach ANY local SQLite database to endleaf without
modifying core framework files. Disabled by default; enable in `agent_os.json`:

    "providers": [
      {
        "name": "habits",
        "module": "framework/examples/example_habits_provider.py",
        "enabled": true,
        "options": {"db_path": "data/habits.db"}
      }
    ]
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any


def _resolve_db(root: Path, options: dict[str, Any]) -> Path:
    return root / str(options.get("db_path") or "data/habits.db")


def get_watched_dbs(root: Path, options: dict[str, Any]) -> dict[str, str]:
    rel = str(options.get("db_path") or "data/habits.db")
    return {"habits.db": rel}


def collect_live_facts(root: Path, today: dt.date, options: dict[str, Any]) -> list[str]:
    db_path = _resolve_db(root, options)
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(log_date) AS latest FROM habit_logs"
            ).fetchone()
            today_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM habit_logs WHERE log_date = ?",
                (today.isoformat(),),
            ).fetchone()["cnt"]
            return [
                f"- **Habits (`{db_path.name}`)**: {row['cnt']} total logs "
                f"(latest: {row['latest'] or 'none'}, today: {today_cnt})"
            ]
        finally:
            conn.close()
    except Exception:
        return []


def run_doctor_checks(
    root: Path,
    today: dt.date,
    options: dict[str, Any],
) -> tuple[list[str], list[str]]:
    db_path = _resolve_db(root, options)
    if not db_path.exists():
        return [], []
    errors: list[str] = []
    warnings: list[str] = []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
        try:
            chk = conn.execute("PRAGMA quick_check;").fetchone()[0]
            if chk != "ok":
                errors.append(f"{db_path.name} quick_check returned: {chk}")
        finally:
            conn.close()
    except Exception as exc:
        errors.append(f"Cannot inspect {db_path.name}: {exc}")

    backup_file = root / "data" / "backups" / "habits_snapshot.json"
    if not backup_file.exists():
        warnings.append("Missing data/backups/habits_snapshot.json (run `python3 framework/core/vault.py backup`)")
    return errors, warnings


def run_backup(root: Path, options: dict[str, Any]) -> str | None:
    db_path = _resolve_db(root, options)
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM habit_logs ORDER BY 1 ASC").fetchall()]
    finally:
        conn.close()

    out_path = root / "data" / "backups" / "habits_snapshot.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "rows": rows,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"Exported {len(rows)} habit log(s) -> data/backups/habits_snapshot.json"
