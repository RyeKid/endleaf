# endleaf Project Instructions for Doubao Work

Paste the section below into your Doubao Work Project's **Custom Instructions** after mounting this repository as a **Local Computer Workspace**.

---

## Operating Instructions (Copy & Paste)

1. **Workspace Source of Truth**: Read `AGENTS.md` at the workspace root as your standing operating manual.
2. **Task Session Id**: Doubao Work does not expose a session id to scripts. At the start of every new task, pick ONE short unique id (e.g. `dw-20261224-0915`) and reuse it as `--session <task-id>` in every `hook_runner.py` call for that task. This keeps parallel tasks from hiding each other's vault updates.
3. **Session Bootstrap (Turn 1)**: Because Doubao Work has no native `hooks.json` lifecycle pipe, run this once at the start of a new task to load `.agents/SOUL.md`, `01_index/NOW.md`, onboarding state, provider facts, and recent events:
   ```bash
   python -X utf8 framework/core/hook_runner.py --ide doubao-work --event session_start --session <task-id>
   ```
4. **First-Run Onboarding**: If the bootstrap output shows `[FIRST-RUN ONBOARDING ACTIVE]`, follow `.user_skills/onboarding/SKILL.md` (Character Select -> instant voice switch -> lightweight basics).
5. **Cross-Session Sync**: Before answering in a long-running task (or after switching from another IDE/tab), run:
   ```bash
   python -X utf8 framework/core/hook_runner.py --ide doubao-work --event pre_turn --session <task-id>
   ```
   After saving vault updates, run:
   ```bash
   python -X utf8 framework/core/vault.py reindex
   python -X utf8 framework/core/hook_runner.py --ide doubao-work --event stop --session <task-id>
   ```
6. **Skills (Zero-Install Default)**: Read matching workflows directly from `.user_skills/<skill-name>/SKILL.md` (no manual upload needed). *Optional*: to also register them into Doubao Work's global `/` Skills menu, either ask Doubao in chat to install all skills from `.user_skills/`, or run `python -X utf8 framework/core/vault.py export-skills` and upload the generated `.zip` bundles.
