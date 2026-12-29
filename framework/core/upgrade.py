#!/usr/bin/env python3
"""Safe, reversible framework upgrader for endleaf (Plan B).

Upgrades ONLY framework-owned files (`framework/`, the marker-fenced section of
`AGENTS.md`, and safe metadata files) while leaving all user data (`01_index/`–
`06_logs/`, `.agents/SOUL.md`, `agent_os.json`, `skills/` overrides, `plugins/`)
completely untouched.

Supports:
  - Local archive (`.zip`, `.tar.gz`, `.tgz`, `.tar`) or extracted release folder (`--from`)
  - GitHub release/tag download (`--repo owner/name [--version vX.Y.Z]`, proxy-aware)
  - Dry-run preview (`--dry-run`)
  - Windows-safe atomic directory swap with automatic rollback on swap errors
  - Post-upgrade `migrate`, `sync-adapters`, `reindex`, `selftest --quick`, and git commit
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

_CORE_DIR = Path(__file__).resolve().parent
if str(_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(_CORE_DIR))

from _core import (  # noqa: E402
    CONSOLE_PY,
    ROOT,
    SUBPROC_FLAGS,
    atomic_write_text,
    get_framework_version,
    load_config,
)
from adapters import list_shadowed_builtin_skills  # noqa: E402

AGENTS_BEGIN = "<!-- endleaf:framework:begin -->"
AGENTS_END = "<!-- endleaf:framework:end -->"
SAFE_METADATA_FILES: tuple[str, ...] = (
    "agent_os.example.json",
    ".github/workflows/ci.yml",
    ".github/workflows/ci-macos.yml",
    "LICENSE",
)
COMMIT_STAGE_PATHS: tuple[str, ...] = (
    "framework",
    "AGENTS.md",
    "agent_os.example.json",
    ".github",
    "LICENSE",
    "adapters",
    ".agents",
    ".claude",
    ".codex",
    ".codebuddy",
    ".workbuddy",
    ".cursor",
    ".user_skills",
    "01_index/DIRECTORY.md",
)


def extract_framework_block(agents_text: str) -> str | None:
    """Return the exact marker-fenced framework block (inclusive of markers), or None."""
    start = agents_text.find(AGENTS_BEGIN)
    if start < 0:
        return None
    end = agents_text.find(AGENTS_END, start + len(AGENTS_BEGIN))
    if end < 0:
        return None
    return agents_text[start : end + len(AGENTS_END)]


def patch_agents_md(user_text: str, new_block: str) -> tuple[str | None, bool]:
    """Replace only the marker-fenced framework block inside user's `AGENTS.md`.

    Returns `(patched_text, True)` when markers are present and well-ordered;
    otherwise returns `(None, False)` so user text is never overwritten blindly.
    """
    start = user_text.find(AGENTS_BEGIN)
    if start < 0:
        return None, False
    end = user_text.find(AGENTS_END, start + len(AGENTS_BEGIN))
    if end < 0:
        return None, False
    patched = user_text[:start] + new_block + user_text[end + len(AGENTS_END) :]
    return patched, True


def _is_within_dir(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _locate_bundle_root(extracted_dir: Path) -> Path:
    """Find the directory containing `framework/VERSION` and `framework/core/vault.py`."""
    candidates = [extracted_dir]
    children = [p for p in sorted(extracted_dir.iterdir()) if p.is_dir()]
    if len(children) == 1:
        candidates.append(children[0])
    else:
        candidates.extend(children)

    for cand in candidates:
        if (cand / "framework" / "VERSION").is_file() and (cand / "framework" / "core" / "vault.py").is_file():
            return cand
    raise ValueError(
        f"Invalid endleaf release bundle at {extracted_dir}: "
        "missing framework/VERSION or framework/core/vault.py"
    )


def _safe_extract_archive(archive_path: Path, dest: Path) -> Path:
    """Extract `.zip` or `.tar*` safely, rejecting any path-traversal entries (zip-slip)."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    name_low = archive_path.name.lower()

    if name_low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                member_name = info.filename
                if member_name.startswith(("/", "\\")) or ".." in Path(member_name).parts:
                    raise ValueError(f"Unsafe archive entry rejected: {member_name}")
                target = (dest_resolved / member_name).resolve()
                if not _is_within_dir(dest_resolved, target):
                    raise ValueError(f"Archive path traversal rejected: {member_name}")
            zf.extractall(dest_resolved)
    elif name_low.endswith((".tar.gz", ".tgz", ".tar")):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk():
                    raise ValueError(f"Unsafe symlink/hardlink entry rejected: {member.name}")
                if member.name.startswith(("/", "\\")) or ".." in Path(member.name).parts:
                    raise ValueError(f"Unsafe archive entry rejected: {member.name}")
                target = (dest_resolved / member.name).resolve()
                if not _is_within_dir(dest_resolved, target):
                    raise ValueError(f"Archive path traversal rejected: {member.name}")
            tf.extractall(dest_resolved)
    else:
        raise ValueError(f"Unsupported archive format: {archive_path.name} (expected .zip, .tar.gz, .tgz, or .tar)")

    return _locate_bundle_root(dest_resolved)


def _download_url(url: str, dest_file: Path, *, timeout: float = 30.0) -> None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "endleaf-upgrader/1.0",
            "Accept": "application/vnd.github+json, application/octet-stream, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dest_file.write_bytes(resp.read())


def _download_github_release(repo: str, version: str, work_dir: Path) -> Path:
    """Download a GitHub release tarball (respects HTTPS_PROXY / HTTP_PROXY env vars)."""
    clean_repo = repo.strip().strip("/")
    if "/" not in clean_repo or len(clean_repo.split("/")) != 2:
        raise ValueError(f"Invalid GitHub repo '{repo}'. Expected 'owner/name'.")

    tar_path = work_dir / "release.tar.gz"
    if version.strip():
        raw_ver = version.strip()
        tags = [raw_ver] if raw_ver.startswith("v") else [f"v{raw_ver}", raw_ver]
        last_err: Exception | None = None
        for tag in tags:
            url = f"https://github.com/{clean_repo}/archive/refs/tags/{tag}.tar.gz"
            try:
                _download_url(url, tar_path)
                return tar_path
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        raise RuntimeError(f"Failed to download tag {tags} from {clean_repo}: {last_err}")

    # Latest release via GitHub API, falling back to refs/heads/main tarball
    api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
    try:
        req = urllib.request.Request(
            api_url,
            headers={
                "User-Agent": "endleaf-upgrader/1.0",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        tarball_url = str(meta.get("tarball_url") or "").strip()
        if tarball_url:
            _download_url(tarball_url, tar_path)
            return tar_path
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        pass

    fallback_url = f"https://github.com/{clean_repo}/archive/refs/heads/main.tar.gz"
    _download_url(fallback_url, tar_path)
    return tar_path


def _git_run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=SUBPROC_FLAGS,
    )


def _list_builtin_skills(base_root: Path) -> set[str]:
    skills_dir = base_root / "framework" / "skills"
    if not skills_dir.exists():
        return set()
    return {
        p.name
        for p in skills_dir.iterdir()
        if p.is_dir() and (p / "SKILL.md").exists()
    }


def _swap_framework_dir(root: Path, incoming_fw: Path) -> None:
    """Windows-safe atomic swap of `framework/` with automatic rollback on failure."""
    live_fw = root / "framework"
    new_fw = root / ".framework.new"
    bak_fw = root / ".framework.bak"

    for stale in (new_fw, bak_fw):
        if stale.exists():
            shutil.rmtree(stale)

    shutil.copytree(
        incoming_fw,
        new_fw,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    moved_live = False
    try:
        if live_fw.exists():
            os.rename(live_fw, bak_fw)
            moved_live = True
        os.rename(new_fw, live_fw)
    except Exception:
        if moved_live and bak_fw.exists() and not live_fw.exists():
            try:
                os.rename(bak_fw, live_fw)
            except OSError:
                pass
        if new_fw.exists():
            shutil.rmtree(new_fw, ignore_errors=True)
        raise

    if bak_fw.exists():
        shutil.rmtree(bak_fw, ignore_errors=True)


def run_upgrade(
    root: Path = ROOT,
    *,
    from_path: str = "",
    repo: str = "",
    version: str = "",
    dry_run: bool = False,
    allow_dirty: bool = False,
    no_commit: bool = False,
    update_readme: bool = False,
    python_exe: str = CONSOLE_PY,
) -> dict[str, Any]:
    """Upgrade `framework/` and marker-fenced `AGENTS.md` block safely."""
    has_git = (root / ".git").exists()
    if has_git and not dry_run and not allow_dirty:
        st = _git_run(root, "status", "--porcelain")
        if st.returncode == 0 and st.stdout.strip():
            raise RuntimeError(
                "Git working tree has uncommitted changes. Commit or stash them first "
                "(or re-run with --allow-dirty)."
            )

    cfg = load_config(root)
    configured_repo = str((cfg.get("framework") or {}).get("upstream_repo") or "").strip()
    target_repo = repo.strip() or configured_repo

    if not from_path and not target_repo:
        raise ValueError(
            "No upgrade source specified. Pass --from <archive-or-dir> for offline upgrade, "
            "or pass --repo <owner/name> (or set framework.upstream_repo in agent_os.json)."
        )

    old_ver = get_framework_version(root)
    old_builtins = _list_builtin_skills(root)
    warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="endleaf_upgrade_") as td:
        tmp_dir = Path(td)
        if from_path:
            src = Path(from_path).expanduser()
            if not src.exists():
                raise FileNotFoundError(f"Upgrade source not found: {src}")
            if src.is_dir():
                bundle_root = _locate_bundle_root(src.resolve())
            else:
                bundle_root = _safe_extract_archive(src, tmp_dir / "extracted")
        else:
            archive = _download_github_release(target_repo, version, tmp_dir)
            bundle_root = _safe_extract_archive(archive, tmp_dir / "extracted")

        new_ver = get_framework_version(bundle_root)
        new_builtins = _list_builtin_skills(bundle_root)
        added_skills = sorted(new_builtins - old_builtins)
        removed_skills = sorted(old_builtins - new_builtins)
        shadowed = list_shadowed_builtin_skills(root)

        agents_src = bundle_root / "AGENTS.md"
        agents_dst = root / "AGENTS.md"
        incoming_block = (
            extract_framework_block(agents_src.read_text(encoding="utf-8", errors="replace"))
            if agents_src.exists()
            else None
        )
        agents_status = "unchanged"
        if incoming_block is not None and agents_dst.exists():
            _, ok = patch_agents_md(
                agents_dst.read_text(encoding="utf-8", errors="replace"),
                incoming_block,
            )
            agents_status = "will_patch_markers" if ok else "missing_markers_will_propose_inbox"
        elif incoming_block is not None and not agents_dst.exists():
            agents_status = "will_create"

        summary: dict[str, Any] = {
            "old_version": old_ver,
            "new_version": new_ver,
            "added_skills": added_skills,
            "removed_skills": removed_skills,
            "shadowed_overrides": shadowed,
            "agents_status": agents_status,
            "dry_run": dry_run,
            "committed": False,
            "warnings": warnings,
            "steps": [],
            "returncode": 0,
        }

        if dry_run:
            return summary

        # 1. Atomic swap of framework/ (Windows-safe rename with rollback)
        _swap_framework_dir(root, bundle_root / "framework")
        summary["steps"].append(f"Swapped framework/ ({old_ver} -> {new_ver})")

        # 2. Patch ONLY marker-fenced section of AGENTS.md
        if incoming_block is not None:
            if not agents_dst.exists():
                atomic_write_text(agents_dst, agents_src.read_text(encoding="utf-8", errors="replace"))
                summary["steps"].append("Created AGENTS.md from release bundle")
            else:
                cur_text = agents_dst.read_text(encoding="utf-8", errors="replace")
                patched, ok = patch_agents_md(cur_text, incoming_block)
                if ok and patched is not None:
                    atomic_write_text(agents_dst, patched)
                    summary["steps"].append("Patched AGENTS.md framework block (User Snapshot untouched)")
                else:
                    inbox_file = root / "00_inbox" / "AGENTS_framework_update.md"
                    atomic_write_text(
                        inbox_file,
                        "# AGENTS.md Framework Section Update\n\n"
                        "Your `AGENTS.md` is missing the `endleaf:framework:begin` / `end` markers, "
                        "so the upgrader left it untouched. Merge the block below manually:\n\n"
                        + incoming_block
                        + "\n",
                    )
                    warnings.append(
                        "AGENTS.md missing framework markers — left untouched and saved update to 00_inbox/AGENTS_framework_update.md"
                    )

        # 3. Refresh safe framework metadata (never overwrite README unless opted in)
        for rel in SAFE_METADATA_FILES:
            src_f = bundle_root / rel
            if src_f.is_file():
                dst_f = root / rel
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)
        if update_readme and (bundle_root / "README.md").is_file():
            shutil.copy2(bundle_root / "README.md", root / "README.md")
            summary["steps"].append("Updated README.md (--update-readme)")

        # 4. Run fresh subprocesses against the NEW framework/core/vault.py
        new_vault = root / "framework" / "core" / "vault.py"
        for sub_args in (
            ["migrate"],
            ["sync-adapters"],
            ["reindex"],
            ["selftest", "--quick"],
        ):
            res = subprocess.run(
                [python_exe, "-X", "utf8", str(new_vault), *sub_args],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=SUBPROC_FLAGS,
            )
            label = " ".join(sub_args)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip()[:400]
                warnings.append(f"Post-upgrade '{label}' exited {res.returncode}: {detail}")
                summary["returncode"] = res.returncode
            else:
                summary["steps"].append(f"Ran {label}")

    # 5. Remind about shadowed user overrides so user can diff if desired
    if summary["shadowed_overrides"]:
        summary["shadowed_after"] = [
            s for s in summary["shadowed_overrides"] if (root / "framework" / "skills" / s).exists()
        ]
    else:
        summary["shadowed_after"] = []

    # 6. Auto-commit upgrade cleanly when verification passed and repo has history
    if has_git and not no_commit and summary["returncode"] == 0:
        has_head = _git_run(root, "rev-parse", "--verify", "HEAD").returncode == 0
        if has_head:
            stage_targets = [p for p in COMMIT_STAGE_PATHS if (root / p).exists()]
            if update_readme and (root / "README.md").exists():
                stage_targets.append("README.md")
            if stage_targets:
                _git_run(root, "add", "--", *stage_targets)
            diff_chk = _git_run(root, "diff", "--cached", "--quiet")
            if diff_chk.returncode != 0:
                msg = f"chore(framework): upgrade endleaf v{old_ver} -> v{new_ver}"
                c_res = _git_run(root, "commit", "-m", msg)
                if c_res.returncode == 0:
                    summary["committed"] = True
                    summary["commit_message"] = msg
                else:
                    warnings.append(f"Auto-commit skipped: {(c_res.stderr or c_res.stdout).strip()[:200]}")

    return summary
