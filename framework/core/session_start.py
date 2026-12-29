#!/usr/bin/env python3
"""IDE-Agnostic SessionStart Context Builder for endleaf.

Builds the Turn-0 bootstrap payload combining:
  - First-run onboarding trigger (ONLY when onboarding is uninitialized/pending;
    emits 0 tokens once completed or skipped)
  - Assistant persona model (`.agents/SOUL.md`, capped)
  - Working memory focus (`01_index/NOW.md`, capped, with staleness guard)
  - Optional live SQLite facts from enabled `providers`
  - Recent 48h structured event stream projection (`data/events.jsonl`)
  - Pending `00_inbox/` items and recently modified vault cards (last 7 days)
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    ROOT,
    atomic_write_json,
    configure_stdio_utf8,
    get_onboarding_status,
    list_soul_presets,
    load_config,
    load_json,
    now_local,
)
import event_bus  # noqa: E402
import providers  # noqa: E402

configure_stdio_utf8()

# Full Character Select banner is shown for at most N sessions / D days while onboarding
# stays pending; afterwards it degrades to a one-line hint so it never taxes every session.
ONBOARDING_FULL_BANNER_MAX_SESSIONS = 5
ONBOARDING_FULL_BANNER_MAX_DAYS = 7
ONBOARDING_NUDGE_FILE_REL = "data/onboarding_nudges.json"


def reset_onboarding_nudges(root: Path = ROOT) -> None:
    try:
        (root / ONBOARDING_NUDGE_FILE_REL).unlink(missing_ok=True)
    except OSError:
        pass


def _onboarding_nudge_state(root: Path, record: bool) -> tuple[int, float]:
    """Return (session_count_including_this_one, first_seen_epoch); persist when `record`."""
    path = root / ONBOARDING_NUDGE_FILE_REL
    data = load_json(path, default={}) or {}
    try:
        count = int(data.get("count") or 0) + 1
        first = float(data.get("first_epoch") or 0.0) or time.time()
    except (TypeError, ValueError):
        count, first = 1, time.time()
    if record:
        try:
            atomic_write_json(path, {"count": count, "first_epoch": round(first, 2)})
        except Exception:
            pass
    return count, first


def parse_card_frontmatter(text: str) -> tuple[str | None, str]:
    """Return (updated_date_str, body) from a Markdown card."""
    lines = text.splitlines()
    updated_str: str | None = None
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            ln = lines[idx].strip()
            if ln == "---":
                return updated_str, "\n".join(lines[idx + 1 :]).strip()
            if ln.startswith("updated:"):
                updated_str = ln.split(":", 1)[1].strip().strip("\"'")
    return updated_str, text.strip()


def collect_db_facts(today: dt.date, root: Path = ROOT) -> list[str]:
    """Collect compact live facts from enabled domain provider plugins (read-only)."""
    return providers.collect_all_live_facts(root=root, today=today)


def _build_onboarding_banner(status: str, root: Path) -> str:
    presets = list_soul_presets(root)
    lines: list[str] = [
        f"[FIRST-RUN ONBOARDING ACTIVE | status={status}]",
        "Follow `.agents/skills/onboarding/SKILL.md` for this user's first-run setup:",
        "- If the user's opening message is an urgent concrete task, complete their task first and add one light invite at the end.",
        "- Otherwise (greeting, `/onboarding`, or auto-launched setup), jump straight into Character Select (no meta-question).",
        "- Present the 5 starter companions below with Name, Intro, Core Compass, and Voice Line (DO NOT show 'Best for' labels) + Option 6 Custom/Remix + note that all names are starter placeholders renamable anytime.",
        "- Match the user's language naturally: if they greet in a non-English language, adapt the intros, compasses, voice lines, and resulting `.agents/SOUL.md` into that language.",
        "- After they pick, apply `.agents/SOUL.md` immediately and switch into that voice for the lightweight follow-up.",
    ]
    if presets:
        lines.append("\nStarter Companions (`framework/templates/souls/`):")
        for idx, p in enumerate(presets, start=1):
            lines.append(
                f"{idx}. **{p['default_name']}** (`{p['preset_id']}`) — {p['intro']}\n"
                f"   Compass: {p['compass']}\n"
                f'   Sample: "{p["sample"]}"'
            )
        lines.append("6. **Custom / Remix** — Build your own from scratch or blend two companions.")
    return "\n".join(lines)


def build_context(root: Path = ROOT, *, record_nudge: bool = True) -> str:
    cfg = load_config(root)
    ws_cfg = cfg.get("workspace") or {}
    soul_cap = int(ws_cfg.get("soul_soft_cap_chars") or 1500)
    now_cap = int(ws_cfg.get("now_soft_cap_chars") or 2000) + 200

    now = now_local(root)
    today = now.date()
    weekday = now.strftime("%A")
    parts: list[str] = [
        f"[Vault Session Bootstrap | {now.strftime('%Y-%m-%d')} {weekday}]",
    ]

    # 0a. First-run onboarding trigger (0 tokens once 'completed'/'skipped'; auto-degrades if ignored)
    ob_status = get_onboarding_status(root)
    if ob_status in ("uninitialized", "pending"):
        count, first_epoch = _onboarding_nudge_state(root, record_nudge)
        age_days = (time.time() - first_epoch) / 86400.0
        if count <= ONBOARDING_FULL_BANNER_MAX_SESSIONS and age_days <= ONBOARDING_FULL_BANNER_MAX_DAYS:
            parts.append(_build_onboarding_banner(ob_status, root))
        else:
            parts.append(
                "[Onboarding pending | low-priority] The user has not picked a companion persona yet. "
                "Do not push it. Only if a natural opening appears, mention once that `/onboarding` picks one "
                "(or `python3 framework/core/vault.py onboarding --status skipped` silences this note)."
            )

    # 0b. Assistant persona model (.agents/SOUL.md)
    soul_file = root / ".agents" / "SOUL.md"
    if soul_file.exists():
        _, soul_text = parse_card_frontmatter(soul_file.read_text(encoding="utf-8", errors="replace"))
        if len(soul_text) > soul_cap:
            soul_text = soul_text[:soul_cap] + "\n...(truncated; read `.agents/SOUL.md` for full text)"
        if soul_text:
            parts.append(soul_text)

    # 1. Working memory (01_index/NOW.md) + staleness guard
    now_file = root / "01_index" / "NOW.md"
    if now_file.exists():
        raw_now = now_file.read_text(encoding="utf-8", errors="replace")
        now_updated, content = parse_card_frontmatter(raw_now)
        if len(content) > now_cap:
            content = content[:now_cap] + "\n...(truncated; read `01_index/NOW.md` directly)"
        if content:
            parts.append(content)

        stale_reasons: list[str] = []
        if now_updated:
            try:
                upd_d = dt.date.fromisoformat(now_updated[:10])
                age_d = (today - upd_d).days
                if age_d >= 3:
                    stale_reasons.append(f"NOW.md last updated {now_updated} ({age_d}d ago)")
            except ValueError:
                pass
        now_mtime = now_file.stat().st_mtime
        newer_dbs: list[str] = []
        for label, rel_db in providers.get_all_watched_dbs(root).items():
            p = root / rel_db
            if p.exists() and p.stat().st_mtime > now_mtime + 3600:
                newer_dbs.append(label)
        if newer_dbs:
            stale_reasons.append(f"provider DBs updated after NOW.md: {', '.join(newer_dbs)}")
        if stale_reasons:
            parts.append(
                "WARNING [Potentially Stale Focus]: "
                + "; ".join(stale_reasons)
                + ". Prefer live provider facts below for numeric truth."
            )

    # 2. Live provider facts (pluggable, empty by default)
    db_facts = collect_db_facts(today, root=root)
    if db_facts:
        parts.append("## Live Provider Facts\n" + "\n".join(db_facts))

    # 3. Recent 48h structured event stream projection
    ev_lines = event_bus.project_recent_lines(
        hours=48.0,
        limit=8,
        events_file=root / "data" / "events.jsonl",
        root=root,
    )
    if ev_lines:
        parts.append("## Recent Event Projection (48h)\n" + "\n".join(ev_lines))

    # 4. Pending items in 00_inbox/
    inbox_dir = root / "00_inbox"
    if inbox_dir.exists():
        pending = [
            p.name
            for p in sorted(inbox_dir.iterdir())
            if p.name != "README.md" and not p.name.startswith(".")
        ]
        if pending:
            parts.append(f"[00_inbox pending ({len(pending)})]: " + ", ".join(pending[:10]))

    # 5. Recently updated vault files (last 7 days)
    cutoff = now.timestamp() - 7 * 86400
    recent: list[tuple[float, str]] = []
    for folder in ("02_profile", "03_areas", "04_entities", "05_projects", "06_logs"):
        base = root / folder
        if not base.exists():
            continue
        for p in base.rglob("*.md"):
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                recent.append((mtime, p.relative_to(root).as_posix()))

    if recent:
        recent.sort(reverse=True)
        top_recent = [
            f"{rel} ({dt.date.fromtimestamp(ts).isoformat()})"
            for ts, rel in recent[:8]
        ]
        parts.append("[Updated in last 7d]: " + " | ".join(top_recent))

    parts.append(
        '[Retrieval Hints]: Look up people/assets in `01_index/ENTITIES.md`, full vault map in `01_index/DIRECTORY.md`, '
        'recent cross-session turns in `data/recent_turns_ring.json`, or run `python3 framework/core/vault.py recall "<query>"`.'
    )
    return "\n\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build endleaf SessionStart context")
    parser.add_argument("--print", dest="print_plain", action="store_true", help="Print plain markdown context")
    args = parser.parse_args()
    print(build_context(record_nudge=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
