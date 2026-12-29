#!/usr/bin/env python3
"""Offline 5-Stage Deterministic Episode Miner for endleaf.

Zero-LLM, zero-external-dependency Python preprocessor that scans local IDE
session transcripts (read-only) matching the active workspace, strips system/tool/code
noise, redacts PII/secrets, patches short-reply context, applies budgeted signal
sampling, and emits a compact behavioral digest for Sleep-Time reviews.

Supports Antigravity, Claude Code, OpenAI Codex, WorkBuddy, and Cursor JSONL logs.

Usage:
    python3 framework/core/episode_miner.py [--days 7] [--budget 10000] [--json]
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import ROOT, configure_stdio_utf8, get_timezone, get_user_name, now_local, redact_text  # noqa: E402
from transcripts import discover_transcript_files, parse_transcript_file  # noqa: E402

configure_stdio_utf8()

CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
URL_RE = re.compile(r"https?://\S+")
SLASH_ONLY_RE = re.compile(r"^/[a-zA-Z0-9_-]+(?:\s+.*)?$")
TRIVIAL_ACK_RE = re.compile(
    r"^(?:ok|okay|yes|yep|yeah|no|nope|sure|thanks|thx|got it|sounds good|continue|go ahead|done|good night|morning|"
    r"好|好的|行|嗯|收到|继续|可以|没问题|是的|对|谢谢)[!！。.~～?？\s]*$",
    re.IGNORECASE,
)

AUTOMATION_PROMPT_SIGS = (
    "[Isolated Worker Mandate",
    "[Scheduled Review]",
    "[Sleep-Time Synthesis]",
)

# Deterministic multilingual behavioral signal vocabularies (English + CJK)
CORRECTION_KWS = (
    "no,", "not what i meant", "actually i", "wrong", "misunderstood", "stop doing",
    "don't ", "do not ", "never ", "instead of", "i'd rather", "prefer not",
    "不是", "错了", "不对", "理解偏", "误解", "其实我", "不要", "别给我",
)
EMOTION_KWS = (
    "tired", "exhausted", "frustrated", "anxious", "stressed", "overwhelmed",
    "excited", "relieved", "burnt out", "burnout", "insomnia", "stuck", "annoyed",
    "happy", "proud", "drained", "conflicted", "worried",
    "累", "烦", "焦虑", "内耗", "压力", "崩溃", "纠结", "开心", "兴奋", "迷茫",
)
PREFERENCE_KWS = (
    "i prefer", "i hate", "i love", "my rule", "non-negotiable", "trade-off",
    "tradeoff", "priority", "decided to", "giving up", "switching to", "principle",
    "喜欢", "讨厌", "决定", "取舍", "底线", "原则", "习惯", "宁愿",
)
PEOPLE_KWS = (
    "my boss", "manager", "founder", "colleague", "coworker", "partner",
    "wife", "husband", "parents", "mom", "dad", "friend", "teammate", "client",
    "老板", "同事", "朋友", "家人", "合伙人", "父母",
)
ENGINEERING_NOISE_KWS = (
    "traceback", "syntaxerror", "sqlite", "json", "css", "html", "api", "pytest",
    "unittest", "docker", "npm", "git commit", "hook", "transcript", "regex",
    "报错", "脚本", "接口", "代码", "部署",
)


def extract_last_question(assistant_text: str, max_chars: int = 80) -> str:
    """Extract the final question sentence from the preceding assistant message."""
    if not assistant_text:
        return ""
    tail = assistant_text.strip()[-450:]
    tail = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", tail)
    tail = re.sub(r"[*`#>]", "", tail)
    parts = re.split(r"[\n.。！!]+", tail)
    for part in reversed(parts):
        cand = part.strip()
        if ("?" in cand or "？" in cand) and len(cand) >= 4:
            q_idx = max(cand.rfind("?"), cand.rfind("？"))
            q = cand[: q_idx + 1].strip()
            if len(q) > max_chars:
                q = "..." + q[-(max_chars - 3) :]
            return q
    return ""


def fold_code_and_long_pastes(text: str) -> str:
    """Collapse code fences, URLs, and raw log/JSON dumps."""
    s = CODE_FENCE_RE.sub(lambda m: f"[code block, ~{len(m.group(0))} chars]", text)
    s = URL_RE.sub("[URL]", s)

    out_paras: list[str] = []
    for para in re.split(r"\n{2,}", s):
        p = para.strip()
        if not p:
            continue
        if len(p) > 500 and (
            p.count("{") + p.count("}") >= 6
            or "Traceback (" in p
            or p.count("\n") >= 10
        ):
            out_paras.append(f"[pasted log/text, ~{len(p)} chars]")
            continue
        out_paras.append(p)
    s = "\n".join(out_paras)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    return s


def score_utterance(text: str) -> tuple[int, list[str]]:
    """Deterministic behavioral signal scoring (0 Token)."""
    low = text.lower()
    score = 0
    hits: list[str] = []

    if any(k in low for k in CORRECTION_KWS):
        score += 3
        hits.append("correction")
    if any(k in low for k in EMOTION_KWS):
        score += 3
        hits.append("emotion")
    if any(k in low for k in PREFERENCE_KWS):
        score += 3
        hits.append("tradeoff")
    if any(k in low for k in PEOPLE_KWS):
        score += 2
        hits.append("people")
    if 25 <= len(text) <= 280:
        score += 2

    if not hits and any(k in low for k in ENGINEERING_NOISE_KWS):
        score -= 1

    return score, hits


def _workspace_path_variants(workspace_hint: str) -> set[str]:
    norm = workspace_hint.replace("\\", "/").rstrip("/").lower()
    if not norm:
        return set()
    return {
        norm,
        norm.replace("/", "\\"),
        norm.replace("/", "\\\\"),
        norm.replace(":", "%3a"),
    }


def workspace_matches(raw_blob: str, workspace_hint: str) -> bool:
    """True only when the FULL workspace path appears with a clean right boundary.

    A bare folder-name match is intentionally rejected: names like `vault` or `notes`
    would otherwise pull unrelated projects' conversations into sleep-time proposals.
    `/home/alex/vault` must not match `/home/alex/vault-old`, but does match
    `/home/alex/vault/notes.md` or a JSON-escaped Windows path.
    """
    low = raw_blob.lower()
    for variant in _workspace_path_variants(workspace_hint):
        start = 0
        while True:
            idx = low.find(variant, start)
            if idx < 0:
                break
            nxt = low[idx + len(variant) : idx + len(variant) + 1]
            if not nxt or not (nxt.isalnum() or nxt in "_-"):
                return True
            start = idx + 1
    return False


def encoded_dir_matches(transcript_path: Path, workspace_hint: str) -> bool:
    """Match per-project log dirs that encode the cwd (Claude Code / WorkBuddy style).

    e.g. `/Users/alex/endleaf` -> `-Users-alex-endleaf`,
         `D:\\work\\endleaf` -> `D--work-endleaf`.
    Requires an exact (case-insensitive) match of the whole encoded path.
    """
    norm = workspace_hint.replace("\\", "/").rstrip("/").lower()
    if not norm:
        return False
    encoded = re.sub(r"[^a-z0-9]", "-", norm)
    return re.sub(r"[^a-z0-9]", "-", transcript_path.parent.name.lower()) == encoded


def transcript_session_id(transcript_path: Path) -> str:
    """Antigravity stores `<brain>/<session-id>/.system_generated/logs/transcript.jsonl`;
    Claude Code / Codex / WorkBuddy name the JSONL file after the session id."""
    if transcript_path.name == "transcript.jsonl" and len(transcript_path.parents) >= 4:
        return transcript_path.parents[2].name
    return transcript_path.stem


def load_workspace_session_ids(root: Path = ROOT) -> set[str]:
    """Session ids that fired lifecycle hooks inside THIS workspace (exact attribution).

    Some clients (e.g. headless CLI runs) never write the workspace path into their logs;
    hook watermarks prove which sessions actually ran here without any guessing.
    """
    try:
        data = json.loads((root / "data" / "session_watermarks.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return set()
    return {str(k).strip().lower() for k in data.keys()} if isinstance(data, dict) else set()


def mine_episodes(
    workspace_hint: str = str(ROOT),
    days: int = 7,
    budget_chars: int = 10000,
    extra_dirs: list[Path] | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    tz = get_timezone(root)
    now_dt = now_local(root)
    cutoff_dt = now_dt - dt.timedelta(days=days)
    cutoff_epoch = cutoff_dt.timestamp()

    raw_bytes_scanned = 0
    convs_scanned = 0
    convs_matched = 0

    all_human_timestamps: list[dt.datetime] = []
    ide_turn_counts: dict[str, int] = collections.Counter()
    episodes_by_conv: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    discovered = discover_transcript_files(root=root, extra_dirs=extra_dirs)
    hooked_session_ids = load_workspace_session_ids(root)
    if not discovered:
        return {
            "telemetry": {
                "window": f"{cutoff_dt:%Y-%m-%d} ~ {now_dt:%Y-%m-%d}",
                "raw_bytes_scanned": 0,
                "output_chars": 0,
                "compression_pct": 0.0,
                "convs_matched": 0,
                "total_human_turns": 0,
                "kept_turns": 0,
                "total_cleaned_turns": 0,
                "sampled": False,
                "budget_chars": budget_chars,
                "time_buckets": {
                    "late_night_01_06": 0,
                    "morning_06_12": 0,
                    "afternoon_12_19": 0,
                    "evening_19_01": 0,
                    "weekend_turns": 0,
                },
                "ide_turns": {},
                "signal_hits": {},
            },
            "lines": [],
            "episodes": [],
        }

    # Sort by mtime
    sortable: list[tuple[float, str, Path]] = []
    for ide_label, tf in discovered:
        try:
            st = tf.stat()
            if st.st_mtime >= cutoff_epoch:
                sortable.append((st.st_mtime, ide_label, tf))
        except OSError:
            continue
    sortable.sort(key=lambda x: x[0])

    for _, ide_label, tf in sortable:
        convs_scanned += 1
        try:
            raw_text = tf.read_text(encoding="utf-8", errors="replace")
            st_size = tf.stat().st_size
        except OSError:
            continue

        if not (
            transcript_session_id(tf).lower() in hooked_session_ids
            or workspace_matches(raw_text, workspace_hint)
            or encoded_dir_matches(tf, workspace_hint)
        ):
            continue

        events = parse_transcript_file(tf)
        if not any(e.role == "user" for e in events):
            continue

        convs_matched += 1
        raw_bytes_scanned += st_size
        conv_id = tf.stem[:8] if tf.name != "transcript.jsonl" else tf.parent.parent.parent.name[:8]

        last_assistant_text = ""
        conv_items: list[dict[str, Any]] = []

        for ev in events:
            if ev.role == "assistant":
                if ev.text:
                    last_assistant_text = ev.text
                    if conv_items:
                        conv_items[-1]["had_assistant_after"] = True
                continue
            if ev.role != "user":
                continue

            ep = ev.epoch
            if ep is None:
                continue
            ts_dt = dt.datetime.fromtimestamp(ep, tz=tz)
            if ts_dt < cutoff_dt:
                continue

            raw_user = ev.text.strip()
            if not raw_user:
                continue
            if any(sig in raw_user for sig in AUTOMATION_PROMPT_SIGS):
                continue

            all_human_timestamps.append(ts_dt)

            if SLASH_ONLY_RE.match(raw_user) and len(raw_user.split()) <= 2:
                continue

            cleaned = fold_code_and_long_pastes(raw_user)
            cleaned = redact_text(cleaned, include_phone=True)
            if not cleaned or TRIVIAL_ACK_RE.match(cleaned):
                continue

            q_ctx = ""
            if len(cleaned) < 24 and last_assistant_text:
                q_ctx = extract_last_question(last_assistant_text, max_chars=80)

            tags: list[str] = []
            if ev.attachment_count > 0:
                tags.append(f"attachments:{ev.attachment_count}")

            # Micro-burst merge (within 120s, no assistant reply in between)
            if (
                conv_items
                and (ts_dt - conv_items[-1]["ts_dt"]).total_seconds() <= 120
                and not conv_items[-1].get("had_assistant_after")
                and len(conv_items[-1]["text"]) + len(cleaned) <= 320
                and not q_ctx
            ):
                conv_items[-1]["text"] = conv_items[-1]["text"] + " ; " + cleaned
            else:
                conv_items.append(
                    {
                        "conv_id": conv_id,
                        "ide": ide_label,
                        "ts_dt": ts_dt,
                        "ts": ts_dt.strftime("%m-%d %H:%M"),
                        "text": cleaned,
                        "tags": tags,
                        "q_ctx": q_ctx,
                        "had_assistant_after": False,
                    }
                )

        for item in conv_items:
            sc, hits = score_utterance(item["text"])
            item["score"] = sc
            item["hits"] = hits
            episodes_by_conv[conv_id].append(item)
            ide_turn_counts[ide_label] += 1

    all_items: list[dict[str, Any]] = [
        item for items in episodes_by_conv.values() for item in items
    ]
    all_items.sort(key=lambda x: x["ts_dt"])

    def format_line(it: dict[str, Any]) -> str:
        tag_str = ("[" + ",".join(it["tags"]) + "] ") if it["tags"] else ""
        hit_str = ("|" + "/".join(it["hits"])) if it["hits"] else ""
        q_str = f'(replying to: "{it["q_ctx"]}") ' if it.get("q_ctx") else ""
        return f"- [{it['ts']} | {it['ide']}{hit_str}] {tag_str}{q_str}{it['text']}"

    total_formatted_chars = sum(len(format_line(it)) + 1 for it in all_items)
    sampled = False

    if total_formatted_chars <= budget_chars:
        selected = all_items
    else:
        sampled = True
        num_convs = max(1, len(episodes_by_conv))
        per_conv_floor = max(600, budget_chars // (2 * num_convs))
        chosen_keys: set[tuple[str, str, str]] = set()
        selected = []
        used_chars = 0

        def item_key(it: dict[str, Any]) -> tuple[str, str, str]:
            return (it["conv_id"], it["ts"], it["text"][:40])

        for _, items in episodes_by_conv.items():
            ranked = sorted(items, key=lambda x: (x["score"], len(x["text"])), reverse=True)
            c_used = 0
            for it in ranked:
                ln_len = len(format_line(it)) + 1
                if c_used + ln_len > per_conv_floor and c_used > 0:
                    continue
                if used_chars + ln_len > budget_chars:
                    break
                chosen_keys.add(item_key(it))
                selected.append(it)
                c_used += ln_len
                used_chars += ln_len

        remaining = [it for it in all_items if item_key(it) not in chosen_keys]
        remaining.sort(key=lambda x: (x["score"], x["ts_dt"].timestamp()), reverse=True)
        for it in remaining:
            ln_len = len(format_line(it)) + 1
            if used_chars + ln_len > budget_chars:
                continue
            selected.append(it)
            used_chars += ln_len

        selected.sort(key=lambda x: x["ts_dt"])

    late_night = sum(1 for t in all_human_timestamps if 1 <= t.hour < 6)
    morning = sum(1 for t in all_human_timestamps if 6 <= t.hour < 12)
    afternoon = sum(1 for t in all_human_timestamps if 12 <= t.hour < 19)
    evening = sum(1 for t in all_human_timestamps if t.hour >= 19 or t.hour == 0)
    weekend = sum(1 for t in all_human_timestamps if t.weekday() >= 5)

    hit_counts: dict[str, int] = collections.Counter()
    for it in all_items:
        for h in it["hits"]:
            hit_counts[h] += 1

    lines_out = [format_line(it) for it in selected]
    output_chars = sum(len(ln) + 1 for ln in lines_out)
    compression_pct = (
        round((1.0 - output_chars / max(1, raw_bytes_scanned)) * 100.0, 2)
        if raw_bytes_scanned > 0
        else 0.0
    )

    telemetry = {
        "window": f"{cutoff_dt:%Y-%m-%d} ~ {now_dt:%Y-%m-%d}",
        "raw_bytes_scanned": raw_bytes_scanned,
        "output_chars": output_chars,
        "compression_pct": compression_pct,
        "convs_matched": convs_matched,
        "total_human_turns": len(all_human_timestamps),
        "kept_turns": len(selected),
        "total_cleaned_turns": len(all_items),
        "sampled": sampled,
        "budget_chars": budget_chars,
        "time_buckets": {
            "late_night_01_06": late_night,
            "morning_06_12": morning,
            "afternoon_12_19": afternoon,
            "evening_19_01": evening,
            "weekend_turns": weekend,
        },
        "ide_turns": dict(ide_turn_counts),
        "signal_hits": dict(hit_counts),
    }

    return {
        "telemetry": telemetry,
        "lines": lines_out,
        "episodes": [
            {
                "ts": it["ts"],
                "conv_id": it["conv_id"],
                "ide": it["ide"],
                "score": it["score"],
                "hits": it["hits"],
                "tags": it["tags"],
                "q_ctx": it["q_ctx"],
                "text": it["text"],
            }
            for it in selected
        ],
    }


def render_markdown(result: dict[str, Any], root: Path = ROOT) -> str:
    t = result["telemetry"]
    tb = t["time_buckets"]
    total_h = max(1, t["total_human_turns"])
    late_pct = round(tb["late_night_01_06"] * 100.0 / total_h, 1)
    wknd_pct = round(tb["weekend_turns"] * 100.0 / total_h, 1)
    ides_str = " / ".join(f"{k}:{v}" for k, v in t["ide_turns"].items()) or "none"
    hits_str = " / ".join(f"{k}:{v}" for k, v in t["signal_hits"].items()) or "none"
    mode_str = (
        f"budget-sampled ({t['kept_turns']}/{t['total_cleaned_turns']} turns, cap {t['budget_chars']} chars)"
        if t["sampled"]
        else f"lossless ({t['kept_turns']} turns)"
    )
    user_name = get_user_name(root)

    header = [
        f"=== Cross-Session Behavioral Episodes for {user_name} ({t['window']}) ===",
        f"- Compression: {t['raw_bytes_scanned']/1024:.1f} KB raw logs -> {t['output_chars']} chars ({t['compression_pct']}% reduction) | {mode_str}",
        f"- Coverage: {t['convs_matched']} workspace session(s) | {t['total_human_turns']} human turn(s) | Sources: {ides_str}",
        f"- Activity rhythm: Late night (01-06) {tb['late_night_01_06']} ({late_pct}%) | Morning {tb['morning_06_12']} | Afternoon {tb['afternoon_12_19']} | Evening {tb['evening_19_01']} | Weekend {wknd_pct}%",
        f"- Signal hits: {hits_str}",
        "",
        "--- Chronological Cleaned Utterances ---",
    ]
    return "\n".join(header + result["lines"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline 5-Stage Episode Miner for Sleep-Time Reviews")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    parser.add_argument("--budget", type=int, default=10000, help="Hard character cap for output (default: 10000)")
    parser.add_argument("--workspace", default=str(ROOT), help="Workspace path filter")
    parser.add_argument("--extra-dir", action="append", default=[], help="Extra directory of JSONL transcripts to scan")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of compact Markdown")
    args = parser.parse_args()

    res = mine_episodes(
        workspace_hint=args.workspace,
        days=max(1, args.days),
        budget_chars=max(1000, args.budget),
        extra_dirs=[Path(d).expanduser() for d in args.extra_dir] or None,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
