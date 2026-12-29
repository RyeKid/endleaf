#!/usr/bin/env python3
"""Multi-IDE Adapter Layer for endleaf.

Unifies lifecycle hook I/O, instruction entrypoints, and canonical skill syncing
across six IDE / desktop agent ecosystems:
  1. antigravity  -> AGENTS.md, .agents/hooks.json, .agents/skills/
  2. claude-code  -> CLAUDE.md (@AGENTS.md), .claude/settings.json, .claude/skills/
  3. codex        -> AGENTS.md, .codex/hooks.json, .codex/skills/
  4. workbuddy    -> CODEBUDDY.md (@AGENTS.md), .codebuddy/settings.json, .codebuddy/skills/
  5. cursor       -> AGENTS.md + .cursor/rules/endleaf.mdc, .cursor/hooks.json, .cursor/skills/
  6. doubao-work  -> AGENTS.md + adapters/doubao-work/PROJECT_INSTRUCTIONS.md, .user_skills/
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import ROOT, atomic_write_json, atomic_write_text, load_config  # noqa: E402

SUPPORTED_IDES: tuple[str, ...] = (
    "antigravity",
    "claude-code",
    "codex",
    "workbuddy",
    "cursor",
    "doubao-work",
)

CURSOR_DELTA_DIR = "data/cursor_deltas"


def cursor_delta_rel(session_id: str = "") -> str:
    """Return an isolated per-session Cursor delta file path under data/cursor_deltas/."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", (session_id or "").strip())[:48].strip("._")
    return f"{CURSOR_DELTA_DIR}/{safe or 'default'}.md"


def _prune_stale_cursor_deltas(delta_dir: Path, max_age_sec: int = 86400) -> None:
    if not delta_dir.exists():
        return
    cutoff = time.time() - max_age_sec
    for p in delta_dir.glob("*.md"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        except OSError:
            pass


CURSOR_DELTA_REL = cursor_delta_rel()


@dataclass
class HookRequest:
    ide: str
    event: str  # "session_start" | "pre_turn" | "stop"
    session_id: str
    transcript_path: str
    user_prompt: str
    last_assistant_message: str
    initial_num_steps: int
    raw: dict[str, Any]


def normalize_hook_input(ide: str, event: str, payload: dict[str, Any]) -> HookRequest:
    """Translate IDE-specific hook stdin JSON into a canonical HookRequest."""
    p = payload if isinstance(payload, dict) else {}
    session_id = str(
        p.get("_session_override")
        or p.get("conversationId")
        or p.get("conversation_id")
        or p.get("session_id")
        or p.get("sessionId")
        or ""
    ).strip()
    transcript_path = str(
        p.get("transcriptPath")
        or p.get("transcript_path")
        or ""
    ).strip()
    user_prompt = str(
        p.get("lastUserInput")
        or p.get("prompt")
        or p.get("user_prompt")
        or ""
    ).strip()
    last_assistant = str(
        p.get("last_assistant_message")
        or p.get("lastAssistantMessage")
        or ""
    ).strip()
    try:
        init_steps = int(p.get("initialNumSteps") or p.get("step_count") or 0)
    except (TypeError, ValueError):
        init_steps = 0

    return HookRequest(
        ide=ide,
        event=event,
        session_id=session_id,
        transcript_path=transcript_path,
        user_prompt=user_prompt,
        last_assistant_message=last_assistant,
        initial_num_steps=init_steps,
        raw=p,
    )


def format_hook_output(
    ide: str,
    event: str,
    context_text: str | None,
    *,
    root: Path = ROOT,
    session_id: str = "",
) -> dict[str, Any]:
    """Format canonical context text into the exact JSON schema expected by `ide`."""
    if ide == "cursor":
        delta_rel = cursor_delta_rel(session_id)
        delta_path = root / delta_rel
        if event == "session_start":
            if not context_text:
                return {}
            note = (
                f"\n\n[Cursor Session Delta File]: `{delta_rel}` "
                "(isolated per-tab cross-session delta file; read it whenever it exists and is non-empty)."
            )
            return {"additional_context": context_text + note}
        if event == "pre_turn":
            # Cursor's beforeSubmitPrompt officially supports `continue` gating rather
            # than mid-turn context injection; mirror any delta into a per-session file
            # so parallel tabs never overwrite or clear each other's updates.
            try:
                _prune_stale_cursor_deltas(root / CURSOR_DELTA_DIR)
                if context_text:
                    atomic_write_text(delta_path, context_text.strip() + "\n")
                elif delta_path.exists():
                    delta_path.unlink(missing_ok=True)
            except Exception:
                pass
            return {"continue": True}
        if event == "stop":
            try:
                if delta_path.exists():
                    delta_path.unlink(missing_ok=True)
            except Exception:
                pass
            return {}
        return {}

    if event == "stop":
        return {}

    if ide == "doubao-work":
        # Doubao Work has no native hooks.json JSON pipe; when invoked via local
        # terminal tool, return a plain-text wrapper dict consumed by hook_runner.py.
        return {"plainText": context_text or ""}

    if not context_text:
        return {}

    if ide == "antigravity":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": context_text,
                    }
                }
            ]
        }

    # Claude Code, OpenAI Codex, and WorkBuddy share the hookSpecificOutput envelope
    native_event = "SessionStart" if event == "session_start" else "UserPromptSubmit"
    return {
        "hookSpecificOutput": {
            "hookEventName": native_event,
            "additionalContext": context_text,
        }
    }


def _hook_cmd(python_cmd: str, ide: str, event: str, *, relative_prefix: str = "") -> str:
    script = f"{relative_prefix}framework/core/hook_runner.py"
    return f"{python_cmd} -X utf8 {script} --ide {ide} --event {event}"


def resolve_effective_skills(root: Path = ROOT) -> dict[str, tuple[str, Path]]:
    """Resolve active skills by overlaying user `skills/` onto built-in `framework/skills/`.

    Returns `{skill_name: (source_kind, path)}` where `source_kind` is one of:
      - `"builtin"`  : from `framework/skills/<name>`
      - `"override"` : user copy in `skills/<name>` shadowing a built-in skill
      - `"custom"`   : user-only skill in `skills/<name>`
    """
    effective: dict[str, tuple[str, Path]] = {}
    builtin_root = root / "framework" / "skills"
    if builtin_root.exists():
        for skill_dir in sorted(builtin_root.iterdir()):
            if skill_dir.is_dir() and (skill_dir / "SKILL.md").exists():
                effective[skill_dir.name] = ("builtin", skill_dir)

    user_root = root / "skills"
    if user_root.exists():
        for skill_dir in sorted(user_root.iterdir()):
            if skill_dir.is_dir() and (skill_dir / "SKILL.md").exists():
                kind = "override" if skill_dir.name in effective else "custom"
                effective[skill_dir.name] = (kind, skill_dir)
    return dict(sorted(effective.items()))


def list_shadowed_builtin_skills(root: Path = ROOT) -> list[str]:
    """Return sorted built-in skill names currently overridden by user copies in `skills/`."""
    return [name for name, (kind, _) in resolve_effective_skills(root).items() if kind == "override"]


def get_ide_skills_dir(ide: str, root: Path = ROOT, workbuddy_dir: str = ".codebuddy") -> Path:
    """Return the IDE-specific skills mirror directory inside `root`."""
    mapping = {
        "antigravity": root / ".agents" / "skills",
        "claude-code": root / ".claude" / "skills",
        "codex": root / ".codex" / "skills",
        "workbuddy": root / workbuddy_dir / "skills",
        "cursor": root / ".cursor" / "skills",
        "doubao-work": root / ".user_skills",
    }
    if ide not in mapping:
        raise ValueError(f"Unsupported IDE '{ide}'")
    return mapping[ide]


def _skill_tree_digest(skill_dir: Path) -> str:
    """Deterministic SHA-1 digest of all files in a skill directory (ignores __pycache__ / .pyc)."""
    h = hashlib.sha1()
    if not skill_dir.exists():
        return ""
    for p in sorted(skill_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(skill_dir)
        if "__pycache__" in rel.parts or p.suffix in (".pyc", ".pyo"):
            continue
        h.update(rel.as_posix().encode("utf-8"))
        h.update(b"\0")
        try:
            h.update(p.read_bytes())
        except OSError:
            pass
        h.update(b"\0")
    return h.hexdigest()[:16]


def sync_merged_skills(root: Path, dst_skills: Path) -> int:
    """Mirror effective skills (`framework/skills/` + user `skills/` overrides) into `dst_skills`."""
    effective = resolve_effective_skills(root)
    dst_skills.mkdir(parents=True, exist_ok=True)
    synced = 0
    for name, (_, src_dir) in effective.items():
        target_dir = dst_skills / name
        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.copytree(src_dir, target_dir)
        synced += 1

    # Remove stale mirrored skill folders that no longer exist in effective skills
    for existing in sorted(dst_skills.iterdir()):
        if existing.is_dir() and (existing / "SKILL.md").exists() and existing.name not in effective:
            shutil.rmtree(existing)
    return synced


def check_skill_mirrors(root: Path = ROOT) -> list[str]:
    """Compare each enabled IDE's skill mirror against effective skills (`framework/skills/` + `skills/`)."""
    cfg = load_config(root)
    ide_cfg = cfg.get("ides") or {}
    enabled = list(ide_cfg.get("enabled") or SUPPORTED_IDES)
    wb_dir = str(ide_cfg.get("workbuddy_dir") or ".codebuddy")
    effective = resolve_effective_skills(root)
    src_digests = {name: _skill_tree_digest(path) for name, (_, path) in effective.items()}

    warnings: list[str] = []
    for ide in enabled:
        if ide not in SUPPORTED_IDES:
            continue
        dst = get_ide_skills_dir(ide, root=root, workbuddy_dir=wb_dir)
        if not dst.exists():
            warnings.append(
                f"[Skill Mirror Drift] {ide} mirror missing ({dst.relative_to(root).as_posix()}/) — "
                "run `python3 framework/core/vault.py sync-adapters`"
            )
            continue
        drifted: list[str] = []
        for name, expected in src_digests.items():
            cand = dst / name
            if not cand.exists() or _skill_tree_digest(cand) != expected:
                drifted.append(name)
        for existing in sorted(dst.iterdir()):
            if existing.is_dir() and (existing / "SKILL.md").exists() and existing.name not in effective:
                drifted.append(f"-{existing.name}")
        if drifted:
            warnings.append(
                f"[Skill Mirror Drift] {ide} ({dst.relative_to(root).as_posix()}/) out of sync: "
                f"{', '.join(drifted)} — run `python3 framework/core/vault.py sync-adapters`"
            )
    return warnings


def _merge_hooks_into_settings(settings_path: Path, managed_hooks: dict[str, Any]) -> None:
    """Safely update only the `hooks` key in an existing settings.json file."""
    existing: dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    existing["hooks"] = managed_hooks
    atomic_write_json(settings_path, existing)


def _claude_hook_cmd(python_cmd: str, event: str) -> str:
    if os.name == "nt":
        return f"{python_cmd} -X utf8 framework/core/hook_runner.py --ide claude-code --event {event}"
    return f'{python_cmd} -X utf8 "${{CLAUDE_PROJECT_DIR:-.}}/framework/core/hook_runner.py" --ide claude-code --event {event}'


def sync_ide_adapter(
    ide: str,
    root: Path = ROOT,
    *,
    python_cmd: str | None = None,
    workbuddy_dir: str | None = None,
) -> list[str]:
    """Generate/update hooks, instruction shims, and merged skill mirrors for one IDE."""
    if ide not in SUPPORTED_IDES:
        raise ValueError(f"Unsupported IDE '{ide}'. Choose from: {', '.join(SUPPORTED_IDES)}")

    cfg = load_config(root)
    ide_cfg = cfg.get("ides") or {}
    py_cmd = python_cmd or str(ide_cfg.get("python_command") or ("python" if os.name == "nt" else "python3"))
    wb_dir = workbuddy_dir or str(ide_cfg.get("workbuddy_dir") or ".codebuddy")
    written: list[str] = []

    if ide == "antigravity":
        hooks_path = root / ".agents" / "hooks.json"
        payload = {
            "session-context-loader": {
                "enabled": True,
                "SessionStart": [
                    {
                        "type": "command",
                        "command": _hook_cmd(py_cmd, "antigravity", "session_start", relative_prefix="../"),
                        "timeout": 5,
                    }
                ],
            },
            "cross-session-delta-sync": {
                "enabled": True,
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": _hook_cmd(py_cmd, "antigravity", "pre_turn", relative_prefix="../"),
                        "timeout": 5,
                    }
                ],
                "Stop": [
                    {
                        "type": "command",
                        "command": _hook_cmd(py_cmd, "antigravity", "stop", relative_prefix="../"),
                        "timeout": 5,
                    }
                ],
            },
        }
        atomic_write_json(hooks_path, payload)
        written.append(".agents/hooks.json")

        cnt = sync_merged_skills(root, root / ".agents" / "skills")
        written.append(f".agents/skills/ ({cnt} skills)")

    elif ide == "claude-code":
        claude_md = root / "CLAUDE.md"
        atomic_write_text(
            claude_md,
            "@AGENTS.md\n\n"
            "<!-- Generated by endleaf adapter sync. Edit AGENTS.md as the single source of truth. -->\n",
        )
        written.append("CLAUDE.md")

        settings_path = root / ".claude" / "settings.json"
        hooks = {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _claude_hook_cmd(py_cmd, "session_start")}
                    ],
                }
            ],
            "UserPromptSubmit": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _claude_hook_cmd(py_cmd, "pre_turn")}
                    ],
                }
            ],
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _claude_hook_cmd(py_cmd, "stop")}
                    ],
                }
            ],
        }
        _merge_hooks_into_settings(settings_path, hooks)
        written.append(".claude/settings.json")

        cnt = sync_merged_skills(root, root / ".claude" / "skills")
        written.append(f".claude/skills/ ({cnt} skills)")

    elif ide == "codex":
        hooks_path = root / ".codex" / "hooks.json"
        payload = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "startup",
                        "hooks": [
                            {"type": "command", "command": _hook_cmd(py_cmd, "codex", "session_start")}
                        ],
                    }
                ],
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {"type": "command", "command": _hook_cmd(py_cmd, "codex", "pre_turn")}
                        ]
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": _hook_cmd(py_cmd, "codex", "stop")}
                        ]
                    }
                ],
            }
        }
        atomic_write_json(hooks_path, payload)
        written.append(".codex/hooks.json")

        cnt = sync_merged_skills(root, root / ".codex" / "skills")
        written.append(f".codex/skills/ ({cnt} skills)")

    elif ide == "workbuddy":
        md_name = "WORKBUDDY.md" if wb_dir == ".workbuddy" else "CODEBUDDY.md"
        wb_md = root / md_name
        atomic_write_text(
            wb_md,
            "@AGENTS.md\n\n"
            "<!-- Generated by endleaf adapter sync. Edit AGENTS.md as the single source of truth. -->\n",
        )
        written.append(md_name)

        settings_path = root / wb_dir / "settings.json"
        hooks = {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _hook_cmd(py_cmd, "workbuddy", "session_start")}
                    ],
                }
            ],
            "UserPromptSubmit": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _hook_cmd(py_cmd, "workbuddy", "pre_turn")}
                    ],
                }
            ],
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": _hook_cmd(py_cmd, "workbuddy", "stop")}
                    ],
                }
            ],
        }
        _merge_hooks_into_settings(settings_path, hooks)
        written.append(f"{wb_dir}/settings.json")

        cnt = sync_merged_skills(root, root / wb_dir / "skills")
        written.append(f"{wb_dir}/skills/ ({cnt} skills)")

    elif ide == "cursor":
        rule_path = root / ".cursor" / "rules" / "endleaf.mdc"
        rule_text = (
            "---\n"
            "description: Core Personal Agent OS protocol and cross-session delta check for endleaf\n"
            "alwaysApply: true\n"
            "---\n\n"
            "# endleaf Workspace Contract\n\n"
            "1. Follow `AGENTS.md` at the workspace root as the authoritative L0 operating manual.\n"
            "2. Read `.agents/SOUL.md` and `01_index/NOW.md` if session startup context was not injected.\n"
            "3. **Cross-Session Delta Check**: Because Cursor's `beforeSubmitPrompt` hook cannot inject\n"
            "   mid-turn context directly, external changes from other tabs/IDEs are written to this\n"
            f"   tab's isolated file named in `[Cursor Session Delta File]` (under `{CURSOR_DELTA_DIR}/<session_id>.md`,\n"
            f"   defaulting to `{CURSOR_DELTA_REL}`). Whenever that file exists and is non-empty, read it\n"
            "   before replying so parallel tabs never rely on stale memory or overwrite each other.\n"
        )
        atomic_write_text(rule_path, rule_text)
        written.append(".cursor/rules/endleaf.mdc")

        hooks_path = root / ".cursor" / "hooks.json"
        payload = {
            "version": 1,
            "hooks": {
                "sessionStart": [
                    {"type": "command", "command": _hook_cmd(py_cmd, "cursor", "session_start")}
                ],
                "beforeSubmitPrompt": [
                    {"type": "command", "command": _hook_cmd(py_cmd, "cursor", "pre_turn")}
                ],
                "stop": [
                    {"type": "command", "command": _hook_cmd(py_cmd, "cursor", "stop")}
                ],
            },
        }
        atomic_write_json(hooks_path, payload)
        written.append(".cursor/hooks.json")

        cnt = sync_merged_skills(root, root / ".cursor" / "skills")
        written.append(f".cursor/skills/ ({cnt} skills)")

    elif ide == "doubao-work":
        # Doubao Work uses Local Computer Project Workspaces + Project Instructions +
        # `.user_skills/<skill>/SKILL.md` (or GUI ZIP upload), without native hooks.json.
        instr_path = root / "adapters" / "doubao-work" / "PROJECT_INSTRUCTIONS.md"
        instr_text = (
            "# endleaf Project Instructions for Doubao Work\n\n"
            "Paste the section below into your Doubao Work Project's **Custom Instructions** "
            "after mounting this repository as a **Local Computer Workspace**.\n\n"
            "---\n\n"
            "## Operating Instructions (Copy & Paste)\n\n"
            "1. **Workspace Source of Truth**: Read `AGENTS.md` at the workspace root as your standing operating manual.\n"
            "2. **Task Session Id**: Doubao Work does not expose a session id to scripts. At the start of every new task, "
            "pick ONE short unique id (e.g. `dw-20261224-0915`) and reuse it as `--session <task-id>` in every "
            "`hook_runner.py` call for that task. This keeps parallel tasks from hiding each other's vault updates.\n"
            "3. **Session Bootstrap (Turn 1)**: Because Doubao Work has no native `hooks.json` lifecycle pipe, "
            "run this once at the start of a new task to load `.agents/SOUL.md`, `01_index/NOW.md`, "
            "onboarding state, provider facts, and recent events:\n"
            "   ```bash\n"
            f"   {py_cmd} -X utf8 framework/core/hook_runner.py --ide doubao-work --event session_start --session <task-id>\n"
            "   ```\n"
            "4. **First-Run Onboarding**: If the bootstrap output shows `[FIRST-RUN ONBOARDING ACTIVE]`, "
            "follow `.user_skills/onboarding/SKILL.md` (Character Select -> instant voice switch -> lightweight basics).\n"
            "5. **Cross-Session Sync**: Before answering in a long-running task (or after switching from another IDE/tab), run:\n"
            "   ```bash\n"
            f"   {py_cmd} -X utf8 framework/core/hook_runner.py --ide doubao-work --event pre_turn --session <task-id>\n"
            "   ```\n"
            "   After saving vault updates, run:\n"
            "   ```bash\n"
            f"   {py_cmd} -X utf8 framework/core/vault.py reindex\n"
            f"   {py_cmd} -X utf8 framework/core/hook_runner.py --ide doubao-work --event stop --session <task-id>\n"
            "   ```\n"
            "6. **Skills (Zero-Install Default)**: Read matching workflows directly from `.user_skills/<skill-name>/SKILL.md` "
            "(no manual upload needed). *Optional*: to also register them into Doubao Work's global `/` Skills menu, "
            "either ask Doubao in chat to install all skills from `.user_skills/`, or run "
            f"`{py_cmd} -X utf8 framework/core/vault.py export-skills` and upload the generated `.zip` bundles.\n"
        )
        atomic_write_text(instr_path, instr_text)
        written.append("adapters/doubao-work/PROJECT_INSTRUCTIONS.md")

        cnt = sync_merged_skills(root, root / ".user_skills")
        written.append(f".user_skills/ ({cnt} skills)")

    return written


def sync_enabled_adapters(
    ides: list[str] | None = None,
    root: Path = ROOT,
    *,
    python_cmd: str | None = None,
    workbuddy_dir: str | None = None,
) -> dict[str, list[str]]:
    cfg = load_config(root)
    targets = ides or list((cfg.get("ides") or {}).get("enabled") or SUPPORTED_IDES)
    results: dict[str, list[str]] = {}
    for ide in targets:
        if ide in SUPPORTED_IDES:
            results[ide] = sync_ide_adapter(
                ide,
                root=root,
                python_cmd=python_cmd,
                workbuddy_dir=workbuddy_dir,
            )
    return results
