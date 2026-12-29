# Upgrading `endleaf`

`endleaf` separates upgradeable framework code from your personal vault inside **one private repository**:

| Zone | Paths | Behavior on `upgrade` |
| :--- | :--- | :--- |
| **Framework** | `framework/` (`core/`, `skills/`, `templates/`, `docs/`, `examples/`, `VERSION`) | Atomically replaced with rollback safety |
| **Marker-fenced contract** | `AGENTS.md` between `<!-- endleaf:framework:begin -->` and `<!-- endleaf:framework:end -->` | Only the fenced block is replaced; Section 1 (`User Snapshot`) stays untouched |
| **Safe metadata** | `agent_os.example.json`, `.github/workflows/ci.yml`, `LICENSE` | Refreshed (`README.md` only with `--update-readme`) |
| **Generated mirrors** | `.agents/skills/`, `.claude/`, `.codex/`, `.codebuddy/`, `.cursor/`, `.user_skills/`, `adapters/` | Regenerated from `framework/skills/` + your `skills/` overrides |
| **Your vault & extensions** | `01_index/`–`07_archive/`, `.agents/SOUL.md`, `agent_os.json`, `skills/`, `plugins/`, `data/` | **Never overwritten** |

---

## 1. Preview & Run an Upgrade

### From GitHub Releases

`vault.py init` defaults `"framework": { "upstream_repo": "RyeKid/endleaf" }` in `agent_os.json`, so you can upgrade directly (or pass `--repo` explicitly to override; standard `HTTPS_PROXY` / `HTTP_PROXY` environment variables are respected):

```bash
python3 framework/core/vault.py upgrade --dry-run
python3 framework/core/vault.py upgrade
# Or explicitly:
python3 framework/core/vault.py upgrade --repo RyeKid/endleaf --dry-run
```

Pin a specific release tag with `--version v0.2.0`.

### Offline / Local Archive (Recommended Behind Firewalls)

Download a release `.zip` or `.tar.gz` (or clone upstream to a separate folder), then upgrade locally:

```bash
python3 framework/core/vault.py upgrade --from ~/Downloads/endleaf-0.2.0.tar.gz --dry-run
python3 framework/core/vault.py upgrade --from ~/Downloads/endleaf-0.2.0.tar.gz
```

---

## 2. What `upgrade` Does Automatically

1. Refuses to run if your Git working tree has uncommitted changes (pass `--allow-dirty` to override).
2. Validates `framework/VERSION` and `framework/core/vault.py` inside the incoming bundle and rejects any unsafe archive path traversal (`zip-slip`) or symlink entries.
3. Atomically swaps `framework/` (rename to `.framework.bak`, rename new copy in place, restore automatically on any error).
4. Replaces only the marker-fenced section of `AGENTS.md`. If you deleted the markers, your file is left untouched and the new framework block is saved to `00_inbox/AGENTS_framework_update.md`.
5. Runs `migrate`, `sync-adapters`, `reindex`, and `selftest --quick` against the **new** framework code.
6. Reports any built-in skills shadowed by your copies in `skills/` so you can diff upstream improvements on your own schedule.
7. Creates one clean Git commit (`chore(framework): upgrade endleaf vX -> vY`). Roll back anytime with:
   ```bash
   git revert HEAD
   ```

---

## 3. Customizing Built-in Skills (Copy-to-Override)

Never edit `framework/skills/` directly — upgrades replace `framework/` cleanly. Copy a built-in skill to `skills/` instead:

```bash
python3 framework/core/vault.py skill override memory-capture
# Edit skills/memory-capture/SKILL.md
python3 framework/core/vault.py sync-adapters
```

Your copy in `skills/` always takes precedence across all 6 IDE mirrors. Inspect active sources anytime:

```bash
python3 framework/core/vault.py skill list
```
