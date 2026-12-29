# endleaf

**A zero-dependency, IDE-native Local Personal Agent OS framework.**

Turn your everyday AI IDE or desktop agent (**Antigravity**, **Claude Code**, **OpenAI Codex**, **WorkBuddy / CodeBuddy**, **Cursor**, or **Doubao Work**) into a durable, local-first personal agent — with **plain Markdown as the single source of truth**, **SQLite FTS5** as a disposable search cache, **cross-session delta sync**, **append-only event sourcing**, and **proposal-only sleep-time reflection**.

- **Zero third-party dependencies**: Pure Python 3.10+ standard library. No Docker, no vector database daemon, no extra LLM API keys.
- **Safe one-command upgrades**: Framework code lives cleanly inside `framework/`, separate from your personal vault (`01_index/`–`07_archive/`, `skills/`, `plugins/`). Upgrade anytime with `python3 framework/core/vault.py upgrade` — and undo with `git revert HEAD`.
- **Native to 6 AI IDEs & Desktop Agents**: Effective skills (`framework/skills/` + your `skills/` overrides) and `AGENTS.md` sync cleanly into Antigravity, Claude Code, Codex, WorkBuddy, Cursor, and Doubao Work.
- **Built to stay clean for years**: Automated L0/L2 size caps, broken-link checks, stale-fact decay (`valid_as_of`), single-way `doctor --ratchet` baseline enforcement, and Git `pre-commit` regression gates.
- **Memory guards that respect user intent**: Built-in **Re-add Guard** (`vault.py forget` / `guard`) stops silent resurrection of deleted or rejected facts, and **Outside-Edit Provenance** protects manual editor changes across turns.
- **Cross-session continuity without context bloat**: Push-core / Pull-L2 delta sync prevents stale rules across simultaneous tabs or across IDEs without blowing up your token budget or prefix cache.
- **Gamified Persona-First Onboarding**: Pick from 5 starter companions (`Sloane`, `Arthur`, `Wren`, `Juno`, `Cole`) — or remix/create your own and rename freely — with an instant live voice switch during setup and zero-token silence once done.
- **Human-in-the-loop governance**: Automated reflections write proposals to `00_inbox/proposed_updates.md` and never silently mutate your profile or auto-commit.

---

## Why `endleaf`?

Most open-source personal agent repos fall into one of two traps:
1. **Static prompt folders** — a few Markdown files with no engineering lifecycle. Within two weeks, files bloat past truncation limits, parallel chat tabs drift out of sync, and rules contradict each other.
2. **Heavy standalone servers** — Docker stacks, vector DBs, and custom model routers that duplicate your AI IDE subscription and isolate your personal context from where you actually work.

`endleaf` takes a third path: **keep your AI IDE as the runtime, and attach a deterministic, stdlib-only local memory & governance kernel to it.**

**Complementary to multi-agent control planes (like Orca):** `endleaf` does not rebuild desktop orchestration, git worktrees, or remote terminal relays. Because tools like [Orca](https://github.com/stablyai/orca) preserve repo-level `AGENTS.md`, `.agents/`, `.claude/`, and `.codex/` configs untouched, `endleaf` runs standalone in any single IDE **and** drops cleanly into Orca-managed workspaces as the portable memory and governance layer.

---

## Architecture

```mermaid
flowchart LR
    IDE["AI IDE / Desktop Agent Runtime<br/>Antigravity | Claude Code | Codex | WorkBuddy | Cursor | Doubao Work"]
    HR["framework/core/hook_runner.py<br/>Unified Stdin/Stdout Adapter"]
    SS["framework/core/session_start.py<br/>Turn-0 Context Bootstrap"]
    CS["framework/core/context_sync_hook.py<br/>Cross-Session Push/Pull Delta + Ring"]
    V["framework/core/vault.py<br/>Init | Recall | Doctor | Upgrade"]
    EB["framework/core/event_bus.py<br/>Append-Only Redacted Event Stream"]
    EM["framework/core/episode_miner.py<br/>5-Stage Multi-IDE Transcript Miner"]
    MD["Your Vault (Git-Tracked, Untouched on Upgrade)<br/>AGENTS.md §1 | SOUL.md | 01_index..06_logs | skills/ | plugins/"]
    FW["Upgradeable Framework<br/>framework/ (core, skills, templates, docs)"]
    DB["Disposable Local State (Git-Ignored)<br/>vault_index.db | watermarks | ring | events.jsonl"]
    PL["plugins/<br/>Optional Domain SQLite Providers"]

    IDE <--> HR
    HR --> SS
    HR --> CS
    SS --> MD
    SS --> EB
    SS --> PL
    CS --> MD
    CS --> DB
    V <--> MD
    V <--> DB
    V --> EM
    V --> FW
    EM -.read-only.-> IDE
```

See [framework/docs/architecture.md](framework/docs/architecture.md) for the full technical design, [framework/docs/upgrading.md](framework/docs/upgrading.md) for upgrade mechanics, and [framework/docs/scheduling.md](framework/docs/scheduling.md) for automated nightly proposals & event rotation.

---

## Character Select Preview

<!-- Replace the code block below with a recorded terminal/IDE demo GIF (`assets/onboarding.gif`) once ready. -->

```text
Starter Companions (all names are placeholders — rename freely or remix two):

  1. Sloane  — Reads your deck at midnight and flags the one slide that sinks the room.
               "Hold on — there's a hidden cost you haven't priced yet."
  2. Arthur  — Quietly three steps ahead; turns a tangled week into a clean sequence.
               "Cleanest order: knock out A today, park B until Friday, watch C."
  3. Wren    — Late-night diner booth energy; reads the room before reaching for a whiteboard.
               "That sounds draining. Want to talk it out, or leave it until tomorrow?"
  4. Juno    — Asks the one question that flips the whole board upside down.
               "What assumption makes you sure A and B are the only two moves?"
  5. Cole    — All signal, zero ceremony. Executes cleanly, speaks only when it matters.
               "Done. Three files updated, tests green. One edge case to confirm: X."
  6. Custom / Remix — Build from scratch or blend two companions.
```

Non-English greetings work out of the box: your companion adapts the intros, voice lines, and resulting `.agents/SOUL.md` to match your language.

---

## Supported IDEs & Desktop Agents (v0.1)

| IDE / Agent | Entry Instructions | Skills Directory | Lifecycle Hooks Config | `SessionStart` Context | Per-Turn Cross-Session Delta | `Stop` Watermark & Ring | Verification |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Antigravity** | `AGENTS.md` | `.agents/skills/` *(synced)* | `.agents/hooks.json` | Native (`injectSteps`) | Native (`PreInvocation`) | Native (`Stop`) | Real client verified |
| **Claude Code** | `CLAUDE.md` (`@AGENTS.md`) | `.claude/skills/` *(synced)* | `.claude/settings.json` | Native (`additionalContext`) | Native (`UserPromptSubmit`) | Native (`Stop` + payload) | Schema & harness tested |
| **OpenAI Codex** | `AGENTS.md` | `.codex/skills/` *(synced)* | `.codex/hooks.json` | Native (`additionalContext`) | Native (`UserPromptSubmit`) | Native (`Stop` + payload) | Schema & harness tested |
| **WorkBuddy / CodeBuddy** | `CODEBUDDY.md` (`@AGENTS.md`) | `.codebuddy/skills/` *(synced)* | `.codebuddy/settings.json` | Native (`additionalContext`) | Native (`UserPromptSubmit`) | Native (`Stop` + payload) | Schema & harness tested |
| **Cursor** | `AGENTS.md` + `.cursor/rules/endleaf.mdc` | `.cursor/skills/` *(synced)* | `.cursor/hooks.json` | Native (`additional_context`) | Per-session file (`data/cursor_deltas/<session>.md`) | Native (`stop`) | Schema & harness tested |
| **Doubao Work** | `AGENTS.md` + `adapters/doubao-work/PROJECT_INSTRUCTIONS.md` | `.user_skills/` *(workspace-direct; optional `.zip` export)* | *(No native hooks.json)* | CLI via Project Instructions (plain text) | CLI via Project Instructions | CLI (`--event stop`) | CLI & bundle tested |

> **Verification honesty note:** Antigravity is verified live on a real desktop client; the other 5 adapters are verified against their documented hook/skill schemas and CLI bundles via automated tests (PRs with real-client feedback are welcome!).
>
> `framework/skills/` holds built-in skills; `skills/` holds your custom skills and copy-to-override customizations (same name always wins). Run `python3 framework/core/vault.py sync-adapters` whenever you add or edit a skill. See [framework/docs/adapters.md](framework/docs/adapters.md) for setup notes on every client.

---

## 60-Second Quickstart & Companion Awakening

**Requirements:** Python 3.10+ (standard library only; SQLite FTS5 is bundled with Python) and Git.

> [!IMPORTANT]
> Your vault will contain personal data. Create it as a **private** repository: on GitHub click **Use this template -> Create a new repository -> Private** (never a public fork). `init` warns you if any git remote is configured, and the pre-commit gate blocks staged secrets.

```bash
# 1. Create a PRIVATE repo from this template, then clone it
git clone https://github.com/<you>/<your-private-vault>.git my-agent-vault
cd my-agent-vault

# 2. Initialize local config, IDE adapters, FTS5 search index, and Git pre-commit gate
# Add `--launch auto` to immediately start your onboarding chat in Claude Code / Codex CLI!
python3 framework/core/vault.py init --launch auto
```

> [!NOTE]
> **Windows users: running `init` is required** (use `python framework/core/vault.py init`). The committed hook configs call `python3`, which on many Windows machines is only a Microsoft Store alias stub; `init` rewrites every hook with an interpreter that actually works, and `vault.py doctor` flags any hook interpreter that fails to run Python 3. Re-running `init` is safe: existing `agent_os.json` customizations are preserved.

### How Onboarding Works
- **CLI agents (`claude`, `codex`, `codebuddy`)**: Running `vault.py init --launch auto` (or confirming the launch prompt at the end of `init`) starts your first session automatically so your assistant speaks first.
- **GUI IDEs & Desktop Agents (Antigravity, Cursor, WorkBuddy, Doubao Work)**: Because IDE hooks cannot push an unsolicited chat bubble before Turn 1, `SessionStart` (or Doubao Work's Turn-1 bootstrap command) pre-arms onboarding automatically — open the workspace and say `"hi"` (or run `/onboarding`) to enter **Character Select**.
- **Character Select (`framework/templates/souls/`)**: Pick one of 5 starter companions (`Sloane`, `Arthur`, `Wren`, `Juno`, `Cole`) — or blend/create your own — and rename them to anything you like. Your companion writes `.agents/SOUL.md` immediately and switches into that voice on the very next turn. Once completed (or skipped), onboarding injects **0 tokens** forever. If you simply ignore it, the full roster is shown for at most 5 sessions / 7 days and then shrinks to a one-line, low-priority hint.

```bash
# Inspect or switch starter personas anytime from CLI
python3 framework/core/vault.py soul list
python3 framework/core/vault.py soul apply wren --name "Sam"
```

---

## Daily CLI Commands

```bash
# Check installed framework version or safely upgrade (default upstream: RyeKid/endleaf; supports local archives via --from)
python3 framework/core/vault.py version
python3 framework/core/vault.py upgrade --dry-run
python3 framework/core/vault.py upgrade --from ~/Downloads/endleaf-0.2.0.tar.gz --dry-run

# Inspect effective skills or copy a built-in skill to skills/ before customizing
python3 framework/core/vault.py skill list
python3 framework/core/vault.py skill override memory-capture

# Rebuild 01_index/DIRECTORY.md and the SQLite FTS5 BM25 search index
python3 framework/core/vault.py reindex

# Fast BM25 search across English & CJK terms, aliases, and tags
python3 framework/core/vault.py recall "roadmap" --limit 10
python3 framework/core/vault.py recall "decision" --tag decisions --archive

# Run vault hygiene audit (budgets, frontmatter, broken links, skill mirror drift, hook health, providers)
python3 framework/core/vault.py doctor

# Generate a read-only sleep-time proposal in 00_inbox/proposed_updates.md
python3 framework/core/vault.py propose --days 7

# Mine denoised cross-IDE user utterances for behavioral reflection (0 tokens)
python3 framework/core/episode_miner.py --days 7 --budget 8000

# Append or inspect structured cross-session events (and rotate logs older than 60d)
python3 framework/core/event_bus.py emit --source cli --domain project --type milestone --summary "Shipped v0.1"
python3 framework/core/event_bus.py tail --limit 10
python3 framework/core/vault.py archive-events --keep-days 60

# Propagate updated skills (built-in + overrides) & hooks to all enabled IDEs
python3 framework/core/vault.py sync-adapters

# Scan tracked files for leaked secrets / IDs / card numbers (also runs on every commit via pre-commit)
python3 framework/core/vault.py scan-secrets

# Optional: package effective skills as .zip bundles for a GUI client's global Skills menu
python3 framework/core/vault.py export-skills

# Run full AST gate + unit tests + integration tests + doctor
python3 framework/core/vault.py selftest
```

---

## Extending with Domain Providers (`plugins/`)

`endleaf` ships with zero vertical bloat — no hardcoded finance, stock, health, or region-specific integrations. To connect your own local SQLite database (habit tracker, reading list, expense ledger, health log) into `session_start`, cross-session write detection, `doctor`, and `backup`, place a Python module under `plugins/` (untouched by upgrades) and register it in `agent_os.json`.

See [framework/examples/example_habits_provider.py](framework/examples/example_habits_provider.py) and [framework/docs/plugins.md](framework/docs/plugins.md).

---

## Repository Layout

```text
endleaf/
├── framework/                 # Upgradeable framework (replaced cleanly by `vault.py upgrade`)
│   ├── VERSION                # Current framework version (0.1.0)
│   ├── core/                  # Stdlib engines (_core, adapters, hook_runner, session_start, context_sync_hook,
│   │                          #   transcripts, episode_miner, event_bus, providers, migrations, upgrade, vault)
│   ├── skills/                # Built-in skills (onboarding, memory-capture, inbox-triage, periodic-review, behavioral-observation)
│   ├── templates/souls/       # 5 starter companion presets (sloane, arthur, wren, juno, cole)
│   ├── examples/              # Reference SQLite provider plugin
│   ├── docs/                  # Architecture, adapter, plugin, and upgrade guides
│   └── tests/                 # Stdlib unittest suite (CI on Linux, macOS, Windows)
├── skills/                    # Your custom skills & copy-to-override customizations (never overwritten)
├── plugins/                   # Your custom SQLite provider plugins (never overwritten)
├── AGENTS.md                  # Section 1 = your snapshot; Sections 2–5 = marker-fenced framework contract
├── agent_os.example.json      # Annotated config reference (documentation only; never read at runtime)
├── .agents/SOUL.md            # Your chosen companion persona (< 1,500 chars, untouched on upgrade)
├── 00_inbox/                  # Raw drops & sleep-time proposals
├── 01_index/                  # L1 indexes (NOW.md, ENTITIES.md, DIRECTORY.md)
├── 02_profile/                # L2 identity, preferences, lifestyle, goals, observations
├── 03_areas/                  # L2 ongoing life/work domains
├── 04_entities/               # L2 people & assets
├── 05_projects/               # L2 time-bounded initiatives
├── 06_logs/                   # L3 append-only decisions & monthly journals
└── 07_archive/                # Cold archive (excluded from recall unless --archive)
```

---

## Security & Privacy Model

- **Private by default**: Create your vault with **Use this template -> Private**. `init` prints a warning listing every configured git remote so you can confirm none is public.
- **Local-first & Git-private**: Sensitive runtime artifacts (`agent_os.json`, `data/*.db`, `data/events.jsonl`, `data/recent_turns_ring.json`, `data/session_watermarks.json`, `data/memory_guard.json`, `data/cursor_deltas/`, `data/onboarding_nudges.json`) are `.gitignore`d by default.
- **Pre-commit secret gate**: `init` installs `.git/hooks/pre-commit`, which runs `python3 framework/core/vault.py scan-secrets --staged` (blocks staged API keys, bot tokens, passwords, card numbers, SSNs/national IDs — findings are masked, never printed in full) before a quick selftest. Run `python3 framework/core/vault.py scan-secrets` anytime for a full scan.
- **No CI on personal vaults**: The bundled GitHub Actions workflow runs only on the upstream template repository (or when `ENDLEAF_UPSTREAM_CI=true` is set), so repositories created from the template never process private notes in Actions.
- **Automatic redaction**: `framework/core/_core.py` scrubs common API keys, bot tokens, passwords, card numbers, SSNs/national IDs, and phone numbers before writing to `events.jsonl`, `recent_turns_ring.json`, or `episode_miner.py` output.
- **Workspace-scoped mining**: `episode_miner.py` only includes transcripts that reference the full workspace path (or a per-project log dir encoding it exactly) — a matching folder name alone is never enough.
- **Proposal-only automation**: Background or periodic jobs never silently mutate truth cards or auto-commit.
- **Hooks execute local code**: Opening this workspace in a supported IDE runs `framework/core/hook_runner.py`. Review hook configs before trusting a vault you did not create yourself.

## Community & Governance

- [CHANGELOG.md](CHANGELOG.md) — Release history (Semantic Versioning)
- [CONTRIBUTING.md](CONTRIBUTING.md) — Contributor workflow & zero-dependency guidelines
- [SECURITY.md](SECURITY.md) — Trust model & vulnerability reporting

## License

[MIT](LICENSE)
