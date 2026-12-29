#!/usr/bin/env python3
"""endleaf Vault CLI: Init + Adapter Sync + SQLite FTS5 Search + Doctor + Propose + Selftest.

Zero third-party dependencies (Python 3.10+ stdlib + built-in SQLite FTS5).

Usage:
    python3 framework/core/vault.py version
    python3 framework/core/vault.py init [--name NAME] [--tz UTC] [--ides all] [--soul sloane] [--launch auto] [--non-interactive]
    python3 framework/core/vault.py soul list
    python3 framework/core/vault.py soul apply <sloane|arthur|wren|juno|cole> [--name CustomName]
    python3 framework/core/vault.py skill list
    python3 framework/core/vault.py skill override <name> [--force]
    python3 framework/core/vault.py onboarding --status <pending|completed|skipped> [--assistant-name NAME] [--preset ID]
    python3 framework/core/vault.py sync-adapters [--ides antigravity,claude-code,codex,workbuddy,cursor,doubao-work]
    python3 framework/core/vault.py export-skills [--out data/skill_bundles]
    python3 framework/core/vault.py scan-secrets [--staged]
    python3 framework/core/vault.py migrate
    python3 framework/core/vault.py upgrade [--from ARCHIVE_OR_DIR | --repo OWNER/NAME] [--version TAG] [--dry-run]
    python3 framework/core/vault.py reindex
    python3 framework/core/vault.py recall "<query>" [--tag TAG] [--archive] [--limit 10]
    python3 framework/core/vault.py stats
    python3 framework/core/vault.py doctor
    python3 framework/core/vault.py propose [--days 2]
    python3 framework/core/vault.py backup
    python3 framework/core/vault.py selftest
"""

from __future__ import annotations

import argparse
import ast
import copy
import datetime as dt
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    CONSOLE_PY,
    DEFAULT_CONFIG,
    ROOT,
    SECRET_SCAN_ALLOW_PRAGMA,
    SUBPROC_FLAGS,
    _deep_merge,
    apply_soul_preset,
    atomic_write_json,
    atomic_write_text,
    configure_stdio_utf8,
    detect_installed_ides,
    detect_launchable_clis,
    detect_local_timezone,
    get_framework_version,
    get_onboarding_status,
    list_soul_presets,
    load_config,
    load_json,
    now_local,
    scan_text_for_secrets,
    zoneinfo_available,
)
from adapters import (  # noqa: E402
    SUPPORTED_IDES,
    check_skill_mirrors,
    resolve_effective_skills,
    sync_enabled_adapters,
)
import event_bus  # noqa: E402
import memory_guard  # noqa: E402
import migrations  # noqa: E402
import providers  # noqa: E402
import session_start  # noqa: E402
import upgrade  # noqa: E402

configure_stdio_utf8()

ACTIVE_LAYERS: list[tuple[str, str]] = [
    ("01_index", "L1 Index Layer"),
    ("02_profile", "L2 Core Profile"),
    ("03_areas", "L2 Life & Work Areas"),
    ("04_entities", "L2 Entities"),
    ("05_projects", "L2 Active Projects"),
    ("06_logs", "L3 Append-Only Logs"),
]

ARCHIVE_DIR = "07_archive"
INBOX_DIR = "00_inbox"
DIRECTORY_FILE = ROOT / "01_index" / "DIRECTORY.md"
INDEX_DB = ROOT / "data" / "vault_index.db"

IGNORED_REL_PATHS = {
    "01_index/DIRECTORY.md",
    "00_inbox/README.md",
}

ALLOWED_ROOT_ENTRIES = {
    ".agents",
    ".claude",
    ".codebuddy",
    ".codex",
    ".cursor",
    ".git",
    ".github",
    ".gitignore",
    ".user_skills",
    ".workbuddy",
    "00_inbox",
    "01_index",
    "02_profile",
    "03_areas",
    "04_entities",
    "05_projects",
    "06_logs",
    "07_archive",
    "AGENTS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "CODEBUDDY.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
    "SECURITY.md",
    "WORKBUDDY.md",
    "adapters",
    "agent_os.example.json",
    "agent_os.json",
    "data",
    "framework",
    "plugins",
    "skills",
}

VALID_TYPES = {"index", "profile", "area", "person", "asset", "project", "log"}
VALID_STATUSES = {"active", "paused", "completed", "reference", "archived"}
VALID_SENSITIVITIES = {"low", "medium", "high"}

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")
DATE_HEADER_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})\s*$")
PATH_REF_RE = re.compile(
    r"`((?:0[0-7]_[a-z]+|framework|skills|plugins|adapters|data|\.agents)/[^`\s:*?<>|\"]+\.[a-zA-Z0-9]+)`"
)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse simple YAML frontmatter without external dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in lines[1:end_idx]:
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if current_list_key and re.match(r"^\s*-\s+", line):
            item = re.sub(r"^\s*-\s+", "", line).strip().strip("\"'")
            meta.setdefault(current_list_key, []).append(item)
            continue

        current_list_key = None
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()

        if val == "":
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            if not inner:
                meta[key] = []
            else:
                meta[key] = [
                    x.strip().strip("\"'")
                    for x in inner.split(",")
                    if x.strip().strip("\"'")
                ]
        else:
            meta[key] = val.strip("\"'")

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def tokenize_for_index(text: str) -> str:
    """Emit space-separated ASCII words + CJK unigrams & overlapping bigrams for FTS5."""
    low = (text or "").lower()
    tokens: list[str] = ASCII_TOKEN_RE.findall(low)
    for m in CJK_RUN_RE.finditer(low):
        run = m.group(0)
        tokens.extend(list(run))
        if len(run) >= 2:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return " ".join(tokens)


def extract_query_terms(query: str) -> tuple[list[str], list[str]]:
    """Return (fts_clauses, highlight_substrings) supporting English and unspaced CJK."""
    low = (query or "").lower().strip()
    fts_clauses: list[str] = []
    highlights: list[str] = []

    for tok in ASCII_TOKEN_RE.findall(low):
        clean = re.sub(r"[^a-z0-9]", "", tok)
        if clean:
            fts_clauses.append(f"{clean}*")
            highlights.append(tok)

    for m in CJK_RUN_RE.finditer(low):
        run = m.group(0)
        if len(run) == 1:
            fts_clauses.append(f'"{run}"')
            highlights.append(run)
        else:
            bigrams = [run[i : i + 2] for i in range(len(run) - 1)]
            for bg in bigrams:
                fts_clauses.append(f'"{bg}"')
            highlights.extend(bigrams)

    seen_f: set[str] = set()
    dedup_f = [x for x in fts_clauses if not (x in seen_f or seen_f.add(x))]
    seen_h: set[str] = set()
    dedup_h = [x for x in highlights if not (x in seen_h or seen_h.add(x))]
    return dedup_f, dedup_h


def iter_markdown_files(include_archive: bool = False, root: Path = ROOT) -> list[Path]:
    dirs = [layer for layer, _ in ACTIVE_LAYERS]
    if include_archive:
        dirs.append(ARCHIVE_DIR)

    results: list[Path] = []
    for d in dirs:
        base = root / d
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.md")):
            rel = path.relative_to(root).as_posix()
            if rel in IGNORED_REL_PATHS:
                continue
            results.append(path)
    return results


def ensure_base_dirs(root: Path = ROOT) -> None:
    for rel in (
        "00_inbox",
        "01_index",
        "02_profile",
        "03_areas",
        "04_entities/people",
        "04_entities/assets",
        "05_projects",
        "06_logs/journal",
        "07_archive",
        "data/backups",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)


def rebuild_fts_index(all_files: list[Path], root: Path = ROOT) -> None:
    """Rebuild disposable local SQLite FTS5 BM25 index."""
    index_db = root / "data" / "vault_index.db"
    index_db.parent.mkdir(parents=True, exist_ok=True)
    max_mtime = max((p.stat().st_mtime for p in all_files), default=0.0)

    conn = sqlite3.connect(index_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(
            """
            DROP TABLE IF EXISTS vault_docs;
            DROP TABLE IF EXISTS vault_fts;
            DROP TABLE IF EXISTS index_meta;

            CREATE TABLE index_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE vault_docs (
                doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                rel_path TEXT UNIQUE NOT NULL,
                is_archive INTEGER NOT NULL,
                title TEXT NOT NULL,
                status TEXT,
                updated TEXT,
                sensitivity TEXT,
                tags_csv TEXT,
                aliases_csv TEXT,
                summary TEXT,
                raw_text TEXT
            );

            CREATE VIRTUAL TABLE vault_fts USING fts5(
                aliases_tok,
                title_tok,
                tags_tok,
                summary_tok,
                body_tok,
                tokenize='unicode61'
            );
            """
        )

        for path in all_files:
            rel = path.relative_to(root).as_posix()
            is_arch = 1 if rel.startswith(f"{ARCHIVE_DIR}/") else 0
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)

            title = str(meta.get("title") or path.stem)
            status = str(meta.get("status") or "-")
            updated = str(meta.get("updated") or dt.date.fromtimestamp(path.stat().st_mtime).isoformat())
            sens = str(meta.get("sensitivity") or "low")
            summary = str(meta.get("summary") or "")

            tags = meta.get("tags") or []
            if isinstance(tags, str):
                tags = [tags]
            aliases = meta.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [aliases]

            cur = conn.execute(
                """
                INSERT INTO vault_docs (
                    rel_path, is_archive, title, status, updated, sensitivity,
                    tags_csv, aliases_csv, summary, raw_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rel,
                    is_arch,
                    title,
                    status,
                    updated,
                    sens,
                    ",".join(str(t).lower() for t in tags),
                    ",".join(str(a) for a in aliases),
                    summary,
                    raw,
                ),
            )
            doc_id = cur.lastrowid
            conn.execute(
                """
                INSERT INTO vault_fts (rowid, aliases_tok, title_tok, tags_tok, summary_tok, body_tok)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    tokenize_for_index(" ".join(str(a) for a in aliases) + " " + rel),
                    tokenize_for_index(title),
                    tokenize_for_index(" ".join(str(t) for t in tags)),
                    tokenize_for_index(summary),
                    tokenize_for_index(body),
                ),
            )

        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES ('max_mtime', ?), ('file_count', ?)",
            (f"{max_mtime:.6f}", str(len(all_files))),
        )
        conn.commit()
    finally:
        conn.close()


def ensure_fresh_fts_index(root: Path = ROOT) -> None:
    """Auto-refresh FTS5 index if missing or stale."""
    index_db = root / "data" / "vault_index.db"
    all_files = iter_markdown_files(include_archive=True, root=root)
    if not index_db.exists():
        rebuild_fts_index(all_files, root=root)
        return
    max_mtime = max((p.stat().st_mtime for p in all_files), default=0.0)
    try:
        conn = sqlite3.connect(index_db)
        try:
            rows = dict(conn.execute("SELECT key, value FROM index_meta").fetchall())
        finally:
            conn.close()
        if (
            int(rows.get("file_count", "-1")) != len(all_files)
            or abs(float(rows.get("max_mtime", "0")) - max_mtime) > 1e-4
        ):
            rebuild_fts_index(all_files, root=root)
    except Exception:
        rebuild_fts_index(all_files, root=root)


def reindex_vault(root: Path = ROOT) -> tuple[int, int, int]:
    ensure_base_dirs(root)
    now = now_local(root)
    now_str = now.strftime("%Y-%m-%d %H:%M")
    grouped: dict[str, list[dict[str, Any]]] = {layer: [] for layer, _ in ACTIVE_LAYERS}
    tag_map: dict[str, list[str]] = {}

    active_files = iter_markdown_files(include_archive=False, root=root)
    for path in active_files:
        rel = path.relative_to(root).as_posix()
        top = rel.split("/", 1)[0]
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, _ = parse_frontmatter(text)
        title = str(meta.get("title") or path.stem)
        status = str(meta.get("status") or "-")
        updated = str(meta.get("updated") or dt.date.fromtimestamp(path.stat().st_mtime).isoformat())
        sensitivity = str(meta.get("sensitivity") or "low")
        summary = str(meta.get("summary") or "(summary pending)").replace("|", "\\|")
        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = [tags]

        grouped.setdefault(top, []).append(
            {
                "rel": rel,
                "title": title.replace("|", "\\|"),
                "status": status,
                "updated": updated,
                "sensitivity": sensitivity,
                "summary": summary,
            }
        )
        for tag in tags:
            tag_map.setdefault(str(tag), []).append(rel)

    archive_root = root / ARCHIVE_DIR
    archive_md_count = len(list(archive_root.rglob("*.md"))) if archive_root.exists() else 0

    lines: list[str] = [
        "---",
        "id: index-directory",
        "title: Vault Directory & Tag Index (DIRECTORY)",
        "type: index",
        "status: active",
        "aliases: [directory, index, map]",
        "tags: [index, directory]",
        f"updated: {now.date().isoformat()}",
        "sensitivity: low",
        "summary: Auto-generated map of all active vault cards and tags (`framework/core/vault.py reindex`)",
        "---",
        "",
        "# Vault Directory & Tag Index",
        "",
        f"> Generated: {now_str} | Archived Markdown cards (`07_archive/`): {archive_md_count} (excluded by default; pass `--archive` to `recall`)",
        "",
    ]

    for layer, label in ACTIVE_LAYERS:
        items = grouped.get(layer, [])
        lines.append(f"## {label} (`{layer}/`)")
        if not items:
            lines.append("- *(empty)*")
            lines.append("")
            continue
        lines.append("| Path | Title | Status | Sensitivity | Updated | Summary |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for item in items:
            lines.append(
                f"| `{item['rel']}` | {item['title']} | {item['status']} | {item['sensitivity']} | {item['updated']} | {item['summary']} |"
            )
        lines.append("")

    lines.append("## Tag Index")
    if not tag_map:
        lines.append("- *(no tags)*")
    else:
        for tag in sorted(tag_map.keys()):
            paths_fmt = ", ".join(f"`{p}`" for p in sorted(set(tag_map[tag])))
            lines.append(f"- `#{tag}`: {paths_fmt}")
    lines.append("")

    dir_file = root / "01_index" / "DIRECTORY.md"
    atomic_write_text(dir_file, "\n".join(lines))
    all_files = iter_markdown_files(include_archive=True, root=root)
    rebuild_fts_index(all_files, root=root)

    total_active = sum(len(v) for v in grouped.values())
    return total_active, len(all_files), archive_md_count


def cmd_reindex(_args: argparse.Namespace) -> int:
    total_active, total_all, arch_cnt = reindex_vault(ROOT)
    print(
        f"Reindexed {total_active} active markdown files -> 01_index/DIRECTORY.md "
        f"& rebuilt FTS5 index ({total_all} total docs, archived: {arch_cnt})"
    )
    return 0


def _extract_best_snippets(raw_text: str, highlights: list[str], max_snips: int = 3) -> list[tuple[int, str]]:
    if not highlights:
        return []
    scored_lines: list[tuple[int, int, str]] = []
    for lineno, line in enumerate(raw_text.splitlines(), start=1):
        clean = line.strip()
        if not clean or clean == "---":
            continue
        low = clean.lower()
        hits = sum(1 for h in highlights if h in low)
        if hits > 0:
            if len(clean) > 140:
                clean = clean[:137] + "..."
            scored_lines.append((hits, lineno, clean))
    scored_lines.sort(key=lambda x: (-x[0], x[1]))
    chosen = sorted(scored_lines[:max_snips], key=lambda x: x[1])
    return [(lineno, text) for _, lineno, text in chosen]


def cmd_recall(args: argparse.Namespace) -> int:
    query = (args.query or "").strip()
    tag_filter = (args.tag or "").strip().lstrip("#").lower()
    if not query and not tag_filter:
        print("Error: provide a search query or --tag.", file=sys.stderr)
        return 1

    ensure_fresh_fts_index(ROOT)
    fts_clauses, highlights = extract_query_terms(query) if query else ([], [])

    conn = sqlite3.connect(INDEX_DB)
    try:
        if fts_clauses:
            fts_expr = " OR ".join(fts_clauses)
            sql = """
                SELECT
                    d.rel_path, d.title, d.updated, d.sensitivity, d.tags_csv, d.summary, d.raw_text,
                    -bm25(vault_fts, 10.0, 8.0, 6.0, 4.0, 1.0) AS score
                FROM vault_fts
                JOIN vault_docs d ON d.doc_id = vault_fts.rowid
                WHERE vault_fts MATCH ?
                  AND (? = 1 OR d.is_archive = 0)
                ORDER BY score DESC, d.rel_path ASC
            """
            rows = conn.execute(sql, (fts_expr, 1 if args.archive else 0)).fetchall()
        else:
            sql = """
                SELECT rel_path, title, updated, sensitivity, tags_csv, summary, raw_text, 10.0 AS score
                FROM vault_docs
                WHERE (? = 1 OR is_archive = 0)
                ORDER BY rel_path ASC
            """
            rows = conn.execute(sql, (1 if args.archive else 0,)).fetchall()
    finally:
        conn.close()

    filtered = []
    for row in rows:
        rel, title, updated, sens, tags_csv, summary, raw_text, score = row
        if tag_filter:
            tag_set = {t for t in (tags_csv or "").split(",") if t}
            if tag_filter not in tag_set:
                continue
        filtered.append((score, rel, title, updated, sens, summary, raw_text))
        if len(filtered) >= args.limit:
            break

    if not filtered:
        scope = "active + archive" if args.archive else "active only (use --archive to include 07_archive)"
        print(f"No matches found for query={query!r} tag={tag_filter!r} [{scope}].")
        return 0

    for rank, (score, rel, title, updated, sens, summary, raw_text) in enumerate(filtered, start=1):
        print(f"{rank}. [{score:.2f}] {rel} | {title} (updated: {updated}, sensitivity: {sens})")
        if summary:
            print(f"   Summary: {summary}")
        for lineno, snip in _extract_best_snippets(raw_text, highlights):
            print(f"   L{lineno}: {snip}")
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    cfg = load_config(ROOT)
    ws_cfg = cfg.get("workspace") or {}
    soft_cap = int(ws_cfg.get("l0_soft_cap_bytes") or 6144)
    hard_cap = int(ws_cfg.get("l0_hard_cap_bytes") or 24000)

    agents_path = ROOT / "AGENTS.md"
    agents_bytes = agents_path.stat().st_size if agents_path.exists() else 0
    soft_ok = "OK" if agents_bytes <= soft_cap else f"WARN (>{soft_cap/1024:.1f}KB soft cap)"
    print(f"AGENTS.md size: {agents_bytes} bytes ({agents_bytes / 1024:.2f} KB) [{soft_ok}, hard cap {hard_cap/1024:.0f} KB]")

    inbox_dir = ROOT / INBOX_DIR
    inbox_items = (
        [p.name for p in sorted(inbox_dir.iterdir()) if p.name != "README.md" and not p.name.startswith(".")]
        if inbox_dir.exists()
        else []
    )
    print(f"00_inbox pending: {len(inbox_items)}" + (f" -> {', '.join(inbox_items)}" if inbox_items else ""))

    for layer, label in ACTIVE_LAYERS:
        base = ROOT / layer
        files = sorted(base.rglob("*.md")) if base.exists() else []
        print(f"  {layer:12s} ({label}): {len(files)} file(s)")

    archive_dir = ROOT / ARCHIVE_DIR
    arch_md = list(archive_dir.rglob("*.md")) if archive_dir.exists() else []
    arch_other = (
        [p for p in archive_dir.rglob("*") if p.is_file() and p.suffix.lower() != ".md" and p.name != ".gitkeep"]
        if archive_dir.exists()
        else []
    )
    print(f"  {ARCHIVE_DIR:12s} (L3 Cold Archive): {len(arch_md)} md, {len(arch_other)} attachments")
    print(f"FTS5 index: {'READY' if INDEX_DB.exists() else 'NOT BUILT (run reindex)'}")
    print(f"Enabled IDEs: {', '.join((cfg.get('ides') or {}).get('enabled') or [])}")
    enabled_provs = [name for name, _, _ in providers.iter_enabled_providers(ROOT)]
    print(f"Enabled providers: {', '.join(enabled_provs) if enabled_provs else 'none'}")
    return 0


def cmd_backup(_args: argparse.Namespace) -> int:
    ensure_base_dirs(ROOT)
    msgs = providers.run_all_backups(ROOT)
    if not msgs:
        print("No enabled provider plugins reported backups (configure `providers` in agent_os.json to attach custom SQLite DBs).")
        return 0
    for m in msgs:
        print(m)
    return 0


def collect_semantic_diagnostics(today: dt.date | None = None, root: Path = ROOT) -> list[str]:
    today = today or now_local(root).date()
    warnings: list[str] = []

    now_path = root / "01_index" / "NOW.md"
    if now_path.exists():
        now_meta, _ = parse_frontmatter(now_path.read_text(encoding="utf-8", errors="replace"))
        upd_s = str(now_meta.get("updated") or "")[:10]
        try:
            age = (today - dt.date.fromisoformat(upd_s)).days
            if age >= 7:
                warnings.append(f"[Stale NOW.md] updated={upd_s} ({age}d old >= 7d; review active focus)")
        except ValueError:
            pass

    dir_file = root / "01_index" / "DIRECTORY.md"
    if dir_file.exists():
        dir_text = dir_file.read_text(encoding="utf-8", errors="replace")
        listed_cnt = sum(1 for ln in dir_text.splitlines() if re.match(r"^\|\s*`0[1-6]_", ln))
        actual_cnt = len(iter_markdown_files(include_archive=False, root=root))
        if listed_cnt != actual_cnt:
            warnings.append(
                f"[DIRECTORY Drift] DIRECTORY.md lists {listed_cnt} file(s) vs {actual_cnt} active card(s) (run `python3 framework/core/vault.py reindex`)"
            )

    return warnings


def run_doctor(root: Path = ROOT) -> tuple[int, list[str], list[str], int]:
    """Run full structural, schema, link, size, semantic, and provider audit."""
    cfg = load_config(root)
    ws_cfg = cfg.get("workspace") or {}
    l0_soft = int(ws_cfg.get("l0_soft_cap_bytes") or 6144)
    l0_hard = int(ws_cfg.get("l0_hard_cap_bytes") or 24000)
    card_soft = int(ws_cfg.get("card_soft_cap_bytes") or 30720)
    now_soft = int(ws_cfg.get("now_soft_cap_chars") or 2000)
    soul_soft = int(ws_cfg.get("soul_soft_cap_chars") or 1500)
    pref_soft = int(ws_cfg.get("preferences_soft_cap_chars") or 1800)
    stale_fact_days = int(ws_cfg.get("dynamic_fact_stale_days") or 60)

    warnings: list[str] = []
    errors: list[str] = []

    # 1. Root hygiene
    stray_root = [p.name for p in sorted(root.iterdir()) if p.name not in ALLOWED_ROOT_ENTRIES]
    if stray_root:
        warnings.append(f"[Root Hygiene] Unexpected root entries: {', '.join(stray_root)}")

    # 2. L0 and core push budgets
    agents_path = root / "AGENTS.md"
    if not agents_path.exists():
        errors.append("[L0 Missing] AGENTS.md not found at workspace root")
    else:
        sz = agents_path.stat().st_size
        if sz > l0_hard:
            errors.append(f"[L0 Overflow] AGENTS.md is {sz} bytes (> {l0_hard} hard cap)")
        elif sz > l0_soft:
            warnings.append(f"[L0 Budget] AGENTS.md is {sz} bytes ({sz/1024:.2f} KB > {l0_soft/1024:.1f} KB soft cap)")

    now_path = root / "01_index" / "NOW.md"
    if now_path.exists():
        _, now_body = parse_frontmatter(now_path.read_text(encoding="utf-8", errors="replace"))
        if len(now_body.strip()) > now_soft:
            warnings.append(f"[NOW.md Cap] 01_index/NOW.md body is {len(now_body.strip())} chars (> {now_soft})")

    soul_path = root / ".agents" / "SOUL.md"
    if soul_path.exists():
        soul_len = len(soul_path.read_text(encoding="utf-8", errors="replace").strip())
        if soul_len > soul_soft:
            warnings.append(f"[SOUL.md Cap] .agents/SOUL.md is {soul_len} chars (> {soul_soft})")

    pref_path = root / "02_profile" / "preferences.md"
    if pref_path.exists():
        _, pref_body = parse_frontmatter(pref_path.read_text(encoding="utf-8", errors="replace"))
        if len(pref_body.strip()) > pref_soft:
            warnings.append(f"[preferences.md Cap] 02_profile/preferences.md body is {len(pref_body.strip())} chars (> {pref_soft})")

    # 3-6. Markdown schema, size cliff, duplicate IDs, path refs, duplicate journal dates, valid_as_of
    today_date = now_local(root).date()
    valid_as_of_re = re.compile(r"valid_as_of\s*[:=]\s*(\d{4}-\d{2}(?:-\d{2})?)")
    seen_ids: dict[str, str] = {}

    for path in iter_markdown_files(include_archive=False, root=root):
        rel = path.relative_to(root).as_posix()
        sz = path.stat().st_size
        if sz > card_soft:
            warnings.append(f"[Size Cliff] {rel} is {sz/1024:.1f} KB (> {card_soft/1024:.0f} KB)")

        raw = path.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(raw)
        if not meta:
            errors.append(f"[Frontmatter] {rel} is missing YAML frontmatter")
            continue

        for vm in valid_as_of_re.finditer(raw):
            ds = vm.group(1)
            try:
                vdate = dt.date.fromisoformat(ds if len(ds) == 10 else f"{ds}-01")
                age_days = (today_date - vdate).days
                if age_days > stale_fact_days:
                    warnings.append(f"[Stale Dynamic Fact] {rel} has valid_as_of={ds} ({age_days}d > {stale_fact_days}d)")
            except ValueError:
                pass

        for req in ("id", "title", "type", "status", "updated", "sensitivity", "summary"):
            if not meta.get(req):
                warnings.append(f"[Frontmatter] {rel} missing required field '{req}'")

        doc_id = str(meta.get("id") or "")
        if doc_id:
            if doc_id in seen_ids:
                errors.append(f"[Duplicate ID] '{doc_id}' shared by {seen_ids[doc_id]} and {rel}")
            else:
                seen_ids[doc_id] = rel

        if meta.get("type") and str(meta["type"]) not in VALID_TYPES:
            warnings.append(f"[Enum] {rel} has non-standard type={meta['type']!r}")
        if meta.get("status") and str(meta["status"]) not in VALID_STATUSES:
            warnings.append(f"[Enum] {rel} has non-standard status={meta['status']!r}")
        if meta.get("sensitivity") and str(meta["sensitivity"]) not in VALID_SENSITIVITIES:
            warnings.append(f"[Enum] {rel} has non-standard sensitivity={meta['sensitivity']!r}")

        if rel.startswith("05_projects/") and str(meta.get("status")) == "completed":
            warnings.append(f"[Archive Candidate] Completed project {rel} can be moved to 07_archive/")

        if rel.startswith("06_logs/journal/"):
            seen_dates: set[str] = set()
            for line in body.splitlines():
                m = DATE_HEADER_RE.match(line.strip())
                if m:
                    d_str = m.group(1)
                    if d_str in seen_dates:
                        warnings.append(f"[Journal Duplicate Date] {rel} has multiple '## {d_str}' headings")
                    seen_dates.add(d_str)

        for m in PATH_REF_RE.finditer(raw):
            ref = (m.group(1) or "").strip()
            if not ref or "<" in ref or "*" in ref or "YYYY" in ref:
                continue
            # Ignore disposable runtime artifacts under data/ and transient sleep-time proposals
            if ref.startswith("data/") or ref == "00_inbox/proposed_updates.md":
                continue
            if not (root / ref).exists():
                warnings.append(f"[Broken Path Ref] {rel} references missing path '{ref}'")

    # 7. Inbox backlog
    inbox_dir = root / INBOX_DIR
    if inbox_dir.exists():
        pending = [p.name for p in inbox_dir.iterdir() if p.name != "README.md" and not p.name.startswith(".")]
        if pending:
            warnings.append(f"[Inbox Pending] {len(pending)} unprocessed item(s) in 00_inbox/: {', '.join(pending[:5])}")

    # 8. Provider plugin checks
    p_errs, p_warns = providers.run_all_doctor_checks(root=root, today=today_date)
    errors.extend(p_errs)
    warnings.extend(p_warns)

    # 9. FTS5 freshness & semantic diagnostics
    ensure_fresh_fts_index(root)
    warnings.extend(collect_semantic_diagnostics(today_date, root=root))

    # 10. Git presence
    if not (root / ".git").exists():
        warnings.append("[Version Control] No local .git repository detected (recommended for rollback safety)")

    # 11. Hook interpreter health (silent hook failures are invisible inside IDEs)
    warnings.extend(check_hook_commands(root))

    # 12. IDE skill mirror consistency
    warnings.extend(check_skill_mirrors(root))

    # 13. AGENTS.md upgrade marker integrity
    if agents_path.exists():
        ag_text = agents_path.read_text(encoding="utf-8", errors="replace")
        if upgrade.extract_framework_block(ag_text) is None:
            warnings.append(
                f"[Upgrade Markers] AGENTS.md is missing `{upgrade.AGENTS_BEGIN}` / `{upgrade.AGENTS_END}` "
                "(future upgrades will write framework changes to 00_inbox/ instead of patching in place)"
            )

    # 14. Memory guard violations (Re-add Guard & Outside-Edit Provenance)
    for viol in memory_guard.get_unacked_violations(root=root):
        if viol.get("kind") == "readd_guard":
            warnings.append(
                f"[Re-add Guard] {viol.get('file')} re-added tombstoned fact "
                f"({viol.get('tombstone_id')}): {str(viol.get('line') or '')[:80]}"
            )
        else:
            warnings.append(
                f"[Owner Edit Violation] {viol.get('file')} removed owner-authored line: "
                f"{str(viol.get('line') or '')[:80]}"
            )

    return (1 if errors else 0), errors, warnings, len(seen_ids)


HOOK_CONFIG_FILES: tuple[str, ...] = (
    ".agents/hooks.json",
    ".claude/settings.json",
    ".codex/hooks.json",
    ".codebuddy/settings.json",
    ".workbuddy/settings.json",
    ".cursor/hooks.json",
)
_HOOK_CMD_RE = re.compile(r'"command"\s*:\s*"([^"\s]+)\s')


def check_hook_commands(root: Path = ROOT) -> list[str]:
    """Verify the interpreter baked into each IDE hook config actually runs Python 3.

    Catches missing interpreters and Windows Microsoft Store `python3` alias stubs,
    which otherwise make every lifecycle hook fail silently inside the IDE.
    """
    users: dict[str, list[str]] = {}
    for rel in HOOK_CONFIG_FILES:
        p = root / rel
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _HOOK_CMD_RE.finditer(text):
            users.setdefault(m.group(1), [])
            if rel not in users[m.group(1)]:
                users[m.group(1)].append(rel)

    warnings: list[str] = []
    fix_hint = "run `python framework/core/vault.py init --python <working-python>` (or `sync-adapters --python <exe>`)"
    for exe, files in sorted(users.items()):
        resolved = shutil.which(exe)
        if not resolved:
            warnings.append(
                f"[Hook Command] '{exe}' used by {', '.join(files)} is not on PATH; hooks will silently fail — {fix_hint}"
            )
            continue
        try:
            res = subprocess.run(
                [resolved, "-c", "import sys; print(sys.version_info[0])"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=SUBPROC_FLAGS,
            )
            ok = res.returncode == 0 and res.stdout.strip() == "3"
        except Exception:
            ok = False
        if not ok:
            stub_note = " (likely a Windows Store alias stub)" if "windowsapps" in resolved.lower() else ""
            warnings.append(
                f"[Hook Command] '{exe}' ({resolved}){stub_note} does not run Python 3; "
                f"hooks in {', '.join(files)} will fail — {fix_hint}"
            )
    return warnings


def cmd_doctor(args: argparse.Namespace) -> int:
    rc, errors, warnings, checked = run_doctor(ROOT)
    print(f"Checked {checked} active card(s) | Errors: {len(errors)} | Warnings: {len(warnings)}")
    for e in errors:
        print(f"  ERROR: {e}")
    for w in warnings:
        print(f"  WARN : {w}")

    bpath = memory_guard.baseline_path(ROOT)
    if getattr(args, "ratchet_init", False):
        ev = memory_guard.evaluate_ratchet(warnings, bpath)
        memory_guard.save_ratchet_baseline(bpath, ev["all_ratcheted_keys"])
        print(f"Ratchet baseline initialized -> data/doctor_baseline.txt ({len(ev['all_ratcheted_keys'])} key(s))")
        return rc

    if getattr(args, "ratchet_prune", False):
        if not bpath.exists():
            print("Ratchet baseline does not exist yet; run `vault.py doctor --ratchet-init` first.")
            return rc
        ev = memory_guard.evaluate_ratchet(warnings, bpath)
        memory_guard.save_ratchet_baseline(bpath, ev["baselined"])
        print(
            f"Ratchet baseline pruned -> data/doctor_baseline.txt "
            f"(removed {len(ev['stale_baseline'])} fixed key(s), kept {len(ev['baselined'])})"
        )
        return rc

    ev = memory_guard.evaluate_ratchet(warnings, bpath)
    ratchet_fail = False
    if ev["enabled"]:
        print(
            f"Ratchet: {len(ev['baselined'])} baselined | "
            f"{len(ev['regressions'])} NEW regression(s) | "
            f"{len(ev['stale_baseline'])} prunable"
        )
        if ev["regressions"]:
            for rk in ev["regressions"]:
                print(f"  REGRESSION: {rk}")
            if getattr(args, "ratchet", False):
                ratchet_fail = True

    if not errors and not warnings:
        print("Vault Health: 100% CLEAN & READY.")
    return 1 if (rc != 0 or ratchet_fail) else 0


def cmd_forget(args: argparse.Namespace) -> int:
    tb = memory_guard.add_tombstone(
        args.text,
        file_rel=args.file,
        reason=args.reason,
        days=args.days,
        source="manual",
        root=ROOT,
    )
    print(f"Registered Re-add Guard tombstone `{tb['id']}` (TTL {args.days}d): {tb['text']}")
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    import json as _json

    act = args.action
    if act == "status":
        print(_json.dumps(memory_guard.get_guard_summary(root=ROOT), ensure_ascii=False, indent=2))
        return 0
    if act == "list":
        tbs = memory_guard.list_active_tombstones(root=ROOT)
        if not tbs:
            print("No active Re-add Guard tombstones.")
            return 0
        for tb in tbs:
            loc = f" [{tb['file']}]" if tb.get("file") else ""
            rsn = f" | {tb['reason']}" if tb.get("reason") else ""
            print(f"- {tb['id']} ({tb.get('source', 'manual')}){loc}: {tb['text']}{rsn}")
        return 0
    if act == "unforget":
        if not args.target:
            print("Usage: vault.py guard unforget <tombstone_id>", file=sys.stderr)
            return 1
        ok = memory_guard.remove_tombstone(args.target, root=ROOT)
        print(f"{'Removed' if ok else 'Not found'}: {args.target}")
        return 0 if ok else 1
    if act == "ack":
        n = memory_guard.ack_violations(root=ROOT)
        print(f"Acknowledged {n} guard violation(s).")
        return 0
    if act == "check":
        if not args.target:
            print('Usage: vault.py guard check "<candidate text>" [--file <rel>]', file=sys.stderr)
            return 1
        hit = memory_guard.check_candidate(args.target, file_rel=args.file, root=ROOT)
        if hit is None:
            print("OK: No active Re-add Guard tombstone matches this candidate.")
            return 0
        tb = hit["tombstone"]
        print(f"BLOCKED (similarity={hit['score']}): matches `{tb['id']}` — {tb['text']}")
        return 1
    return 1


def cmd_propose(args: argparse.Namespace) -> int:
    """Generate a read-only sleep-time proposal into 00_inbox/proposed_updates.md."""
    ensure_base_dirs(ROOT)
    now = now_local(ROOT)
    today = now.date()
    sem_warnings = collect_semantic_diagnostics(today, root=ROOT)
    db_facts = session_start.collect_db_facts(today, root=ROOT)
    ev_grouped = event_bus.project_journal_candidates(days=max(args.days, 3), root=ROOT)

    miner_out = ""
    miner_script = ROOT / "framework" / "core" / "episode_miner.py"
    if miner_script.exists():
        try:
            res = subprocess.run(
                [CONSOLE_PY, "-X", "utf8", str(miner_script), "--days", str(args.days), "--budget", "2500"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=SUBPROC_FLAGS,
            )
            if res.returncode == 0:
                miner_out = res.stdout.strip()
        except Exception:
            pass

    lines: list[str] = [
        "---",
        f"generated_at: {now.strftime('%Y-%m-%d %H:%M')}",
        "status: pending",
        "policy: proposal_only_never_auto_write",
        f"semantic_items: {len(sem_warnings)}",
        f"event_days: {len(ev_grouped)}",
        "---",
        "",
        f"# Sleep-Time Review Proposal ({now.strftime('%Y-%m-%d %H:%M')})",
        "",
        "> **Governance Rule**: Automated or sleep-time runs NEVER overwrite vault cards or auto-commit. Review and approve items explicitly.",
        "",
        "## 1. Semantic Diagnostics",
    ]
    if sem_warnings:
        lines.extend(f"- [ ] {w}" for w in sem_warnings)
    else:
        lines.append("- *(no drift or staleness warnings)*")

    lines.extend(["", "## 2. Live Provider Facts"])
    if db_facts:
        lines.extend(db_facts)
    else:
        lines.append("- *(no enabled provider DB facts)*")

    lines.extend(["", "## 3. Event Stream -> Journal Candidates (`data/events.jsonl`)"])
    suppressed_total = 0
    if ev_grouped:
        for day_s in sorted(ev_grouped.keys(), reverse=True):
            kept_evs, supp_evs = memory_guard.filter_proposal_items(
                ev_grouped[day_s],
                lambda e: str(e.get("summary") or ""),
                root=ROOT,
            )
            suppressed_total += len(supp_evs)
            if not kept_evs:
                continue
            lines.append(f"### {day_s}")
            for ev in kept_evs:
                lines.append(f"- [ ] `[{ev.get('domain')}]` {ev.get('summary')}")
    else:
        lines.append("- *(no recent structured events)*")
    if suppressed_total:
        lines.append(f"- *(Re-add Guard suppressed {suppressed_total} previously rejected/deleted item(s))*")

    lines.extend(["", f"## 4. Recent Session Episodes (last {args.days}d)"])
    if miner_out:
        lines.extend(["```text", miner_out, "```"])
    else:
        lines.append("- *(no matching workspace transcripts found)*")

    active_tbs = memory_guard.list_active_tombstones(root=ROOT)
    lines.extend(["", f"## 5. Active Re-add Guard ({len(active_tbs)} tombstone(s))"])
    if active_tbs:
        for tb in active_tbs[-10:]:
            rsn = f" ({tb['reason']})" if tb.get("reason") else ""
            lines.append(f"- `{tb['id']}` {tb['text']}{rsn}")
    else:
        lines.append("- *(no active tombstones)*")
    lines.append("")

    out_path = ROOT / INBOX_DIR / "proposed_updates.md"
    atomic_write_text(out_path, "\n".join(lines))
    print(f"Generated sleep-time proposal -> 00_inbox/proposed_updates.md ({len(sem_warnings)} diagnostic item(s))")
    return 0


def _install_pre_commit_hook(root: Path, py_cmd: str = "") -> bool:
    git_hooks = root / ".git" / "hooks"
    if not (root / ".git").exists():
        return False
    git_hooks.mkdir(parents=True, exist_ok=True)
    hook_path = git_hooks / "pre-commit"
    py = py_cmd or ("python" if os.name == "nt" else "python3")
    content = (
        "#!/bin/sh\n"
        "# endleaf pre-commit safety gate (LF-only)\n"
        "# 1) Block staged secrets / government IDs / card numbers  2) Fast regression + vault doctor\n"
        f"{py} -X utf8 framework/core/vault.py scan-secrets --staged || exit 1\n"
        f"{py} -X utf8 framework/core/vault.py selftest --quick\n"
    )
    atomic_write_text(hook_path, content)
    try:
        st = hook_path.stat()
        hook_path.chmod(st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return True


SCAN_SKIP_SUFFIXES = {".db", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".woff2", ".ico", ".glb"}
SCAN_SKIP_DIRS = {".git", "data", "__pycache__", "node_modules"}
SCAN_MAX_BYTES = 2 * 1024 * 1024


def _git_bytes(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        timeout=30,
        creationflags=SUBPROC_FLAGS,
    )


def collect_scan_targets(root: Path = ROOT, staged: bool = False) -> list[tuple[str, bytes]]:
    """Collect (relative_path, content_bytes) for secret scanning.

    - `staged=True`: exact staged blobs from the git index (what is about to be committed).
    - otherwise: git-tracked files, or a filesystem walk when nothing is tracked yet.
    """
    items: list[tuple[str, bytes]] = []
    if staged:
        res = _git_bytes(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
        if res.returncode != 0:
            raise RuntimeError(res.stderr.decode("utf-8", "replace").strip() or "git diff --cached failed")
        for name in [n for n in res.stdout.decode("utf-8", "replace").split("\0") if n]:
            if Path(name).suffix.lower() in SCAN_SKIP_SUFFIXES:
                continue
            blob = _git_bytes(root, "show", f":{name}")
            if blob.returncode == 0:
                items.append((name, blob.stdout))
    else:
        names: list[str] = []
        if (root / ".git").exists():
            res = _git_bytes(root, "ls-files", "-z")
            if res.returncode == 0:
                names = [n for n in res.stdout.decode("utf-8", "replace").split("\0") if n]
        if not names:
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                rel_parts = p.relative_to(root).parts
                if any(part in SCAN_SKIP_DIRS for part in rel_parts):
                    continue
                names.append(p.relative_to(root).as_posix())
        for name in sorted(names):
            p = root / name
            if p.suffix.lower() in SCAN_SKIP_SUFFIXES or not p.is_file():
                continue
            try:
                items.append((name, p.read_bytes()))
            except OSError:
                continue
    return [(n, b) for n, b in items if len(b) <= SCAN_MAX_BYTES and b"\0" not in b[:8192]]


def scan_secrets(root: Path = ROOT, staged: bool = False) -> tuple[int, list[str]]:
    targets = collect_scan_targets(root, staged=staged)
    hits: list[str] = []
    for name, data in targets:
        for label, lineno, preview in scan_text_for_secrets(data.decode("utf-8", "replace")):
            hits.append(f"{name}:{lineno} [{label}] {preview}")
    return len(targets), hits


def cmd_scan_secrets(args: argparse.Namespace) -> int:
    try:
        n_files, hits = scan_secrets(ROOT, staged=args.staged)
    except Exception as exc:
        print(f"[SCAN] Could not scan: {exc}", file=sys.stderr)
        return 2
    scope = "staged file(s)" if args.staged else "file(s)"
    if not hits:
        print(f"[SCAN] {n_files} {scope} clean — no secrets, government IDs, or card numbers detected.")
        return 0
    print(f"[SCAN] BLOCKED: {len(hits)} potential secret(s) in {n_files} {scope}:", file=sys.stderr)
    for h in hits:
        print(f"  - {h}", file=sys.stderr)
    print(
        "Remove the value (store only a pointer such as 'saved in password manager entry X'), "
        f"or mark an intentional synthetic fixture line with `{SECRET_SCAN_ALLOW_PRAGMA}`.",
        file=sys.stderr,
    )
    return 1


def _remote_privacy_warning(root: Path = ROOT) -> str | None:
    if not (root / ".git").exists():
        return None
    try:
        res = _git_bytes(root, "remote", "-v")
    except Exception:
        return None
    urls = sorted({ln.split()[1] for ln in res.stdout.decode("utf-8", "replace").splitlines() if len(ln.split()) >= 2})
    if not urls:
        return None
    return (
        "[PRIVACY] This vault has git remote(s): "
        + ", ".join(urls)
        + "\n          Your vault will hold personal data. Make sure every remote is a PRIVATE repository before pushing "
        "(GitHub: 'Use this template' -> Private, never a public fork)."
    )


def _parse_ides_arg(raw: str) -> list[str]:
    val = (raw or "").strip().lower()
    if not val or val == "all":
        return list(SUPPORTED_IDES)
    chosen = [x.strip() for x in val.split(",") if x.strip()]
    invalid = [x for x in chosen if x not in SUPPORTED_IDES]
    if invalid:
        raise ValueError(f"Unknown IDE(s): {', '.join(invalid)}. Supported: {', '.join(SUPPORTED_IDES)}")
    return chosen


def cmd_export_skills(args: argparse.Namespace) -> int:
    """Export effective skills (`framework/skills/` + user `skills/` overrides) into standalone ZIP bundles."""
    effective = resolve_effective_skills(ROOT)
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    exported: list[str] = []
    for name, (_, skill_dir) in effective.items():
        zip_path = out_dir / f"{name}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(skill_dir.rglob("*")):
                if f.is_file():
                    arcname = f"{name}/{f.relative_to(skill_dir).as_posix()}"
                    zf.write(f, arcname=arcname)
        exported.append(zip_path.relative_to(ROOT).as_posix() if zip_path.is_relative_to(ROOT) else str(zip_path))

    print(f"[EXPORT] Packaged {len(exported)} skill bundle(s) -> {', '.join(exported)}")
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    print(f"endleaf framework v{get_framework_version(ROOT)}")
    return 0


def cmd_skill(args: argparse.Namespace) -> int:
    if args.skill_cmd == "list":
        effective = resolve_effective_skills(ROOT)
        if not effective:
            print("No skills found.")
            return 0
        print("=== Effective Skills (user skills/ overrides framework/skills/) ===")
        for name, (kind, path) in effective.items():
            rel = path.relative_to(ROOT).as_posix()
            tag = {"builtin": "builtin ", "override": "OVERRIDE", "custom": "custom  "}[kind]
            print(f"  [{tag}] {name:26s} <- {rel}/")
        print("\nTo customize a built-in skill without upgrade conflicts:")
        print("  python3 framework/core/vault.py skill override <name>")
        return 0

    if args.skill_cmd == "override":
        skill_name = args.name.strip()
        src = ROOT / "framework" / "skills" / skill_name
        if not src.exists() or not (src / "SKILL.md").exists():
            available = ", ".join(
                sorted(p.name for p in (ROOT / "framework" / "skills").iterdir() if p.is_dir() and (p / "SKILL.md").exists())
            )
            print(f"[SKILL] Built-in skill '{skill_name}' not found. Available: {available}", file=sys.stderr)
            return 1
        dst = ROOT / "skills" / skill_name
        if dst.exists() and not args.force:
            print(
                f"[SKILL] Override already exists at skills/{skill_name}/. "
                "Edit it directly, or pass --force to replace it with the latest built-in copy.",
                file=sys.stderr,
            )
            return 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        print(f"[SKILL] Copied framework/skills/{skill_name}/ -> skills/{skill_name}/")
        print("Edit skills/" + skill_name + "/SKILL.md, then run: python3 framework/core/vault.py sync-adapters")
        return 0

    return 1


def cmd_archive_events(args: argparse.Namespace) -> int:
    res = event_bus.archive_old_events(keep_days=args.keep_days, root=ROOT)
    if res["archived"] == 0:
        print(f"[ARCHIVE] No events older than {args.keep_days} day(s) (cutoff {res['cutoff_date']}; {res['kept']} active).")
    else:
        print(
            f"[ARCHIVE] Rotated {res['archived']} event(s) into {', '.join(res['months'])} "
            f"(cutoff {res['cutoff_date']}; {res['kept']} remain active)."
        )
    return 0


def cmd_migrate(_args: argparse.Namespace) -> int:
    applied = migrations.run_migrations(ROOT)
    if not applied:
        print(f"[MIGRATE] Up to date (framework v{get_framework_version(ROOT)}; no pending migrations).")
    else:
        print(f"[MIGRATE] Applied {len(applied)} migration(s): {', '.join(applied)}")
    return 0


def cmd_upgrade(args: argparse.Namespace) -> int:
    try:
        res = upgrade.run_upgrade(
            ROOT,
            from_path=args.from_path or "",
            repo=args.repo or "",
            version=args.version or "",
            dry_run=bool(args.dry_run),
            allow_dirty=bool(args.allow_dirty),
            no_commit=bool(args.no_commit),
            update_readme=bool(args.update_readme),
        )
    except Exception as exc:
        print(f"[UPGRADE] ERROR: {exc}", file=sys.stderr)
        return 1

    header = "DRY RUN PREVIEW" if res["dry_run"] else "COMPLETE"
    print(f"[UPGRADE {header}] endleaf v{res['old_version']} -> v{res['new_version']}")
    print(f"  AGENTS.md status : {res['agents_status']}")
    if res["added_skills"]:
        print(f"  Added skills     : {', '.join(res['added_skills'])}")
    if res["removed_skills"]:
        print(f"  Removed skills   : {', '.join(res['removed_skills'])}")
    for step in res["steps"]:
        print(f"  - {step}")
    shadowed = res.get("shadowed_after") if not res["dry_run"] else res.get("shadowed_overrides")
    if shadowed:
        print("  User skill overrides preserved (diff against framework/skills/ if you want upstream changes):")
        for s in shadowed:
            print(f"    * skills/{s}/  (built-in at framework/skills/{s}/)")
    if res.get("committed"):
        print(f"  Git commit       : {res['commit_message']} (undo with `git revert HEAD`)")
    for w in res["warnings"]:
        print(f"  WARN : {w}", file=sys.stderr)
    return int(res["returncode"])


def cmd_sync_adapters(args: argparse.Namespace) -> int:
    ides = _parse_ides_arg(args.ides) if args.ides else None
    results = sync_enabled_adapters(
        ides=ides,
        root=ROOT,
        python_cmd=args.python or None,
        workbuddy_dir=args.workbuddy_dir or None,
    )
    for ide, files in results.items():
        print(f"[SYNC] {ide:12s} -> {', '.join(files)}")
    return 0


ONBOARDING_LAUNCH_PROMPT = (
    "Wake up and begin first-run onboarding using .agents/skills/onboarding/SKILL.md. "
    "Jump straight into Character Select."
)


def build_cli_launch_command(
    launch_target: str,
    available_clis: list[tuple[str, str]] | None = None,
) -> tuple[str, list[str]] | None:
    """Resolve an interactive agent CLI command that initiates onboarding immediately."""
    target = (launch_target or "").strip().lower()
    if target in ("", "none", "false", "no"):
        return None
    clis = available_clis if available_clis is not None else detect_launchable_clis()
    if not clis:
        return None
    alias_map = {
        "claude": "claude-code",
        "claude-code": "claude-code",
        "codex": "codex",
        "codebuddy": "workbuddy",
        "workbuddy": "workbuddy",
    }
    if target == "auto":
        ide_name, binary = clis[0]
        return ide_name, [binary, ONBOARDING_LAUNCH_PROMPT]
    wanted = alias_map.get(target, target)
    for ide_name, binary in clis:
        if ide_name == wanted:
            return ide_name, [binary, ONBOARDING_LAUNCH_PROMPT]
    return None


def cmd_soul(args: argparse.Namespace) -> int:
    if args.soul_cmd == "list":
        presets = list_soul_presets(ROOT)
        if not presets:
            print("No SOUL presets found under framework/templates/souls/.")
            return 1
        print("=== Starter Companions (framework/templates/souls/) ===")
        print("All names are starter placeholders — keep them, rename freely, or remix two.\n")
        for idx, p in enumerate(presets, start=1):
            print(f"{idx}. {p['default_name']} ({p['preset_id']})")
            print(f"   Intro  : {p['intro']}")
            print(f"   Compass: {p['compass']}")
            print(f'   Sample : "{p["sample"]}"\n')
        print("6. Custom / Remix — write your own .agents/SOUL.md or blend two companions.")
        return 0

    if args.soul_cmd == "apply":
        final_name, soul_path = apply_soul_preset(
            args.preset,
            assistant_name=args.name or "",
            root=ROOT,
        )
        chars = len(soul_path.read_text(encoding="utf-8", errors="replace").strip())
        print(f"[SOUL] Applied preset '{args.preset}' as '{final_name}' -> .agents/SOUL.md ({chars} chars)")
        return 0

    return 1


def cmd_onboarding(args: argparse.Namespace) -> int:
    """Update onboarding status in local `agent_os.json`."""
    cfg_path = ROOT / "agent_os.json"
    existing = load_json(cfg_path, default=None)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(existing, dict):
        cfg.update(existing)

    status = args.status.strip().lower()
    completed_at = now_local(ROOT).isoformat(timespec="seconds") if status in ("completed", "skipped") else ""
    cfg["onboarding"] = {
        "status": status,
        "completed_at": completed_at,
    }
    if args.assistant_name or args.preset:
        asst = dict(cfg.get("assistant") or {})
        if args.assistant_name:
            asst["name"] = args.assistant_name.strip()
        if args.preset:
            asst["preset"] = args.preset.strip().lower()
        cfg["assistant"] = asst

    if status == "pending":
        session_start.reset_onboarding_nudges(ROOT)

    atomic_write_json(cfg_path, cfg)
    print(f"[ONBOARDING] Status set to '{status}' in agent_os.json")
    return 0


def build_init_config(
    existing_raw: dict[str, Any] | None,
    *,
    name: str = "",
    tz_name: str = "",
    ides_raw: str = "",
    py_cmd: str = "",
    wb_dir: str = "",
    detected_tz: str = "UTC",
    detected_offset: float = 0.0,
    skip_onboarding: bool = False,
    now_iso: str = "",
) -> dict[str, Any]:
    """Compute the config `init` writes, preserving every existing user customization.

    Only explicitly provided values override an existing `agent_os.json`; first runs
    fall back to detected / neutral defaults. Completed or skipped onboarding is kept.
    """
    had_existing = isinstance(existing_raw, dict)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if had_existing:
        cfg = _deep_merge(cfg, copy.deepcopy(existing_raw))

    user = cfg.setdefault("user", {})
    if name.strip():
        user["name"] = name.strip()
    user["name"] = str(user.get("name") or "User").strip() or "User"
    if tz_name.strip():
        user["timezone"] = tz_name.strip()
        user["utc_offset_hours"] = detected_offset
    elif not had_existing or not (existing_raw.get("user") or {}).get("timezone"):
        user["timezone"] = detected_tz or "UTC"
        user["utc_offset_hours"] = detected_offset

    ides = cfg.setdefault("ides", {})
    if ides_raw.strip():
        ides["enabled"] = _parse_ides_arg(ides_raw)
    elif not had_existing:
        ides["enabled"] = list(SUPPORTED_IDES)
    if py_cmd.strip():
        ides["python_command"] = py_cmd.strip()
    if wb_dir.strip():
        ides["workbuddy_dir"] = wb_dir.strip()

    prev_status = str((cfg.get("onboarding") or {}).get("status") or "pending") if had_existing else "pending"
    prev_done_at = str((cfg.get("onboarding") or {}).get("completed_at") or "")
    if skip_onboarding:
        cfg["onboarding"] = {"status": "skipped", "completed_at": now_iso}
    elif prev_status in ("completed", "skipped"):
        cfg["onboarding"] = {"status": prev_status, "completed_at": prev_done_at or now_iso}
    else:
        cfg["onboarding"] = {"status": "pending", "completed_at": ""}
    return cfg


def cmd_init(args: argparse.Namespace) -> int:
    """Bootstrap or re-run setup: config, IDE adapters, skill mirrors, FTS5 index, and pre-commit gate.

    Safe to re-run: existing `agent_os.json` customizations are preserved unless overridden by flags.
    """
    ensure_base_dirs(ROOT)
    cfg_path = ROOT / "agent_os.json"
    existing_raw = load_json(cfg_path, default=None)
    had_existing = isinstance(existing_raw, dict)
    current = load_config(ROOT)
    detected_tz, detected_offset = detect_local_timezone()
    detected_ides = detect_installed_ides()
    cur_ides = list((current.get("ides") or {}).get("enabled") or []) if had_existing else []
    default_ides_str = ",".join(cur_ides) if cur_ides else (",".join(detected_ides) if detected_ides else "all")

    name = args.name
    tz_name = args.tz
    ides_raw = args.ides
    interactive = (not args.non_interactive) and (sys.stdin is not None) and sys.stdin.isatty()

    if interactive:
        if not name:
            cur_name = str((current.get("user") or {}).get("name") or "User")
            name = input(f"Your display name [{cur_name}]: ").strip() or cur_name
        if not tz_name:
            cur_tz = str((current.get("user") or {}).get("timezone") or "") if had_existing else ""
            default_tz = cur_tz or detected_tz
            prompt_hint = (
                "e.g. America/New_York, Europe/London, Asia/Tokyo, or LOCAL"
                if default_tz == "LOCAL"
                else "IANA name or LOCAL"
            )
            tz_name = input(f"Timezone ({prompt_hint}) [{default_tz}]: ").strip() or default_tz
        if not ides_raw:
            ides_raw = input(f"IDEs to configure (all or comma-separated) [{default_ides_str}]: ").strip() or default_ides_str

    try:
        cfg = build_init_config(
            existing_raw,
            name=name or "",
            tz_name=tz_name or "",
            ides_raw=ides_raw or "",
            py_cmd=args.python or "",
            wb_dir=args.workbuddy_dir or "",
            detected_tz=detected_tz,
            detected_offset=detected_offset,
            skip_onboarding=bool(getattr(args, "skip_onboarding", False)),
            now_iso=now_local(ROOT).isoformat(timespec="seconds"),
        )
    except ValueError as exc:
        print(f"[INIT] {exc}", file=sys.stderr)
        return 2

    atomic_write_json(cfg_path, cfg)
    user_name = cfg["user"]["name"]
    user_tz = cfg["user"]["timezone"]
    enabled_ides = list(cfg["ides"]["enabled"])
    py_cmd = str(cfg["ides"]["python_command"])
    wb_dir = str(cfg["ides"]["workbuddy_dir"])
    ob_status = str(cfg["onboarding"]["status"])
    mode = "updated (existing customizations preserved)" if had_existing else "created"
    print(f"[INIT] agent_os.json {mode}: user={user_name}, tz={user_tz}, ides={','.join(enabled_ides)}, onboarding={ob_status}")
    if str(user_tz).upper() == "LOCAL":
        print("[INIT] Note: timezone follows live OS local time (including DST changes).")
    elif not zoneinfo_available(str(user_tz)):
        print(
            f"[INIT] Note: Python's ZoneInfo database does not have '{user_tz}' "
            "(common on Windows without `tzdata`). Local OS DST is used when matching your system timezone; "
            "for other IANA zones, run `pip install tzdata` or pass `--tz LOCAL`."
        )

    if getattr(args, "soul", ""):
        final_asst, _ = apply_soul_preset(
            args.soul,
            assistant_name=getattr(args, "assistant_name", "") or "",
            root=ROOT,
        )
        print(f"[SOUL] Applied preset '{args.soul}' as '{final_asst}' -> .agents/SOUL.md")

    results = sync_enabled_adapters(
        ides=enabled_ides,
        root=ROOT,
        python_cmd=py_cmd,
        workbuddy_dir=wb_dir,
    )
    for ide, files in results.items():
        print(f"[SYNC] {ide:12s} -> {', '.join(files)}")

    if _install_pre_commit_hook(ROOT, py_cmd):
        print("[INIT] Installed .git/hooks/pre-commit safety gate (secret scan + quick selftest)")

    total_active, total_all, arch_cnt = reindex_vault(ROOT)
    print(f"[INIT] Built FTS5 index ({total_active} active, {total_all} total, {arch_cnt} archived)")

    rc, errors, warnings, checked = run_doctor(ROOT)
    print(f"[INIT] Doctor checked {checked} cards | Errors: {len(errors)} | Warnings: {len(warnings)}")
    for e in errors:
        print(f"  ERROR: {e}")
    for w in warnings:
        if w.startswith("[Hook Command]"):
            print(f"  WARN : {w}")

    privacy_note = _remote_privacy_warning(ROOT)
    if privacy_note:
        print(privacy_note)

    if rc != 0:
        return rc

    launch_target = getattr(args, "launch", "none") or "none"
    avail_clis = detect_launchable_clis()
    if launch_target == "none" and interactive and ob_status == "pending" and avail_clis:
        first_ide, first_bin = avail_clis[0]
        ans = input(f"\nLaunch your first onboarding chat now with {first_ide} ({Path(first_bin).name})? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            launch_target = first_ide

    launch_spec = build_cli_launch_command(launch_target, available_clis=avail_clis)
    if launch_spec is not None:
        ide_name, cmd = launch_spec
        print(f"[INIT] Launching {ide_name} onboarding session...")
        return subprocess.call(cmd, cwd=str(ROOT))

    if ob_status == "pending":
        print(
            '\nNext step: open this folder in Antigravity, Claude Code, Codex, WorkBuddy, Cursor, or Doubao Work '
            'and say "hi" (or run /onboarding) to pick your companion persona.'
        )
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Run AST syntax gate, offline core unit tests, and vault doctor hard-error gate."""
    t_start = time.time()

    py_targets: list[Path] = []
    for base in (
        ROOT / "framework" / "core",
        ROOT / "framework" / "examples",
        ROOT / "framework" / "tests",
        ROOT / "plugins",
    ):
        if base.exists():
            py_targets.extend(sorted(base.rglob("*.py")))
    for p in py_targets:
        try:
            ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=str(p))
        except SyntaxError as exc:
            print(f"[FAIL] AST syntax error in {p.relative_to(ROOT).as_posix()}:{exc.lineno}: {exc.msg}", file=sys.stderr)
            return 1
    print(f"[PASS] AST syntax gate ({len(py_targets)} Python file(s))")

    suites: list[tuple[str, list[str]]] = [
        ("_core", [CONSOLE_PY, "-X", "utf8", str(ROOT / "framework" / "core" / "_core.py"), "selftest"]),
        ("event_bus", [CONSOLE_PY, "-X", "utf8", str(ROOT / "framework" / "core" / "event_bus.py"), "selftest"]),
        ("memory_guard", [CONSOLE_PY, "-X", "utf8", str(ROOT / "framework" / "core" / "memory_guard.py"), "selftest"]),
        ("context_sync_hook", [CONSOLE_PY, "-X", "utf8", str(ROOT / "framework" / "core" / "context_sync_hook.py"), "--selftest"]),
    ]
    test_suite = ROOT / "framework" / "tests" / "test_endleaf.py"
    if test_suite.exists() and not getattr(args, "quick", False):
        suites.append(
            ("integration_tests", [CONSOLE_PY, "-X", "utf8", "-m", "unittest", "discover", "-s", "framework/tests", "-v"])
        )

    for name, cmd in suites:
        t0 = time.time()
        res = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=SUBPROC_FLAGS,
        )
        ms = int((time.time() - t0) * 1000)
        if res.returncode != 0:
            print(f"[FAIL] {name} exited {res.returncode} ({ms}ms):", file=sys.stderr)
            if res.stdout.strip():
                print(res.stdout.strip(), file=sys.stderr)
            if res.stderr.strip():
                print(res.stderr.strip(), file=sys.stderr)
            return 1
        combined = (res.stdout.strip() or res.stderr.strip()).splitlines()
        tail = combined[-1] if combined else "OK"
        print(f"[PASS] {name:20s} ({ms:4d}ms) {tail}")

    doc_rc, errors, warnings, checked = run_doctor(ROOT)
    print(f"[DOCTOR] Checked {checked} card(s) | Errors: {len(errors)} | Warnings: {len(warnings)}")
    for e in errors:
        print(f"  ERROR: {e}", file=sys.stderr)
    bpath = memory_guard.baseline_path(ROOT)
    ratchet_fail = False
    if bpath.exists():
        ev = memory_guard.evaluate_ratchet(warnings, bpath)
        print(
            f"[RATCHET] {len(ev['baselined'])} baselined | "
            f"{len(ev['regressions'])} NEW regression(s) | "
            f"{len(ev['stale_baseline'])} prunable"
        )
        if ev["regressions"]:
            for rk in ev["regressions"]:
                print(f"  REGRESSION: {rk}", file=sys.stderr)
            ratchet_fail = True
    if doc_rc != 0 or ratchet_fail:
        return 1

    elapsed = time.time() - t_start
    print(f"ALL {len(suites)} TEST SUITES & VAULT DOCTOR PASSED in {elapsed:.2f}s")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="endleaf Personal Agent OS Vault CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize agent_os.json, IDE adapters, skills, and FTS5 index")
    p_init.add_argument("--name", default="", help="Display name for user")
    p_init.add_argument("--tz", default="", help="IANA timezone or LOCAL (auto-detected by default)")
    p_init.add_argument("--ides", default="", help="Comma-separated IDEs or 'all'")
    p_init.add_argument("--python", default="", help="Python executable written into IDE hook configs")
    p_init.add_argument("--workbuddy-dir", default="", choices=["", ".codebuddy", ".workbuddy"], help="WorkBuddy config dir (default: keep existing, else .codebuddy)")
    p_init.add_argument("--soul", default="", help="Optional starter SOUL preset (sloane, arthur, wren, juno, cole)")
    p_init.add_argument("--assistant-name", default="", help="Optional custom name for your companion")
    p_init.add_argument("--skip-onboarding", action="store_true", help="Mark conversational onboarding as skipped")
    p_init.add_argument("--launch", default="none", help="Auto-launch onboarding CLI: auto, claude, codex, codebuddy, or none")
    p_init.add_argument("--non-interactive", action="store_true", help="Do not prompt on stdin")
    p_init.set_defaults(func=cmd_init)

    p_soul = sub.add_parser("soul", help="List or apply gamified starter SOUL companion presets")
    soul_sub = p_soul.add_subparsers(dest="soul_cmd", required=True)
    soul_sub.add_parser("list", help="Display the 5 starter companions + custom option")
    p_sa = soul_sub.add_parser("apply", help="Install a starter preset into .agents/SOUL.md")
    p_sa.add_argument("preset", help="Preset id: sloane, arthur, wren, juno, or cole")
    p_sa.add_argument("--name", default="", help="Custom companion name (replaces starter placeholder)")
    p_soul.set_defaults(func=cmd_soul)

    p_ob = sub.add_parser("onboarding", help="Update first-run onboarding state in agent_os.json")
    p_ob.add_argument("--status", required=True, choices=["pending", "completed", "skipped"])
    p_ob.add_argument("--assistant-name", default="", help="Persist companion name in agent_os.json")
    p_ob.add_argument("--preset", default="", help="Persist chosen preset id or 'custom'")
    p_ob.set_defaults(func=cmd_onboarding)

    p_sync = sub.add_parser("sync-adapters", help="Sync hooks, instruction shims, and canonical skills to enabled IDEs")
    p_sync.add_argument("--ides", default="", help="Comma-separated IDEs or 'all'")
    p_sync.add_argument("--python", default="", help="Override Python executable in hook commands")
    p_sync.add_argument("--workbuddy-dir", default="", help="Override WorkBuddy config dir (.codebuddy or .workbuddy)")
    p_sync.set_defaults(func=cmd_sync_adapters)

    p_exp = sub.add_parser("export-skills", help="Package canonical skills as standalone .zip bundles for GUI upload (e.g. Doubao Work)")
    p_exp.add_argument("--out", default="data/skill_bundles", help="Output directory (default: data/skill_bundles)")
    p_exp.set_defaults(func=cmd_export_skills)

    p_scan = sub.add_parser("scan-secrets", help="Scan files for API keys, tokens, government IDs, and card numbers")
    p_scan.add_argument("--staged", action="store_true", help="Scan only staged git blobs (used by the pre-commit gate)")
    p_scan.set_defaults(func=cmd_scan_secrets)

    sub.add_parser("version", help="Print installed endleaf framework version").set_defaults(func=cmd_version)

    p_skill = sub.add_parser("skill", help="Inspect effective skills or create a safe user override copy")
    skill_sub = p_skill.add_subparsers(dest="skill_cmd", required=True)
    skill_sub.add_parser("list", help="List all effective skills and show overrides")
    p_so = skill_sub.add_parser("override", help="Copy a built-in skill to skills/<name>/ for safe customization")
    p_so.add_argument("name", help="Built-in skill name (e.g. memory-capture)")
    p_so.add_argument("--force", action="store_true", help="Overwrite an existing copy in skills/<name>/")
    p_skill.set_defaults(func=cmd_skill)

    sub.add_parser("migrate", help="Apply pending idempotent config/workspace migrations").set_defaults(func=cmd_migrate)

    p_ae = sub.add_parser("archive-events", help="Rotate old events into data/events_archive/events-YYYY-MM.jsonl")
    p_ae.add_argument("--keep-days", type=int, default=60, help="Keep recent days in active events.jsonl (default: 60)")
    p_ae.set_defaults(func=cmd_archive_events)

    p_up = sub.add_parser("upgrade", help="Safely upgrade framework/ without touching user data or overrides")
    p_up.add_argument("--from", dest="from_path", default="", help="Local release archive (.zip/.tar.gz) or directory")
    p_up.add_argument("--repo", default="", help="GitHub repo (owner/name); falls back to agent_os.json framework.upstream_repo")
    p_up.add_argument("--version", default="", help="Specific release tag to download (e.g. v0.2.0)")
    p_up.add_argument("--dry-run", action="store_true", help="Preview version/skill/AGENTS.md changes without writing")
    p_up.add_argument("--allow-dirty", action="store_true", help="Proceed even if git working tree has uncommitted edits")
    p_up.add_argument("--no-commit", action="store_true", help="Skip automatic git commit after upgrade")
    p_up.add_argument("--update-readme", action="store_true", help="Also replace root README.md from the release bundle")
    p_up.set_defaults(func=cmd_upgrade)

    sub.add_parser("reindex", help="Rebuild 01_index/DIRECTORY.md and SQLite FTS5 search index").set_defaults(func=cmd_reindex)

    p_recall = sub.add_parser("recall", help="BM25 search across English & CJK terms, aliases, and tags")
    p_recall.add_argument("query", nargs="?", default="", help="Keyword or natural language query")
    p_recall.add_argument("--tag", default="", help="Filter by tag")
    p_recall.add_argument("--archive", action="store_true", help="Include 07_archive/")
    p_recall.add_argument("--limit", type=int, default=10, help="Max results")
    p_recall.set_defaults(func=cmd_recall)

    sub.add_parser("stats", help="Show vault summary, L0 budget, enabled IDEs, and providers").set_defaults(func=cmd_stats)
    p_doc = sub.add_parser("doctor", help="Run structural, frontmatter, size-cap, link, and provider checks")
    p_doc.add_argument("--ratchet", action="store_true", help="Fail if any NEW ratcheted warning appears beyond data/doctor_baseline.txt")
    p_doc.add_argument("--ratchet-init", action="store_true", help="Write current structural warnings to data/doctor_baseline.txt")
    p_doc.add_argument("--ratchet-prune", action="store_true", help="Remove fixed warnings from data/doctor_baseline.txt")
    p_doc.set_defaults(func=cmd_doctor)

    p_forget = sub.add_parser("forget", help="Register a Re-add Guard tombstone for a rejected/deleted memory fact")
    p_forget.add_argument("text", help="Fact statement to block from silent resurrection")
    p_forget.add_argument("--file", default="", help="Optional guarded file path scope (e.g. 02_profile/preferences.md)")
    p_forget.add_argument("--reason", default="", help="Optional short reason for forgetting")
    p_forget.add_argument("--days", type=int, default=180, help="Tombstone TTL in days (default 180)")
    p_forget.set_defaults(func=cmd_forget)

    p_guard = sub.add_parser("guard", help="Inspect or manage Re-add Guard & Outside-Edit Provenance state")
    p_guard.add_argument("action", choices=["status", "list", "unforget", "ack", "check"])
    p_guard.add_argument("target", nargs="?", default="", help="Tombstone ID (unforget) or candidate text (check)")
    p_guard.add_argument("--file", default="", help="Optional file scope for check")
    p_guard.set_defaults(func=cmd_guard)

    p_prop = sub.add_parser("propose", help="Write read-only sleep-time proposal to 00_inbox/proposed_updates.md")
    p_prop.add_argument("--days", type=int, default=2, help="Lookback days for episode miner (default: 2)")
    p_prop.set_defaults(func=cmd_propose)

    sub.add_parser("backup", help="Run backups for all enabled provider plugins").set_defaults(func=cmd_backup)

    p_self = sub.add_parser("selftest", help="Run AST gate, unit tests, integration tests, and vault doctor")
    p_self.add_argument("--quick", action="store_true", help="Skip integration suite for fast pre-commit checks")
    p_self.set_defaults(func=cmd_selftest)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
