#!/usr/bin/env python3
"""Unified Lifecycle Hook Runner for all 5 supported IDEs.

Single entry point invoked by Antigravity, Claude Code, OpenAI Codex, WorkBuddy,
and Cursor hook configs:

    python3 -X utf8 framework/core/hook_runner.py --ide <ide> --event <session_start|pre_turn|stop>

Reads IDE-specific JSON from stdin (non-blocking), delegates to the IDE-agnostic
core engines (`session_start.py` / `context_sync_hook.py`), and prints the exact
JSON envelope expected by the calling IDE. Never raises or blocks an IDE turn.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import ROOT, configure_stdio_utf8  # noqa: E402
from adapters import SUPPORTED_IDES, format_hook_output, normalize_hook_input  # noqa: E402
import context_sync_hook  # noqa: E402
import session_start  # noqa: E402

configure_stdio_utf8()


def read_stdin_json_nonblocking(timeout_sec: float = 0.25) -> dict[str, Any]:
    """Read hook JSON from stdin without hanging in interactive shells."""
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    buf: list[str] = []

    def _reader() -> None:
        try:
            buf.append(sys.stdin.read())
        except Exception:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout_sec)
    if not buf:
        return {}
    raw = buf[0].strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def dispatch_hook(
    ide: str,
    event: str,
    raw_payload: dict[str, Any],
    *,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Execute hook event and return IDE-specific response dict."""
    req = normalize_hook_input(ide, event, raw_payload)
    wm_file = root / "data" / "session_watermarks.json"
    events_file = root / "data" / "events.jsonl"
    ring_file = root / "data" / "recent_turns_ring.json"

    if event == "session_start":
        msg = session_start.build_context(root=root)
        sid = req.session_id or ("doubao-work-default" if ide == "doubao-work" else "")
        if sid:
            try:
                context_sync_hook.record_baseline(
                    sid,
                    root=root,
                    wm_file=wm_file,
                    events_file=events_file,
                    transcript_path=req.transcript_path,
                    ide=ide,
                )
            except Exception:
                pass
        return format_hook_output(ide, event, msg, root=root, session_id=sid)

    if event == "pre_turn":
        sid = req.session_id or ("doubao-work-default" if ide == "doubao-work" else "")
        delta = context_sync_hook.compute_pre_turn_delta(
            sid,
            ide=ide,
            initial_num_steps=req.initial_num_steps,
            user_prompt=req.user_prompt,
            transcript_path=req.transcript_path,
            root=root,
            wm_file=wm_file,
            events_file=events_file,
        )
        return format_hook_output(ide, event, delta, root=root, session_id=sid)

    if event == "stop":
        sid = req.session_id or ("doubao-work-default" if ide == "doubao-work" else "")
        if sid:
            context_sync_hook.handle_stop(
                sid,
                ide=ide,
                transcript_path=req.transcript_path,
                last_assistant_message=req.last_assistant_message,
                root=root,
                wm_file=wm_file,
                events_file=events_file,
                ring_file=ring_file,
            )
        return format_hook_output(ide, event, None, root=root, session_id=sid)

    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified Multi-IDE Lifecycle Hook Runner")
    parser.add_argument("--ide", choices=list(SUPPORTED_IDES), required=True)
    parser.add_argument("--event", choices=["session_start", "pre_turn", "stop"], required=True)
    parser.add_argument(
        "--session",
        default="",
        help="Explicit session id (overrides IDE payload). Use one stable id per task for IDEs without native session ids, e.g. Doubao Work.",
    )
    args = parser.parse_args()

    try:
        raw_payload = read_stdin_json_nonblocking()
        if args.session.strip():
            raw_payload = dict(raw_payload)
            raw_payload["_session_override"] = args.session.strip()
        out = dispatch_hook(args.ide, args.event, raw_payload)
        if args.ide == "doubao-work":
            plain = str(out.get("plainText") or "").strip()
            if plain:
                print(plain)
        else:
            print(json.dumps(out, ensure_ascii=False))
    except Exception:
        if args.ide != "doubao-work":
            fallback = {"continue": True} if (args.ide == "cursor" and args.event == "pre_turn") else {}
            print(json.dumps(fallback, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
