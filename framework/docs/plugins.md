# Domain Provider Plugins Guide

Core `endleaf` never hardcodes domain-specific databases (finance, health, stocks, CRM, reading lists). Instead, attach any local SQLite database through a lightweight provider module registered in `agent_os.json`.

## 1. Registering a Provider

Add an entry under `"providers"` in your local `agent_os.json`:

```json
{
  "providers": [
    {
      "name": "habits",
      "module": "plugins/my_habits_provider.py",
      "enabled": true,
      "options": {
        "db_path": "data/habits.db"
      }
    }
  ]
}
```

> Security rule: provider module paths must resolve inside the workspace root.

## 2. Optional Provider Hooks

A provider module can implement any subset of four functions:

```python
from pathlib import Path
import datetime as dt

def get_watched_dbs(root: Path, options: dict) -> dict[str, str]:
    """Return {label: relative_db_path} for cross-session WAL write detection."""
    return {"habits.db": options.get("db_path", "data/habits.db")}

def collect_live_facts(root: Path, today: dt.date, options: dict) -> list[str]:
    """Return compact Markdown bullets injected at SessionStart and `vault.py propose`."""
    return ["- **Habits**: 12 logs this week"]

def run_doctor_checks(root: Path, today: dt.date, options: dict) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) audited by `framework/core/vault.py doctor`."""
    return [], []

def run_backup(root: Path, options: dict) -> str | None:
    """Export irreplaceable tables to Git-friendly JSON under data/backups/."""
    return "Exported habits snapshot"
```

See [framework/examples/example_habits_provider.py](../examples/example_habits_provider.py) for a complete working example.
