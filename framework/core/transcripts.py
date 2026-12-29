#!/usr/bin/env python3
"""Unified multi-IDE transcript parser for endleaf.

Normalizes session JSONL logs across:
  - Antigravity (`~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`)
  - Claude Code (`~/.claude/projects/<encoded-cwd>/<session>.jsonl`)
  - OpenAI Codex (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`)
  - WorkBuddy / CodeBuddy (`~/.codebuddy/projects/.../*.jsonl` or `transcript_path`)
  - Cursor (`transcript_path` JSONL when provided)

All parsers are read-only, stdlib-only, and tolerant of schema drift.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from _core import ROOT, load_config

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE)>",
    re.DOTALL,
)

READ_TOOL_NAMES = {
    "read_file",
    "view_file",
    "read",
    "readfile",
    "get_file",
    "cat",
}


@dataclass
class TranscriptEvent:
    role: str  # "user" | "assistant" | "system"
    text: str
    epoch: float | None = None
    step_index: int = 0
    read_paths: list[str] = field(default_factory=list)
    attachment_count: int = 0


def parse_iso_epoch(ts_str: str | None) -> float | None:
    if not ts_str:
        return None
    try:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except Exception:
        return None


def _extract_text_blocks(content: Any) -> tuple[str, list[str]]:
    """Extract concatenated text and read-tool file paths from str or Anthropic/OpenAI content lists."""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return "", []

    texts: list[str] = []
    read_paths: list[str] = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").lower()
        if btype in ("text", "input_text", "output_text"):
            t = block.get("text")
            if isinstance(t, str) and t.strip():
                texts.append(t)
        elif btype in ("tool_use", "function_call"):
            tname = str(block.get("name") or "").lower()
            if tname in READ_TOOL_NAMES:
                inp = block.get("input") or block.get("arguments") or {}
                if isinstance(inp, str):
                    try:
                        inp = json.loads(inp)
                    except Exception:
                        inp = {}
                if isinstance(inp, dict):
                    raw_p = (
                        inp.get("file_path")
                        or inp.get("Path")
                        or inp.get("AbsolutePath")
                        or inp.get("path")
                        or ""
                    )
                    if raw_p:
                        read_paths.append(str(raw_p))
    return "\n".join(texts).strip(), read_paths


def _strip_antigravity_user_wrappers(raw: str) -> str:
    if not raw:
        return ""
    m = USER_REQ_RE.search(raw)
    if m:
        return m.group(1).strip()
    return META_BLOCK_RE.sub("", raw).strip()


def _parse_single_record(obj: dict[str, Any], idx: int) -> TranscriptEvent | None:
    rtype = str(obj.get("type") or "")
    ep = parse_iso_epoch(
        obj.get("created_at") or obj.get("timestamp") or obj.get("ts")
    )
    step_idx = int(obj.get("step_index", idx))

    # 1. Antigravity format
    if rtype in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
        raw_content = str(obj.get("content") or "")
        read_paths: list[str] = []
        for tc in obj.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            if str(tc.get("name") or "").lower() in READ_TOOL_NAMES:
                args = tc.get("args") or tc.get("input") or {}
                if isinstance(args, dict):
                    raw_p = args.get("Path") or args.get("AbsolutePath") or args.get("file_path") or args.get("path") or ""
                    if raw_p:
                        read_paths.append(str(raw_p))
        if rtype == "USER_INPUT":
            media = obj.get("media")
            att_cnt = len(media) if isinstance(media, list) else 0
            return TranscriptEvent(
                role="user",
                text=_strip_antigravity_user_wrappers(raw_content),
                epoch=ep,
                step_index=step_idx,
                read_paths=read_paths,
                attachment_count=att_cnt,
            )
        if rtype == "PLANNER_RESPONSE":
            return TranscriptEvent(
                role="assistant",
                text=raw_content.strip(),
                epoch=ep,
                step_index=step_idx,
                read_paths=read_paths,
            )
        return TranscriptEvent(
            role="system",
            text=raw_content.strip(),
            epoch=ep,
            step_index=step_idx,
        )

    # 2. Claude Code & WorkBuddy JSONL format
    if rtype in ("user", "assistant", "system"):
        msg = obj.get("message")
        if isinstance(msg, dict):
            text, reads = _extract_text_blocks(msg.get("content"))
            return TranscriptEvent(
                role=rtype,
                text=_strip_antigravity_user_wrappers(text) if rtype == "user" else text,
                epoch=ep,
                step_index=step_idx,
                read_paths=reads,
            )
        text, reads = _extract_text_blocks(obj.get("content") or obj.get("text") or "")
        return TranscriptEvent(
            role=rtype,
            text=_strip_antigravity_user_wrappers(text) if rtype == "user" else text,
            epoch=ep,
            step_index=step_idx,
            read_paths=reads,
        )

    # 3. OpenAI Codex rollout JSONL format
    if rtype == "response_item":
        payload = obj.get("payload") or {}
        if not isinstance(payload, dict):
            return None
        ptype = str(payload.get("type") or "")
        if ptype in ("function_call", "custom_tool_call"):
            tname = str(payload.get("name") or "").lower()
            if tname in READ_TOOL_NAMES:
                raw_args = payload.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args = {}
                raw_p = (
                    args.get("file_path") or args.get("path") or args.get("Path") or ""
                    if isinstance(args, dict)
                    else ""
                )
                if raw_p:
                    return TranscriptEvent(
                        role="assistant",
                        text="",
                        epoch=ep,
                        step_index=step_idx,
                        read_paths=[str(raw_p)],
                    )
            return None
        role = str(payload.get("role") or "").lower()
        if role in ("user", "assistant", "system"):
            text, reads = _extract_text_blocks(payload.get("content"))
            return TranscriptEvent(
                role=role,
                text=_strip_antigravity_user_wrappers(text) if role == "user" else text,
                epoch=ep,
                step_index=step_idx,
                read_paths=reads,
            )
        return None

    if rtype == "event_msg":
        payload = obj.get("payload") or {}
        if not isinstance(payload, dict):
            return None
        ev_type = str(payload.get("type") or payload.get("event") or "").lower()
        if ev_type == "user_message":
            msg_txt = str(payload.get("message") or payload.get("text") or "").strip()
            if msg_txt:
                return TranscriptEvent(role="user", text=msg_txt, epoch=ep, step_index=step_idx)
        elif ev_type == "agent_message":
            msg_txt = str(payload.get("message") or payload.get("text") or "").strip()
            if msg_txt:
                return TranscriptEvent(role="assistant", text=msg_txt, epoch=ep, step_index=step_idx)
        return None

    # 4. Generic chat JSONL fallback (`{"role": "user"|"assistant", "content": "..."}`)
    role = str(obj.get("role") or "").lower()
    if role in ("user", "assistant", "system"):
        text, reads = _extract_text_blocks(obj.get("content") or obj.get("text") or "")
        return TranscriptEvent(
            role=role,
            text=_strip_antigravity_user_wrappers(text) if role == "user" else text,
            epoch=ep,
            step_index=step_idx,
            read_paths=reads,
        )
    return None


def parse_transcript_file(path: Path) -> list[TranscriptEvent]:
    """Parse any supported IDE JSONL transcript into normalized TranscriptEvents."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    events: list[TranscriptEvent] = []
    for idx, raw in enumerate(lines):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ev = _parse_single_record(obj, idx)
        if ev is not None:
            events.append(ev)
    return events


def discover_transcript_files(
    root: Path = ROOT,
    extra_dirs: list[Path] | None = None,
) -> list[tuple[str, Path]]:
    """Discover local transcript JSONL files across all configured/detected IDEs.

    Returns list of `(ide_label, path)` deduplicated by resolved path.
    """
    home = Path.home()
    cfg = load_config(root)
    custom_dirs = [Path(d).expanduser() for d in ((cfg.get("ides") or {}).get("transcript_dirs") or [])]
    if extra_dirs:
        custom_dirs.extend(extra_dirs)

    candidates: list[tuple[str, Path]] = []

    # Antigravity (IDE & CLI)
    for label, base in (
        ("antigravity", home / ".gemini" / "antigravity" / "brain"),
        ("antigravity-cli", home / ".gemini" / "antigravity-cli" / "brain"),
    ):
        if base.exists():
            for p in base.glob("*/.system_generated/logs/transcript.jsonl"):
                candidates.append((label, p))

    # Claude Code
    claude_projects = home / ".claude" / "projects"
    if claude_projects.exists():
        for p in claude_projects.rglob("*.jsonl"):
            candidates.append(("claude-code", p))

    # OpenAI Codex
    codex_sessions = home / ".codex" / "sessions"
    if codex_sessions.exists():
        for p in codex_sessions.rglob("*.jsonl"):
            candidates.append(("codex", p))

    # WorkBuddy / CodeBuddy
    for label, base in (
        ("workbuddy", home / ".codebuddy" / "projects"),
        ("workbuddy", home / ".workbuddy" / "projects"),
    ):
        if base.exists():
            for p in base.rglob("*.jsonl"):
                candidates.append((label, p))

    # User-configured extra transcript directories (Cursor / custom)
    for d in custom_dirs:
        if d.exists():
            for p in d.rglob("*.jsonl"):
                candidates.append(("custom", p))

    seen: set[str] = set()
    unique: list[tuple[str, Path]] = []
    for label, p in candidates:
        key = str(p.resolve()).lower()
        if key not in seen:
            seen.add(key)
            unique.append((label, p))
    return unique


def resolve_transcript_for_session(session_id: str, explicit_path: str = "") -> Path | None:
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.exists():
            return p
    if not session_id:
        return None
    home = Path.home()
    # Direct Antigravity fast lookup
    for base in (home / ".gemini" / "antigravity" / "brain", home / ".gemini" / "antigravity-cli" / "brain"):
        cand = base / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.exists():
            return cand
    # Claude Code / WorkBuddy direct filename match
    for base in (home / ".claude" / "projects", home / ".codebuddy" / "projects", home / ".workbuddy" / "projects"):
        if base.exists():
            for p in base.rglob(f"{session_id}.jsonl"):
                return p
    return None
