# Security Policy

## Trust Model — Hooks Execute Local Code

Opening a `endleaf` workspace in **Antigravity**, **Claude Code**, **OpenAI Codex**, **WorkBuddy / CodeBuddy**, or **Cursor** automatically executes `framework/core/hook_runner.py` via that IDE's lifecycle hook configuration (`.agents/hooks.json`, `.claude/settings.json`, `.codex/hooks.json`, `.codebuddy/settings.json`, `.cursor/hooks.json`).

**Always review hook configs and `plugins/` modules before trusting a repository you did not create yourself.**

## Privacy Protections Built Into `endleaf`

- **Private-vault first**: Create your personal vault with GitHub's **Use this template -> Private** (never a public fork). `vault.py init` warns if any git remote is configured.
- **No CI on personal vaults**: `.github/workflows/ci.yml` executes only on the upstream template repo or when `ENDLEAF_UPSTREAM_CI=true` is explicitly set.
- **Pre-commit secret gate**: `vault.py init` installs `.git/hooks/pre-commit`, running `framework/core/vault.py scan-secrets --staged` to block staged API keys, bot tokens, passwords, card numbers, and SSNs/national IDs. Findings are always masked.
- **Automatic runtime redaction**: `framework/core/_core.py` scrubs common credentials, card numbers, IDs, and phone numbers before writing to `data/events.jsonl`, `data/recent_turns_ring.json`, or `episode_miner.py` output.
- **Workspace-scoped transcript mining**: `episode_miner.py` only reads transcripts matching the full workspace path, an exact encoded project log directory, or a session ID recorded in `data/session_watermarks.json`.
- **Safe archive upgrades**: `framework/core/upgrade.py` rejects `..` path traversal (`zip-slip`), absolute paths, and symlink/hardlink entries inside release archives.
- **Plugin sandboxing note**: Provider modules registered in `agent_os.json` must resolve inside the workspace root, though Python plugins still run with your user account's permissions — only enable plugins you trust.

## Reporting a Vulnerability

If you discover a security issue (e.g., archive traversal bypass, secret scanner gap, or unsafe hook behavior):
- **Do not** post exploit details in a public issue if active users could be affected.
- Use **GitHub Private Vulnerability Reporting** (Security tab -> Report a vulnerability) on the upstream repository.
- Include reproduction steps, OS, Python version, and affected IDE/version. We aim to acknowledge reports within 72 hours.
