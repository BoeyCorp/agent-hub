#!/usr/bin/env python3
import json
import tempfile
import unittest
from pathlib import Path

from scripts import codex_scanner


class TestCodexScanner(unittest.TestCase):
    def test_empty_result_structure(self):
        res = codex_scanner.empty_result()
        self.assertEqual(res["id"], "codex")
        self.assertEqual(res["name"], "Codex")
        self.assertFalse(res["ready"])
        self.assertIn("activeSessions", res)
        self.assertIn("recentSessions", res)
        self.assertIn("quotaGroups", res)
        self.assertIn("todayTokenCost", res)
        self.assertEqual(res["todayTokenCost"], 0.0)

    def test_clean_model_display_name(self):
        self.assertEqual(codex_scanner.clean_model_display_name("gpt-6-luna"), "GPT-6 Luna")
        self.assertEqual(codex_scanner.clean_model_display_name("gpt-6.2-sol"), "GPT-6.2 Sol")
        self.assertEqual(codex_scanner.clean_model_display_name("gpt-6.3-astra"), "GPT-6.3 Astra")
        self.assertEqual(codex_scanner.clean_model_display_name("gpt-5"), "GPT-5")
        self.assertEqual(codex_scanner.clean_model_display_name("o3-mini"), "OpenAI o3-mini")

    def test_scan_codex_with_temp_dir(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            sessions_dir = base / "sessions" / "2026" / "10" / "06"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.check_active_lock_threads", return_value={}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(base, force=True)
            self.assertEqual(res["id"], "codex")
            self.assertIn("todayPrompts", res)
            self.assertIn("quotaGroups", res)

    def test_codex_session_task_complete_is_waiting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cid = "01a10f08-d494-7501-a1c4-a0772361481d"
            sessions_dir = base / "sessions" / "2026" / "10" / "06"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            rollout = sessions_dir / f"rollout-2026-10-06T10-26-39-{cid}.jsonl"

            lines = [
                {"type": "session_meta", "payload": {"id": cid, "cwd": "/home/boeyadmin"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
                {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "review code"}]}},
                {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage"}}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1"}},
            ]
            with open(rollout, "w", encoding="utf-8") as f:
                for line in lines:
                    f.write(json.dumps(line) + "\n")

            # Set mtime to past (> 2s ago)
            import os, time
            past_mtime = time.time() - 60
            os.utime(rollout, (past_mtime, past_mtime))

            # Simulate held lock
            from unittest.mock import patch
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.check_active_lock_threads", return_value={cid: 99999}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(base, force=True)

            self.assertTrue(res["hasActiveSession"])
            self.assertEqual(res["activeStatus"], "Waiting")
            self.assertEqual(len(res["recentSessions"]), 1)
            sess = res["recentSessions"][0]
            self.assertTrue(sess["isActive"])
            self.assertFalse(sess["notFullyIdle"])
            self.assertFalse(sess["isWorking"])
            self.assertEqual(sess["preview"], "review code")
            self.assertEqual(sess["stepCount"], 1)

    def test_codex_session_task_started_is_working(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cid = "01a10f08-d494-7501-a1c4-a0772361481d"
            sessions_dir = base / "sessions" / "2026" / "10" / "06"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            rollout = sessions_dir / f"rollout-2026-10-06T10-26-39-{cid}.jsonl"

            lines = [
                {"type": "session_meta", "payload": {"id": cid, "cwd": "/home/boeyadmin"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
                {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "generating code"}]}},
            ]
            with open(rollout, "w", encoding="utf-8") as f:
                for line in lines:
                    f.write(json.dumps(line) + "\n")

            import os
            from unittest.mock import patch
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.check_active_lock_threads", return_value={cid: 99999}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(base, force=True)

            self.assertTrue(res["hasActiveSession"])
            self.assertEqual(res["activeStatus"], "Working")
            self.assertEqual(len(res["recentSessions"]), 1)
            sess = res["recentSessions"][0]
            self.assertTrue(sess["isActive"])
            self.assertTrue(sess["notFullyIdle"])
            self.assertTrue(sess["isWorking"])

    def test_codex_session_without_lock_is_idle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cid = "01a10f08-d494-7501-a1c4-a0772361481d"
            sessions_dir = base / "sessions" / "2026" / "10" / "06"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            rollout = sessions_dir / f"rollout-2026-10-06T10-26-39-{cid}.jsonl"

            lines = [
                {"type": "session_meta", "payload": {"id": cid, "cwd": "/home/boeyadmin"}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1"}},
            ]
            with open(rollout, "w", encoding="utf-8") as f:
                for line in lines:
                    f.write(json.dumps(line) + "\n")

            import os
            from unittest.mock import patch
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.check_active_lock_threads", return_value={}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(base, force=True)

            self.assertFalse(res["hasActiveSession"])
            self.assertEqual(res["activeStatus"], "Idle")
            sess = res["recentSessions"][0]
            self.assertFalse(sess["isActive"])
            self.assertFalse(sess["notFullyIdle"])
            self.assertFalse(sess["isWorking"])

    def _create_hermes_db(self, db_path: Path) -> None:
        import sqlite3
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db_path)
        con.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT,
                model TEXT,
                billing_provider TEXT,
                billing_base_url TEXT,
                billing_mode TEXT,
                started_at REAL,
                ended_at REAL,
                last_activity_at REAL,
                message_count INTEGER,
                tool_call_count INTEGER,
                api_call_count INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_write_tokens INTEGER,
                title TEXT,
                cwd TEXT
            );
            CREATE TABLE session_model_usage (
                session_id TEXT,
                model TEXT,
                billing_provider TEXT,
                billing_base_url TEXT,
                billing_mode TEXT,
                task TEXT,
                api_call_count INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_write_tokens INTEGER,
                first_seen REAL,
                last_seen REAL
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                content TEXT,
                tool_name TEXT,
                timestamp REAL
            );
            CREATE TABLE session_turn_leases (
                conversation_id TEXT PRIMARY KEY,
                holder TEXT,
                acquired_at REAL,
                expires_at REAL
            );
            CREATE TABLE gateway_heartbeats (
                backend_id TEXT PRIMARY KEY,
                pid INTEGER,
                started_at REAL,
                last_heartbeat REAL
            );
            """
        )
        con.commit()
        con.close()

    def test_hermes_codex_working_and_filters_other_providers(self):
        import os
        import sqlite3
        import time
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            codex_dir = root / "missing_codex"  # intentionally does not exist
            hermes_dir = root / ".hermes"
            prof_db = hermes_dir / "profiles" / "cerberus" / "state.db"
            self._create_hermes_db(prof_db)

            now = time.time()
            con = sqlite3.connect(prof_db)
            # 1) Active OpenAI Codex / ChatGPT subscription session
            con.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-codex-1", "local", "gpt-6.2-sol", "openai-codex",
                    "https://chatgpt.com/backend-api/codex", "subscription_included",
                    now - 120, None, now - 5, 4, 1, 2, 1000, 200, 5000, 0,
                    "Bot Chat", "/home/boeyadmin",
                ),
            )
            con.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-codex-1", "gpt-6.2-sol", "openai-codex",
                    "https://chatgpt.com/backend-api/codex", "subscription_included",
                    "", 2, 1000, 200, 5000, 0, now - 110, now - 5,
                ),
            )
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)",
                ("sess-codex-1", "user", "Check Unifi report", None, now - 100),
            )
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)",
                ("sess-codex-1", "assistant", "Running check", None, now - 90),
            )
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)",
                ("sess-codex-1", "tool", "ok", "terminal", now - 85),
            )
            con.execute(
                "INSERT INTO session_turn_leases VALUES (?,?,?,?)",
                ("sess-codex-1", f"pid={os.getpid()}:turn=1", now - 5, now + 120),
            )
            # 2) Non-Codex provider session (must be ignored)
            con.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-nous-1", "local", "upstage/solar-mini-4-5:free", "nous",
                    "https://inference-api.nousresearch.com/v1", "",
                    now - 60, None, now - 2, 2, 0, 1, 999999, 99999, 0, 0,
                    "Nous Chat", "/home/boeyadmin",
                ),
            )
            con.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-nous-1", "upstage/solar-mini-4-5:free", "nous",
                    "https://inference-api.nousresearch.com/v1", "", "",
                    1, 999999, 99999, 0, 0, now - 60, now - 2,
                ),
            )
            con.commit()
            con.close()

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res = codex_scanner.scan(codex_dir, force=True, hermes_dir=hermes_dir)

            self.assertTrue(res["ready"])
            self.assertTrue(res["hasActiveSession"])
            self.assertEqual(res["activeStatus"], "Working")
            self.assertEqual(res["currentModel"], "GPT-6.2 Sol")
            self.assertEqual(res["todayPrompts"], 1)
            self.assertEqual(res["todaySteps"], 1)
            self.assertEqual(res["todayTotalTokens"], 6200)
            self.assertEqual(res["todayInputTokens"], 1000)
            self.assertEqual(res["todayOutputTokens"], 200)
            self.assertEqual(res["todayCacheReadTokens"], 5000)
            self.assertEqual(res["toolUsage"].get("terminal"), 1)
            self.assertEqual(len(res["activeSessions"]), 1)
            self.assertTrue(res["activeSessions"][0]["isWorking"])
            self.assertEqual(res["activeSessions"][0]["preview"], "Check Unifi report")
            self.assertIn("cerberus", res["activeSessions"][0]["title"])

            # Removing the active turn lease transitions open recent session to Waiting
            con = sqlite3.connect(prof_db)
            con.execute("DELETE FROM session_turn_leases")
            con.commit()
            con.close()

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res_wait = codex_scanner.scan(codex_dir, force=True, hermes_dir=hermes_dir)

            self.assertTrue(res_wait["hasActiveSession"])
            self.assertEqual(res_wait["activeStatus"], "Waiting")
            self.assertFalse(res_wait["activeSessions"][0]["isWorking"])

            # Ending the session transitions to Idle
            con = sqlite3.connect(prof_db)
            con.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (now, "sess-codex-1"))
            con.commit()
            con.close()

            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmpdir, "AGENT_HUB_OFFLINE": "1"}), \
                 patch("scripts.codex_scanner.fetch_codex_rpc_cached", return_value={}):
                res_idle = codex_scanner.scan(codex_dir, force=True, hermes_dir=hermes_dir)

            self.assertFalse(res_idle["hasActiveSession"])
            self.assertEqual(res_idle["activeStatus"], "Idle")

    def test_hermes_chatgpt_quota_fallback(self):
        import base64
        import io
        import os
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmpdir:
            hermes_dir = Path(tmpdir) / ".hermes"
            hermes_dir.mkdir(parents=True, exist_ok=True)
            jwt_payload = base64.urlsafe_b64encode(
                json.dumps({
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "acc-123",
                        "chatgpt_plan_type": "plus",
                    }
                }).encode("utf-8")
            ).decode("ascii").rstrip("=")
            fake_jwt = f"eyJhbGciOiJub25lIn0.{jwt_payload}.sig"
            (hermes_dir / "auth.json").write_text(
                json.dumps({
                    "providers": {
                        "openai-codex": {
                            "tokens": {"access_token": fake_jwt},
                            "auth_mode": "chatgpt",
                        }
                    }
                }),
                encoding="utf-8",
            )

            api_body = json.dumps({
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 15,
                        "limit_window_seconds": 18000,
                        "reset_at": 1800000000,
                    },
                    "secondary_window": {
                        "used_percent": 4,
                        "limit_window_seconds": 604800,
                        "reset_at": 1800500000,
                    },
                },
            }).encode("utf-8")

            mock_resp = MagicMock()
            mock_resp.read.return_value = api_body
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False

            with patch.dict(os.environ, {"AGENT_HUB_OFFLINE": "0"}), \
                 patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
                quota, err = codex_scanner._fetch_hermes_chatgpt_quota(hermes_dir)

            self.assertEqual(err, "")
            self.assertIsNotNone(quota)
            self.assertEqual(quota["tierLabel"], "ChatGPT Plus")
            buckets = quota["quotaGroups"][0]["buckets"]
            self.assertEqual(len(buckets), 2)
            self.assertEqual(buckets[0]["usedPercent"], 15)
            self.assertEqual(buckets[0]["remainingPercent"], 85)
            self.assertEqual(buckets[0]["window"], "5h")
            self.assertEqual(buckets[1]["usedPercent"], 4)
            self.assertEqual(buckets[1]["window"], "weekly")
            req = mock_open.call_args[0][0]
            self.assertEqual(req.full_url, "https://chatgpt.com/backend-api/wham/usage")
            self.assertEqual(req.get_header("Chatgpt-account-id"), "acc-123")

    def test_monthly_analytics_includes_hermes_codex(self):
        import datetime as dt
        import sqlite3
        import time
        from scripts import monthly_analytics

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            codex_dir = root / "empty_codex"
            hermes_dir = root / ".hermes"
            prof_db = hermes_dir / "profiles" / "cerberus" / "state.db"
            self._create_hermes_db(prof_db)

            now = time.time()
            today_str = dt.datetime.fromtimestamp(now).date().isoformat()
            con = sqlite3.connect(prof_db)
            con.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-m1", "local", "gpt-6.2-sol", "openai-codex",
                    "https://chatgpt.com/backend-api/codex", "subscription_included",
                    now - 60, None, now - 5, 2, 0, 1, 2000, 500, 10000, 0,
                    "Monthly Test", "/home/boeyadmin",
                ),
            )
            con.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sess-m1", "gpt-6.2-sol", "openai-codex",
                    "https://chatgpt.com/backend-api/codex", "subscription_included",
                    "", 1, 2000, 500, 10000, 0, now - 60, now - 5,
                ),
            )
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)",
                ("sess-m1", "user", "hi", None, now - 50),
            )
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)",
                ("sess-m1", "assistant", "hello", None, now - 40),
            )
            con.commit()
            con.close()

            daily = monthly_analytics.scan_codex_monthly(
                {today_str}, base_dir=codex_dir, hermes_dir=hermes_dir
            )
            self.assertIn(today_str, daily)
            self.assertEqual(daily[today_str]["prompts"], 1)
            self.assertEqual(daily[today_str]["steps"], 1)
            self.assertEqual(daily[today_str]["tokens"], 12500)
            self.assertEqual(daily[today_str]["models"]["GPT-6.2 Sol"], 12500)


if __name__ == "__main__":
    unittest.main()
