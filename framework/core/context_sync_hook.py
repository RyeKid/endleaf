#!/usr/bin/env python3
"""IDE-Agnostic Cross-Session Delta Context Sync Engine for endleaf.

Prevents multi-window memory drift across simultaneous IDE conversations without
bloating prompts or breaking LLM prefix caches:
  - Maintains per-session watermarks (`data/session_watermarks.json`, gitignored):
    SHA-1 hashes of core Markdown & Skill files, read-immune WAL-aware SQLite write
    signatures for registered providers, and the line cursor of `data/events.jsonl`.
  - Push vs. Pull Split:
    * Core behavioral contracts (`.agents/SOUL.md`, `01_index/NOW.md`,
      `02_profile/preferences.md`): inlined directly (Push) whenever externally edited.
    * Domain L2 cards & Skills: listed by relative path (Pull) so the agent re-reads
      only when relevant to the current turn.
  - Legacy / Mid-Session Audit: scans any supported IDE transcript JSONL for prior
    file reads whose on-disk mtime is newer than the read timestamp.
  - Anti-Self-Echo & Mid-Turn Guards: `pre_turn` sets `in_turn=True`; `stop` advances
    the session watermark and clears `in_turn=False` so a session never echoes its own writes.
  - Cross-IDE Bounded Ring Buffer (`data/recent_turns_ring.json`): stores compact recent
    turns across IDEs with per-conversation anti-monopoly caps and automatic PII redaction.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    ROOT,
    atomic_write_json,
    configure_stdio_utf8,
    file_lock,
    get_timezone,
    get_user_name,
    load_config,
    now_local,
    redact_text,
)
import event_bus  # noqa: E402
import memory_guard  # noqa: E402
import providers  # noqa: E402
from transcripts import parse_transcript_file, resolve_transcript_for_session  # noqa: E402

configure_stdio_utf8()

WATERMARKS_FILE = ROOT / "data" / "session_watermarks.json"
EVENTS_FILE = ROOT / "data" / "events.jsonl"
RING_FILE = ROOT / "data" / "recent_turns_ring.json"
MAX_TRACKED_CONVERSATIONS = 60
RING_USER_MAX_CHARS = 100
RING_ASSISTANT_MAX_CHARS = 120
SYNC_VER = 2

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_TRIVIAL_ACK_RE = re.compile(
    r"^(?:ok|okay|yes|yep|yeah|no|nope|sure|thanks|thx|got it|continue|done|good night|morning|"
    r"好|好的|行|嗯|收到|继续|可以|没问题|是的|对|谢谢)[!！。.~～?？\s]*$",
    re.IGNORECASE,
)
_RING_SKIP_SIGS = (
    "[Isolated Worker Mandate",
    "[Scheduled Review]",
    "[Sleep-Time Synthesis]",
)


def _core_push_caps(root: Path = ROOT) -> dict[str, int]:
    cfg = load_config(root)
    files = (cfg.get("sync") or {}).get("core_push_files") or [
        ".agents/SOUL.md",
        "01_index/NOW.md",
        "02_profile/preferences.md",
    ]
    return {str(f): 2200 for f in files}


def _core_required(root: Path = ROOT) -> tuple[str, ...]:
    cfg = load_config(root)
    files = (cfg.get("sync") or {}).get("core_required_files") or [
        ".agents/SOUL.md",
        "01_index/NOW.md",
    ]
    return tuple(str(f) for f in files)


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return "\n".join(lines[idx + 1 :]).strip()
    return text.strip()


def _read_core_inline_body(rel: str, root: Path = ROOT) -> str:
    p = root / rel
    if not p.exists():
        return ""
    body = _strip_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
    cap = _core_push_caps(root).get(rel, 2200)
    if len(body) > cap:
        body = body[:cap] + f"\n...(truncated; read `{rel}` directly)"
    return body


def _sha1_file(path: Path) -> str:
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()[:12]
    except Exception:
        return ""


def _db_sig(db_path: Path) -> str:
    """Read-immune, WAL-aware write signature for SQLite databases."""
    if not db_path.exists():
        return "missing"
    try:
        st = db_path.stat()
        with db_path.open("rb") as fh:
            hdr = fh.read(32)
        change_cnt = int.from_bytes(hdr[24:28], "big") if len(hdr) >= 28 else 0
    except Exception:
        return "err"

    wal = Path(str(db_path) + "-wal")
    wal_sig = "0"
    if wal.exists():
        try:
            wst = wal.stat()
            if wst.st_size > 0:
                wal_sig = f"{wst.st_size}:{hashlib.sha1(wal.read_bytes()).hexdigest()[:12]}"
        except Exception:
            wal_sig = "werr"
    return f"{change_cnt}:{st.st_size}|{wal_sig}"


def _hash_with_cache(path: Path, rel: str, prev_stats: dict[str, Any]) -> tuple[str, list[Any]] | None:
    """Return `(sha1_12, [mtime_ns, size, sha1_12])`, skipping file read when stat matches."""
    try:
        st = path.stat()
    except OSError:
        return None
    cached = prev_stats.get(rel)
    if (
        isinstance(cached, list)
        and len(cached) == 3
        and cached[0] == st.st_mtime_ns
        and cached[1] == st.st_size
        and isinstance(cached[2], str)
        and cached[2]
    ):
        return cached[2], cached
    h = _sha1_file(path)
    if not h:
        return None
    return h, [st.st_mtime_ns, st.st_size, h]


def collect_watched_snapshot(
    root: Path = ROOT,
    events_file: Path = EVENTS_FILE,
    prev_file_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture stat-cached content hashes of key vault/skill files, provider DB sigs, and byte offset."""
    prev_stats = prev_file_stats if isinstance(prev_file_stats, dict) else {}
    file_hashes: dict[str, str] = {}
    file_stats: dict[str, list[Any]] = {}
    candidates: list[Path] = []

    for rel in ("AGENTS.md", ".agents/SOUL.md", "01_index/NOW.md", "01_index/ENTITIES.md", "06_logs/decisions.md"):
        p = root / rel
        if p.exists():
            candidates.append(p)

    for folder in ("02_profile", "03_areas", "04_entities", "05_projects"):
        base = root / folder
        if base.exists():
            candidates.extend(sorted(base.rglob("*.md")))

    cur_j = root / "06_logs" / "journal" / f"{now_local(root).date().strftime('%Y-%m')}.md"
    if cur_j.exists():
        candidates.append(cur_j)

    for skills_root in (
        root / "framework" / "skills",
        root / "skills",
        root / ".agents" / "skills",
    ):
        if skills_root.exists():
            candidates.extend(sorted(skills_root.glob("*/SKILL.md")))

    for p in candidates:
        rel = p.relative_to(root).as_posix()
        res = _hash_with_cache(p, rel, prev_stats)
        if res is not None:
            file_hashes[rel], file_stats[rel] = res

    db_sigs: dict[str, str] = {}
    for label, rel_db in providers.get_all_watched_dbs(root).items():
        db_sigs[label] = _db_sig(root / rel_db)

    ev_offset = 0
    if events_file.exists():
        try:
            ev_offset = events_file.stat().st_size
        except OSError:
            ev_offset = 0

    return {
        "sync_ver": SYNC_VER,
        "updated_epoch": round(time.time(), 2),
        "updated_iso": now_local(root).isoformat(timespec="seconds"),
        "file_hashes": file_hashes,
        "file_stats": file_stats,
        "db_sigs": db_sigs,
        "events_byte_offset": ev_offset,
    }


def _load_watermarks(wm_file: Path = WATERMARKS_FILE) -> dict[str, Any]:
    if not wm_file.exists():
        return {}
    try:
        data = json.loads(wm_file.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_watermarks(data: dict[str, Any], wm_file: Path = WATERMARKS_FILE) -> None:
    if len(data) > MAX_TRACKED_CONVERSATIONS:
        ordered = sorted(
            data.items(),
            key=lambda kv: float((kv[1] or {}).get("updated_epoch") or 0.0),
            reverse=True,
        )
        data = dict(ordered[:MAX_TRACKED_CONVERSATIONS])
    try:
        with file_lock(wm_file.parent / f".{wm_file.name}.lock"):
            atomic_write_json(wm_file, data)
    except Exception:
        pass


def record_baseline(
    session_id: str,
    root: Path = ROOT,
    wm_file: Path = WATERMARKS_FILE,
    events_file: Path = EVENTS_FILE,
    in_turn: bool = False,
    last_input_hash: str = "",
    last_user_prompt: str = "",
    transcript_path: str = "",
    ide: str = "",
) -> dict[str, Any]:
    """Persist current workspace snapshot as the watermark baseline for a session."""
    all_wm = _load_watermarks(wm_file) if session_id else {}
    prev = all_wm.get(session_id) or {}
    snap = collect_watched_snapshot(
        root=root,
        events_file=events_file,
        prev_file_stats=prev.get("file_stats"),
    )
    snap["in_turn"] = in_turn
    if last_input_hash:
        snap["last_input_hash"] = last_input_hash
    if ide:
        snap["ide"] = ide
    if not session_id:
        return snap

    snap["transcript_path"] = transcript_path or str(prev.get("transcript_path") or "")
    snap["last_user_prompt"] = last_user_prompt if last_user_prompt else str(prev.get("last_user_prompt") or "")
    if not snap.get("ide") and prev.get("ide"):
        snap["ide"] = str(prev["ide"])
    all_wm[session_id] = snap
    _save_watermarks(all_wm, wm_file)
    return snap


# ---------------------------------------------------------------------------
# Cross-IDE Bounded Recent-Turns Ring Buffer (Pull-Only)
# ---------------------------------------------------------------------------


def _clean_ring_user(text: str) -> str:
    s = (text or "").strip()
    if not s or any(sig in s for sig in _RING_SKIP_SIGS):
        return ""
    s = _CODE_FENCE_RE.sub("[code]", s)
    s = re.sub(r"\s+", " ", s).strip()
    if (s.startswith("/") and len(s.split()) <= 2) or len(s) < 4 or _TRIVIAL_ACK_RE.match(s):
        return ""
    return s


def _clean_ring_assistant(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    s = _CODE_FENCE_RE.sub("[code]", s)
    lines = [ln.strip().lstrip("#*- >").strip() for ln in s.splitlines() if ln.strip()]
    joined = " ".join(lines[:3])
    joined = re.sub(r"\[([^\]]+)\]\(file:///[^)]+\)", r"\1", joined)
    joined = re.sub(r"[`*]+", "", joined)
    return re.sub(r"\s+", " ", joined).strip()


def build_ring_entry_from_turn(
    session_id: str,
    ide: str,
    user_text: str,
    assistant_text: str,
    step_key: str | int,
    epoch: float | None = None,
    root: Path = ROOT,
) -> dict[str, Any] | None:
    u_clean = _clean_ring_user(user_text)
    if not u_clean:
        return None
    a_clean = _clean_ring_assistant(assistant_text)
    ep = epoch or time.time()
    tz = get_timezone(root)
    ts_local = dt.datetime.fromtimestamp(ep, tz=tz).strftime("%m-%d %H:%M")

    u_snip = redact_text(u_clean, include_phone=True)
    if len(u_snip) > RING_USER_MAX_CHARS:
        u_snip = u_snip[: RING_USER_MAX_CHARS - 3] + "..."
    a_snip = redact_text(a_clean, include_phone=True)
    if len(a_snip) > RING_ASSISTANT_MAX_CHARS:
        a_snip = a_snip[: RING_ASSISTANT_MAX_CHARS - 3] + "..."

    return {
        "key": f"{session_id[:12]}:{step_key}",
        "session_id": session_id[:12],
        "ide": ide or "ide",
        "ts": round(ep, 2),
        "ts_local": ts_local,
        "user": u_snip,
        "assistant": a_snip,
    }


def extract_latest_turn_for_ring(
    session_id: str,
    ide: str,
    transcript_path: str | Path | None = None,
    fallback_prompt: str = "",
    fallback_assistant: str = "",
    root: Path = ROOT,
) -> dict[str, Any] | None:
    """Extract the latest completed turn from hook payload or transcript JSONL."""
    if fallback_prompt and fallback_assistant:
        h = hashlib.sha1(fallback_prompt.encode("utf-8", errors="replace")).hexdigest()[:8]
        return build_ring_entry_from_turn(
            session_id=session_id,
            ide=ide,
            user_text=fallback_prompt,
            assistant_text=fallback_assistant,
            step_key=h,
            root=root,
        )

    tp = resolve_transcript_for_session(session_id, str(transcript_path or ""))
    if tp is None or not tp.exists():
        if fallback_prompt:
            h = hashlib.sha1(fallback_prompt.encode("utf-8", errors="replace")).hexdigest()[:8]
            return build_ring_entry_from_turn(
                session_id=session_id,
                ide=ide,
                user_text=fallback_prompt,
                assistant_text=fallback_assistant,
                step_key=h,
                root=root,
            )
        return None

    events = parse_transcript_file(tp)
    last_user_idx = -1
    for i in range(len(events) - 1, -1, -1):
        if events[i].role == "user" and events[i].text.strip():
            last_user_idx = i
            break
    if last_user_idx < 0:
        return None

    u_ev = events[last_user_idx]
    a_text = fallback_assistant
    if not a_text:
        for j in range(len(events) - 1, last_user_idx, -1):
            if events[j].role == "assistant" and events[j].text.strip():
                a_text = events[j].text
                break

    return build_ring_entry_from_turn(
        session_id=session_id,
        ide=ide,
        user_text=u_ev.text,
        assistant_text=a_text,
        step_key=u_ev.step_index,
        epoch=u_ev.epoch,
        root=root,
    )


def load_recent_ring(ring_file: Path = RING_FILE) -> list[dict[str, Any]]:
    if not ring_file.exists():
        return []
    try:
        data = json.loads(ring_file.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return list(data["entries"])
    except Exception:
        pass
    return []


def update_recent_ring(
    entry: dict[str, Any],
    ring_file: Path = RING_FILE,
    root: Path = ROOT,
    max_total: int | None = None,
    max_per_conv: int | None = None,
) -> list[dict[str, Any]]:
    """Upsert turn into bounded ring buffer with per-session anti-monopoly cap."""
    cfg = load_config(root)
    sync_cfg = cfg.get("sync") or {}
    cap_total = max_total if max_total is not None else int(sync_cfg.get("ring_max_total") or 24)
    cap_per = max_per_conv if max_per_conv is not None else int(sync_cfg.get("ring_max_per_conv") or 4)

    lock_file = ring_file.parent / f".{ring_file.name}.lock"
    with file_lock(lock_file):
        entries = load_recent_ring(ring_file)
        key = str(entry.get("key") or "")
        entries = [e for e in entries if str(e.get("key") or "") != key]
        entries.append(entry)

        entries.sort(key=lambda e: float(e.get("ts") or 0.0), reverse=True)
        per_sess: dict[str, int] = {}
        bounded: list[dict[str, Any]] = []
        for e in entries:
            sid = str(e.get("session_id") or "")
            cnt = per_sess.get(sid, 0)
            if cnt >= cap_per:
                continue
            per_sess[sid] = cnt + 1
            bounded.append(e)
            if len(bounded) >= cap_total:
                break

        bounded.reverse()
        payload = {
            "version": 1,
            "max_total": cap_total,
            "max_per_conv": cap_per,
            "updated_iso": now_local(root).isoformat(timespec="seconds"),
            "entries": bounded,
        }
        try:
            atomic_write_json(ring_file, payload)
        except Exception:
            pass
    return bounded


def get_recent_ring_lines(
    limit: int = 5,
    exclude_session_id: str | None = None,
    ring_file: Path = RING_FILE,
    root: Path = ROOT,
) -> list[str]:
    entries = load_recent_ring(ring_file)
    excl = (exclude_session_id or "")[:12]
    filtered = [e for e in entries if not (excl and str(e.get("session_id") or "") == excl)]
    user_name = get_user_name(root)
    lines: list[str] = []
    for e in filtered[-max(1, limit) :]:
        ide = e.get("ide") or "ide"
        ts_loc = e.get("ts_local") or ""
        u = e.get("user") or ""
        a = e.get("assistant") or ""
        suffix = f" -> Assistant: {a}" if a else ""
        lines.append(f"- [{ts_loc} | {ide}] {user_name}: {u}{suffix}")
    return lines


def _normalize_workspace_rel(raw_path: str, root: Path = ROOT) -> str | None:
    if not raw_path:
        return None
    s = str(raw_path).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            s = json.loads(s)
        except Exception:
            s = s.strip('"')
    s = s.replace("\\", "/")
    root_norm = str(root.resolve()).replace("\\", "/").rstrip("/")
    if s.lower().startswith(root_norm.lower() + "/"):
        return s[len(root_norm) + 1 :]
    try:
        return Path(s).resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return None


def _fmt_local_short(epoch: float, root: Path = ROOT) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=get_timezone(root)).strftime("%m-%d %H:%M")


def audit_transcript_staleness(
    transcript_path: str | Path | None,
    watched_files: dict[str, str],
    root: Path = ROOT,
) -> tuple[list[tuple[str, float, float]], list[str]]:
    """Scan a session's transcript JSONL for stale reads and unseen required core files."""
    read_epochs: dict[str, float] = {}
    saw_soul = False
    saw_now = False

    tp = Path(transcript_path) if transcript_path else None
    if tp and tp.exists():
        for ev in parse_transcript_file(tp):
            ep = ev.epoch
            if ev.role == "system" and ep is not None:
                if "# SOUL" in ev.text:
                    saw_soul = True
                    read_epochs[".agents/SOUL.md"] = max(read_epochs.get(".agents/SOUL.md", 0.0), ep)
                if "# NOW" in ev.text or "Active Focus" in ev.text:
                    saw_now = True
                    read_epochs["01_index/NOW.md"] = max(read_epochs.get("01_index/NOW.md", 0.0), ep)
            for raw_p in ev.read_paths:
                rel = _normalize_workspace_rel(raw_p, root=root)
                if rel and ep is not None:
                    read_epochs[rel] = max(read_epochs.get(rel, 0.0), ep)

    stale_reads: list[tuple[str, float, float]] = []
    for rel in sorted(watched_files.keys()):
        if rel not in read_epochs:
            continue
        p = root / rel
        if not p.exists():
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt > read_epochs[rel] + 2.0:
            stale_reads.append((rel, read_epochs[rel], mt))

    missing_core: list[str] = []
    for core_rel in _core_required(root):
        if core_rel not in watched_files:
            continue
        if core_rel == ".agents/SOUL.md" and not saw_soul and core_rel not in read_epochs:
            missing_core.append(core_rel)
        elif core_rel == "01_index/NOW.md" and not saw_now and core_rel not in read_epochs:
            missing_core.append(core_rel)
        elif core_rel not in (".agents/SOUL.md", "01_index/NOW.md") and core_rel not in read_epochs:
            missing_core.append(core_rel)

    return stale_reads, missing_core


def _read_new_event_lines_by_offset(
    prev: dict[str, Any],
    events_file: Path = EVENTS_FILE,
    limit: int = 8,
    root: Path = ROOT,
) -> list[str]:
    """Read only newly appended events using byte offset (O(delta), rotation-safe)."""
    if not events_file.exists():
        return []
    try:
        cur_size = events_file.stat().st_size
    except OSError:
        return []

    if "events_byte_offset" in prev:
        prev_off = int(prev.get("events_byte_offset") or 0)
        if cur_size == prev_off:
            return []
        if cur_size > prev_off:
            try:
                with events_file.open("rb") as fh:
                    fh.seek(prev_off)
                    raw_chunk = fh.read(cur_size - prev_off)
            except OSError:
                return []
            out: list[str] = []
            for ln in raw_chunk.decode("utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    out.append(event_bus.format_event_line(json.loads(s)))
                except Exception:
                    pass
            return out[-limit:]

        # Active log shrank (monthly archival rotated it): filter strictly by timestamp
        # so already-seen events are never replayed.
        prev_epoch = float(prev.get("updated_epoch") or 0.0)
        tz = get_timezone(root)
        out_rot: list[str] = []
        for ln in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
                ts_raw = str(ev.get("ts") or "")
                ev_dt = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ev_dt.tzinfo is None:
                    ev_dt = ev_dt.replace(tzinfo=tz)
                if ev_dt.timestamp() > prev_epoch:
                    out_rot.append(event_bus.format_event_line(ev))
            except Exception:
                pass
        return out_rot[-limit:]

    # Backward compatibility for pre-offset watermarks storing `events_line_count`
    prev_count = int(prev.get("events_line_count") or 0)
    raw_lines = [
        ln.strip()
        for ln in events_file.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    if prev_count < 0 or prev_count >= len(raw_lines):
        return []
    out_legacy: list[str] = []
    for ln in raw_lines[prev_count:][-limit:]:
        try:
            out_legacy.append(event_bus.format_event_line(json.loads(ln)))
        except Exception:
            pass
    return out_legacy


def _format_core_push_blocks(core_rels: list[str], root: Path = ROOT) -> str:
    blocks: list[str] = []
    for rel in core_rels:
        body = _read_core_inline_body(rel, root=root)
        if body:
            blocks.append(f"#### `{rel}` (inlined latest version — supersedes earlier turn memory)\n{body}")
    return "\n\n".join(blocks)


def compute_pre_turn_delta(
    session_id: str,
    *,
    ide: str = "ide",
    initial_num_steps: int = 0,
    user_prompt: str = "",
    transcript_path: str = "",
    root: Path = ROOT,
    wm_file: Path = WATERMARKS_FILE,
    events_file: Path = EVENTS_FILE,
    guard_file: Path | None = None,
) -> str | None:
    """Compute cross-session delta message if external updates occurred; else None."""
    if not session_id:
        return None

    input_hash = hashlib.sha1(user_prompt.encode("utf-8", errors="replace")).hexdigest()[:12]
    all_wm = _load_watermarks(wm_file)
    prev = all_wm.get(session_id)
    cur = collect_watched_snapshot(
        root=root,
        events_file=events_file,
        prev_file_stats=(prev or {}).get("file_stats"),
    )
    push_caps = _core_push_caps(root)

    # Case A: Brand-new or legacy/unwatermarked session
    is_legacy_or_upgrade = (prev is None) or (int(prev.get("sync_ver") or 1) < SYNC_VER)
    if is_legacy_or_upgrade:
        cur["in_turn"] = True
        cur["last_input_hash"] = input_hash
        cur["last_user_prompt"] = user_prompt[:400]
        cur["ide"] = ide
        if transcript_path:
            cur["transcript_path"] = str(transcript_path)
        all_wm[session_id] = cur
        _save_watermarks(all_wm, wm_file)

        # Brand-new session (SessionStart already ran) -> stay silent
        if prev is None and initial_num_steps <= 4:
            return None

        stale_reads, missing_core = audit_transcript_staleness(
            transcript_path, cur["file_hashes"], root=root
        )
        stale_core = [rel for rel, _, _ in stale_reads if rel in push_caps]
        push_cores = list(dict.fromkeys(missing_core + stale_core))
        stale_other = [(rel, r_ep, m_ep) for rel, r_ep, m_ep in stale_reads if rel not in push_caps]

        parts: list[str] = ["[Cross-Session Catch-Up Sync | Audited prior session reads against disk]"]
        if push_cores:
            parts.append(
                "### Core Contracts Updated / Unseen (Inlined Latest)\n\n"
                + _format_core_push_blocks(push_cores, root=root)
            )
        if stale_other:
            items = "\n".join(
                f"  - `{rel}` (read at {_fmt_local_short(r_ep, root)}, modified at {_fmt_local_short(m_ep, root)})"
                for rel, r_ep, m_ep in stale_other[:10]
            )
            parts.append(
                "- **Previously read domain cards modified externally (re-read before relying on them)**:\n"
                + items
            )
        elif not push_cores:
            parts.append("- No stale reads detected; real-time delta watermark established.")

        db_lines = providers.collect_all_live_facts(root=root, today=now_local(root).date())
        if db_lines:
            parts.append("- **Live Provider Snapshot**:\n" + "\n".join(db_lines))
        ev_lines = event_bus.tail_event_lines_fast(events_file, limit=6)
        if ev_lines:
            parts.append("- **Recent Events**:\n" + "\n".join(ev_lines))
        return "\n\n".join(parts)

    # Case B: Mid-turn tool-loop guard (same prompt inside active turn stays silent)
    prev_age = time.time() - float(prev.get("updated_epoch") or 0.0)
    if prev.get("in_turn") and prev.get("last_input_hash") == input_hash and prev_age < 600:
        return None

    # Case C: Normal incremental delta check across turns
    prev_files: dict[str, str] = prev.get("file_hashes") or {}
    cur_files: dict[str, str] = cur.get("file_hashes") or {}
    changed_files = [rel for rel, h in sorted(cur_files.items()) if prev_files.get(rel) != h]
    deleted_files = sorted(set(prev_files.keys()) - set(cur_files.keys()))

    # Outside-Edit Provenance check on guarded profile/contract files
    peer_hashes_by_file: dict[str, set[str]] = {}
    for other_sid, other_wm in all_wm.items():
        if other_sid == session_id or not isinstance(other_wm, dict):
            continue
        for f_rel, f_hash in (other_wm.get("file_hashes") or {}).items():
            peer_hashes_by_file.setdefault(f_rel, set()).add(str(f_hash))

    outside_edits: list[tuple[str, dict[str, Any]]] = []
    for rel in changed_files:
        if not memory_guard.is_guarded_rel(rel):
            continue
        f_path = root / rel
        if not f_path.exists():
            continue
        try:
            f_text = f_path.read_text(encoding="utf-8", errors="replace")
            oe = memory_guard.detect_outside_edit(
                rel,
                f_text,
                cur_files[rel],
                peer_hashes_by_file.get(rel, set()),
                root=root,
                guard_file=guard_file,
            )
            if oe.get("is_outside_edit"):
                outside_edits.append((rel, oe))
        except Exception:
            pass

    guard_alerts = memory_guard.get_unacked_violations(root=root, guard_file=guard_file)
    if guard_alerts:
        memory_guard.ack_violations(root=root, guard_file=guard_file)

    prev_dbs: dict[str, str] = prev.get("db_sigs") or {}
    cur_dbs: dict[str, str] = cur.get("db_sigs") or {}
    changed_dbs = [k for k, v in cur_dbs.items() if prev_dbs.get(k) != v]

    new_events = _read_new_event_lines_by_offset(prev, events_file=events_file, limit=8, root=root)

    cur["in_turn"] = True
    cur["last_input_hash"] = input_hash
    cur["last_user_prompt"] = user_prompt[:400]
    cur["ide"] = ide or str(prev.get("ide") or "ide")
    cur["transcript_path"] = transcript_path or str(prev.get("transcript_path") or "")
    all_wm[session_id] = cur
    _save_watermarks(all_wm, wm_file)

    if not changed_files and not deleted_files and not changed_dbs and not new_events and not guard_alerts:
        return None

    changed_core = [f for f in changed_files if f in push_caps]
    changed_other = [f for f in changed_files if f not in push_caps]

    parts = [
        f"[Cross-Session Delta Sync | External workspace updates since {str(prev.get('updated_iso', ''))[5:16]}]"
    ]
    if outside_edits:
        oe_lines: list[str] = []
        for oe_rel, oe in outside_edits[:6]:
            added_s = "; ".join(f"+{x[:60]}" for x in oe.get("added", [])[:3])
            rem_s = "; ".join(f"-{x[:60]}" for x in oe.get("removed", [])[:3])
            detail = " | ".join(s for s in (added_s, rem_s) if s)
            oe_lines.append(f"- `{oe_rel}`: {detail}")
        parts.append(
            "### Owner Manual Edit (High-Precedence Provenance)\n"
            + "\n".join(oe_lines)
            + "\nTreat these direct editor changes as authoritative owner truth — do not silently revert them or re-add deleted lines."
        )
    if guard_alerts:
        ga_lines: list[str] = []
        for v in guard_alerts[:5]:
            if v.get("kind") == "readd_guard":
                ga_lines.append(f"- `[Re-add Guard]` `{v.get('file')}` re-added tombstoned fact (`{v.get('tombstone_id')}`): {v.get('line')}")
            else:
                ga_lines.append(f"- `[Owner Edit Violation]` `{v.get('file')}` removed owner-authored line: {v.get('line')}")
        parts.append("**[Memory Guard Alert]** Previous agent turn conflicted with owner edits/deletions:\n" + "\n".join(ga_lines))
    if changed_core:
        parts.append(
            "### Core Contracts Updated (Inlined Latest)\n\n"
            + _format_core_push_blocks(changed_core, root=root)
        )
    if changed_other:
        shown = ", ".join(f"`{f}`" for f in changed_other[:12])
        extra = f" (+{len(changed_other) - 12} more)" if len(changed_other) > 12 else ""
        parts.append(
            f"- **Modified domain cards / skills**: {shown}{extra}\n"
            "  (Re-read these files before answering if relevant to this turn; do not rely on stale turn cache.)"
        )
    if deleted_files:
        parts.append("- **Removed files**: " + ", ".join(f"`{f}`" for f in deleted_files[:6]))
    if new_events:
        parts.append("- **New cross-session events**:\n" + "\n".join(new_events))
    if changed_dbs:
        db_lines = providers.collect_all_live_facts(root=root, today=now_local(root).date())
        if db_lines:
            parts.append(f"- **Updated provider DBs ({', '.join(changed_dbs)})**:\n" + "\n".join(db_lines))

    return "\n\n".join(parts)


def handle_stop(
    session_id: str,
    *,
    ide: str = "ide",
    transcript_path: str = "",
    last_assistant_message: str = "",
    root: Path = ROOT,
    wm_file: Path = WATERMARKS_FILE,
    events_file: Path = EVENTS_FILE,
    ring_file: Path = RING_FILE,
) -> None:
    """Advance watermark on turn completion (anti-self-echo) and update cross-IDE ring buffer."""
    if not session_id:
        return
    all_wm = _load_watermarks(wm_file)
    prev = all_wm.get(session_id) or {}
    prev_hash = str(prev.get("last_input_hash") or "")
    prev_prompt = str(prev.get("last_user_prompt") or "")
    tp = transcript_path or str(prev.get("transcript_path") or "")

    record_baseline(
        session_id,
        root=root,
        wm_file=wm_file,
        events_file=events_file,
        in_turn=False,
        last_input_hash=prev_hash,
        last_user_prompt=prev_prompt,
        transcript_path=tp,
        ide=ide,
    )
    try:
        memory_guard.record_agent_turn_end(root=root, last_user_prompt=prev_prompt)
    except Exception:
        pass

    try:
        ring_entry = extract_latest_turn_for_ring(
            session_id=session_id,
            ide=ide,
            transcript_path=tp,
            fallback_prompt=prev_prompt,
            fallback_assistant=last_assistant_message,
            root=root,
        )
        if ring_entry is not None:
            update_recent_ring(ring_entry, ring_file=ring_file, root=root)
    except Exception:
        pass


def run_selftest() -> int:
    with tempfile.TemporaryDirectory(prefix="endleaf_sync_") as td:
        troot = Path(td)
        (troot / ".agents").mkdir(parents=True)
        (troot / "01_index").mkdir(parents=True)
        (troot / "02_profile").mkdir(parents=True)
        (troot / "03_areas" / "work").mkdir(parents=True)
        (troot / "data").mkdir(parents=True)

        soul_f = troot / ".agents" / "SOUL.md"
        now_f = troot / "01_index" / "NOW.md"
        pref_f = troot / "02_profile" / "preferences.md"
        area_f = troot / "03_areas" / "work" / "roadmap.md"
        soul_f.write_text("# SOUL\nIndependent judgment > sycophancy", encoding="utf-8")
        now_f.write_text("---\nupdated: 2026-06-01\n---\n# NOW\nv1 focus", encoding="utf-8")
        pref_f.write_text("---\nupdated: 2026-06-01\n---\n# Preferences\nv1 concise replies", encoding="utf-8")
        area_f.write_text("# Roadmap\nv1 milestone", encoding="utf-8")
        ev_f = troot / "data" / "events.jsonl"
        wm_f = troot / "data" / "watermarks.json"
        ring_f = troot / "data" / "recent_turns_ring.json"

        # 1. Fresh session A stays silent on turn 1
        record_baseline("sess-A", root=troot, wm_file=wm_f, events_file=ev_f, ide="claude-code")
        assert compute_pre_turn_delta("sess-A", ide="claude-code", initial_num_steps=1, user_prompt="hello", root=troot, wm_file=wm_f, events_file=ev_f) is None

        # 2. Session B starts on v1 baseline
        record_baseline("sess-B", root=troot, wm_file=wm_f, events_file=ev_f, ide="cursor")

        # 3. Session A edits preferences.md (Push) and roadmap.md (Pull) + emits event
        pref_f.write_text("---\nupdated: 2026-06-02\n---\n# Preferences\nv2 lead with conclusions", encoding="utf-8")
        area_f.write_text("# Roadmap\nv2 updated Q3 scope", encoding="utf-8")
        event_bus.emit("claude-code", "project", "update", "Updated Q3 roadmap", events_file=ev_f, root=troot)

        # Mid-turn in Session A stays silent
        assert compute_pre_turn_delta("sess-A", ide="claude-code", initial_num_steps=5, user_prompt="hello", root=troot, wm_file=wm_f, events_file=ev_f) is None

        # Stop closes A's turn -> next turn in A has zero self-echo AND records ring turn
        handle_stop(
            "sess-A",
            ide="claude-code",
            last_assistant_message="Updated roadmap and preferences.",
            root=troot,
            wm_file=wm_f,
            events_file=ev_f,
            ring_file=ring_f,
        )
        assert compute_pre_turn_delta("sess-A", ide="claude-code", initial_num_steps=8, user_prompt="next question", root=troot, wm_file=wm_f, events_file=ev_f) is None

        # 4. Session B receives Push for preferences.md AND Pull-only pointer for roadmap.md
        delta_b = compute_pre_turn_delta("sess-B", ide="cursor", initial_num_steps=10, user_prompt="status?", root=troot, wm_file=wm_f, events_file=ev_f)
        assert delta_b is not None
        assert "v2 lead with conclusions" in delta_b
        assert "03_areas/work/roadmap.md" in delta_b and "v2 updated Q3 scope" not in delta_b
        assert "Updated Q3 roadmap" in delta_b

        # 5. Legacy transcript staleness audit (Claude Code JSONL format)
        tr_f = troot / "claude_sess.jsonl"
        old_ts = "2026-05-01T10:00:00Z"
        tr_lines = [
            json.dumps({"type": "user", "timestamp": old_ts, "message": {"role": "user", "content": "Review my preferences and roadmap"}}),
            json.dumps({
                "type": "assistant",
                "timestamp": old_ts,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": str(pref_f)}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": str(area_f)}},
                    ],
                },
            }),
        ]
        tr_f.write_text("\n".join(tr_lines) + "\n", encoding="utf-8")
        wm_data = _load_watermarks(wm_f)
        wm_data["sess-LEGACY"] = {"updated_epoch": time.time(), "file_hashes": {}}
        _save_watermarks(wm_data, wm_f)

        delta_leg = compute_pre_turn_delta(
            "sess-LEGACY",
            ide="claude-code",
            initial_num_steps=20,
            user_prompt="check again",
            transcript_path=str(tr_f),
            root=troot,
            wm_file=wm_f,
            events_file=ev_f,
        )
        assert delta_leg is not None
        assert "Independent judgment > sycophancy" in delta_leg
        assert "v2 lead with conclusions" in delta_leg
        assert "03_areas/work/roadmap.md" in delta_leg

        # 6. Anti-monopoly ring cap (6 turns from 1 session capped to 4)
        for i in range(6):
            e = build_ring_entry_from_turn("mono-sess", "codex", f"Discussing architecture step {i}", f"Reply {i}", i, epoch=1000.0 + i, root=troot)
            assert e is not None
            update_recent_ring(e, ring_file=ring_f, root=troot)
        ring_entries = load_recent_ring(ring_f)
        assert sum(1 for x in ring_entries if x["session_id"] == "mono-sess") == 4

        # 7. Stat-cache hit & byte-offset rotation safety
        cached_snap = _load_watermarks(wm_f)["sess-B"]
        assert "file_stats" in cached_snap and "events_byte_offset" in cached_snap
        snap2 = collect_watched_snapshot(root=troot, events_file=ev_f, prev_file_stats=cached_snap["file_stats"])
        assert snap2["file_hashes"] == cached_snap["file_hashes"]
        assert _read_new_event_lines_by_offset(cached_snap, events_file=ev_f, root=troot) == []

        # 8. Outside-edit provenance vs peer agent edit (isolated temp guard file)
        gf_t = troot / "data" / "memory_guard.json"
        record_baseline("sess-OE", root=troot, wm_file=wm_f, events_file=ev_f, ide="cursor")
        pref_f.write_text("---\nupdated: 2026-06-03\n---\n# Preferences\n- Keep answers direct and concise.\n", encoding="utf-8")
        compute_pre_turn_delta("sess-OE", ide="cursor", initial_num_steps=6, user_prompt="seed", root=troot, wm_file=wm_f, events_file=ev_f, guard_file=gf_t)
        pref_f.write_text(
            "---\nupdated: 2026-06-03\n---\n# Preferences\n- Keep answers direct and concise.\n- Owner hand-edited priority rule.\n",
            encoding="utf-8",
        )
        d_oe = compute_pre_turn_delta("sess-OE", ide="cursor", initial_num_steps=8, user_prompt="next", root=troot, wm_file=wm_f, events_file=ev_f, guard_file=gf_t)
        assert d_oe is not None and "Owner Manual Edit" in d_oe and "hand-edited" in d_oe

    print("[PASS] context_sync_hook selftest (Push core, Pull L2, stat cache, byte offset, ring, outside-edit)")
    return 0


if __name__ == "__main__":
    if any(a in ("selftest", "--selftest") for a in sys.argv[1:]):
        raise SystemExit(run_selftest())
