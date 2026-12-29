#!/usr/bin/env python3
"""Zero-dependency stdlib foundation primitives for endleaf.

Consolidates workspace path discovery, user configuration loading (`agent_os.json`),
cross-platform timezone & IDE auto-detection, SOUL preset loading, cross-platform
advisory file locking (`fcntl` / `msvcrt`), PII/secret redaction, atomic JSON I/O,
and read-only SQLite connections.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

CORE_DIR = Path(__file__).resolve().parent
FRAMEWORK_DIR = CORE_DIR.parent
ROOT = FRAMEWORK_DIR.parent
CONFIG_FILE = ROOT / "agent_os.json"
EXAMPLE_CONFIG_FILE = ROOT / "agent_os.example.json"

SUBPROC_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
CONSOLE_PY = (
    str(Path(sys.executable).with_name("python.exe"))
    if os.name == "nt"
    and sys.executable.lower().endswith("pythonw.exe")
    and Path(sys.executable).with_name("python.exe").exists()
    else sys.executable
)

SOUL_PRESET_ORDER: tuple[str, ...] = ("sloane", "arthur", "wren", "juno", "cole")

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "framework": {
        "version": "0.1.0",
        "upstream_repo": "RyeKid/endleaf",
        "applied_migrations": [],
    },
    "user": {
        "name": "User",
        "timezone": "UTC",
        "utc_offset_hours": 0,
    },
    "assistant": {
        "name": "",
        "preset": "",
    },
    "onboarding": {
        "status": "pending",
        "completed_at": "",
    },
    "workspace": {
        "name": "endleaf",
        "l0_soft_cap_bytes": 6144,
        "l0_hard_cap_bytes": 24000,
        "card_soft_cap_bytes": 30720,
        "now_soft_cap_chars": 2000,
        "soul_soft_cap_chars": 1500,
        "preferences_soft_cap_chars": 1800,
        "dynamic_fact_stale_days": 60,
    },
    "ides": {
        "enabled": ["antigravity", "claude-code", "codex", "workbuddy", "cursor", "doubao-work"],
        "python_command": "python" if os.name == "nt" else "python3",
        "workbuddy_dir": ".codebuddy",
        "transcript_dirs": [],
    },
    "sync": {
        "core_push_files": [
            ".agents/SOUL.md",
            "01_index/NOW.md",
            "02_profile/preferences.md",
        ],
        "core_required_files": [
            ".agents/SOUL.md",
            "01_index/NOW.md",
        ],
        "ring_max_total": 24,
        "ring_max_per_conv": 4,
    },
    "providers": [],
}

SCRUB_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(?:sk|pk|ghp|gho|github_pat|AIza|xoxb|xoxp|hf)[-_A-Za-z0-9]{16,}\b"),
        "[REDACTED_KEY]",
    ),
    (
        re.compile(r"\bbot\d{6,12}:[A-Za-z0-9_-]{25,}\b"),
        "[REDACTED_BOT_TOKEN]",
    ),
    (
        re.compile(r"(?i)(?:api[_-]?key|token|secret|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9_\-.]{12,}['\"]?"),
        "[REDACTED_SECRET]",
    ),
    (
        re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
        "[REDACTED_SSN]",
    ),
    (
        re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
        "[REDACTED_ID]",
    ),
    (
        re.compile(r"(?<!\d)(?:62\d{14,17}|4\d{15}|5[1-5]\d{14}|3[47]\d{13})(?!\d)"),
        "[REDACTED_CARD]",
    ),
]
PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-\s]?)?(?:\(?\d{3}\)?[-\s]?\d{3}[-\s]?\d{4}|1[3-9]\d{9})(?!\d)")

# Lines containing this pragma are skipped by `scan_text_for_secrets` (for intentional synthetic test fixtures).
SECRET_SCAN_ALLOW_PRAGMA = "scan-secrets: allow"


def configure_stdio_utf8() -> None:
    """Safely configure UTF-8 stdout/stderr/stdin across platforms and headless runners."""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(root: Path = ROOT) -> dict[str, Any]:
    """Load runtime config: neutral built-in defaults deep-merged with local `agent_os.json`.

    `agent_os.example.json` is documentation only and is intentionally NEVER read at
    runtime, so sample identities (e.g. an example user name) can't leak into real
    sessions before `vault.py init` runs.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    data = load_json(root / "agent_os.json", default=None)
    if isinstance(data, dict):
        cfg = _deep_merge(cfg, copy.deepcopy(data))
    env_tz = os.environ.get("ENDLEAF_TZ", "").strip()
    if env_tz:
        cfg.setdefault("user", {})["timezone"] = env_tz
    env_name = os.environ.get("ENDLEAF_USER", "").strip()
    if env_name:
        cfg.setdefault("user", {})["name"] = env_name
    return cfg


def get_user_name(root: Path = ROOT) -> str:
    cfg = load_config(root)
    return str((cfg.get("user") or {}).get("name") or "User").strip() or "User"


def get_onboarding_status(root: Path = ROOT) -> str:
    """Return 'uninitialized' | 'pending' | 'completed' | 'skipped'."""
    cfg_path = root / "agent_os.json"
    if not cfg_path.exists():
        return "uninitialized"
    data = load_json(cfg_path, default={})
    if not isinstance(data, dict):
        return "pending"
    status = str((data.get("onboarding") or {}).get("status") or "pending").strip().lower()
    if status in ("completed", "skipped", "pending"):
        return status
    return "pending"


WINDOWS_TZ_TO_IANA: dict[str, str] = {
    "UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "Pacific Standard Time": "America/Los_Angeles",
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "India Standard Time": "Asia/Kolkata",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "New Zealand Standard Time": "Pacific/Auckland",
}


def _detect_windows_iana_tz() -> str:
    """Map Windows registry TimeZoneKeyName to an IANA name when recognized."""
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation",
        ) as key:
            win_tz, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
        return WINDOWS_TZ_TO_IANA.get(str(win_tz).strip(), "")
    except Exception:
        return ""


def zoneinfo_available(tz_name: str) -> bool:
    """True when `ZoneInfo(tz_name)` resolves locally (Windows lacks tzdata by default)."""
    if not tz_name or tz_name.upper() == "LOCAL":
        return True
    if ZoneInfo is None:
        return False
    try:
        ZoneInfo(tz_name)
        return True
    except Exception:
        return False


def detect_local_timezone() -> tuple[str, float]:
    """Detect local OS timezone IANA label (with Windows registry mapping) and UTC offset hours."""
    local_now = dt.datetime.now().astimezone()
    offset = local_now.utcoffset() or dt.timedelta(0)
    offset_hours = round(offset.total_seconds() / 3600.0, 2)
    env_tz = os.environ.get("TZ", "").strip()
    if env_tz and zoneinfo_available(env_tz):
        return env_tz, offset_hours
    tz_key = getattr(local_now.tzinfo, "key", None)
    if isinstance(tz_key, str) and tz_key:
        return tz_key, offset_hours
    localtime = Path("/etc/localtime")
    if os.name != "nt" and localtime.is_symlink():
        try:
            target = str(localtime.resolve())
            if "/zoneinfo/" in target:
                return target.split("/zoneinfo/", 1)[1], offset_hours
        except OSError:
            pass
    win_iana = _detect_windows_iana_tz()
    if win_iana:
        return win_iana, offset_hours
    return "LOCAL", offset_hours


def detect_installed_ides(home: Path | None = None) -> list[str]:
    """Best-effort detection of supported AI IDEs / CLIs present on the machine."""
    h = home or Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA") or (h / "AppData" / "Local"))
    doubao_present = (
        (local_app / "DoubaoWork").exists()
        or (h / "Library" / "Application Support" / "DoubaoWork").exists()
    )
    found: list[str] = []
    checks = [
        ("antigravity", (h / ".gemini" / "antigravity").exists() or bool(shutil.which("agy"))),
        ("claude-code", (h / ".claude").exists() or bool(shutil.which("claude"))),
        ("codex", (h / ".codex").exists() or bool(shutil.which("codex"))),
        (
            "workbuddy",
            (h / ".codebuddy").exists()
            or (h / ".workbuddy").exists()
            or bool(shutil.which("codebuddy")),
        ),
        ("cursor", (h / ".cursor").exists() or bool(shutil.which("cursor"))),
        ("doubao-work", doubao_present),
    ]
    for ide, present in checks:
        if present:
            found.append(ide)
    return found


def detect_launchable_clis() -> list[tuple[str, str]]:
    """Return installed interactive agent CLIs capable of auto-launching Turn 1."""
    found: list[tuple[str, str]] = []
    for ide, binary in (("claude-code", "claude"), ("codex", "codex"), ("workbuddy", "codebuddy")):
        resolved = shutil.which(binary)
        if resolved:
            found.append((ide, resolved))
    return found


def parse_simple_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Minimal key:value frontmatter splitter for preset templates."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            body = "\n".join(lines[idx + 1 :]).lstrip("\n")
            return meta, body
        if ":" in lines[idx]:
            k, v = lines[idx].split(":", 1)
            meta[k.strip()] = v.strip().strip("\"'")
    return {}, text


def get_framework_version(root: Path = ROOT) -> str:
    """Read the installed framework semantic version from `framework/VERSION`."""
    version_file = root / "framework" / "VERSION"
    if not version_file.exists():
        return "0.0.0"
    try:
        ver = version_file.read_text(encoding="utf-8", errors="replace").strip()
        return ver or "0.0.0"
    except OSError:
        return "0.0.0"


def list_soul_presets(root: Path = ROOT) -> list[dict[str, str]]:
    """Load starter companion presets from `framework/templates/souls/*.md` in curated order."""
    souls_dir = root / "framework" / "templates" / "souls"
    if not souls_dir.exists():
        return []
    by_id: dict[str, dict[str, str]] = {}
    for p in sorted(souls_dir.glob("*.md")):
        meta, body = parse_simple_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        pid = (meta.get("preset_id") or p.stem).strip().lower()
        by_id[pid] = {
            "preset_id": pid,
            "default_name": meta.get("default_name") or pid.title(),
            "intro": meta.get("intro") or "",
            "compass": meta.get("compass") or "",
            "sample": meta.get("sample") or "",
            "body": body,
            "path": p.relative_to(root).as_posix(),
        }
    ordered: list[dict[str, str]] = []
    for pid in SOUL_PRESET_ORDER:
        if pid in by_id:
            ordered.append(by_id.pop(pid))
    for pid in sorted(by_id.keys()):
        ordered.append(by_id[pid])
    return ordered


def apply_soul_preset(
    preset_id: str,
    *,
    assistant_name: str = "",
    root: Path = ROOT,
) -> tuple[str, Path]:
    """Install a starter SOUL preset into `.agents/SOUL.md` with optional custom name."""
    pid = preset_id.strip().lower()
    presets = {p["preset_id"]: p for p in list_soul_presets(root)}
    if pid not in presets:
        available = ", ".join(presets.keys())
        raise ValueError(f"Unknown SOUL preset '{preset_id}'. Available: {available}")

    chosen = presets[pid]
    final_name = (assistant_name or chosen["default_name"]).strip()
    rendered = chosen["body"].replace("{{ASSISTANT_NAME}}", final_name).strip() + "\n"
    soul_path = root / ".agents" / "SOUL.md"
    atomic_write_text(soul_path, rendered)

    cfg_path = root / "agent_os.json"
    if cfg_path.exists():
        cfg = load_json(cfg_path, default={})
        if isinstance(cfg, dict):
            cfg["assistant"] = {"name": final_name, "preset": pid}
            atomic_write_json(cfg_path, cfg)

    return final_name, soul_path


def get_timezone(root: Path = ROOT) -> dt.tzinfo:
    """Resolve configured timezone while preserving dynamic OS DST on Windows without tzdata."""
    cfg = load_config(root)
    user_cfg = cfg.get("user") or {}
    tz_name = str(user_cfg.get("timezone") or "").strip()
    live_local = dt.datetime.now().astimezone().tzinfo or dt.timezone.utc

    if not tz_name or tz_name.upper() == "LOCAL":
        return live_local
    if ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    # Windows without `tzdata`: if configured IANA matches the live OS timezone, follow OS DST.
    if tz_name == _detect_windows_iana_tz():
        return live_local
    if "utc_offset_hours" in user_cfg and user_cfg["utc_offset_hours"] is not None:
        try:
            return dt.timezone(dt.timedelta(hours=float(user_cfg["utc_offset_hours"])))
        except (TypeError, ValueError):
            pass
    return live_local


def now_local(root: Path = ROOT) -> dt.datetime:
    return dt.datetime.now(tz=get_timezone(root))


def redact_text(text: str, *, include_phone: bool = False) -> str:
    out = str(text)
    for pat, repl in SCRUB_PATTERNS:
        out = pat.sub(repl, out)
    if include_phone:
        out = PHONE_PATTERN.sub("[REDACTED_PHONE]", out)
    return out


def redact_obj(obj: Any, *, include_phone: bool = False) -> Any:
    if isinstance(obj, str):
        return redact_text(obj, include_phone=include_phone)
    if isinstance(obj, dict):
        return {str(k): redact_obj(v, include_phone=include_phone) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v, include_phone=include_phone) for v in obj]
    return obj


def scan_text_for_secrets(text: str) -> list[tuple[str, int, str]]:
    """Detect likely credentials / government IDs / card numbers in text.

    Returns `(label, line_number, masked_preview)` tuples. Never returns the raw secret.
    Phone numbers are intentionally excluded to avoid false positives on ordinary numbers.
    """
    findings: list[tuple[str, int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if SECRET_SCAN_ALLOW_PRAGMA in line:
            continue
        for pat, tag in SCRUB_PATTERNS:
            m = pat.search(line)
            if m:
                token = m.group(0)
                label = tag.strip("[]").replace("REDACTED_", "").lower()
                findings.append((label, lineno, f"{token[:4]}... ({len(token)} chars)"))
    return findings


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform advisory lock (fcntl on POSIX, msvcrt on Windows)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0 and lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()


def connect_ro_sqlite(db_path: Path, timeout: float = 1.5) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def run_selftest() -> int:
    configure_stdio_utf8()
    with tempfile.TemporaryDirectory(prefix="endleaf_core_") as td:
        tp = Path(td)

        # 1. Config loading, deep merge, and onboarding status
        assert get_onboarding_status(tp) == "uninitialized"

        # 1a. Example config must never leak into runtime identity before init
        (tp / "agent_os.example.json").write_text(
            json.dumps({"user": {"name": "ExampleName"}, "assistant": {"name": "ExampleBot"}}),
            encoding="utf-8",
        )
        assert get_user_name(tp) == "User", "Example config leaked into runtime identity"
        assert load_config(tp)["assistant"]["name"] == ""

        # 1b. Env overrides must not mutate the shared DEFAULT_CONFIG
        os.environ["ENDLEAF_USER"] = "EnvOnly"
        try:
            assert get_user_name(tp) == "EnvOnly"
        finally:
            del os.environ["ENDLEAF_USER"]
        assert DEFAULT_CONFIG["user"]["name"] == "User", "DEFAULT_CONFIG was mutated"
        assert get_user_name(tp) == "User"

        (tp / "agent_os.json").write_text(
            json.dumps({
                "user": {"name": "Taylor", "timezone": "UTC", "utc_offset_hours": 0},
                "onboarding": {"status": "completed", "completed_at": "2026-12-23T00:00:00Z"},
            }),
            encoding="utf-8",
        )
        assert get_user_name(tp) == "Taylor"
        assert get_onboarding_status(tp) == "completed"
        assert get_timezone(tp) is not None

        # 2. Secret & PII redaction (synthetic tokens built dynamically)
        fake_api_key = "sk-" + "1234567890" + "abcdefghij"
        fake_bot_tok = "bot" + "1234567:" + "A" * 12 + "_" + "B" * 14
        fake_card = "4111" + "1111" + "1111" + "1111"
        raw = (
            f"key={fake_api_key} {fake_bot_tok} "
            f"password=mysecretpass123 ssn=123-45-6789 card={fake_card} phone=555-867-5309"  # scan-secrets: allow
        )
        r_default = redact_text(raw, include_phone=False)
        for tag in ("[REDACTED_KEY]", "[REDACTED_BOT_TOKEN]", "[REDACTED_SECRET]", "[REDACTED_SSN]", "[REDACTED_CARD]"):
            assert tag in r_default, f"Missing {tag} in {r_default}"
        assert "555-867-5309" in r_default
        r_phone = redact_text(raw, include_phone=True)
        assert "[REDACTED_PHONE]" in r_phone and "555-867-5309" not in r_phone

        # 2b. Secret scanner: detects + masks, honors allow pragma, ignores phones
        found_labels = {lbl for lbl, _, _ in scan_text_for_secrets(raw)}
        for lbl in ("key", "bot_token", "secret", "ssn", "card"):
            assert lbl in found_labels, f"Scanner missed {lbl}: {found_labels}"
        assert all(fake_api_key not in prev for _, _, prev in scan_text_for_secrets(raw)), "Scanner leaked raw secret"
        assert scan_text_for_secrets(f"{fake_api_key}  # {SECRET_SCAN_ALLOW_PRAGMA}") == []
        assert scan_text_for_secrets("call me at 555-867-5309") == []

        # 3. Atomic JSON & cross-platform file lock
        jp = tp / "sub" / "state.json"
        with file_lock(tp / "sub" / "state.lock"):
            atomic_write_json(jp, {"ok": True, "i18n": "hello 世界"})
        assert load_json(jp) == {"ok": True, "i18n": "hello 世界"}
        assert load_json(tp / "missing.json", default={"fallback": 1}) == {"fallback": 1}

        # 4. Read-only SQLite helper
        dbp = tp / "ro.db"
        c_rw = sqlite3.connect(dbp)
        try:
            c_rw.execute("CREATE TABLE items (id INTEGER, label TEXT)")
            c_rw.execute("INSERT INTO items VALUES (7, 'ok')")
            c_rw.commit()
        finally:
            c_rw.close()

        c_ro = connect_ro_sqlite(dbp)
        try:
            row = c_ro.execute("SELECT id, label FROM items").fetchone()
            assert row["id"] == 7 and row["label"] == "ok"
        finally:
            c_ro.close()

    print("[PASS] _core selftest (config, onboarding, redaction, file_lock, atomic JSON, ro SQLite)")
    return 0


if __name__ == "__main__":
    if any(a in ("selftest", "--selftest") for a in sys.argv[1:]):
        raise SystemExit(run_selftest())
