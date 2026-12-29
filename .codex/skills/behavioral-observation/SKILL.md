---
name: behavioral-observation
description: >-
  Decoupled Bayesian behavioral pattern modeling and Sleep-Time reflection
  protocol backed by 02_profile/observations.md, 06_logs/journal/, and
  framework/core/episode_miner.py. Strictly separates Awake daily chat (zero intrusive
  profiling) from Sleep-Time synthesis with explicit user transparency and veto power.
---

# Behavioral Observation & Sleep-Time Synthesis Protocol

Distinguish **Stated Preferences** (`identity.md` / `preferences.md`) from **Revealed Preferences** (`02_profile/observations.md`) without overfitting, Barnum-effect platitudes, or intrusive mid-chat psycho-analysis.

---

## 1. Strict Mode Separation (Awake vs. Sleep-Time)

| Mode | When Active | Allowed Actions | Forbidden Actions |
| :--- | :--- | :--- | :--- |
| **Awake (Daily Chat)** | Normal Q&A, work sessions, casual chat | Act as a grounded, helpful partner. Optionally append a quiet dated evidence note (or `Low`-confidence seed) to `02_profile/observations.md` if a clear, non-trivial pattern appears. | **NEVER** psycho-analyze the user mid-conversation or bring up unverified `Low`-confidence guesses unprompted. |
| **Sleep-Time (Periodic / On-Demand)** | Weekly/monthly `periodic-review`, or when the user asks for a behavioral review or blind-spot check | Cross-reference `framework/core/episode_miner.py`, `06_logs/journal/`, `02_profile/observations.md`, and enabled provider DBs to present **1–3 high-signal, falsifiable observations** for user review & veto. | **NEVER** auto-promote hypotheses into `identity.md` or `preferences.md` without explicit user approval. |

---

## 2. Bayesian Evidence & Anti-Overfitting Rules

Every entry in `02_profile/observations.md` must satisfy:

1. **Confidence Ladder**:
   - `Low` (`n = 1-2`): Early signal from a single context. Never treat as established fact.
   - `Medium` (`n = 3-5`): Replicated across `>= 2` dates or data sources (e.g., transcripts + provider logs). Ready for Sleep-Time discussion.
   - `High`: Cross-checked AND explicitly confirmed by the user -> eligible to promote to `identity.md` or `preferences.md`.
2. **Mandatory Falsification Condition**: Every hypothesis must state what concrete counter-evidence would downgrade or refute it. Unfalsifiable claims are deleted.
3. **Anti-Barnum Filter**: Reject generic statements that fit almost anyone ("gets tired after long weeks"). Keep only specific trade-offs, triggers, and constraints observed in real sessions.
4. **Active Refutation**: When counter-evidence appears, downgrade or move the hypothesis to the `Refuted Archive` with the counter-example date.
5. **Truth-Layer Isolation**: Never copy unverified hypotheses into `AGENTS.md`, `01_index/NOW.md`, `identity.md`, or `preferences.md`.

---

## 3. Sleep-Time Synthesis Checklist

1. Read `02_profile/observations.md` and the current month's `06_logs/journal/YYYY-MM.md`.
2. Run `python3 framework/core/episode_miner.py --days 7` to mine denoised, PII-redacted user utterances and activity-rhythm telemetry across all local IDE sessions (Antigravity, Claude Code, Codex, WorkBuddy, Cursor).
3. Pay closest attention to **corrections / pushbacks**, **revealed trade-offs**, and **recurring friction points**.
4. Update `02_profile/observations.md` (keep the active pool lean: **<= 10 active hypotheses**).
5. Present at most **1–3 highest-signal findings** with exact dates/evidence and ask the user to **Confirm**, **Keep observing**, or **Veto/Refute**.
6. Run `python3 framework/core/vault.py reindex`.
