#!/usr/bin/env python3
"""Append-Only Event Bus & Projections for endleaf.

Provides an immutable JSONL event stream (`data/events.jsonl`) with automatic
PII/secret redaction and lightweight read-only projections for session startup,
cross-session delta sync, and sleep-time journal proposal drafting.

Usage:
    python3 framework/core/event_bus.py emit --source manual --domain project --type note --summary "..."
    python3 framework/core/event_bus.py tail [--limit 15] [--domain project]
    python3 framework/core/event_bus.py summary [--hours 48]
    python3 framework/core/event_bus.py selftest
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    ROOT,
    atomic_write_text,
    configure_stdio_utf8,
    file_lock,
    get_timezone,
    now_local,
    redact_obj,
    redact_text,
)

configure_stdio_utf8()

EVENTS_FILE = ROOT / "data" / "events.jsonl"
_APPEND_LOCK = threading.Lock()


def emit(
    source: str,
    domain: str,
    ev_type: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    date_str: str | None = None,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Append a single immutable, redacted event line to events.jsonl."""
    now = now_local(root)
    ev_date = date_str or now.date().isoformat()
    ev_id = f"ev_{now.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
    record: dict[str, Any] = {
        "id": ev_id,
        "ts": now.isoformat(timespec="seconds"),
        "date": ev_date,
        "source": str(source).strip(),
        "domain": str(domain).strip(),
        "type": str(ev_type).strip(),
        "summary": redact_text(summary).strip(),
        "payload": redact_obj(payload or {}),
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    events_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file = events_file.parent / f".{events_file.name}.lock"
    with _APPEND_LOCK, file_lock(lock_file):
        with events_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    return record


def emit_safe(
    source: str,
    domain: str,
    ev_type: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    date_str: str | None = None,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
) -> dict[str, Any] | None:
    """Best-effort emit that never interrupts caller workflows."""
    try:
        return emit(
            source=source,
            domain=domain,
            ev_type=ev_type,
            summary=summary,
            payload=payload,
            date_str=date_str,
            events_file=events_file,
            root=root,
        )
    except Exception:
        return None


def archive_dir_for(events_file: Path = EVENTS_FILE) -> Path:
    return events_file.parent / "events_archive"


def _iter_jsonl_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        return [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []


def archive_old_events(
    keep_days: int = 60,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Rotate events older than `keep_days` into `events_archive/events-YYYY-MM.jsonl`.

    Atomic on the active log and thread/process locked so concurrent `emit()` calls
    never lose or interleave lines.
    """
    cutoff_date = (now_local(root).date() - dt.timedelta(days=max(1, int(keep_days)))).isoformat()
    if not events_file.exists():
        return {"archived": 0, "kept": 0, "months": [], "cutoff_date": cutoff_date}

    lock_file = events_file.parent / f".{events_file.name}.lock"
    arch_dir = archive_dir_for(events_file)
    to_archive: dict[str, list[str]] = {}
    to_keep: list[str] = []

    with _APPEND_LOCK, file_lock(lock_file):
        for raw in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
                ev_date = str(ev.get("date") or "")[:10]
            except Exception:
                to_keep.append(s)
                continue
            if len(ev_date) == 10 and ev_date[:4].isdigit() and ev_date[4] == "-" and ev_date < cutoff_date:
                ym = ev_date[:7]
                to_archive.setdefault(ym, []).append(s)
            else:
                to_keep.append(s)

        if not to_archive:
            return {"archived": 0, "kept": len(to_keep), "months": [], "cutoff_date": cutoff_date}

        arch_dir.mkdir(parents=True, exist_ok=True)
        archived_cnt = 0
        for ym, lines in sorted(to_archive.items()):
            arch_file = arch_dir / f"events-{ym}.jsonl"
            with arch_file.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines) + "\n")
            archived_cnt += len(lines)

        active_payload = ("\n".join(to_keep) + "\n") if to_keep else ""
        atomic_write_text(events_file, active_payload)

    return {
        "archived": archived_cnt,
        "kept": len(to_keep),
        "months": sorted(to_archive.keys()),
        "cutoff_date": cutoff_date,
    }


def tail_event_lines_fast(events_file: Path = EVENTS_FILE, limit: int = 8, max_bytes: int = 32768) -> list[str]:
    """Read at most the trailing `max_bytes` of `events_file` and return formatted lines."""
    if not events_file.exists() or limit <= 0:
        return []
    try:
        size = events_file.stat().st_size
        if size <= 0:
            return []
        with events_file.open("rb") as fh:
            start = max(0, size - max_bytes)
            if start > 0:
                fh.seek(start)
            chunk = fh.read()
    except OSError:
        return []
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # Drop potentially truncated leading line
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        try:
            out.append(format_event_line(json.loads(s)))
        except Exception:
            continue
    return out[-limit:]


def read_events(
    since_date: str | None = None,
    hours: float | None = None,
    domain: str | None = None,
    limit: int | None = None,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
    include_archive: bool = True,
) -> list[dict[str, Any]]:
    """Read and filter events chronologically (transparently spans monthly archives)."""
    tz = get_timezone(root)
    cutoff_ts: dt.datetime | None = None
    if hours is not None:
        cutoff_ts = now_local(root) - dt.timedelta(hours=float(hours))

    files_to_scan: list[Path] = []
    if include_archive:
        arch_dir = archive_dir_for(events_file)
        if arch_dir.exists():
            min_ym = ""
            if since_date:
                min_ym = str(since_date)[:7]
            elif cutoff_ts is not None:
                min_ym = cutoff_ts.strftime("%Y-%m")
            for p in sorted(arch_dir.glob("events-*.jsonl")):
                stem = p.stem  # events-YYYY-MM
                ym = stem[len("events-") :]
                if min_ym and ym < min_ym:
                    continue
                files_to_scan.append(p)
    if events_file.exists():
        files_to_scan.append(events_file)

    if not files_to_scan:
        return []

    out: list[dict[str, Any]] = []
    for fpath in files_to_scan:
        for s in _iter_jsonl_lines(fpath):
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if domain and ev.get("domain") != domain:
                continue
            if since_date and str(ev.get("date") or "") < since_date:
                continue
            if cutoff_ts is not None:
                ts_raw = str(ev.get("ts") or "")
                try:
                    ev_dt = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if ev_dt.tzinfo is None:
                        ev_dt = ev_dt.replace(tzinfo=tz)
                    if ev_dt < cutoff_ts:
                        continue
                except Exception:
                    pass
            out.append(ev)

    if limit is not None and limit > 0 and len(out) > limit:
        return out[-limit:]
    return out


def format_event_line(ev: dict[str, Any]) -> str:
    ts = str(ev.get("ts") or "")
    stamp = f"{ts[5:10]} {ts[11:16]}" if len(ts) >= 16 else str(ev.get("date") or "")
    dom = ev.get("domain") or "misc"
    src = ev.get("source") or ""
    tag = f"{dom}/{src}" if (src and src != dom) else dom
    return f"- [{stamp} | {tag}] {ev.get('summary') or ev.get('type')}"


def project_recent_lines(
    hours: float = 48.0,
    limit: int = 8,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
) -> list[str]:
    """Project recent structured events into compact bullet lines."""
    evs = read_events(hours=hours, limit=limit, events_file=events_file, root=root)
    return [format_event_line(e) for e in evs]


def project_journal_candidates(
    since_date: str | None = None,
    days: int = 3,
    events_file: Path = EVENTS_FILE,
    root: Path = ROOT,
) -> dict[str, list[dict[str, Any]]]:
    """Group recent events by YYYY-MM-DD for sleep-time journal proposal drafting."""
    if not since_date:
        since_date = (now_local(root).date() - dt.timedelta(days=days)).isoformat()
    evs = read_events(since_date=since_date, events_file=events_file, root=root)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for ev in evs:
        d = str(ev.get("date") or "")[:10]
        if d:
            grouped.setdefault(d, []).append(ev)
    return grouped


def cmd_emit(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = json.loads(args.payload) if args.payload else {}
    ev = emit(
        source=args.source,
        domain=args.domain,
        ev_type=args.type,
        summary=args.summary,
        payload=payload,
        date_str=args.date or None,
    )
    print(json.dumps(ev, ensure_ascii=False))
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    evs = read_events(domain=args.domain or None, limit=args.limit)
    if args.json:
        print(json.dumps(evs, ensure_ascii=False, indent=2))
        return 0
    if not evs:
        print("(No events recorded yet)")
        return 0
    for ev in evs:
        print(format_event_line(ev))
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    lines = project_recent_lines(hours=args.hours, limit=args.limit)
    if not lines:
        print(f"No structured events in the last {args.hours:g} hours.")
        return 0
    print(f"=== Event Stream Projection (last {args.hours:g}h, {len(lines)} item(s)) ===")
    for ln in lines:
        print(ln)
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    res = archive_old_events(keep_days=args.keep_days, events_file=EVENTS_FILE, root=ROOT)
    if res["archived"] == 0:
        print(f"No events older than {args.keep_days} day(s) (cutoff {res['cutoff_date']}; {res['kept']} active).")
    else:
        print(
            f"Archived {res['archived']} event(s) into {', '.join(res['months'])} "
            f"(cutoff {res['cutoff_date']}; {res['kept']} remain active)."
        )
    return 0


def cmd_selftest(_args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="endleaf_events_") as td:
        tf = Path(td) / "events.jsonl"
        fake_key = "sk-" + "1234567890" + "abcdefghij"
        fake_card = "4111" + "1111" + "1111" + "1111"
        e1 = emit(
            "cli",
            "habits",
            "checkin",
            f"Completed morning run token={fake_key}",
            {"card": fake_card, "minutes": 35},
            events_file=tf,
        )
        assert "[REDACTED_KEY]" in e1["summary"], f"Key redaction failed: {e1}"
        assert "[REDACTED_CARD]" in str(e1["payload"]["card"]), f"Card redaction failed: {e1}"

        emit(
            "vault",
            "project",
            "milestone",
            "Shipped Project Apollo v1 prototype",
            {"project": "apollo"},
            events_file=tf,
        )
        evs = read_events(hours=24, events_file=tf)
        assert len(evs) == 2
        lines = project_recent_lines(hours=24, limit=5, events_file=tf)
        assert len(lines) == 2
        grouped = project_journal_candidates(days=1, events_file=tf)
        assert sum(len(v) for v in grouped.values()) == 2

        # Monthly archival + transparent spanning read + fast tail
        old_date = (now_local(ROOT).date() - dt.timedelta(days=90)).isoformat()
        emit("cli", "project", "old_note", "Archived milestone", date_str=old_date, events_file=tf)
        arch_res = archive_old_events(keep_days=60, events_file=tf)
        assert arch_res["archived"] == 1 and arch_res["kept"] == 2, f"Archive failed: {arch_res}"
        assert len(read_events(events_file=tf, include_archive=False)) == 2
        assert len(read_events(events_file=tf, include_archive=True)) == 3
        fast = tail_event_lines_fast(tf, limit=2)
        assert len(fast) == 2 and "Apollo" in fast[-1]
    print("[PASS] event_bus selftest (append, redaction, query, projections, monthly archive, fast tail)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="endleaf Event Bus & Projections CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_em = sub.add_parser("emit", help="Append a structured event to data/events.jsonl")
    p_em.add_argument("--source", required=True)
    p_em.add_argument("--domain", required=True)
    p_em.add_argument("--type", required=True)
    p_em.add_argument("--summary", required=True)
    p_em.add_argument("--payload", default="")
    p_em.add_argument("--date", default="")
    p_em.set_defaults(func=cmd_emit)

    p_tl = sub.add_parser("tail", help="Show latest events")
    p_tl.add_argument("--limit", type=int, default=15)
    p_tl.add_argument("--domain", default="")
    p_tl.add_argument("--json", action="store_true")
    p_tl.set_defaults(func=cmd_tail)

    p_sm = sub.add_parser("summary", help="Show projected recent event lines")
    p_sm.add_argument("--hours", type=float, default=48.0)
    p_sm.add_argument("--limit", type=int, default=12)
    p_sm.set_defaults(func=cmd_summary)

    p_ar = sub.add_parser("archive", help="Rotate older events into data/events_archive/events-YYYY-MM.jsonl")
    p_ar.add_argument("--keep-days", type=int, default=60, help="Keep recent days in active events.jsonl (default: 60)")
    p_ar.set_defaults(func=cmd_archive)

    sub.add_parser("selftest", help="Run isolated unit tests").set_defaults(func=cmd_selftest)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
