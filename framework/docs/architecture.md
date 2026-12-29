# Architecture Guide

`endleaf` is designed around five first-principles constraints for long-lived personal agents.

## 1. Progressive Memory Hierarchy (L0 -> L1 -> L2 -> L3)

Loading everything into every prompt fails as soon as a personal vault passes a few dozen notes. `endleaf` enforces strict layer budgets audited by `framework/core/vault.py doctor`:

| Layer | Path | Budget / Policy | Loading Mode |
| :--- | :--- | :--- | :--- |
| **L0 Hot Core** | `AGENTS.md` | `< 6 KB` soft cap (`< 24 KB` hard cap) | Always loaded by IDE |
| **Persona** | `.agents/SOUL.md` | `< 1,500 chars` | Injected at `SessionStart`, pushed inline if edited |
| **L1 Index** | `01_index/NOW.md`, `ENTITIES.md`, `DIRECTORY.md` | `NOW.md < 2,000 chars` | `NOW.md` injected at Turn-0; others read on Turn-1 |
| **L2 State Truth** | `02_profile/`, `03_areas/`, `04_entities/`, `05_projects/` | `< 30 KB` per card; overwrite current truth | Pull on demand (except `preferences.md` Push on edit) |
| **L3 Append-Only Logs** | `06_logs/decisions.md`, `06_logs/journal/YYYY-MM.md` | Append-only; 1–2 line bullets | Queried via `recall` or Sleep-Time review |
| **L3 Cold Archive** | `07_archive/` | Excluded from default `recall` | Included only via `vault.py recall --archive` |

## 2. Plaintext Truth vs. Disposable Cache

- **Markdown files** are the sole durable source of truth — human-readable, diffable, and Git-versioned.
- **`data/vault_index.db`** is a disposable SQLite FTS5 BM25 cache. Deleting it loses nothing; the next `recall` or `reindex` rebuilds it automatically.
- The tokenizer emits ASCII tokens alongside CJK unigrams and overlapping bigrams so both English and unspaced Chinese/Japanese/Korean queries rank cleanly without third-party NLP libraries.

## 3. Cross-Session Delta Sync (Push Core / Pull L2)

When you keep multiple IDE tabs open — or switch between Antigravity, Claude Code, Codex, WorkBuddy, and Cursor on the same workspace — older sessions hold stale memory of files edited elsewhere.

`framework/core/context_sync_hook.py` solves this deterministically:
1. **Per-session watermarks** (`data/session_watermarks.json`) store SHA-1 hashes of tracked Markdown/Skill files, read-immune WAL-aware SQLite write signatures (reading the 4-byte SQLite header change counter + non-empty WAL hash), and the line cursor of `data/events.jsonl`.
2. **Push vs. Pull split**:
   - Editing high-leverage contracts (`.agents/SOUL.md`, `01_index/NOW.md`, `02_profile/preferences.md`) pushes the updated body inline on the next turn so the model cannot lazily reuse stale rules.
   - Editing domain L2 cards or skills injects only the changed file paths so the model re-reads them only when relevant.
3. **Anti-self-echo & mid-turn guards**: `pre_turn` marks `in_turn=True` (skipping redundant tool-loop firings within the same turn); `stop` advances the session's own watermark so a tab never echoes its own writes back to itself.
4. **Cross-IDE recent-turns ring buffer** (`data/recent_turns_ring.json`): bounded to 24 total turns with a per-session cap of 4 turns so one long coding session cannot evict context from other tabs or IDEs.

## 4. Append-Only Event Bus & Projections

`framework/core/event_bus.py` appends immutable, automatically redacted JSON lines to `data/events.jsonl`. Downstream consumers project views from this single stream:
- `session_start.py` injects the last 48 hours of structured events.
- `context_sync_hook.py` delivers only unseen events since a session's last watermark.
- `vault.py propose` groups recent events by date into candidate journal bullets.

## 5. Decoupled Sleep-Time Reflection (Proposal-Only)

`framework/core/episode_miner.py` scans local transcripts across all supported IDEs (read-only) through a 5-stage zero-LLM pipeline:
1. **Workspace scoping** (skips unrelated repositories).
2. **Anti-self-echo filtering** (drops automated review prompts).
3. **Denoising & PII redaction** (folds code blocks/long logs, drops trivial acknowledgements, scrubs secrets/phones, merges <120s micro-bursts, patches short replies with the preceding assistant question).
4. **Budgeted signal sampling** (lossless when under character budget; fair per-conversation floor + behavioral signal scoring for corrections, emotions, trade-offs, and people mentions when over budget).
5. **Activity-rhythm telemetry** (time-of-day and weekend distributions computed before dropping short replies).

`python3 framework/core/vault.py propose` combines diagnostics, provider facts, event-bus projections, and mined episodes into `00_inbox/proposed_updates.md` without modifying any vault card.
