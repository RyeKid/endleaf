# Custom Domain Provider Plugins (`plugins/`)

This directory belongs to **you** and is never modified by `python3 framework/core/vault.py upgrade`.

Place custom Python modules here to connect your own local SQLite databases (habit tracker, reading list, expense ledger, health log, etc.) into `session_start`, cross-session delta detection, `doctor`, and `backup`.

Register enabled plugins under `"providers"` in your local `agent_os.json`:

```json
{
  "providers": [
    {
      "name": "habits",
      "module": "plugins/my_habits_provider.py",
      "enabled": true,
      "options": { "db_path": "data/habits.db" }
    }
  ]
}
```

See [`framework/examples/example_habits_provider.py`](../framework/examples/example_habits_provider.py) and [`framework/docs/plugins.md`](../framework/docs/plugins.md) for the complete reference implementation.
