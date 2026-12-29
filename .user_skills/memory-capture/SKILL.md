---
name: memory-capture
description: >-
  Use whenever a conversation reveals durable facts, preference changes, new
  people or assets, active project updates, or major decisions that should be
  persisted into the local Markdown vault and indexes.
---

# Memory Capture & State Maintenance Protocol

Keep the personal vault accurate, conflict-free, and fast to navigate over years of daily use.

## 1. Routing Table

| Information Type | Target Location | Write Mode |
| :--- | :--- | :--- |
| Core identity, background, stable traits | `02_profile/identity.md` | Overwrite current truth |
| Cross-domain AI collaboration rules & guardrails | `02_profile/preferences.md` | Compact/overwrite (**< 1,800 chars**; never append dated logs) |
| Lifestyle, routines, personal tastes | `02_profile/lifestyle.md` | Overwrite current truth (Pull-only) |
| Long-term vision, principles, annual goals | `02_profile/goals.md` | Overwrite current truth |
| Unverified behavioral hypothesis | `02_profile/observations.md` | Append dated evidence via `behavioral-observation` (**never** mix into `identity.md` until confirmed) |
| Ongoing domain (work, health, finance, learning, etc.) | `03_areas/<domain>/<topic>.md` | Overwrite current truth |
| Person or organization | `04_entities/people/<slug>.md` | Overwrite + register aliases in `01_index/ENTITIES.md` |
| Device, subscription, or key asset | `04_entities/assets/<slug>.md` | Overwrite + register aliases in `01_index/ENTITIES.md` |
| Time-bounded initiative / project | `05_projects/<slug>.md` | Overwrite + link in `01_index/NOW.md` |
| Major decision & rationale | `06_logs/decisions.md` | Append only (chronological) |
| Notable event / session milestone | `06_logs/journal/YYYY-MM.md` | Append only under a single `## YYYY-MM-DD` heading |

Create new subdirectories under `03_areas/` only when real content exists.

## 2. Standard L2 Card Template

Every L2 card must begin with YAML frontmatter and a compact TL;DR:

```markdown
---
id: <unique-slug>
title: <Human-readable title>
type: profile | area | person | asset | project
status: active | paused | completed | reference
aliases: [alias-1, alias-2]
tags: [tag1, tag2]
updated: YYYY-MM-DD
sensitivity: low | medium | high
summary: One-sentence current state summary for DIRECTORY.md
---

# <Title>

## TL;DR
- 3-5 high-density current-state bullets

## Details
...
```

## 3. Hygiene, Anti-Drift & Correction Compaction

1. **Sync L2 and L1 together**: Whenever a fact changes, update the L2 card AND sync `01_index/NOW.md` or `01_index/ENTITIES.md` so indexes never contradict detail cards.
2. **Track evolution & freshness**:
   - When a major goal or life-stage truth changes in `identity.md` or `goals.md`, update the TL;DR and add one concise line under `## Evolution` (`- YYYY-MM: Shifted from A to B | Trigger: X`).
   - Tag time-sensitive dynamic facts with `(valid_as_of: YYYY-MM)` so `framework/core/vault.py doctor` flags entries older than 60 days for light re-verification.
3. **Compile corrections into their owning scope**:
   - Never pile unbounded dated correction logs into `02_profile/preferences.md`.
   - Persona/tone shift -> `.agents/SOUL.md` (< 1,500 chars); Domain workflow rule -> relevant Skill; Refuted inference -> `02_profile/observations.md` (Refuted Archive); Cross-domain AI guardrail only -> compact into `02_profile/preferences.md` (< 1,800 chars).
4. **Enforce size caps**:
   - `AGENTS.md` < 6 KB; `01_index/NOW.md` body < 2,000 chars; `02_profile/preferences.md` body < 1,800 chars; every active Markdown card < 30 KB.
   - Never create duplicate `## YYYY-MM-DD` headings inside `06_logs/journal/YYYY-MM.md`.
5. **Respect Re-add Guard & Outside-Edit Provenance**:
   - Before re-adding a disputed or previously removed preference/profile fact, check `python3 framework/core/vault.py guard check "<text>"`. To permanently suppress a rejected fact, run `python3 framework/core/vault.py forget "<fact>" --reason "..."`.
   - When `context_sync_hook` flags `Owner Manual Edit (High-Precedence Provenance)`, treat those direct editor changes as authoritative owner truth — never silently revert them or resurrect deleted lines unless the user explicitly asks.
6. **Rebuild search index**: Run `python3 framework/core/vault.py reindex` after adding/removing cards or changing frontmatter.
7. **Never store secrets**: Redact keys, tokens, passwords, card numbers, and government IDs.
8. **Report transparently**: Finish with one concise line: `Saved to vault: <paths>`.
