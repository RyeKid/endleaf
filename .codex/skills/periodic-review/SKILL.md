---
name: periodic-review
description: >-
  Use when conducting a weekly or monthly vault and life/project review,
  archiving completed projects, pruning stale focus from 01_index/NOW.md, or
  auditing vault hygiene and L0/L2 budgets.
---

# Periodic Review & Vault Hygiene Workflow

Keep the vault lean, accurate, and aligned with the user's current reality over months and years.

## Steps

1. **Run automated diagnostics and provider backups**:
   ```bash
   python3 framework/core/vault.py backup
   python3 framework/core/vault.py doctor
   ```
   Resolve any reported `ERROR` or high-priority `WARN` items (`AGENTS.md` > 6 KB, single card > 30 KB, broken path references, duplicate journal date headings, stale `valid_as_of` facts, or pending `00_inbox/` items).
2. **Audit `01_index/NOW.md` and `05_projects/`**:
   - Identify completed, paused, or abandoned projects.
   - Confirm with the user before archiving finished project cards into `07_archive/projects/YYYY/` with `status: completed` and a short outcome summary.
   - Trim resolved items from `01_index/NOW.md` so its body stays under 2,000 characters.
3. **Distill timeline logs**:
   - Ensure `06_logs/journal/YYYY-MM.md` captures key milestones and lessons without verbosity.
   - Record major work or personal decisions in `06_logs/decisions.md`.
4. **Run Sleep-Time Behavioral Synthesis (`behavioral-observation`)**:
   - Run `python3 framework/core/episode_miner.py --days 7` (or review `00_inbox/proposed_updates.md`).
   - Update evidence/counter-evidence in `02_profile/observations.md` and surface **1–3 high-signal, falsifiable observations** for the user to confirm, keep observing, or refute.
5. **Refresh L0, L1, and IDE adapters**:
   - Check that `AGENTS.md` L0 Snapshot still reflects the user's current reality.
   - Run `python3 framework/core/vault.py reindex` (and `python3 framework/core/vault.py sync-adapters` if skills changed).
6. **Deliver a concise briefing**: Summarize 3–5 sharp insights covering progress, bottlenecks, behavioral blind spots, and recommended next-cycle focus.
