#!/usr/bin/env python3
"""Orca-inspired Memory Governance Primitives for endleaf.

Zero third-party dependencies (Python 3.10+ stdlib only):
  1. Re-add Guard: remembers deleted/rejected memory lines (tombstones) and flags
     if an agent turn quietly re-inserts a tombstoned fact without the owner asking.
  2. Outside-Edit Provenance: distinguishes direct owner edits made outside AI
     sessions from agent/cross-session edits, protects owner-authored lines, and
     auto-tombstones lines the owner deleted by hand.
  3. Doctor Single-Way Ratchet: locks pre-existing structural warnings in a tracked
     baseline file so new regressions fail CI/pre-commit while legacy debt can only
     shrink.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import ROOT, atomic_write_json, atomic_write_text, configure_stdio_utf8, load_json  # noqa: E402

configure_stdio_utf8()

MAX_TOMBSTONES = 200
MAX_OWNER_LINES_PER_FILE = 80
MAX_VIOLATIONS = 50
DEFAULT_MANUAL_TTL_DAYS = 180
DEFAULT_AUTO_TTL_DAYS = 30
OWNER_AUTHORED_TTL_DAYS = 30

SIM_SAME_LINE = 0.80
SIM_TOMBSTONE_MATCH = 0.72
SIM_OWNER_LINE_MATCH = 0.75
OWNER_ASKED_BYPASS = 0.50
OWNER_EDIT_BYPASS = 0.35

_FRONTMATTER_RE = re.compile(r"^---\r?\n.*?\r?\n---\r?\n?", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_MD_NOISE_RE = re.compile(r"[`*_~>|#\[\]()]")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_SIZE_UNIT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:KB|bytes|chars)\b")

RATCHET_PREFIXES: tuple[str, ...] = (
    "[L0 Budget]",
    "[NOW.md Cap]",
    "[SOUL.md Cap]",
    "[preferences.md Cap]",
    "[Size Cliff]",
    "[Frontmatter]",
    "[Enum]",
    "[Journal Duplicate Date]",
    "[Broken Path Ref]",
    "[Root Hygiene]",
    "[Hook Command]",
    "[Skill Mirror]",
    "[Upgrade Markers]",
    "[Re-add Guard]",
    "[Owner Edit Violation]",
)


def guard_path(root: Path = ROOT) -> Path:
    return root / "data" / "memory_guard.json"


def baseline_path(root: Path = ROOT) -> Path:
    return root / "data" / "doctor_baseline.txt"


def is_guarded_rel(rel: str) -> bool:
    norm = (rel or "").replace("\\", "/").lstrip("./")
    if norm in (".agents/SOUL.md", "01_index/NOW.md"):
        return True
    return norm.startswith("02_profile/") and norm.endswith(".md")


def _default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "tombstones": [],
        "owner_authored": {},
        "known_lines": {},
        "last_seen_hashes": {},
        "last_agent_hashes": {},
        "violations": [],
    }


def load_guard_state(guard_file: Path | None = None, root: Path = ROOT) -> dict[str, Any]:
    path = guard_file or guard_path(root)
    raw = load_json(path, default=None)
    st = _default_state()
    if isinstance(raw, dict):
        for k in st:
            if k in raw and isinstance(raw[k], type(st[k])):
                st[k] = raw[k]
    return st


def save_guard_state(state: dict[str, Any], guard_file: Path | None = None, root: Path = ROOT) -> None:
    path = guard_file or guard_path(root)
    if len(state.get("tombstones", [])) > MAX_TOMBSTONES:
        state["tombstones"] = state["tombstones"][-MAX_TOMBSTONES:]
    if len(state.get("violations", [])) > MAX_VIOLATIONS:
        state["violations"] = state["violations"][-MAX_VIOLATIONS:]
    owner_map = state.get("owner_authored") or {}
    if isinstance(owner_map, dict):
        for k, rows in list(owner_map.items()):
            if isinstance(rows, list) and len(rows) > MAX_OWNER_LINES_PER_FILE:
                owner_map[k] = rows[-MAX_OWNER_LINES_PER_FILE:]
    atomic_write_json(path, state)


def _prune_expired(state: dict[str, Any], now_ts: float) -> None:
    state["tombstones"] = [
        tb for tb in (state.get("tombstones") or [])
        if isinstance(tb, dict) and float(tb.get("expires_at") or 0.0) > now_ts
    ]
    owner_map = state.get("owner_authored") or {}
    if isinstance(owner_map, dict):
        for rel in list(owner_map.keys()):
            kept = [
                row for row in (owner_map.get(rel) or [])
                if isinstance(row, dict) and float(row.get("expires_at") or 0.0) > now_ts
            ]
            if kept:
                owner_map[rel] = kept
            else:
                owner_map.pop(rel, None)


def _strip_bullet(line: str) -> str:
    s = line.strip()
    if s.startswith("- ") or s.startswith("* "):
        s = s[2:].strip()
    return _MD_NOISE_RE.sub("", s).strip()


def tokenize_fact(text: str) -> tuple[set[str], set[str]]:
    """Return (tokens, numeric_literals) supporting English and CJK scripts."""
    cleaned = _MD_NOISE_RE.sub(" ", text or "").lower()
    tokens: set[str] = set(_ASCII_WORD_RE.findall(cleaned))
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    numbers = set(_NUM_RE.findall(text or ""))
    return tokens, numbers


def numbers_conflict(nums_a: set[str], nums_b: set[str]) -> bool:
    """True when both sides introduce different numbers (e.g. target 1800 vs 2100)."""
    return bool(nums_a - nums_b) and bool(nums_b - nums_a)


def fact_similarity(line_a: str, line_b: str) -> float:
    ta, na = tokenize_fact(line_a)
    tb, nb = tokenize_fact(line_b)
    if numbers_conflict(na, nb):
        return 0.0
    if not ta or not tb:
        sa = re.sub(r"\s+", " ", (line_a or "").strip().lower())
        sb = re.sub(r"\s+", " ", (line_b or "").strip().lower())
        return 1.0 if (sa and sa == sb) else 0.0
    inter = len(ta & tb)
    if inter == 0:
        return 0.0
    jaccard = inter / len(ta | tb)
    min_len = min(len(ta), len(tb))
    containment = (inter / min_len) if min_len >= 3 else 0.0
    return max(jaccard, containment)


def owner_asked_overlap(fact_line: str, user_prompt: str) -> float:
    tf, _ = tokenize_fact(fact_line)
    if not tf:
        return 0.0
    tp, _ = tokenize_fact(user_prompt or "")
    if not tp:
        return 0.0
    return len(tf & tp) / len(tf)


def extract_guard_bullets(md_text: str) -> list[str]:
    """Extract normalized bullet statements (excluding frontmatter and code fences)."""
    body = _FRONTMATTER_RE.sub("", md_text or "", count=1)
    body = _CODE_FENCE_RE.sub("", body)
    out: list[str] = []
    seen: set[str] = set()
    for raw_ln in body.splitlines():
        s = raw_ln.strip()
        if not (s.startswith("- ") or s.startswith("* ")):
            continue
        norm = _strip_bullet(s)
        if len(norm) < 10 or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return out


def _diff_bullets(prev_bullets: list[str], cur_bullets: list[str]) -> tuple[list[str], list[str]]:
    added = [
        ln for ln in cur_bullets
        if not any(fact_similarity(ln, old) >= SIM_SAME_LINE for old in prev_bullets)
    ]
    removed = [
        old for old in prev_bullets
        if not any(fact_similarity(old, ln) >= SIM_SAME_LINE for ln in cur_bullets)
    ]
    return added, removed


def _make_tombstone(
    text: str,
    file_rel: str = "",
    reason: str = "",
    source: str = "manual",
    ttl_days: int = DEFAULT_MANUAL_TTL_DAYS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now_ts is None else now_ts
    return {
        "id": f"tb_{secrets.token_hex(3)}",
        "text": _strip_bullet(text)[:240] or text.strip()[:240],
        "file": (file_rel or "").replace("\\", "/").lstrip("./"),
        "reason": (reason or "").strip()[:160],
        "source": source,
        "created_at": round(ts, 1),
        "expires_at": round(ts + max(1, int(ttl_days)) * 86400, 1),
    }


def _upsert_tombstone(state: dict[str, Any], tb: dict[str, Any]) -> dict[str, Any]:
    for existing in state.get("tombstones") or []:
        if (
            existing.get("file", "") == tb.get("file", "")
            and fact_similarity(str(existing.get("text") or ""), tb["text"]) >= SIM_SAME_LINE
        ):
            existing["expires_at"] = max(float(existing.get("expires_at") or 0.0), float(tb["expires_at"]))
            if tb.get("reason"):
                existing["reason"] = tb["reason"]
            return existing
    state.setdefault("tombstones", []).append(tb)
    return tb


def add_tombstone(
    text: str,
    file_rel: str = "",
    reason: str = "",
    days: int = DEFAULT_MANUAL_TTL_DAYS,
    source: str = "manual",
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now_ts is None else now_ts
    st = load_guard_state(guard_file=guard_file, root=root)
    _prune_expired(st, ts)
    tb = _upsert_tombstone(st, _make_tombstone(text, file_rel, reason, source, days, ts))
    save_guard_state(st, guard_file=guard_file, root=root)
    return tb


def remove_tombstone(
    tid: str,
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
) -> bool:
    st = load_guard_state(guard_file=guard_file, root=root)
    before = len(st.get("tombstones") or [])
    st["tombstones"] = [tb for tb in (st.get("tombstones") or []) if tb.get("id") != tid]
    removed = len(st["tombstones"]) < before
    if removed:
        save_guard_state(st, guard_file=guard_file, root=root)
    return removed


def list_active_tombstones(
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    ts = time.time() if now_ts is None else now_ts
    st = load_guard_state(guard_file=guard_file, root=root)
    return [
        tb for tb in (st.get("tombstones") or [])
        if isinstance(tb, dict) and float(tb.get("expires_at") or 0.0) > ts
    ]


def check_candidate(
    text: str,
    file_rel: str = "",
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    norm_rel = (file_rel or "").replace("\\", "/").lstrip("./")
    best: tuple[float, dict[str, Any]] | None = None
    for tb in list_active_tombstones(root=root, guard_file=guard_file, now_ts=now_ts):
        tb_file = str(tb.get("file") or "")
        if tb_file and norm_rel and tb_file != norm_rel:
            continue
        score = fact_similarity(text, str(tb.get("text") or ""))
        if score >= SIM_TOMBSTONE_MATCH and (best is None or score > best[0]):
            best = (score, tb)
    if best is None:
        return None
    return {"score": round(best[0], 3), "tombstone": best[1]}


def filter_proposal_items(
    items: list[Any],
    text_getter: Callable[[Any], str],
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> tuple[list[Any], list[tuple[Any, dict[str, Any]]]]:
    kept: list[Any] = []
    suppressed: list[tuple[Any, dict[str, Any]]] = []
    active = list_active_tombstones(root=root, guard_file=guard_file, now_ts=now_ts)
    if not active:
        return list(items), []
    for item in items:
        txt = text_getter(item) or ""
        hit: dict[str, Any] | None = None
        for tb in active:
            if fact_similarity(txt, str(tb.get("text") or "")) >= SIM_TOMBSTONE_MATCH:
                hit = tb
                break
        if hit is not None:
            suppressed.append((item, hit))
        else:
            kept.append(item)
    return kept, suppressed


def detect_outside_edit(
    rel: str,
    cur_text: str,
    cur_hash: str,
    peer_session_hashes: set[str] | None = None,
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Detect whether a guarded file changed via direct owner edit outside AI sessions."""
    norm_rel = (rel or "").replace("\\", "/").lstrip("./")
    if not is_guarded_rel(norm_rel):
        return {"is_outside_edit": False, "added": [], "removed": []}

    ts = time.time() if now_ts is None else now_ts
    st = load_guard_state(guard_file=guard_file, root=root)
    _prune_expired(st, ts)
    cur_bullets = extract_guard_bullets(cur_text)
    known_map = st.setdefault("known_lines", {})
    seen_map = st.setdefault("last_seen_hashes", {})
    agent_map = st.setdefault("last_agent_hashes", {})
    peers = peer_session_hashes or set()

    if norm_rel not in known_map:
        known_map[norm_rel] = cur_bullets
        seen_map[norm_rel] = cur_hash
        save_guard_state(st, guard_file=guard_file, root=root)
        return {"is_outside_edit": False, "added": [], "removed": []}

    if (
        cur_hash == seen_map.get(norm_rel)
        or cur_hash == agent_map.get(norm_rel)
        or cur_hash in peers
    ):
        known_map[norm_rel] = cur_bullets
        seen_map[norm_rel] = cur_hash
        save_guard_state(st, guard_file=guard_file, root=root)
        return {"is_outside_edit": False, "added": [], "removed": []}

    prev_bullets = list(known_map.get(norm_rel) or [])
    added, removed = _diff_bullets(prev_bullets, cur_bullets)

    for rline in removed:
        _upsert_tombstone(
            st,
            _make_tombstone(
                rline,
                file_rel=norm_rel,
                reason="Removed by owner outside AI session",
                source="owner_deleted",
                ttl_days=DEFAULT_AUTO_TTL_DAYS,
                now_ts=ts,
            ),
        )

    owner_map = st.setdefault("owner_authored", {})
    oa_list = list(owner_map.get(norm_rel) or [])
    for aline in added:
        if not any(fact_similarity(aline, str(row.get("line") or "")) >= SIM_SAME_LINE for row in oa_list):
            oa_list.append(
                {
                    "line": aline[:240],
                    "ts": round(ts, 1),
                    "expires_at": round(ts + OWNER_AUTHORED_TTL_DAYS * 86400, 1),
                }
            )
        st["tombstones"] = [
            tb for tb in (st.get("tombstones") or [])
            if not (
                (not tb.get("file") or tb.get("file") == norm_rel)
                and fact_similarity(aline, str(tb.get("text") or "")) >= SIM_TOMBSTONE_MATCH
            )
        ]
    if oa_list:
        owner_map[norm_rel] = oa_list

    known_map[norm_rel] = cur_bullets
    seen_map[norm_rel] = cur_hash
    save_guard_state(st, guard_file=guard_file, root=root)
    return {"is_outside_edit": bool(added or removed), "added": added, "removed": removed}


def _iter_guarded_files(root: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for rel in (".agents/SOUL.md", "01_index/NOW.md"):
        p = root / rel
        if p.exists():
            out.append((rel, p))
    prof = root / "02_profile"
    if prof.exists():
        for p in sorted(prof.rglob("*.md")):
            out.append((p.relative_to(root).as_posix(), p))
    return out


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    h.update(path.read_bytes())
    return h.hexdigest()[:16]


def record_agent_turn_end(
    root: Path = ROOT,
    last_user_prompt: str = "",
    *,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Record agent turn-end hashes and detect Re-add Guard / Owner-Edit violations."""
    ts = time.time() if now_ts is None else now_ts
    st = load_guard_state(guard_file=guard_file, root=root)
    _prune_expired(st, ts)

    known_map = st.setdefault("known_lines", {})
    seen_map = st.setdefault("last_seen_hashes", {})
    agent_map = st.setdefault("last_agent_hashes", {})
    tombstones = st.get("tombstones") or []
    owner_map = st.get("owner_authored") or {}
    new_violations: list[dict[str, Any]] = []
    changed_any = False

    for rel, path in _iter_guarded_files(root):
        try:
            cur_hash = _sha1_file(path)
            if cur_hash == seen_map.get(rel):
                continue
            cur_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        changed_any = True
        cur_bullets = extract_guard_bullets(cur_text)
        agent_map[rel] = cur_hash

        if rel in known_map:
            prev_bullets = list(known_map.get(rel) or [])
            added, removed = _diff_bullets(prev_bullets, cur_bullets)

            for aline in added:
                for tb in tombstones:
                    tb_file = str(tb.get("file") or "")
                    if tb_file and tb_file != rel:
                        continue
                    if fact_similarity(aline, str(tb.get("text") or "")) >= SIM_TOMBSTONE_MATCH:
                        if owner_asked_overlap(str(tb.get("text") or ""), last_user_prompt) < OWNER_ASKED_BYPASS:
                            v = {
                                "kind": "readd_guard",
                                "file": rel,
                                "line": aline[:160],
                                "tombstone_id": tb.get("id", ""),
                                "tombstone_text": str(tb.get("text") or "")[:120],
                                "reason": str(tb.get("reason") or ""),
                                "ts": round(ts, 1),
                                "acked": False,
                            }
                            st.setdefault("violations", []).append(v)
                            new_violations.append(v)
                            break

            oa_rows = owner_map.get(rel) or []
            for rline in removed:
                for oa in oa_rows:
                    oa_line = str(oa.get("line") or "")
                    if fact_similarity(rline, oa_line) >= SIM_OWNER_LINE_MATCH:
                        if owner_asked_overlap(oa_line, last_user_prompt) < OWNER_EDIT_BYPASS:
                            v = {
                                "kind": "owner_edit_violation",
                                "file": rel,
                                "line": oa_line[:160],
                                "ts": round(ts, 1),
                                "acked": False,
                            }
                            st.setdefault("violations", []).append(v)
                            new_violations.append(v)
                            break

        known_map[rel] = cur_bullets
        seen_map[rel] = cur_hash

    if changed_any or new_violations:
        save_guard_state(st, guard_file=guard_file, root=root)
    return new_violations


def get_unacked_violations(
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
) -> list[dict[str, Any]]:
    st = load_guard_state(guard_file=guard_file, root=root)
    return [v for v in (st.get("violations") or []) if isinstance(v, dict) and not v.get("acked")]


def ack_violations(*, root: Path = ROOT, guard_file: Path | None = None) -> int:
    st = load_guard_state(guard_file=guard_file, root=root)
    count = 0
    for v in st.get("violations") or []:
        if isinstance(v, dict) and not v.get("acked"):
            v["acked"] = True
            count += 1
    if count:
        save_guard_state(st, guard_file=guard_file, root=root)
    return count


def get_guard_summary(
    *,
    root: Path = ROOT,
    guard_file: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now_ts is None else now_ts
    st = load_guard_state(guard_file=guard_file, root=root)
    active_tb = [
        tb for tb in (st.get("tombstones") or [])
        if isinstance(tb, dict) and float(tb.get("expires_at") or 0.0) > ts
    ]
    owner_count = sum(
        1 for rows in (st.get("owner_authored") or {}).values() if isinstance(rows, list)
        for r in rows if isinstance(r, dict) and float(r.get("expires_at") or 0.0) > ts
    )
    unacked = sum(1 for v in (st.get("violations") or []) if isinstance(v, dict) and not v.get("acked"))
    return {
        "active_tombstones": len(active_tb),
        "owner_authored_lines": owner_count,
        "unacked_violations": unacked,
        "tracked_files": len(st.get("known_lines") or {}),
    }


def normalize_ratchet_key(warning: str) -> str | None:
    s = (warning or "").strip()
    if not any(s.startswith(p) for p in RATCHET_PREFIXES):
        return None
    s = _SIZE_UNIT_RE.sub("<size>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def load_ratchet_baseline(path: Path) -> set[str]:
    if not path.exists():
        return set()
    keys: set[str] = set()
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        keys.add(s)
    return keys


def save_ratchet_baseline(path: Path, keys: Iterable[str]) -> None:
    ordered = sorted({k.strip() for k in keys if k and k.strip()})
    header = [
        "# Doctor single-way ratchet baseline.",
        "# Existing structural warnings listed here are tolerated; NEW warnings fail `vault.py doctor --ratchet`.",
        "# After fixing warnings, run `python3 framework/core/vault.py doctor --ratchet-prune` to tighten the baseline.",
        "",
    ]
    atomic_write_text(path, "\n".join(header + ordered) + "\n")


def evaluate_ratchet(warnings: list[str], bpath: Path) -> dict[str, Any]:
    enabled = bpath.exists()
    baseline = load_ratchet_baseline(bpath) if enabled else set()
    cur_keys_set: set[str] = set()
    for w in warnings:
        k = normalize_ratchet_key(w)
        if k is not None:
            cur_keys_set.add(k)
    cur_keys = sorted(cur_keys_set)
    baselined = sorted(k for k in cur_keys if k in baseline)
    regressions = sorted(k for k in cur_keys if k not in baseline) if enabled else []
    stale_baseline = sorted(k for k in baseline if k not in cur_keys_set) if enabled else []
    return {
        "enabled": enabled,
        "baselined": baselined,
        "regressions": regressions,
        "stale_baseline": stale_baseline,
        "all_ratcheted_keys": cur_keys,
    }


def run_selftest() -> int:
    with tempfile.TemporaryDirectory(prefix="endleaf_guard_") as td:
        troot = Path(td)
        (troot / ".agents").mkdir(parents=True)
        (troot / "01_index").mkdir(parents=True)
        (troot / "02_profile").mkdir(parents=True)
        (troot / "data").mkdir(parents=True)
        gf = guard_path(troot)
        bf = baseline_path(troot)
        now_t = 1_790_000_000.0

        # 1. Token similarity & numeric conflict safety
        assert fact_similarity("skip dairy coffee and oat lattes", "skip dairy coffee and lattes") >= SIM_TOMBSTONE_MATCH
        assert fact_similarity("daily target budget 1800 kcal", "daily target budget 2100 kcal") == 0.0
        assert numbers_conflict({"1800"}, {"2100"}) is True
        assert numbers_conflict({"1800"}, set()) is False

        # 2. Cold start + peer session hash recognition
        pref = troot / "02_profile" / "preferences.md"
        pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Lead with conclusions and keep replies concise.\n", encoding="utf-8")
        h1 = _sha1_file(pref)
        r0 = detect_outside_edit("02_profile/preferences.md", pref.read_text("utf-8"), h1, set(), root=troot, guard_file=gf, now_ts=now_t)
        assert r0["is_outside_edit"] is False

        pref.write_text(
            "---\nupdated: 2026-12-27\n---\n# Pref\n- Lead with conclusions and keep replies concise.\n- Rule written by peer agent tab.\n",
            encoding="utf-8",
        )
        h2 = _sha1_file(pref)
        r_peer = detect_outside_edit("02_profile/preferences.md", pref.read_text("utf-8"), h2, {h2}, root=troot, guard_file=gf, now_ts=now_t + 10)
        assert r_peer["is_outside_edit"] is False

        # 3. Direct owner edit outside AI session -> tombstone removed line & protect added line
        pref.write_text(
            "---\nupdated: 2026-12-27\n---\n# Pref\n- Lead with conclusions and keep replies concise.\n- Owner hand-authored top-priority guideline.\n",
            encoding="utf-8",
        )
        h3 = _sha1_file(pref)
        r_out = detect_outside_edit("02_profile/preferences.md", pref.read_text("utf-8"), h3, {h2}, root=troot, guard_file=gf, now_ts=now_t + 20)
        assert r_out["is_outside_edit"] is True
        assert len(r_out["removed"]) == 1 and "peer agent" in r_out["removed"][0]
        assert len(r_out["added"]) == 1 and "hand-authored" in r_out["added"][0]

        # 4. Agent Stop hook silently re-adds removed line + drops owner line -> BOTH flagged
        pref.write_text(
            "---\nupdated: 2026-12-27\n---\n# Pref\n- Lead with conclusions and keep replies concise.\n- Rule written by peer agent tab.\n",
            encoding="utf-8",
        )
        viols = record_agent_turn_end(troot, "casual weather question", guard_file=gf, now_ts=now_t + 30)
        kinds = {v["kind"] for v in viols}
        assert kinds == {"readd_guard", "owner_edit_violation"}, f"Expected both violations, got: {viols}"
        assert len(get_unacked_violations(root=troot, guard_file=gf)) == 2
        assert ack_violations(root=troot, guard_file=gf) == 2

        # 5. Explicit owner request bypasses Re-add Guard
        tb = add_tombstone("avoid scheduling meetings before 10am", file_rel="02_profile/lifestyle.md", reason="rejected", root=troot, guard_file=gf, now_ts=now_t + 40)
        life = troot / "02_profile" / "lifestyle.md"
        life.write_text("---\nupdated: 2026-12-27\n---\n# Life\n- Prefer quiet morning focus blocks.\n", encoding="utf-8")
        detect_outside_edit("02_profile/lifestyle.md", life.read_text("utf-8"), _sha1_file(life), set(), root=troot, guard_file=gf, now_ts=now_t + 41)
        life.write_text(
            "---\nupdated: 2026-12-27\n---\n# Life\n- Prefer quiet morning focus blocks.\n- avoid scheduling meetings before 10am\n",
            encoding="utf-8",
        )
        viols_bypass = record_agent_turn_end(troot, "please restore avoid scheduling meetings before 10am", guard_file=gf, now_ts=now_t + 42)
        assert viols_bypass == []

        # 6. Proposal filtering + unforget
        kept, supp = filter_proposal_items(
            ["avoid scheduling meetings before 10am note", "Completed 5km evening run"],
            lambda x: x,
            root=troot,
            guard_file=gf,
            now_ts=now_t + 43,
        )
        assert len(kept) == 1 and "5km" in kept[0] and len(supp) == 1
        assert remove_tombstone(tb["id"], root=troot, guard_file=gf) is True
        assert check_candidate("avoid scheduling meetings before 10am", root=troot, guard_file=gf, now_ts=now_t + 44) is None

        # 7. Doctor single-way ratchet
        base_warns = [
            "[Broken Path Ref] a.md references missing path 'x/y.md'",
            "[Size Cliff] old.md is 31.2 KB (> 30 KB)",
            "[Inbox Pending] 1 unprocessed item(s) in 00_inbox/: proposed_updates.md",
            "[Data Stale: Health] export is 20d old",
        ]
        init_ev = evaluate_ratchet(base_warns, bf)
        assert init_ev["enabled"] is False and len(init_ev["all_ratcheted_keys"]) == 2
        save_ratchet_baseline(bf, init_ev["all_ratcheted_keys"])
        next_ev = evaluate_ratchet(
            [
                "[Size Cliff] old.md is 32.5 KB (> 30 KB)",
                "[Broken Path Ref] b.md references missing path 'foo/bar.md'",
                "[Inbox Pending] 2 unprocessed item(s)",
            ],
            bf,
        )
        assert next_ev["enabled"] is True
        assert len(next_ev["baselined"]) == 1
        assert len(next_ev["regressions"]) == 1 and "b.md" in next_ev["regressions"][0]
        assert len(next_ev["stale_baseline"]) == 1 and "a.md" in next_ev["stale_baseline"][0]

    print("[PASS] memory_guard selftest (matching, num conflict, outside-edit, re-add guard, owner bypass, ratchet)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="endleaf memory guard & ratchet helpers")
    parser.add_argument("cmd", nargs="?", default="selftest", choices=["selftest", "status"])
    args = parser.parse_args()
    if args.cmd == "selftest":
        return run_selftest()
    print(get_guard_summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
