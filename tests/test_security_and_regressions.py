#!/usr/bin/env python3
"""Regression and security tests covering P0/P1/P2 review fixes across Agent Hub."""

import contextlib
import datetime as dt
import io
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import (
    antigravity_scanner,
    claude_scanner,
    codex_scanner,
    hub_focus_or_resume,
    hub_hooks,
    hub_scanner,
    monthly_analytics,
    pricing,
    quota_alerts,
    quota_pace,
    quota_status,
    scanner_common,
)


class TestClaudeScannerRegressions(unittest.TestCase):
    def test_read_configured_model_defaults_when_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            self.assertEqual(claude_scanner.read_configured_model(base), "Claude (Default)")
            (base / "settings.json").write_text("{}", encoding="utf-8")
            self.assertEqual(claude_scanner.read_configured_model(base), "Claude (Default)")

    def test_empty_result_has_token_breakdown_keys(self):
        res = claude_scanner.empty_result()
        self.assertEqual(res["todayCacheCreationTokens"], 0)
        self.assertEqual(res["todayInputTokens"], 0)
        self.assertEqual(res["todayOutputTokens"], 0)

    def test_midnight_rollover_and_streaming_dedup_and_cwd(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            proj = base / "projects" / "my-proj"
            proj.mkdir(parents=True)
            tfile = proj / "sess-1.jsonl"
            # Two streaming chunks with same message.id on day 1, plus one user message with real cwd
            lines = [
                {
                    "type": "user",
                    "timestamp": "2026-10-05T10:00:00Z",
                    "cwd": "/workspace/real-project",
                    "message": {"content": "hello"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-10-05T10:00:01Z",
                    "message": {
                        "id": "msg_stream_1",
                        "model": "claude-3-5-sonnet",
                        "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 50},
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-10-05T10:00:02Z",
                    "message": {
                        "id": "msg_stream_1",
                        "model": "claude-3-5-sonnet",
                        "usage": {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 50},
                    },
                },
            ]
            tfile.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}):
                # Day 1 scan populates cache
                _, _, _, _, _, tbm_d1, extra_d1 = claude_scanner.parse_transcripts(
                    base / "projects",
                    today_str="2026-10-05",
                    recent_dates=["2026-10-05"],
                    base_dir=base,
                )
                # Deduplicated: should count 100+40+200+50 = 390 (not 390 + 360)
                self.assertEqual(sum(tbm_d1.values()), 390)
                self.assertEqual(extra_d1["todayOutputTokens"], 40)
                self.assertEqual(extra_d1["todayCacheCreationTokens"], 50)
                self.assertEqual(extra_d1["sessionCwds"].get("sess-1"), "/workspace/real-project")

                # Day 2 scan reads same unchanged file from cache — must NOT leak Day 1 tokens into Day 2!
                _, _, _, _, _, tbm_d2, extra_d2 = claude_scanner.parse_transcripts(
                    base / "projects",
                    today_str="2026-10-06",
                    recent_dates=["2026-10-05", "2026-10-06"],
                    base_dir=base,
                )
                self.assertEqual(sum(tbm_d2.values()), 0)
                self.assertEqual(extra_d2["todayOutputTokens"], 0)
                self.assertEqual(extra_d2["todayCacheCreationTokens"], 0)


class TestCodexScannerRegressions(unittest.TestCase):
    def test_missing_base_dir_returns_empty_result(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "does-not-exist"
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}):
                res = codex_scanner.scan(missing, force=True)
            self.assertFalse(res["ready"])
            self.assertEqual(res["todayPrompts"], 0)

    def test_no_hardcoded_username_in_source(self):
        src = (Path(__file__).resolve().parent.parent / "scripts" / "codex_scanner.py").read_text(encoding="utf-8")
        self.assertNotIn("/home/boeyadmin", src)

    def test_total_token_usage_delta_and_non_dict_base_instructions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            today_str = dt.date.today().isoformat()
            sdir = base / "sessions" / today_str[:4] / today_str[5:7] / today_str[8:10]
            sdir.mkdir(parents=True)
            cid = "01a10f08-d494-7501-a1c4-a0772361481d"
            rollout = sdir / f"rollout-{today_str}T10-00-00-{cid}.jsonl"
            lines = [
                {"type": "session_meta", "timestamp": f"{today_str}T10:00:00Z", "payload": {"id": cid, "cwd": "/tmp", "model": "gpt-6-luna", "base_instructions": "plain-string-not-dict"}},
                {"type": "event_msg", "timestamp": f"{today_str}T10:01:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100}}}},
                {"type": "event_msg", "timestamp": f"{today_str}T10:02:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1500, "cached_input_tokens": 300, "output_tokens": 200}}}},
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.check_active_lock_threads", return_value={}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(base, force=True)
            # Cumulative final totals should be 1500 input (1200 non-cached + 300 cached) + 200 output = 1700 (not 1000+1500!)
            self.assertEqual(res["todayTotalTokens"], 1700)
            self.assertEqual(res["todayCacheReadTokens"], 300)
            self.assertEqual(res["todayOutputTokens"], 200)

    def test_kill_session_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertFalse(codex_scanner.kill_session("../etc/passwd", Path(tmpdir)))
            self.assertFalse(codex_scanner.kill_session("foo/bar", Path(tmpdir)))


class TestAntigravityScannerRegressions(unittest.TestCase):
    def test_conversation_summaries_db_parses_timestamp_and_workspace_and_closes_sqlite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            db_path = base / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("""
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT,
                        title TEXT,
                        preview TEXT,
                        step_count INTEGER,
                        last_modified_time REAL,
                        workspace_uris TEXT,
                        agent_name TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER
                    )
                """)
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "conv-abc-123",
                        "Test Summary Title",
                        "Summary preview text",
                        12,
                        1789990000.0,
                        json.dumps(["file:///home/user/my%20repo"]),
                        "Antigravity",
                        "",
                        0,
                    ),
                )
                conn.commit()

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.antigravity_scanner.fetch_agy_usage_quota", return_value={}), \
                 patch("scripts.antigravity_scanner.parse_presence", return_value=set()):
                res = antigravity_scanner.scan(base, force=True)

            sessions = [s for s in res["recentSessions"] if s["conversationId"] == "conv-abc-123"]
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["workspace"], "/home/user/my repo")
            self.assertTrue(sessions[0]["lastModified"].startswith("2026-"))
            self.assertTrue(sessions[0]["date"].startswith("2026-"))

    def test_check_session_working_reads_past_4kb_tail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cid = "big-tail-session-1"
            tpath = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            # Write an active step whose JSON line is > 6KB (bigger than the old 4KB tail read)
            big_payload = "x" * 7000
            line = json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}], "content": big_payload})
            tpath.write_text(line + "\n", encoding="utf-8")
            self.assertTrue(antigravity_scanner.check_session_working(cid, base))

    def test_kill_session_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertFalse(antigravity_scanner.kill_session("../escape", Path(tmpdir)))
            self.assertFalse(antigravity_scanner.kill_session("a/b", Path(tmpdir)))


class TestHubScannerRegressions(unittest.TestCase):
    def test_kill_cli_rejects_invalid_session_id_with_nonzero_exit(self):
        script = Path(__file__).resolve().parent.parent / "scripts" / "hub_scanner.py"
        res = subprocess.run(
            [sys.executable, str(script), "--kill", "../bad/id", "--agent", "claude"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_placeholder_quota_excluded_and_zero_cost_preserved_and_cache_creation_summed(self):
        placeholder_group = {
            "name": "Auth Required",
            "placeholder": True,
            "buckets": [{"id": "none", "label": "None", "remainingPercent": 0, "remainingFraction": 0.0}],
        }
        c_mock = {
            "ready": True, "hasActiveSession": False, "activeStatus": "Idle",
            "activeSessions": [], "recentSessions": [],
            "quotaGroups": [placeholder_group],
            "todayPrompts": 1, "todaySteps": 1, "todayTotalTokens": 1000,
            "todayTokenCost": 0.0,
            "todayCacheReadTokens": 100, "todayCacheCreationTokens": 20,
            "todayInputTokens": 800, "todayOutputTokens": 80,
            "todayCacheHitRate": 10.0, "recentDays": [], "toolUsage": {}, "models": [],
        }
        a_mock = dict(c_mock, quotaGroups=[], todayCacheCreationTokens=30, todayTokenCost=0.0)
        x_mock = dict(c_mock, quotaGroups=[], todayCacheCreationTokens=50, todayTokenCost=0.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch.object(hub_scanner.claude_scanner, "scan", return_value=c_mock), \
                 patch.object(hub_scanner.antigravity_scanner, "scan", return_value=a_mock), \
                 patch.object(hub_scanner.codex_scanner, "scan", return_value=x_mock), \
                 patch.object(hub_scanner.spend_summary, "get_spend", return_value={}), \
                 patch.object(hub_scanner.quota_alerts, "check_alerts") as mock_alerts:
                res = hub_scanner.scan_hub(
                    enable_claude=True,
                    enable_antigravity=True,
                    enable_codex=True,
                    force=True,
                    alert_threshold=25,
                    enable_live_pricing=False,
                )

            # todayTokenCost == 0.0 must NOT be overwritten with a synthetic nonzero estimate
            self.assertEqual(res["todayTokenCost"], 0.0)
            # Cache creation tokens summed across all 3 providers (20 + 30 + 50 = 100)
            self.assertEqual(res["todayCacheCreationTokens"], 100)
            # Placeholder group must NOT be passed to quota_alerts as a real 0% bucket
            mock_alerts.assert_called_once()
            groups_by_agent = mock_alerts.call_args[0][1]
            self.assertEqual(groups_by_agent["claude"], [])

    def test_group_session_hierarchy_depth2_and_cycles(self):
        sessions = [
            {"agentId": "claude", "conversationId": "root", "isSubagent": False, "parentConversationId": ""},
            {"agentId": "claude", "conversationId": "child", "isSubagent": True, "parentConversationId": "root"},
            {"agentId": "claude", "conversationId": "grandchild", "isSubagent": True, "parentConversationId": "child"},
            {"agentId": "claude", "conversationId": "self-loop", "isSubagent": True, "parentConversationId": "self-loop"},
            {"agentId": "claude", "conversationId": "cyc-a", "isSubagent": True, "parentConversationId": "cyc-b"},
            {"agentId": "claude", "conversationId": "cyc-b", "isSubagent": True, "parentConversationId": "cyc-a"},
        ]
        grouped = scanner_common.group_session_hierarchy(sessions)
        self.assertEqual(len(grouped), 6)
        by_id = {s["conversationId"]: s for s in grouped}
        self.assertEqual(by_id["root"].get("indent", 0), 0)
        self.assertEqual(by_id["child"]["indent"], 1)
        self.assertEqual(by_id["grandchild"]["indent"], 2)


class TestQuotaAndPricingRegressions(unittest.TestCase):
    def test_quota_alerts_flag_injection_pango_escape_nan_and_bounds(self):
        captured = []

        def fake_run(cmd, **kwargs):
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("shutil.which", side_effect=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None), \
             patch("subprocess.run", side_effect=fake_run):
            quota_alerts.send_notification("invalid-urgency", "--evil Title", "A & B <tag>")

        self.assertEqual(len(captured), 1)
        cmd = captured[0]
        self.assertIn("--", cmd)
        sep_idx = cmd.index("--")
        self.assertEqual(cmd[sep_idx + 1], "--evil Title")
        self.assertEqual(cmd[sep_idx + 2], "A &amp; B &lt;tag&gt;")
        # Invalid urgency coerced to "normal"
        self.assertEqual(cmd[cmd.index("-u") + 1], "normal")

        # Inverted thresholds (crit > warn) must still behave safely
        self.assertEqual(quota_alerts.level_for(5, warn_pct=10, crit_pct=30), "critical")
        self.assertEqual(quota_alerts.level_for(50, warn_pct=10, crit_pct=30), "ok")

        # NaN / non-numeric fraction and placeholder groups must be ignored cleanly
        with tempfile.TemporaryDirectory() as d:
            notes = []
            groups = {
                "claude": [
                    {"name": "G", "buckets": [
                        {"id": "nan", "label": "NaN", "remainingFraction": float("nan")},
                        {"id": "str", "label": "Bad", "remainingPercent": "oops"},
                    ]},
                    {"name": "Placeholder", "placeholder": True, "buckets": [
                        {"id": "p", "label": "P", "remainingPercent": 0},
                    ]},
                ]
            }
            quota_alerts.check_alerts(Path(d), groups, warn_pct=25, crit_pct=10, notifier=lambda *a: notes.append(a))
            self.assertEqual(notes, [])

    def test_quota_status_ssl_expired_ratelimits_and_null_next_allowed(self):
        self.assertEqual(quota_status.classify_error("SSL certificate expired"), "offline")
        self.assertEqual(quota_status.classify_error("account/rateLimits/read failed"), "error")
        self.assertEqual(quota_status.classify_error("HTTP 429 rate limit exceeded"), "rateLimited")

        st = quota_status.derive_status(
            "codex",
            True,
            failure={"last_error": "HTTP 429", "next_allowed": None},
            now=1000.0,
        )
        self.assertEqual(st["state"], "rateLimited")
        self.assertIn("Retrying automatically.", st["message"])

    def test_quota_pace_expired_reset_skew_regex_and_corrupt_store(self):
        now = 1_800_000_000.0
        past_iso = dt.datetime.fromtimestamp(now - 60, tz=dt.timezone.utc).isoformat()
        expired_bucket = {"id": "b", "window": "5h", "remainingFraction": 0.5, "resetTime": past_iso}
        r = quota_pace.compute_pace(expired_bucket, [], now)
        self.assertEqual(r["paceStatus"], "noData")

        # Backwards clock skew (sample in the future relative to now)
        future_iso = dt.datetime.fromtimestamp(now + 3600, tz=dt.timezone.utc).isoformat()
        b = {"id": "b", "window": "5h", "remainingFraction": 0.5, "resetTime": future_iso}
        r_skew = quota_pace.compute_pace(b, [[now + 120, 0.4, 0.0]], now)
        self.assertIn(r_skew["paceStatus"], ("collecting", "noData", "early", "lasts", "runsOut", "idle"))

        # Regex word boundary & positive-number checks
        self.assertIsNone(quota_pace.window_seconds({"label": "v2h release"}))
        self.assertIsNone(quota_pace.window_seconds({"label": "0h limit"}))
        self.assertEqual(quota_pace.window_seconds({"label": "2h limit"}), 7200)

        # Corrupt samples file sanitized on load
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / quota_pace.SAMPLES_FILE
            p.write_text(json.dumps({"k": [["bad", 0.5, 0.0], [now, float("nan"), 0.0], [now, 0.3, 0.0]]}))
            loaded = quota_pace.load_samples(Path(d))
            self.assertEqual(len(loaded.get("k", [])), 1)

    def test_pricing_exact_match_beats_higher_priority_prefix_and_offline_and_nan(self):
        tbl = {
            "sources": [
                ("OpenRouter", {"gemini-3-5-flash": (1e-6, 2e-6, 1e-7, 1.25e-6)}),
                ("LiteLLM", {"gemini-3-5-flash-lite": (1e-7, 2e-7, 1e-8, 1.25e-7)}),
            ],
            "aliases": {},
            "fetchedAt": "",
            "bundledUpdated": "",
        }
        rates, src = pricing.lookup("gemini-3-5-flash-lite", tbl)
        self.assertEqual(src, "LiteLLM")
        self.assertAlmostEqual(rates[0], 1e-7)

        self.assertIsNone(pricing._rate(float("nan")))
        self.assertIsNone(pricing._rate(float("inf")))
        self.assertIsNone(pricing._rate("-1"))

        with tempfile.TemporaryDirectory() as d:
            cache_dir = Path(d)
            (cache_dir / pricing.CACHE_FILE).write_text("{corrupt json", encoding="utf-8")
            tables = pricing._tables_for(cache_dir)
            self.assertTrue(tables["sources"])

            with patch.dict(os.environ, {"AGENT_HUB_OFFLINE": "1"}), \
                 patch.object(pricing, "refresh") as mock_refresh:
                pricing.ensure_fresh(cache_dir, enabled=True)
                mock_refresh.assert_not_called()


class TestHooksFocusAndMonthlyRegressions(unittest.TestCase):
    def test_hub_hooks_cli_contract_symlink_and_claude_or_true(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir)
            real_claude = d / "real_claude.json"
            real_claude.write_text("{}", encoding="utf-8")
            os.chmod(real_claude, 0o600)
            claude_link = d / "claude_link.json"
            claude_link.symlink_to(real_claude)
            agy_path = d / "agy_hooks.json"

            buf = io.StringIO()
            with patch.object(sys, "argv", ["hub_hooks.py", "install", "--agent", "claude", "--claude-path", str(claude_link), "--agy-path", str(agy_path)]), \
                 patch("sys.stdout", buf):
                rc = hub_hooks.main()
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["changed"])
            self.assertTrue(out["installed"])
            self.assertTrue(out["claudeInstalled"])
            self.assertFalse(out["antigravityInstalled"])
            self.assertFalse(out["allInstalled"])
            # Symlink preserved and mode stays 0o600
            self.assertTrue(claude_link.is_symlink())
            self.assertEqual(stat.S_IMODE(real_claude.stat().st_mode), 0o600)
            # Command contains || true
            data = json.loads(real_claude.read_text(encoding="utf-8"))
            cmds = [h["command"] for groups in data["hooks"].values() for g in groups for h in g.get("hooks", [])]
            self.assertTrue(cmds and all("|| true" in c for c in cmds))

    def test_focus_rejects_lua_injection_and_handles_parens_in_comm_and_multi_window(self):
        # Injection address must be rejected before invoking hyprctl
        with patch("subprocess.run") as mock_run:
            self.assertFalse(hub_focus_or_resume.focus_hyprland_window("0x123; dispatch exec id"))
            mock_run.assert_not_called()

        # get_ppid handles comm containing ')' and spaces
        fake_stat = "4242 (my (weird) proc) S 1337 4242 4242 0 -1 0\n"
        with patch("builtins.open", return_value=io.StringIO(fake_stat)):
            self.assertEqual(hub_focus_or_resume.get_ppid(4242), 1337)

        # Multi-window PID disambiguation picks the matching title
        candidates = [
            {"address": "0xaaa", "pid": 100, "title": "other terminal"},
            {"address": "0xbbb", "pid": 100, "title": "Claude — target-project"},
        ]
        chosen = hub_focus_or_resume._pick_client_for_pid(candidates, "cid-999", "target-project")
        self.assertEqual(chosen["address"], "0xbbb")

    def test_monthly_analytics_codex_no_double_count_cache_creation_and_cost_rank(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            claude_dir = base / "claude"
            agy_dir = base / "agy"
            codex_dir = base / "codex"
            claude_dir.mkdir()
            agy_dir.mkdir()
            codex_dir.mkdir()

            day = "2026-10-08"
            ts_sec = int(dt.datetime(2026, 10, 8, 12, 0, tzinfo=dt.timezone.utc).timestamp())
            # Codex history.jsonl has 1 prompt
            (codex_dir / "history.jsonl").write_text(
                json.dumps({"ts": ts_sec, "session_id": "s1", "text": "fix bug"}) + "\n",
                encoding="utf-8",
            )
            # Codex rollout transcript also contains the same user message + token usage
            sdir = codex_dir / "sessions" / "2026" / "10" / "08"
            sdir.mkdir(parents=True)
            (sdir / "rollout-2026-10-08T12-00-00-s1.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "session_meta", "timestamp": f"{day}T12:00:00Z", "payload": {"id": "s1", "model": "gpt-6-luna"}}),
                    json.dumps({"type": "response_item", "timestamp": f"{day}T12:00:01Z", "payload": {"role": "user", "content": [{"type": "input_text", "text": "fix bug"}]}}),
                    json.dumps({"type": "event_msg", "timestamp": f"{day}T12:00:02Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100}}}}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Claude transcript with cache_creation_input_tokens and expensive model
            pdir = claude_dir / "projects" / "p1"
            pdir.mkdir(parents=True)
            (pdir / "c1.jsonl").write_text(
                json.dumps({
                    "type": "assistant",
                    "timestamp": f"{day}T13:00:00Z",
                    "message": {
                        "id": "m1",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 500, "output_tokens": 200, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 1000},
                    },
                }) + "\n",
                encoding="utf-8",
            )

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}):
                res = monthly_analytics.aggregate_monthly(
                    num_days=3,
                    end_date=dt.date(2026, 10, 9),
                    claude_base_dir=claude_dir,
                    antigravity_base_dir=agy_dir,
                    codex_base_dir=codex_dir,
                    cache_path=base / "mcache.json",
                    force=True,
                )

            day_row = [d for d in res["daily"] if d["date"] == day][0]
            # Codex prompts must be 1 (from authoritative history.jsonl), NOT 2!
            self.assertEqual(day_row["agents"]["codex"]["prompts"], 1)
            # Cache creation tokens (1000) included in denominator:
            # cacheRead = 200 (codex) + 500 (claude) = 700
            # non-cached input = 800 (codex) + 500 (claude) = 1300
            # cacheCreate = 1000 (claude)
            # hit rate = 700 / (1300 + 700 + 1000) * 100 = 23.3%
            self.assertAlmostEqual(res["summary"]["overallCacheHitRate"], 23.3, delta=0.2)
            # byModel sorted by cost descending
            costs = [m["cost"] for m in res["byModel"]]
            self.assertEqual(costs, sorted(costs, reverse=True))


class TestT3CodeProviderSupport(unittest.TestCase):
    def test_antigravity_acp_active_running_and_extra_dir_prompts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cli_dir = root / "antigravity-cli"
            acp_dir = root / "antigravity-acp"
            cli_dir.mkdir()
            acp_dir.mkdir()

            today = dt.date.today().isoformat()
            cid = "t3-acp-session-1"
            tpath = acp_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "created_at": f"{today}T10:00:00Z", "content": "check plugin"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "created_at": f"{today}T10:00:02Z", "input_tokens": 500, "output_tokens": 100, "cache_read_tokens": 200}),
                ]) + "\n",
                encoding="utf-8",
            )

            db_path = acp_dir / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("""
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT,
                        title TEXT,
                        preview TEXT,
                        step_count INTEGER,
                        last_modified_time REAL,
                        workspace_uris TEXT,
                        agent_name TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        status TEXT,
                        not_fully_idle INTEGER,
                        killed INTEGER
                    )
                """)
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (cid, "T3 Thread", "Working...", 5, 1796116000.0, '["file:///tmp/repo"]', "Antigravity", "", 0, "CASCADE_RUN_STATUS_RUNNING", 1, 0),
                )
                conn.commit()

            active_ids, working_ids, pids = antigravity_scanner.detect_acp_active_sessions({acp_dir: [999999]})
            self.assertIn(cid, active_ids)
            self.assertIn(cid, working_ids)
            self.assertEqual(pids.get(cid), 999999)

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.antigravity_scanner.fetch_agy_usage_quota", return_value={}), \
                 patch("scripts.antigravity_scanner.parse_presence", return_value=set()):
                res = antigravity_scanner.scan(cli_dir, force=True, extra_dirs=[acp_dir])
            self.assertEqual(res["todayPrompts"], 1)
            self.assertEqual(res["todayTotalTokens"], 800)

    def test_model_from_step_content_rejects_template_placeholders_and_tool_outputs(self):
        # Must reject code/test placeholders like `{}`
        self.assertEqual(
            antigravity_scanner.model_from_step_content(
                "<SETTINGS_CHANGE> The user changed setting `Model Selection` from {} to {}. No need to comment on this change."
            ),
            "",
        )
        # Must accept genuine Antigravity settings-change notification (USER_SETTINGS_CHANGE and legacy SETTINGS_CHANGE)
        self.assertEqual(
            antigravity_scanner.model_from_step_content(
                "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to Gemini 3.8 Flash (High). No need to comment on this change."
            ),
            "Gemini 3.8 Flash (High)",
        )
        self.assertEqual(
            antigravity_scanner.model_from_step_content(
                "<SETTINGS_CHANGE> The user changed setting `Model Selection` from None to Claude Opus 5.5 (High). No need to comment on this change."
            ),
            "Claude Opus 5.5 (High)",
        )
        # GENERIC tool output containing a real-looking SETTINGS_CHANGE must NOT hijack model name
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            day = "2026-10-10"
            tpath = base / "brain" / "conv-safe" / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(
                "\n".join([
                    json.dumps({"created_at": f"{day}T10:00:00Z", "type": "GENERIC", "content": "<SETTINGS_CHANGE> The user changed setting `Model Selection` from None to FakeModel 9.9. No need"}),
                    json.dumps({"created_at": f"{day}T10:01:00Z", "type": "PLANNER_RESPONSE", "input_tokens": 100, "output_tokens": 20}),
                ]) + "\n",
                encoding="utf-8",
            )
            res = monthly_analytics.scan_antigravity_monthly({day}, base, {})[day]
            self.assertNotIn("FakeModel 9.9", res["models"])

    def test_hub_hooks_installs_and_removes_t3_antigravity_hooks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            t3_dir = root / "t3"
            t3_cfg = t3_dir / "providers" / "antigravity" / "abc123" / "config"
            t3_cfg.mkdir(parents=True)
            home_claude = root / ".claude" / "settings.json"
            home_agy = root / ".gemini" / "config" / "hooks.json"

            with patch.dict(os.environ, {"T3_USERDATA_DIR": str(t3_dir)}), \
                 patch("scripts.hub_hooks.default_claude_settings_path", return_value=home_claude), \
                 patch("scripts.hub_hooks.default_antigravity_hooks_path", return_value=home_agy):
                res = hub_hooks.install_all()
                self.assertTrue(res["allInstalled"])
                self.assertTrue((t3_cfg / "hooks.json").exists())
                t3_data = json.loads((t3_cfg / "hooks.json").read_text(encoding="utf-8"))
                self.assertTrue(hub_hooks.antigravity_hooks_installed(t3_data))

                rem = hub_hooks.remove_all()
                self.assertFalse(rem["installed"])
                t3_after = json.loads((t3_cfg / "hooks.json").read_text(encoding="utf-8"))
                self.assertFalse(hub_hooks.antigravity_hooks_installed(t3_after))

    def test_claude_sdk_transcript_prompts_and_codex_monthly_unindexed_prompts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            day = "2026-10-08"

            # Claude: transcript without history.jsonl (T3 Code / SDK mode)
            claude_dir = base / "claude"
            pdir = claude_dir / "projects" / "proj-t3"
            pdir.mkdir(parents=True)
            (pdir / "sdk-sess-1.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "user", "timestamp": f"{day}T10:00:00Z", "cwd": "/repo", "message": {"content": "fix this bug"}}),
                    json.dumps({"type": "assistant", "timestamp": f"{day}T10:00:02Z", "message": {"id": "m1", "model": "claude-3-5-sonnet", "content": [{"type": "tool_use", "id": "t1", "name": "Read"}], "usage": {"input_tokens": 100, "output_tokens": 20}}}),
                    json.dumps({"type": "user", "timestamp": f"{day}T10:00:03Z", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(claude_scanner._claude_transcript_is_busy(pdir / "sdk-sess-1.jsonl", now_ts=1_900_000_000.0))

            # Codex: old history.jsonl covers s_old, but T3 Code rollout s_t3 is NOT in history.jsonl
            codex_dir = base / "codex"
            codex_dir.mkdir()
            ts_old = int(dt.datetime(2026, 10, 7, 12, 0, tzinfo=dt.timezone.utc).timestamp())
            (codex_dir / "history.jsonl").write_text(json.dumps({"ts": ts_old, "session_id": "s_old", "text": "old"}) + "\n", encoding="utf-8")
            sdir = codex_dir / "sessions" / "2026" / "10" / "08"
            sdir.mkdir(parents=True)
            (sdir / "rollout-2026-10-08T11-00-00-s_t3.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "session_meta", "timestamp": f"{day}T11:00:00Z", "payload": {"id": "s_t3", "model": "gpt-6-luna"}}),
                    json.dumps({"type": "event_msg", "timestamp": f"{day}T11:00:01Z", "payload": {"type": "task_started"}}),
                    json.dumps({"type": "event_msg", "timestamp": f"{day}T11:00:02Z", "payload": {"type": "task_complete"}}),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(codex_scanner._extract_codex_cid_from_rollout_name("rollout-2026-10-08T11-00-00-01a2-beef.jsonl"), "01a2-beef")

            agy_dir = base / "agy"
            agy_dir.mkdir()
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}):
                res = monthly_analytics.aggregate_monthly(
                    num_days=3,
                    end_date=dt.date(2026, 10, 9),
                    claude_base_dir=claude_dir,
                    antigravity_base_dir=agy_dir,
                    codex_base_dir=codex_dir,
                    cache_path=base / "mcache.json",
                    force=True,
                )
            day_row = [d for d in res["daily"] if d["date"] == day][0]
            # Claude SDK session counted 1 human prompt (and ignored tool_result user message)
            self.assertEqual(day_row["agents"]["claude"]["prompts"], 1)
            # Codex T3 session NOT in history.jsonl counted 1 prompt
            self.assertEqual(day_row["agents"]["codex"]["prompts"], 1)


if __name__ == "__main__":
    unittest.main()
