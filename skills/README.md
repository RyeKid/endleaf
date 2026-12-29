# Personal Skills & Overrides (`skills/`)

This directory belongs to **you** and is never modified by `python3 framework/core/vault.py upgrade`.

## Adding a Custom Skill

Create a folder containing a `SKILL.md` file with YAML frontmatter:

```text
skills/
└── my-workflow/
    └── SKILL.md
```

Then mirror it into all enabled IDEs:

```bash
python3 framework/core/vault.py sync-adapters
```

## Overriding a Built-in Skill

Do **not** edit files inside `framework/skills/` directly — upgrades replace `framework/` cleanly. Instead, copy the built-in skill here and customize your copy:

```bash
python3 framework/core/vault.py skill override memory-capture
# Edit skills/memory-capture/SKILL.md
python3 framework/core/vault.py sync-adapters
```

When a skill exists in both `skills/` and `framework/skills/`, your copy in `skills/` always wins. When you upgrade `endleaf`, your override stays intact and the upgrader notifies you so you can compare against the new built-in version if desired.

Check active sources and overrides anytime:

```bash
python3 framework/core/vault.py skill list
```
