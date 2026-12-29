#!/usr/bin/env python3
"""Comprehensive stdlib integration tests for endleaf.

Covers:
  - All 5 IDE hook envelopes (Antigravity, Claude Code, Codex, WorkBuddy, Cursor)
  - Cursor beforeSubmitPrompt delta file fallback (`data/.cursor_delta.md`)
  - Multi-IDE transcript parsing (Antigravity, Claude Code, Codex rollout, generic)
  - Episode miner 5-stage denoising, PII redaction, and telemetry
  - Provider plugin lifecycle (watched DBs, live facts, doctor checks, backup)
  - Vault reindex, English + CJK FTS5 BM25 recall, doctor, and adapter sync
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CORE_DIR = ROOT / "framework" / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import _core  # noqa: E402
import adapters  # noqa: E402
import context_sync_hook  # noqa: E402
import episode_miner  # noqa: E402
import event_bus  # noqa: E402
import memory_guard  # noqa: E402
import hook_runner  # noqa: E402
import migrations  # noqa: E402
import providers  # noqa: E402
import session_start  # noqa: E402
import transcripts  # noqa: E402
import upgrade  # noqa: E402
import vault  # noqa: E402


def _make_mini_workspace(base: Path) -> Path:
    """Create an isolated minimal workspace inside a tempdir matching the framework/ layout."""
    (base / "framework" / "skills" / "memory-capture").mkdir(parents=True)
    (base / "framework" / "skills" / "memory-capture" / "SKILL.md").write_text(
        "---\nname: memory-capture\ndescription: Test skill\n---\n# Memory Capture\n",
        encoding="utf-8",
    )
    (base / "framework" / "VERSION").write_text("0.1.0\n", encoding="utf-8")
    (base / "skills").mkdir(parents=True)
    (base / ".agents").mkdir(parents=True)
    (base / ".agents" / "SOUL.md").write_text(
        "# SOUL\nCandid and grounded assistant.\n",
        encoding="utf-8",
    )
    (base / "AGENTS.md").write_text("# Operating Manual\n", encoding="utf-8")
    (base / "00_inbox").mkdir(parents=True)
    (base / "00_inbox" / "README.md").write_text("# Inbox\n", encoding="utf-8")
    (base / "01_index").mkdir(parents=True)
    (base / "01_index" / "NOW.md").write_text(
        "---\nid: index-now\ntitle: NOW\ntype: index\nstatus: active\n"
        "updated: 2026-12-23\nsensitivity: low\nsummary: Active focus\n---\n\n# NOW\nShip Project Apollo.\n",
        encoding="utf-8",
    )
    (base / "02_profile").mkdir(parents=True)
    (base / "02_profile" / "preferences.md").write_text(
        "---\nid: profile-pref\ntitle: Preferences\ntype: profile\nstatus: active\n"
        "updated: 2026-12-23\nsensitivity: low\nsummary: Rules\n---\n\n# Preferences\nLead with conclusions.\n",
        encoding="utf-8",
    )
    (base / "03_areas" / "work").mkdir(parents=True)
    (base / "03_areas" / "work" / "notes.md").write_text(
        "---\nid: area-work-notes\ntitle: Work Notes\ntype: area\nstatus: active\n"
        "aliases: [apollo, 架构笔记]\ntags: [work, architecture]\n"
        "updated: 2026-12-23\nsensitivity: low\nsummary: Multilingual architecture notes\n---\n\n"
        "# Work Notes\nEvaluating zero-dependency local agent memory and 中文检索性能.\n",
        encoding="utf-8",
    )
    (base / "06_logs" / "journal").mkdir(parents=True)
    (base / "07_archive").mkdir(parents=True)
    (base / "data").mkdir(parents=True)
    return base


class TestMultiIDEAdapters(unittest.TestCase):
    def test_all_five_ide_envelopes_and_cursor_delta_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_ides_") as td:
            ws = _make_mini_workspace(Path(td))

            # 1. Verify SessionStart envelopes for all 5 IDEs
            ag_out = hook_runner.dispatch_hook("antigravity", "session_start", {"conversationId": "ag-1"}, root=ws)
            self.assertIn("injectSteps", ag_out)
            self.assertIn("Vault Session Bootstrap", ag_out["injectSteps"][0]["systemMessage"]["systemMessage"])

            for ide in ("claude-code", "codex", "workbuddy"):
                out = hook_runner.dispatch_hook(ide, "session_start", {"session_id": f"{ide}-1"}, root=ws)
                self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
                self.assertIn("Ship Project Apollo", out["hookSpecificOutput"]["additionalContext"])

            cur_start = hook_runner.dispatch_hook("cursor", "session_start", {"conversation_id": "cur-1"}, root=ws)
            self.assertIn("additional_context", cur_start)
            self.assertIn("Ship Project Apollo", cur_start["additional_context"])

            db_start = hook_runner.dispatch_hook("doubao-work", "session_start", {}, root=ws)
            self.assertIn("plainText", db_start)
            self.assertIn("Ship Project Apollo", db_start["plainText"])

            # 2. External update -> verify pre_turn delta across Claude Code & Cursor fallback
            (ws / "02_profile" / "preferences.md").write_text(
                "---\nid: profile-pref\ntitle: Preferences\ntype: profile\nstatus: active\n"
                "updated: 2026-12-23\nsensitivity: low\nsummary: Rules\n---\n\n# Preferences\nUpdated rule: zero fluff.\n",
                encoding="utf-8",
            )

            cc_delta = hook_runner.dispatch_hook(
                "claude-code",
                "pre_turn",
                {"session_id": "claude-code-1", "prompt": "What changed?"},
                root=ws,
            )
            self.assertEqual(cc_delta["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("Updated rule: zero fluff.", cc_delta["hookSpecificOutput"]["additionalContext"])

            cur_pre = hook_runner.dispatch_hook(
                "cursor",
                "pre_turn",
                {"conversation_id": "cur-1", "prompt": "Check updates"},
                root=ws,
            )
            self.assertEqual(cur_pre, {"continue": True})
            delta_file = ws / adapters.cursor_delta_rel("cur-1")
            self.assertTrue(delta_file.exists())
            self.assertIn("Updated rule: zero fluff.", delta_file.read_text(encoding="utf-8"))

            db_delta = hook_runner.dispatch_hook("doubao-work", "pre_turn", {"prompt": "Check"}, root=ws)
            self.assertIn("Updated rule: zero fluff.", db_delta["plainText"])
            hook_runner.dispatch_hook("doubao-work", "stop", {"last_assistant_message": "Synced."}, root=ws)

            # 3. Stop clears self-echo; next Cursor turn without external changes removes delta file
            hook_runner.dispatch_hook(
                "cursor",
                "stop",
                {"conversation_id": "cur-1", "last_assistant_message": "Noted the updated preference."},
                root=ws,
            )
            cur_pre_clean = hook_runner.dispatch_hook(
                "cursor",
                "pre_turn",
                {"conversation_id": "cur-1", "prompt": "Next question"},
                root=ws,
            )
            self.assertEqual(cur_pre_clean, {"continue": True})
            self.assertFalse(delta_file.exists())

            # Ring buffer captured both Doubao Work and Cursor turns cleanly
            ring = context_sync_hook.load_recent_ring(ws / "data" / "recent_turns_ring.json")
            self.assertEqual(len(ring), 2)
            by_ide = {e["ide"]: e for e in ring}
            self.assertIn("cursor", by_ide)
            self.assertIn("doubao-work", by_ide)
            self.assertIn("Check updates", by_ide["cursor"]["user"])

    def test_cursor_parallel_tabs_isolate_delta_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_cur_tabs_") as td:
            ws = _make_mini_workspace(Path(td))
            ss_a = hook_runner.dispatch_hook("cursor", "session_start", {"conversation_id": "cur-tab-a"}, root=ws)
            ss_b = hook_runner.dispatch_hook("cursor", "session_start", {"conversation_id": "cur-tab-b"}, root=ws)
            rel_a = adapters.cursor_delta_rel("cur-tab-a")
            rel_b = adapters.cursor_delta_rel("cur-tab-b")
            self.assertNotEqual(rel_a, rel_b)
            self.assertIn(f"[Cursor Session Delta File]: `{rel_a}`", ss_a["additional_context"])
            self.assertIn(f"[Cursor Session Delta File]: `{rel_b}`", ss_b["additional_context"])

            # External update occurs -> Tab A sees delta; Tab B also runs pre_turn then stop cleanly
            (ws / "02_profile" / "preferences.md").write_text(
                "---\nupdated: 2026-12-29\n---\n# Preferences\n- Parallel Cursor update rule.\n",
                encoding="utf-8",
            )
            hook_runner.dispatch_hook("cursor", "pre_turn", {"conversation_id": "cur-tab-a", "prompt": "check A"}, root=ws)
            file_a = ws / rel_a
            file_b = ws / rel_b
            self.assertTrue(file_a.exists())
            self.assertIn("Parallel Cursor update rule.", file_a.read_text(encoding="utf-8"))

            # Tab B runs stop + clean pre_turn -> MUST NOT delete or overwrite Tab A's pending delta
            hook_runner.dispatch_hook("cursor", "stop", {"conversation_id": "cur-tab-b", "last_assistant_message": "done B"}, root=ws)
            hook_runner.dispatch_hook("cursor", "pre_turn", {"conversation_id": "cur-tab-b", "prompt": "clean B"}, root=ws)
            self.assertTrue(file_a.exists(), "Tab B clobbered Tab A's pending delta file!")
            self.assertFalse(file_b.exists())

            # Tab A finishes stop -> ONLY Tab A's delta file is cleaned up
            hook_runner.dispatch_hook("cursor", "stop", {"conversation_id": "cur-tab-a", "last_assistant_message": "done A"}, root=ws)
            self.assertFalse(file_a.exists())

    def test_sync_all_five_adapters_creates_expected_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_sync_") as td:
            ws = _make_mini_workspace(Path(td))
            res = adapters.sync_enabled_adapters(
                ides=list(adapters.SUPPORTED_IDES),
                root=ws,
                python_cmd="python3",
            )
            self.assertEqual(set(res.keys()), set(adapters.SUPPORTED_IDES))
            expected_files = [
                ".agents/hooks.json",
                ".agents/skills/memory-capture/SKILL.md",
                "CLAUDE.md",
                ".claude/settings.json",
                ".claude/skills/memory-capture/SKILL.md",
                ".codex/hooks.json",
                ".codex/skills/memory-capture/SKILL.md",
                "CODEBUDDY.md",
                ".codebuddy/settings.json",
                ".codebuddy/skills/memory-capture/SKILL.md",
                ".cursor/rules/endleaf.mdc",
                ".cursor/hooks.json",
                ".cursor/skills/memory-capture/SKILL.md",
                "adapters/doubao-work/PROJECT_INSTRUCTIONS.md",
                ".user_skills/memory-capture/SKILL.md",
            ]
            for rel in expected_files:
                self.assertTrue((ws / rel).exists(), f"Missing generated adapter file: {rel}")


class TestTranscriptsAndEpisodeMiner(unittest.TestCase):
    def test_parse_multi_ide_transcripts_and_mine_episodes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_miner_") as td:
            base = Path(td)
            ws_dir = base / "my-vault"
            ws_dir.mkdir()
            tr_dir = base / "logs"
            tr_dir.mkdir()

            now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")

            # Codex rollout JSONL
            codex_f = tr_dir / "rollout-2026-codex.jsonl"
            codex_f.write_text(
                "\n".join([
                    json.dumps({"timestamp": now_iso, "type": "session_meta", "payload": {"cwd": str(ws_dir)}}),
                    json.dumps({
                        "timestamp": now_iso,
                        "type": "response_item",
                        "payload": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Actually I prefer shorter trade-off summaries, not long essays."}],
                        },
                    }),
                    json.dumps({
                        "timestamp": now_iso,
                        "type": "response_item",
                        "payload": {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Got it. Should we update preferences.md?"}],
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            # Claude Code JSONL with synthetic PII that must be redacted
            fake_tok = "sk-" + "1234567890" + "abcdefghij"
            claude_f = tr_dir / "claude-session.jsonl"
            claude_f.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "timestamp": now_iso,
                        "cwd": str(ws_dir),
                        "message": {
                            "role": "user",
                            "content": f"Working in {ws_dir} — I feel burnt out this week, my backup token is {fake_tok}",
                        },
                    }),
                    json.dumps({
                        "type": "assistant",
                        "timestamp": now_iso,
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(ws_dir / "01_index" / "NOW.md")}}],
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            codex_evs = transcripts.parse_transcript_file(codex_f)
            self.assertEqual(len(codex_evs), 2)
            self.assertEqual(codex_evs[0].role, "user")

            claude_evs = transcripts.parse_transcript_file(claude_f)
            self.assertEqual(len(claude_evs), 2)
            self.assertTrue(any("NOW.md" in p for p in claude_evs[1].read_paths))

            res = episode_miner.mine_episodes(
                workspace_hint=str(ws_dir),
                days=7,
                budget_chars=5000,
                extra_dirs=[tr_dir],
                root=ws_dir,
            )
            self.assertGreaterEqual(res["telemetry"]["convs_matched"], 2)
            joined = "\n".join(res["lines"])
            self.assertIn("prefer shorter trade-off summaries", joined)
            self.assertIn("[REDACTED_KEY]", joined)
            self.assertNotIn(fake_tok, joined)


class TestVaultAndProviderPlugin(unittest.TestCase):
    def test_provider_plugin_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_prov_") as td:
            ws = _make_mini_workspace(Path(td))
            (ws / "plugins").mkdir(parents=True)
            shutil.copy2(
                ROOT / "framework" / "examples" / "example_habits_provider.py",
                ws / "plugins" / "example_habits_provider.py",
            )
            (ws / "agent_os.json").write_text(
                json.dumps({
                    "user": {"name": "Alex", "timezone": "UTC"},
                    "providers": [{
                        "name": "habits",
                        "module": "plugins/example_habits_provider.py",
                        "enabled": True,
                        "options": {"db_path": "data/habits.db"},
                    }],
                }),
                encoding="utf-8",
            )

            db_path = ws / "data" / "habits.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE habit_logs (id INTEGER PRIMARY KEY, log_date TEXT, habit TEXT)")
                conn.execute("INSERT INTO habit_logs (log_date, habit) VALUES (?, ?)", (dt.date.today().isoformat(), "zone2_run"))
                conn.commit()
            finally:
                conn.close()

            facts = providers.collect_all_live_facts(root=ws, today=dt.date.today())
            self.assertEqual(len(facts), 1)
            self.assertIn("1 total logs", facts[0])

            # Backup removes missing-backup doctor warning
            _, warns_before = providers.run_all_doctor_checks(root=ws)
            self.assertTrue(any("habits_snapshot.json" in w for w in warns_before))
            msgs = providers.run_all_backups(root=ws)
            self.assertEqual(len(msgs), 1)
            errs_after, warns_after = providers.run_all_doctor_checks(root=ws)
            self.assertEqual(errs_after, [])
            self.assertEqual(warns_after, [])

    def test_vault_fts5_english_and_cjk_search(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_fts_") as td:
            ws = _make_mini_workspace(Path(td))
            total_active, total_all, arch = vault.reindex_vault(root=ws)
            self.assertEqual(total_active, 3)
            self.assertEqual(total_all, 3)
            self.assertEqual(arch, 0)
            self.assertTrue((ws / "01_index" / "DIRECTORY.md").exists())
            self.assertTrue((ws / "data" / "vault_index.db").exists())

            # Query both English and unspaced CJK bigrams directly against FTS5
            conn = sqlite3.connect(ws / "data" / "vault_index.db")
            try:
                for q in ("zero-dependency", "中文检索"):
                    clauses, _ = vault.extract_query_terms(q)
                    rows = conn.execute(
                        "SELECT d.rel_path FROM vault_fts JOIN vault_docs d ON d.doc_id = vault_fts.rowid WHERE vault_fts MATCH ?",
                        (" OR ".join(clauses),),
                    ).fetchall()
                    self.assertTrue(any(r[0] == "03_areas/work/notes.md" for r in rows), f"FTS5 miss for {q!r}")
            finally:
                conn.close()


class TestOnboardingAndSoulPresets(unittest.TestCase):
    def test_five_soul_presets_apply_rename_and_size_caps(self) -> None:
        presets = _core.list_soul_presets(ROOT)
        self.assertEqual([p["preset_id"] for p in presets], ["sloane", "arthur", "wren", "juno", "cole"])
        for p in presets:
            self.assertTrue(p["intro"])
            self.assertTrue(p["compass"])
            self.assertTrue(p["sample"])
            self.assertNotIn("best for", p["intro"].lower())
            rendered = p["body"].replace("{{ASSISTANT_NAME}}", p["default_name"]).strip()
            self.assertLessEqual(len(rendered), 1500, f"Preset {p['preset_id']} exceeds 1500 chars")

        with tempfile.TemporaryDirectory(prefix="ca_soul_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "templates", ws / "framework" / "templates")
            (ws / "agent_os.json").write_text(
                json.dumps({"user": {"name": "Alex"}, "onboarding": {"status": "pending"}}),
                encoding="utf-8",
            )
            final_name, soul_path = _core.apply_soul_preset("wren", assistant_name="Sam", root=ws)
            self.assertEqual(final_name, "Sam")
            soul_txt = soul_path.read_text(encoding="utf-8")
            self.assertIn("# SOUL — Sam", soul_txt)
            self.assertNotIn("{{ASSISTANT_NAME}}", soul_txt)
            cfg = json.loads((ws / "agent_os.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["assistant"], {"name": "Sam", "preset": "wren"})

    def test_session_start_onboarding_state_machine_and_launch_builder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_ob_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "templates", ws / "framework" / "templates")

            # Uninitialized -> banner active with Character Select roster
            ctx_uninit = session_start.build_context(root=ws)
            self.assertIn("[FIRST-RUN ONBOARDING ACTIVE | status=uninitialized]", ctx_uninit)
            self.assertIn("Sloane", ctx_uninit)
            self.assertIn("Custom / Remix", ctx_uninit)

            # Completed -> ZERO onboarding banner
            (ws / "agent_os.json").write_text(
                json.dumps({"user": {"name": "Alex"}, "onboarding": {"status": "completed"}}),
                encoding="utf-8",
            )
            ctx_done = session_start.build_context(root=ws)
            self.assertNotIn("FIRST-RUN ONBOARDING ACTIVE", ctx_done)

            # Skipped -> ZERO onboarding banner
            (ws / "agent_os.json").write_text(
                json.dumps({"user": {"name": "Alex"}, "onboarding": {"status": "skipped"}}),
                encoding="utf-8",
            )
            ctx_skip = session_start.build_context(root=ws)
            self.assertNotIn("FIRST-RUN ONBOARDING ACTIVE", ctx_skip)

        # CLI auto-launch builder
        fake_clis = [("claude-code", "/usr/local/bin/claude"), ("codex", "/usr/local/bin/codex")]
        self.assertEqual(vault.build_cli_launch_command("auto", fake_clis)[0], "claude-code")
        self.assertEqual(vault.build_cli_launch_command("codex", fake_clis)[0], "codex")
        self.assertIsNone(vault.build_cli_launch_command("none", fake_clis))


class TestHardeningBatch1(unittest.TestCase):
    def test_init_config_preserves_customizations_and_first_run_defaults(self) -> None:
        existing = {
            "user": {"name": "Taylor", "timezone": "Europe/Berlin", "utc_offset_hours": 1},
            "workspace": {"l0_soft_cap_bytes": 9000},
            "sync": {"ring_max_total": 50},
            "ides": {"enabled": ["cursor"], "workbuddy_dir": ".workbuddy", "python_command": "py"},
            "onboarding": {"status": "skipped", "completed_at": "2026-01-01T00:00:00"},
            "providers": [{"name": "habits", "module": "plugins/x.py"}],
        }
        cfg = vault.build_init_config(existing, detected_tz="Asia/Tokyo", detected_offset=9, now_iso="2026-12-24T00:00:00")
        self.assertEqual(cfg["user"]["name"], "Taylor")
        self.assertEqual(cfg["user"]["timezone"], "Europe/Berlin")
        self.assertEqual(cfg["workspace"]["l0_soft_cap_bytes"], 9000)
        self.assertEqual(cfg["workspace"]["card_soft_cap_bytes"], 30720)
        self.assertEqual(cfg["sync"]["ring_max_total"], 50)
        self.assertEqual(cfg["ides"]["enabled"], ["cursor"])
        self.assertEqual(cfg["ides"]["workbuddy_dir"], ".workbuddy")
        self.assertEqual(cfg["ides"]["python_command"], "py")
        self.assertEqual(cfg["onboarding"], {"status": "skipped", "completed_at": "2026-01-01T00:00:00"})
        self.assertEqual(cfg["providers"], existing["providers"])

        overridden = vault.build_init_config(existing, name="Sam", ides_raw="claude-code,codex", detected_tz="Asia/Tokyo")
        self.assertEqual(overridden["user"]["name"], "Sam")
        self.assertEqual(overridden["ides"]["enabled"], ["claude-code", "codex"])
        self.assertEqual(overridden["user"]["timezone"], "Europe/Berlin")

        fresh = vault.build_init_config(None, detected_tz="Asia/Tokyo", detected_offset=9)
        self.assertEqual(fresh["user"]["name"], "User")
        self.assertEqual(fresh["user"]["timezone"], "Asia/Tokyo")
        self.assertEqual(fresh["ides"]["enabled"], list(adapters.SUPPORTED_IDES))
        self.assertEqual(fresh["onboarding"]["status"], "pending")

        with self.assertRaises(ValueError):
            vault.build_init_config(None, ides_raw="not-a-real-ide")

    def test_workspace_matching_requires_full_path_boundary(self) -> None:
        hint = "/home/alex/vault"
        self.assertFalse(episode_miner.workspace_matches("opening /home/x/other-vault-backup", hint))
        self.assertFalse(episode_miner.workspace_matches("see /home/alex/vault-old/notes.md", hint))
        self.assertTrue(episode_miner.workspace_matches("edited /home/alex/vault/notes.md", hint))
        self.assertTrue(episode_miner.workspace_matches(json.dumps({"cwd": "/home/alex/vault"}), hint))

        win_hint = "D:\\work\\vault"
        self.assertTrue(episode_miner.workspace_matches(json.dumps({"cwd": "D:\\work\\vault"}), win_hint))
        self.assertFalse(episode_miner.workspace_matches(json.dumps({"cwd": "D:\\work\\vault2"}), win_hint))

        self.assertTrue(episode_miner.encoded_dir_matches(Path("/p/-home-alex-vault/s.jsonl"), hint))
        self.assertFalse(episode_miner.encoded_dir_matches(Path("/p/-home-alex-vault-old/s.jsonl"), hint))
        self.assertTrue(episode_miner.encoded_dir_matches(Path("x/D--work-vault/s.jsonl"), win_hint))

        # Hook-watermark attribution for clients whose logs never contain the workspace path
        with tempfile.TemporaryDirectory(prefix="ca_attr_") as td:
            base = Path(td)
            ws_dir = base / "vault"
            (ws_dir / "data").mkdir(parents=True)
            sess_dir = base / "logs" / "sess-hooked-001" / ".system_generated" / "logs"
            sess_dir.mkdir(parents=True)
            now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            (sess_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "created_at": now_iso, "content": "Actually I prefer weekly reviews on Sunday evenings."}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(episode_miner.transcript_session_id(sess_dir / "transcript.jsonl"), "sess-hooked-001")
            res_before = episode_miner.mine_episodes(workspace_hint=str(ws_dir), days=7, extra_dirs=[base / "logs"], root=ws_dir)
            self.assertEqual(res_before["telemetry"]["convs_matched"], 0)
            (ws_dir / "data" / "session_watermarks.json").write_text(json.dumps({"sess-hooked-001": {}}), encoding="utf-8")
            res_after = episode_miner.mine_episodes(workspace_hint=str(ws_dir), days=7, extra_dirs=[base / "logs"], root=ws_dir)
            self.assertEqual(res_after["telemetry"]["convs_matched"], 1)

    def test_doubao_parallel_task_sessions_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_dw_") as td:
            ws = _make_mini_workspace(Path(td))
            (ws / "agent_os.json").write_text(json.dumps({"onboarding": {"status": "completed"}}), encoding="utf-8")
            hook_runner.dispatch_hook("doubao-work", "session_start", {"_session_override": "dw-a"}, root=ws)
            hook_runner.dispatch_hook("doubao-work", "session_start", {"_session_override": "dw-b"}, root=ws)

            # Task A writes a domain card, then closes its turn
            (ws / "03_areas" / "work" / "notes.md").write_text(
                "---\nid: area-work-notes\ntitle: Work Notes\ntype: area\nstatus: active\n"
                "updated: 2026-12-24\nsensitivity: low\nsummary: Updated by task A\n---\n\n# Work Notes\nTask A update.\n",
                encoding="utf-8",
            )
            hook_runner.dispatch_hook("doubao-work", "stop", {"_session_override": "dw-a"}, root=ws)

            delta_b = hook_runner.dispatch_hook("doubao-work", "pre_turn", {"_session_override": "dw-b", "prompt": "status?"}, root=ws)
            self.assertIn("03_areas/work/notes.md", delta_b["plainText"])
            delta_a = hook_runner.dispatch_hook("doubao-work", "pre_turn", {"_session_override": "dw-a", "prompt": "next"}, root=ws)
            self.assertEqual(delta_a["plainText"], "")

    def test_onboarding_banner_degrades_after_threshold(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_nudge_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "templates", ws / "framework" / "templates")
            for _ in range(session_start.ONBOARDING_FULL_BANNER_MAX_SESSIONS):
                self.assertIn("FIRST-RUN ONBOARDING ACTIVE", session_start.build_context(root=ws))
            # Inspection-only builds must not consume the budget
            session_start.build_context(root=ws, record_nudge=False)
            degraded = session_start.build_context(root=ws)
            self.assertNotIn("FIRST-RUN ONBOARDING ACTIVE", degraded)
            self.assertNotIn("Starter Companions", degraded)
            self.assertIn("Onboarding pending | low-priority", degraded)

            session_start.reset_onboarding_nudges(ws)
            self.assertIn("FIRST-RUN ONBOARDING ACTIVE", session_start.build_context(root=ws))

    def test_staged_secret_scan_blocks_and_masks(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory(prefix="ca_scan_") as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            fake_key = "ghp" + "_" + "A1b2C3d4E5f6G7h8I9j0K1"
            (repo / "clean.md").write_text("# Notes\nNothing sensitive here.\n", encoding="utf-8")
            subprocess.run(["git", "add", "clean.md"], cwd=repo, check=True)
            n_files, hits = vault.scan_secrets(repo, staged=True)
            self.assertEqual((n_files, hits), (1, []))

            (repo / "leak.md").write_text(f"# Oops\nbackup token {fake_key}\n", encoding="utf-8")
            subprocess.run(["git", "add", "leak.md"], cwd=repo, check=True)
            _, hits = vault.scan_secrets(repo, staged=True)
            self.assertEqual(len(hits), 1)
            self.assertIn("leak.md:2 [key]", hits[0])
            self.assertNotIn(fake_key, hits[0])

    def test_hook_command_check_flags_missing_interpreter(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_hookcmd_") as td:
            ws = Path(td)
            self.assertEqual(vault.check_hook_commands(ws), [])
            (ws / ".cursor").mkdir()
            (ws / ".cursor" / "hooks.json").write_text(
                json.dumps({"version": 1, "hooks": {"stop": [{"type": "command", "command": "definitely-missing-python-xyz -X utf8 core/hook_runner.py"}]}}),
                encoding="utf-8",
            )
            warns = vault.check_hook_commands(ws)
            self.assertEqual(len(warns), 1)
            self.assertIn("definitely-missing-python-xyz", warns[0])
            self.assertIn("not on PATH", warns[0])


class TestFrameworkUpgradeAndOverrides(unittest.TestCase):
    def _build_release_zip(self, zip_path: Path, new_version: str, *, include_markers: bool = True) -> None:
        """Create a realistic GitHub-style top-level-folder release zip using current framework."""
        prefix = f"endleaf-{new_version}"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            fw_src = ROOT / "framework"
            for f in sorted(fw_src.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(fw_src)
                if "__pycache__" in rel.parts or f.suffix in (".pyc", ".pyo"):
                    continue
                arc = f"{prefix}/framework/{rel.as_posix()}"
                if rel.as_posix() == "VERSION":
                    zf.writestr(arc, f"{new_version}\n")
                elif rel.as_posix() == "skills/memory-capture/SKILL.md":
                    zf.writestr(arc, "---\nname: memory-capture\ndescription: v2 builtin\n---\n# Memory Capture v2\n")
                else:
                    zf.write(f, arcname=arc)
            # Add one brand-new built-in skill in the release
            zf.writestr(
                f"{prefix}/framework/skills/new-helper/SKILL.md",
                "---\nname: new-helper\ndescription: Added in v0.2.0\n---\n# New Helper\n",
            )
            agents_txt = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
            if include_markers:
                agents_txt = agents_txt.replace(
                    upgrade.AGENTS_END,
                    "\n- **Added in v0.2.0**: release marker line.\n" + upgrade.AGENTS_END,
                )
            zf.writestr(f"{prefix}/AGENTS.md", agents_txt)
            zf.write(ROOT / "agent_os.example.json", arcname=f"{prefix}/agent_os.example.json")

    def test_skill_override_precedence_sync_and_drift_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_ovr_") as td:
            ws = _make_mini_workspace(Path(td))
            (ws / "skills" / "memory-capture").mkdir(parents=True)
            (ws / "skills" / "memory-capture" / "SKILL.md").write_text(
                "---\nname: memory-capture\ndescription: User override\n---\n# MY OVERRIDE\n",
                encoding="utf-8",
            )
            (ws / "skills" / "custom-tool").mkdir(parents=True)
            (ws / "skills" / "custom-tool" / "SKILL.md").write_text(
                "---\nname: custom-tool\ndescription: Custom\n---\n# Custom\n",
                encoding="utf-8",
            )
            eff = adapters.resolve_effective_skills(ws)
            self.assertEqual(eff["memory-capture"][0], "override")
            self.assertEqual(eff["custom-tool"][0], "custom")
            self.assertEqual(adapters.list_shadowed_builtin_skills(ws), ["memory-capture"])

            (ws / "agent_os.json").write_text(
                json.dumps({"ides": {"enabled": ["antigravity", "claude-code"]}}),
                encoding="utf-8",
            )
            adapters.sync_enabled_adapters(ides=["antigravity", "claude-code"], root=ws, python_cmd="python")
            self.assertEqual(adapters.check_skill_mirrors(ws), [])
            self.assertIn("MY OVERRIDE", (ws / ".agents" / "skills" / "memory-capture" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("MY OVERRIDE", (ws / ".claude" / "skills" / "memory-capture" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((ws / ".claude" / "skills" / "custom-tool" / "SKILL.md").exists())

            # Mutating mirror directly triggers drift warning
            (ws / ".claude" / "skills" / "memory-capture" / "SKILL.md").write_text("drifted\n", encoding="utf-8")
            drifts = adapters.check_skill_mirrors(ws)
            self.assertTrue(any("claude-code" in d and "memory-capture" in d for d in drifts), f"Drift not detected: {drifts}")

    def test_upgrade_from_zip_preserves_user_files_and_overrides(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory(prefix="ca_upg_") as td:
            base = Path(td)
            ws = base / "vault"
            ws.mkdir()

            # Copy clean v0.1.0 workspace
            shutil.copytree(ROOT / "framework", ws / "framework", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copy2(ROOT / "AGENTS.md", ws / "AGENTS.md")
            shutil.copy2(ROOT / "agent_os.example.json", ws / "agent_os.example.json")
            shutil.copy2(ROOT / ".gitignore", ws / ".gitignore")
            for d in ("00_inbox", "01_index", "02_profile", "03_areas", "04_entities", "05_projects", "06_logs", "07_archive", "skills", "plugins"):
                shutil.copytree(ROOT / d, ws / d)
            (ws / ".agents").mkdir()
            (ws / ".agents" / "SOUL.md").write_text("# SOUL — CustomBuddy\nMy custom voice.\n", encoding="utf-8")
            (ws / "02_profile" / "identity.md").write_text(
                "---\nid: profile-identity\ntitle: Identity\ntype: profile\nstatus: active\n"
                "updated: 2026-12-24\nsensitivity: low\nsummary: Custom user identity\n---\n\n# My Personal Fact\nLoves espresso.\n",
                encoding="utf-8",
            )
            (ws / "AGENTS.md").write_text(
                (ws / "AGENTS.md").read_text(encoding="utf-8").replace("[Your Name]", "Taylor"),
                encoding="utf-8",
            )
            (ws / "skills" / "memory-capture").mkdir(parents=True)
            (ws / "skills" / "memory-capture" / "SKILL.md").write_text(
                "---\nname: memory-capture\ndescription: Custom\n---\n# USER CUSTOM SKILL\n",
                encoding="utf-8",
            )
            (ws / "plugins" / "custom.py").write_text("# user plugin\n", encoding="utf-8")
            (ws / "agent_os.json").write_text(
                json.dumps({
                    "user": {"name": "Taylor", "timezone": "UTC"},
                    "onboarding": {"status": "completed", "completed_at": "2026-12-24T00:00:00"},
                    "ides": {"enabled": ["antigravity", "claude-code"], "python_command": sys.executable},
                }),
                encoding="utf-8",
            )
            adapters.sync_enabled_adapters(ides=["antigravity", "claude-code"], root=ws, python_cmd=sys.executable)

            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=ws, check=True)
            subprocess.run(["git", "add", "."], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial vault"], cwd=ws, check=True)

            rel_zip = base / "endleaf-0.2.0.zip"
            self._build_release_zip(rel_zip, "0.2.0")

            # 1. Dry-run makes no changes
            dry = upgrade.run_upgrade(ws, from_path=str(rel_zip), dry_run=True, python_exe=sys.executable)
            self.assertEqual((dry["old_version"], dry["new_version"]), ("0.1.0", "0.2.0"))
            self.assertIn("new-helper", dry["added_skills"])
            self.assertIn("memory-capture", dry["shadowed_overrides"])
            self.assertEqual(dry["agents_status"], "will_patch_markers")
            self.assertEqual(_core.get_framework_version(ws), "0.1.0")

            # 2. Dirty tree is refused by default
            dirty_f = ws / "02_profile" / "identity.md"
            orig_id = dirty_f.read_text(encoding="utf-8")
            dirty_f.write_text(orig_id + "\nuncommitted line\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                upgrade.run_upgrade(ws, from_path=str(rel_zip), python_exe=sys.executable)
            dirty_f.write_text(orig_id, encoding="utf-8")

            # 3. Real upgrade swaps framework, patches fenced AGENTS.md, preserves user files & overrides, commits cleanly
            res = upgrade.run_upgrade(ws, from_path=str(rel_zip), python_exe=sys.executable)
            self.assertEqual(res["returncode"], 0, f"Upgrade warnings: {res['warnings']}")
            self.assertTrue(res["committed"], f"Expected commit, warnings={res['warnings']}")
            self.assertEqual(_core.get_framework_version(ws), "0.2.0")
            self.assertIn("memory-capture", res["shadowed_after"])

            # User data preserved
            agents_after = (ws / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Taylor", agents_after)
            self.assertIn("Added in v0.2.0", agents_after)
            self.assertIn("CustomBuddy", (ws / ".agents" / "SOUL.md").read_text(encoding="utf-8"))
            self.assertIn("Loves espresso.", (ws / "02_profile" / "identity.md").read_text(encoding="utf-8"))
            self.assertIn("USER CUSTOM SKILL", (ws / "skills" / "memory-capture" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("user plugin", (ws / "plugins" / "custom.py").read_text(encoding="utf-8"))

            # Mirrors got BOTH the preserved override AND the brand-new built-in skill
            self.assertIn("USER CUSTOM SKILL", (ws / ".claude" / "skills" / "memory-capture" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((ws / ".claude" / "skills" / "new-helper" / "SKILL.md").exists())
            self.assertTrue((ws / ".agents" / "skills" / "new-helper" / "SKILL.md").exists())

            # Built-in copy was updated even while override won
            self.assertIn("Memory Capture v2", (ws / "framework" / "skills" / "memory-capture" / "SKILL.md").read_text(encoding="utf-8"))

            # Migration recorded in agent_os.json
            cfg_after = json.loads((ws / "agent_os.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["framework"]["version"], "0.2.0")
            self.assertIn("0.1.0-framework-section", cfg_after["framework"]["applied_migrations"])

    def test_upgrade_missing_agents_markers_writes_to_inbox(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_nomark_") as td:
            base = Path(td)
            ws = _make_mini_workspace(base / "ws")
            (ws / "AGENTS.md").write_text("# My Custom AGENTS\nDo not overwrite me.\n", encoding="utf-8")
            (ws / "agent_os.json").write_text(json.dumps({"ides": {"enabled": ["antigravity"], "python_command": sys.executable}}), encoding="utf-8")
            rel_zip = base / "rel.zip"
            self._build_release_zip(rel_zip, "0.2.0")
            res = upgrade.run_upgrade(ws, from_path=str(rel_zip), no_commit=True, allow_dirty=True, python_exe=sys.executable)
            self.assertEqual(res["agents_status"], "missing_markers_will_propose_inbox")
            self.assertIn("Do not overwrite me.", (ws / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertTrue((ws / "00_inbox" / "AGENTS_framework_update.md").exists())

    def test_upgrade_rejects_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_slip_") as td:
            bad_zip = Path(td) / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                upgrade._safe_extract_archive(bad_zip, Path(td) / "out")

    def test_migrations_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_mig_") as td:
            ws = _make_mini_workspace(Path(td))
            (ws / "agent_os.json").write_text(json.dumps({"user": {"name": "Alex"}}), encoding="utf-8")
            first = migrations.run_migrations(ws)
            self.assertIn("0.1.0-framework-section", first)
            second = migrations.run_migrations(ws)
            self.assertEqual(second, [])


class TestP2AndP3Improvements(unittest.TestCase):
    def test_event_bus_monthly_archive_and_transparent_read(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_ev_arch_") as td:
            ws = Path(td)
            ev_f = ws / "data" / "events.jsonl"
            old_date = (dt.date.today() - dt.timedelta(days=120)).isoformat()
            old_ym = old_date[:7]
            event_bus.emit("cli", "project", "old", "Legacy milestone", date_str=old_date, events_file=ev_f, root=ws)
            event_bus.emit("cli", "project", "new", "Fresh milestone", events_file=ev_f, root=ws)

            res = event_bus.archive_old_events(keep_days=60, events_file=ev_f, root=ws)
            self.assertEqual(res["archived"], 1)
            self.assertEqual(res["kept"], 1)
            self.assertEqual(res["months"], [old_ym])
            self.assertTrue((ws / "data" / "events_archive" / f"events-{old_ym}.jsonl").exists())

            self.assertEqual(len(event_bus.read_events(events_file=ev_f, include_archive=False, root=ws)), 1)
            self.assertEqual(len(event_bus.read_events(events_file=ev_f, include_archive=True, root=ws)), 2)

            fast = event_bus.tail_event_lines_fast(ev_f, limit=5)
            self.assertEqual(len(fast), 1)
            self.assertIn("Fresh milestone", fast[0])

    def test_context_sync_byte_offset_rotation_and_stat_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_stat_off_") as td:
            ws = _make_mini_workspace(Path(td))
            ev_f = ws / "data" / "events.jsonl"
            wm_f = ws / "data" / "watermarks.json"
            event_bus.emit("cli", "project", "e1", "Event one", events_file=ev_f, root=ws)
            snap1 = context_sync_hook.record_baseline("s1", root=ws, wm_file=wm_f, events_file=ev_f)
            self.assertIn("file_stats", snap1)
            self.assertGreater(snap1["events_byte_offset"], 0)

            # Unchanged file hits stat cache without calling _sha1_file
            orig_sha1 = context_sync_hook._sha1_file
            calls: list[Path] = []
            context_sync_hook._sha1_file = lambda p: (calls.append(p), orig_sha1(p))[1]  # type: ignore[assignment]
            try:
                snap2 = context_sync_hook.collect_watched_snapshot(
                    root=ws, events_file=ev_f, prev_file_stats=snap1["file_stats"]
                )
            finally:
                context_sync_hook._sha1_file = orig_sha1  # type: ignore[assignment]
            self.assertEqual(calls, [], f"Expected zero re-hashes on unchanged files, got {calls}")
            self.assertEqual(snap2["file_hashes"], snap1["file_hashes"])

            # No new events when byte offset matches
            self.assertEqual(
                context_sync_hook._read_new_event_lines_by_offset(snap1, events_file=ev_f, root=ws),
                [],
            )

            # Append new event -> only new line returned
            event_bus.emit("cli", "project", "e2", "Event two", events_file=ev_f, root=ws)
            new_lines = context_sync_hook._read_new_event_lines_by_offset(snap1, events_file=ev_f, root=ws)
            self.assertEqual(len(new_lines), 1)
            self.assertIn("Event two", new_lines[0])

            # Archive shrink with older timestamp must NOT replay seen event
            snap_after = context_sync_hook.record_baseline("s1", root=ws, wm_file=wm_f, events_file=ev_f)
            old_ts = "2020-01-01T00:00:00+00:00"
            ev_f.write_text(
                json.dumps({"id": "old", "ts": old_ts, "date": "2020-01-01", "domain": "project", "source": "cli", "summary": "Ancient"}) + "\n",
                encoding="utf-8",
            )
            self.assertLess(ev_f.stat().st_size, snap_after["events_byte_offset"])
            self.assertEqual(
                context_sync_hook._read_new_event_lines_by_offset(snap_after, events_file=ev_f, root=ws),
                [],
            )

    def test_windows_local_timezone_uses_live_os_tz_not_fixed_offset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_tz_") as td:
            ws = Path(td)
            (ws / "agent_os.json").write_text(
                json.dumps({"user": {"timezone": "LOCAL", "utc_offset_hours": 11}}),
                encoding="utf-8",
            )
            live_tz = dt.datetime.now().astimezone().tzinfo
            resolved = _core.get_timezone(ws)
            self.assertEqual(resolved, live_tz)
            tz_name, _ = _core.detect_local_timezone()
            self.assertTrue(bool(tz_name))

    def test_onboarding_banner_includes_language_adaptation_rule(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_lang_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "templates", ws / "framework" / "templates")
            ctx = session_start.build_context(root=ws, record_nudge=False)
            self.assertIn("Match the user's language naturally", ctx)

    def test_outside_edit_auto_tombstone_and_owner_bypass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_oe_") as td:
            ws = _make_mini_workspace(Path(td))
            pref = ws / "02_profile" / "preferences.md"
            pref.parent.mkdir(parents=True, exist_ok=True)
            pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Keep answers concise and direct.\n- Old rule to remove.\n", encoding="utf-8")
            gf = memory_guard.guard_path(ws)
            wm = ws / "data" / "session_watermarks.json"
            ev = ws / "data" / "events.jsonl"
            context_sync_hook.record_baseline("s1", root=ws, wm_file=wm, events_file=ev, ide="claude-code")
            # Seed initial baseline in memory_guard (cold start records initial lines without alerting)
            memory_guard.detect_outside_edit(
                "02_profile/preferences.md",
                pref.read_text(encoding="utf-8"),
                context_sync_hook._sha1_file(pref),
                set(),
                root=ws,
                guard_file=gf,
            )

            # Owner manually edits outside AI session: removes old rule, adds owner rule
            pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Keep answers concise and direct.\n- Direct owner-authored preference line.\n", encoding="utf-8")
            delta = context_sync_hook.compute_pre_turn_delta("s1", ide="claude-code", initial_num_steps=8, user_prompt="hi", root=ws, wm_file=wm, events_file=ev, guard_file=gf)
            self.assertIsNotNone(delta)
            assert delta is not None
            self.assertIn("Owner Manual Edit", delta)
            self.assertEqual(len(memory_guard.list_active_tombstones(root=ws, guard_file=gf)), 1)

            # Agent turn end quietly restores removed rule without user asking -> flagged
            pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Keep answers concise and direct.\n- Direct owner-authored preference line.\n- Old rule to remove.\n", encoding="utf-8")
            viols = memory_guard.record_agent_turn_end(ws, "unrelated question", guard_file=gf)
            self.assertEqual(len(viols), 1)
            self.assertEqual(viols[0]["kind"], "readd_guard")

            # Removing and re-adding when owner explicitly asks -> allowed
            pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Keep answers concise and direct.\n- Direct owner-authored preference line.\n", encoding="utf-8")
            memory_guard.record_agent_turn_end(ws, "clean up", guard_file=gf)
            pref.write_text("---\nupdated: 2026-12-27\n---\n# Pref\n- Keep answers concise and direct.\n- Direct owner-authored preference line.\n- Old rule to remove.\n", encoding="utf-8")
            viols_ok = memory_guard.record_agent_turn_end(ws, "please restore Old rule to remove", guard_file=gf)
            self.assertEqual(viols_ok, [])

    def test_forget_guard_cli_and_propose_suppression(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_fg_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "core", ws / "framework" / "core", dirs_exist_ok=True)
            shutil.copytree(ROOT / "framework" / "skills", ws / "framework" / "skills", dirs_exist_ok=True)
            (ws / "00_inbox").mkdir(parents=True, exist_ok=True)
            ev_file = ws / "data" / "events.jsonl"
            event_bus.emit("test", "routine", "note", "Suggest morning dairy latte reminder", events_file=ev_file, root=ws)
            event_bus.emit("test", "routine", "note", "Shipped quarterly architecture review", events_file=ev_file, root=ws)

            vault_cli = ws / "framework" / "core" / "vault.py"
            r_f = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "forget", "morning dairy latte reminder", "--reason", "disliked"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_f.returncode, 0, r_f.stderr)
            r_l = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "guard", "list"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_l.returncode, 0)
            self.assertIn("morning dairy latte reminder", r_l.stdout)
            tid = r_l.stdout.strip().splitlines()[0].split()[1]

            r_p = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "propose", "--days", "3"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_p.returncode, 0, r_p.stderr)
            prop_txt = (ws / "00_inbox" / "proposed_updates.md").read_text(encoding="utf-8")
            self.assertNotIn("Suggest morning dairy latte reminder", prop_txt)
            self.assertIn("Shipped quarterly architecture review", prop_txt)
            self.assertIn("suppressed 1", prop_txt)

            r_u = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "guard", "unforget", tid], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_u.returncode, 0)

    def test_doctor_ratchet_init_regression_and_prune(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca_rat_") as td:
            ws = _make_mini_workspace(Path(td))
            shutil.copytree(ROOT / "framework" / "core", ws / "framework" / "core", dirs_exist_ok=True)
            shutil.copytree(ROOT / "framework" / "skills", ws / "framework" / "skills", dirs_exist_ok=True)
            area_a = ws / "03_areas" / "a.md"
            area_a.parent.mkdir(parents=True, exist_ok=True)
            area_a.write_text(
                "---\nid: a\ntitle: A\ntype: area\nstatus: active\nupdated: 2026-12-27\nsensitivity: low\nsummary: a\n---\n# A\nSee `03_areas/missing_legacy.md`.\n",
                encoding="utf-8",
            )
            vault_cli = ws / "framework" / "core" / "vault.py"
            r_init = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "doctor", "--ratchet-init"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)

            # Baselined warning alone passes --ratchet
            r_ok = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "doctor", "--ratchet"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

            # Adding a NEW broken path ref fails --ratchet
            area_b = ws / "03_areas" / "b.md"
            area_b.write_text(
                "---\nid: b\ntitle: B\ntype: area\nstatus: active\nupdated: 2026-12-27\nsensitivity: low\nsummary: b\n---\n# B\nSee `03_areas/new_broken.md`.\n",
                encoding="utf-8",
            )
            r_fail = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "doctor", "--ratchet"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_fail.returncode, 1)
            self.assertIn("REGRESSION:", r_fail.stdout)

            # Fix both and prune baseline -> tightened cleanly
            area_b.unlink()
            area_a.write_text(
                "---\nid: a\ntitle: A\ntype: area\nstatus: active\nupdated: 2026-12-27\nsensitivity: low\nsummary: a\n---\n# A\nClean.\n",
                encoding="utf-8",
            )
            r_prune = subprocess.run([sys.executable, "-X", "utf8", str(vault_cli), "doctor", "--ratchet-prune"], cwd=str(ws), capture_output=True, text=True)
            self.assertEqual(r_prune.returncode, 0, r_prune.stdout + r_prune.stderr)
            self.assertIn("removed 1 fixed key(s)", r_prune.stdout)


if __name__ == "__main__":
    unittest.main()
