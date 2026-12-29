# Changelog

All notable changes to `endleaf` will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-24

### Added
- **Memory governance primitives** (`framework/core/memory_guard.py`, Orca-inspired): **Re-add Guard** (`vault.py forget` / `guard`, numeric-conflict-aware tombstones + `propose` filtering + explicit owner-request bypass), **Outside-Edit Provenance** (distinguishes direct owner editor changes from cross-session AI writes in `context_sync_hook.py` and auto-tombstones hand-deleted bullets), and **Doctor Single-Way Ratchet** (`doctor --ratchet`, `--ratchet-init`, `--ratchet-prune` backed by `data/doctor_baseline.txt`).
- **Zero-dependency Python 3.10+ core** (`framework/core/`): config loader (`agent_os.json`), cross-platform advisory locks (`fcntl` / `msvcrt`), Windows registry timezone mapping with dynamic OS DST support, secret/PII redaction, atomic writes, and read-only SQLite helpers.
- **L0–L3 Markdown vault** with disposable SQLite FTS5 BM25 search supporting both English (including hyphenated terms) and unspaced CJK queries (`framework/core/vault.py`).
- **6-client adapter layer** (`framework/core/adapters.py`, `framework/core/hook_runner.py`): Antigravity, Claude Code, OpenAI Codex, WorkBuddy / CodeBuddy, Cursor (per-session `data/cursor_deltas/<session_id>.md` multi-tab isolated fallback with `stop` cleanup & 24h pruning), and Doubao Work (plain-text Project Instructions + zero-upload `.user_skills/`).
- **Cross-session delta sync** (`framework/core/context_sync_hook.py`): Push-core / Pull-L2 split, stat-cached SHA-1 hashing, byte-offset rotation-safe event cursor, anti-self-echo guards, and bounded cross-IDE `recent_turns_ring.json`.
- **Append-only redacted event bus** (`framework/core/event_bus.py`): monthly log archival (`archive-events`), transparent archive reads, and fast trailing reads.
- **Gamified Character Select onboarding** (`framework/templates/souls/`, `framework/skills/onboarding/`): 5 starter companions (`Sloane`, `Arthur`, `Wren`, `Juno`, `Cole`) plus Custom/Remix, live voice switch, CLI auto-launch (`init --launch auto`), nudge auto-expiry, and runtime multilingual adaptation.
- **5-stage zero-LLM episode miner** (`framework/core/episode_miner.py`) with exact full-path + hook-watermark workspace attribution.
- **Pluggable SQLite provider system** (`framework/core/providers.py`, `framework/examples/example_habits_provider.py`).
- **Visible `framework/` upgrade architecture**: copy-to-override `skills/`, marker-fenced `AGENTS.md`, idempotent `migrations.py`, Windows-safe atomic swap `upgrade.py` (offline archive + GitHub download + zip-slip protection + auto-commit rollback), and `doctor` checks for hook interpreters, skill mirror drift, and upgrade markers.
- **Security & hygiene tooling**: `vault.py scan-secrets --staged` pre-commit gate, upstream-only GitHub Actions CI (`ubuntu`/`macos`/`windows` × Python `3.10`–`3.13`), plus `CONTRIBUTING.md`, `SECURITY.md`, and `framework/docs/scheduling.md`.
