# Contributing to `endleaf`

Thank you for contributing! `endleaf` is intentionally small, readable, and dependency-free.

## Core Principles

1. **Zero third-party dependencies**: All code under `framework/` must run on **Python 3.10+ standard library only** (plus bundled `sqlite3` with FTS5).
2. **Keep personal & vertical logic out of core**: Domain integrations (finance, stocks, health, region-specific services) belong in user `plugins/` — never hardcoded into `framework/core/`.
3. **Edit source, not generated mirrors**:
   - Edit built-in skills under `framework/skills/` — never edit `.agents/skills/`, `.claude/skills/`, `.codex/skills/`, `.codebuddy/skills/`, `.cursor/skills/`, or `.user_skills/` directly.
   - Regenerate mirrors via `python3 framework/core/vault.py sync-adapters` before committing.
4. **Stay cross-platform**: Use `pathlib.Path`, UTF-8 (`encoding="utf-8"`), LF line endings, and `_core.file_lock()` / `_core.atomic_write_text()`.
5. **Respect privacy**: Never commit real user names, local paths, tokens, or personal data. Mark intentional synthetic secret test fixtures with `# scan-secrets: allow`.

## Local Checks Before Opening a Pull Request

```bash
python3 -X utf8 framework/core/vault.py sync-adapters
python3 -X utf8 framework/core/vault.py scan-secrets
python3 -X utf8 framework/core/vault.py selftest
```

All four test suites, the AST syntax gate, secret scan, and `vault.py doctor` (`Errors: 0`) must pass.

## Release Checklist (Maintainers)

1. Bump `framework/VERSION` and add an entry to `CHANGELOG.md`.
2. Add an idempotent migration in `framework/core/migrations.py` if `agent_os.json` schema changed.
3. Verify `upgrade.py` handles upgrading from the previous tagged release cleanly (dry-run + real run).
4. Tag `vX.Y.Z` so users can upgrade via `python3 framework/core/vault.py upgrade --version vX.Y.Z`.
