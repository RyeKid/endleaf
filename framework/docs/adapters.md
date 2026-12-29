# Multi-IDE Adapter Guide

`endleaf` keeps one canonical instruction file (`AGENTS.md`), built-in skills (`framework/skills/`), and optional user overrides/custom skills (`skills/`), then projects them into each IDE's native configuration via `framework/core/adapters.py` and `framework/core/hook_runner.py`.

Run this anytime after editing skills or switching machines/OS:

```bash
python3 framework/core/vault.py sync-adapters
```

---

## 1. Antigravity

- **Instructions**: `AGENTS.md` (loaded natively).
- **Skills**: Mirrored to `.agents/skills/` (built-in + `skills/` overrides).
- **Hooks**: `.agents/hooks.json` (`SessionStart`, `PreInvocation`, `Stop`).
- **Execution note**: Antigravity executes hook commands with working directory `.agents/`, so generated commands reference `../framework/core/hook_runner.py`.
- **Transcripts**: Auto-discovered under `~/.gemini/antigravity/brain/` and `~/.gemini/antigravity-cli/brain/`.

## 2. Claude Code

- **Instructions**: `CLAUDE.md` containing `@AGENTS.md` (single source of truth).
- **Skills**: Mirrored to `.claude/skills/`.
- **Hooks**: `.claude/settings.json` (`SessionStart`, `UserPromptSubmit`, `Stop`) returning `hookSpecificOutput.additionalContext`.
- **Transcripts**: Auto-discovered under `~/.claude/projects/` and via `transcript_path` in hook stdin. On `Stop`, `last_assistant_message` is also captured directly from the hook payload for instant ring-buffer updates.

## 3. OpenAI Codex (CLI & App)

- **Instructions**: `AGENTS.md` (loaded natively).
- **Skills**: Mirrored to `.codex/skills/` (built-in + `skills/` overrides).
- **Hooks**: `.codex/hooks.json` (`SessionStart`, `UserPromptSubmit`, `Stop`) returning `hookSpecificOutput.additionalContext`.
- **First-run trust**: Codex requires trusting local repo hooks via `/hooks` (and hooks enabled in `~/.codex/config.toml` under `[features] hooks = true` on older builds).
- **Transcripts**: Auto-discovered under `~/.codex/sessions/**/rollout-*.jsonl` (`response_item` and `event_msg` records).

## 4. WorkBuddy / CodeBuddy

- **Instructions**: `CODEBUDDY.md` containing `@AGENTS.md` (or `WORKBUDDY.md` if initialized with `--workbuddy-dir .workbuddy`).
- **Skills**: Mirrored to `.codebuddy/skills/` (or `.workbuddy/skills/`).
- **Hooks**: `.codebuddy/settings.json` (`SessionStart`, `UserPromptSubmit`, `Stop`) returning `hookSpecificOutput.additionalContext`.
- **Switching config folder**:
  ```bash
  python3 framework/core/vault.py init --ides workbuddy --workbuddy-dir .workbuddy --non-interactive
  ```

## 5. Cursor

- **Instructions**: `AGENTS.md` + `.cursor/rules/endleaf.mdc` (`alwaysApply: true`).
- **Skills**: Mirrored to `.cursor/skills/`.
- **Hooks**: `.cursor/hooks.json` (`version: 1`, `sessionStart`, `beforeSubmitPrompt`, `stop`).
- **Per-turn delta fallback**:
  - `sessionStart` injects Turn-0 context natively via `{"additional_context": "..."}`.
  - Cursor's `beforeSubmitPrompt` hook supports `{"continue": true}` gating rather than direct mid-turn context injection. To preserve cross-session consistency without parallel tabs clobbering each other, `sessionStart` binds each tab to an isolated gitignored file `data/cursor_deltas/<session_id>.md` via `[Cursor Session Delta File]` (defaulting to `data/cursor_deltas/default.md`). `hook_runner.py` writes deltas only to that tab's file, deletes it when no updates exist or on `stop`, prunes stale `.md` files older than 24h, and `.cursor/rules/endleaf.mdc` instructs Cursor to read it whenever present.
- **Verification note**: Antigravity is verified live on a real desktop client; Claude Code, OpenAI Codex, WorkBuddy, Cursor, and Doubao Work are currently verified against their documented hook/skill schemas and CLI bundles in automated tests (`framework/tests/test_endleaf.py`).
- **Transcripts**: Parsed automatically whenever Cursor supplies `transcript_path` in hook payloads, or from directories added to `ides.transcript_dirs` in `agent_os.json`.

## 6. Doubao Work

Doubao Work operates as a local-workspace desktop agent without a native `hooks.json` subprocess pipeline. `endleaf` adapts cleanly using Doubao Work's native capabilities:

- **Workspace mount**: Create a Project in Doubao Work, set execution mode to **Local Computer**, and attach this repository directory.
- **Project Instructions**: Copy-paste `adapters/doubao-work/PROJECT_INSTRUCTIONS.md` into the Project's **Custom Instructions** field. On Turn 1, Doubao Work runs `python3 -X utf8 framework/core/hook_runner.py --ide doubao-work --event session_start --session <task-id>`, which emits clean **plain-text Markdown** (no JSON hook wrapper) containing `.agents/SOUL.md`, `01_index/NOW.md`, onboarding status, provider facts, and recent events.
- **Per-task session ids**: Doubao Work exposes no session id to scripts, so the instructions tell the agent to pick one short id per task (e.g. `dw-20261224-0915`) and pass it as `--session` to every hook call. Without it, all Doubao Work tasks would share one watermark and hide each other's vault updates (calls without `--session` fall back to `doubao-work-default`).
- **Skills (Zero-Install Default)**: All canonical skills are mirrored into `.user_skills/<skill-name>/SKILL.md`, and Doubao Work reads them directly inside your mounted local workspace with **no manual upload or dragging required**.
  - *Optional — register into Doubao Work's global `/` Skills panel*: either ask Doubao in chat (*"Install all skills from `.user_skills/` into my Skills library"*) or run `python3 framework/core/vault.py export-skills` to generate standalone `.zip` bundles under `data/skill_bundles/` for GUI upload (**Plugins · Skills · Partners -> Skills -> + Add**).
- **Scheduled Reflections**: Doubao Work's built-in **Scheduled Tasks** can invoke `python3 -X utf8 framework/core/vault.py propose --days 2` to generate read-only review proposals in `00_inbox/proposed_updates.md`.

---

## First-Run Onboarding Across CLI vs. GUI IDEs

IDE security models prevent passive repository hooks from emitting an unsolicited assistant bubble before the user sends Turn 1. `endleaf` handles both surfaces cleanly:

- **CLI Agents (`claude`, `codex`, `codebuddy`)**: `python3 framework/core/vault.py init --launch auto` passes an opening prompt directly to the CLI so the interactive session starts with the agent immediately presenting Character Select.
- **GUI IDEs & Desktop Agents (Antigravity, Cursor, WorkBuddy, Doubao Work)**: `SessionStart` (or Doubao Work's Turn-1 bootstrap instruction) injects `[FIRST-RUN ONBOARDING ACTIVE]` automatically while `onboarding.status` is `uninitialized` or `pending`. Typing `"hi"` or invoking `/onboarding` launches Character Select immediately (without hijacking urgent concrete tasks). Once marked `completed` or `skipped`, onboarding emits **0 tokens**.
