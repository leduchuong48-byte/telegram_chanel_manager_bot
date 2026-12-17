from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession
from telethon.tl.types import User

from app.core.config_manager import ConfigManager
from app.main import create_app
from tg_media_dedupe_bot.config import bootstrap_bot_session, load_config, logger as config_logger
from tg_media_dedupe_bot.health import check_telethon_session, run_component_checks


class StabilityHardeningTest(unittest.TestCase):
    def _isolated_project(self) -> tuple[tempfile.TemporaryDirectory[str], Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        (root / "config.json").write_text(
            json.dumps(
                {
                    "web_admin": {"secret_key": "test-secret"},
                    "bot": {
                        "bot_token": "cfg-token",
                        "api_id": "123",
                        "api_hash": "cfg-hash",
                        "web_tg_session": "./sessions/webui",
                    },
                    "database": {"path": "./data/bot.db"},
                }
            ),
            encoding="utf-8",
        )
        old_env = dict(os.environ)
        os.environ.clear()
        os.environ.update({"APP_ROOT": str(root), "TG_BOT_TOKEN": "cfg-token"})
        return tmp, root, old_env

    def test_load_config_resolves_runtime_paths_to_app_root(self) -> None:
        tmp, root, old_env = self._isolated_project()
        other_tmp = tempfile.TemporaryDirectory()
        old_cwd = Path.cwd()
        try:
            other_root = Path(other_tmp.name)
            (other_root / ".env").write_text("TG_SESSION=/app/sessions/wrong\n", encoding="utf-8")
            (other_root / "config.json").write_text(
                json.dumps({"bot": {"web_tg_session": "/app/sessions/wrong"}, "database": {"path": "/app/data/wrong.db"}}),
                encoding="utf-8",
            )
            os.chdir(other_root)
            cfg = load_config()
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()
            other_tmp.cleanup()

        self.assertEqual(cfg.db_path, root.resolve() / "data" / "bot.db")
        self.assertEqual(cfg.tg_session, str(root.resolve() / "sessions" / "user"))

    def test_bot_session_is_distinct_from_web_session_even_with_explicit_overlap(self) -> None:
        tmp, root, old_env = self._isolated_project()
        try:
            os.environ["TG_SESSION"] = "./sessions/webui"
            cfg = load_config()
            self.assertEqual(cfg.tg_session, str(root.resolve() / "sessions" / "user"))
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

    def test_bot_session_bootstrap_is_consistent_and_idempotent(self) -> None:
        tmp, root, old_env = self._isolated_project()
        try:
            source = root / "sessions" / "webui.session"
            source.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(source) as conn:
                conn.execute("CREATE TABLE sessions (dc_id INTEGER)")
                conn.execute("INSERT INTO sessions VALUES (42)")
            target = root / "sessions" / "user.session"
            self.assertTrue(bootstrap_bot_session(str(target.with_suffix("")), str(source.with_suffix(""))))
            self.assertFalse(bootstrap_bot_session(str(target.with_suffix("")), str(source.with_suffix(""))))
            with sqlite3.connect(target) as conn:
                self.assertEqual(conn.execute("SELECT dc_id FROM sessions").fetchone()[0], 42)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

    def test_bot_session_accepts_write_while_web_session_has_open_transaction(self) -> None:
        tmp, root, old_env = self._isolated_project()
        (root / "sessions").mkdir()
        web = SQLiteSession(str(root / "sessions" / "webui"))
        bot = None
        try:
            web.set_dc(2, "149.154.167.51", 443)
            web.auth_key = AuthKey(data=b"x" * 256)
            web.save()
            cfg = load_config()
            self.assertTrue(bootstrap_bot_session(cfg.tg_session, str(root / "sessions" / "webui")))
            web.process_entities([User(id=123, access_hash=456, first_name="fixture")])
            self.assertTrue(web._conn.in_transaction)
            bot = SQLiteSession(cfg.tg_session)
            bot.process_entities([User(id=124, access_hash=457, first_name="fixture")])
            bot.save()
        finally:
            if bot is not None:
                bot.close()
            web.close()
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

    def test_telethon_session_check_reports_unopenable_sqlite_path(self) -> None:
        tmp, root, old_env = self._isolated_project()
        try:
            session_dir = root / "sessions"
            session_dir.mkdir(parents=True, exist_ok=True)
            bad_session = session_dir / "user.session"
            bad_session.mkdir()
            cfg = load_config()

            result = check_telethon_session(cfg)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

        self.assertEqual(result.status, "fail")
        self.assertIn("TG_SESSION SQLite open failed", result.detail)

    def test_health_endpoint_reports_component_status(self) -> None:
        tmp, root, old_env = self._isolated_project()
        try:
            manager = ConfigManager(root / "config.json")
            app = create_app(manager)
            route = next(route for route in app.routes if getattr(route, "path", "") == "/health")
            with mock.patch("app.main.run_component_checks") as checks:
                checks.return_value = {
                    "status": "ok",
                    "components": {
                        "config": {"status": "ok", "detail": "config readable"},
                        "db": {"status": "ok", "detail": "database ok"},
                        "telethon_session": {"status": "ok", "detail": "session ok"},
                        "bot_polling": {"status": "running", "detail": "bot task started"},
                    },
                }
                result = __import__("asyncio").run(route.endpoint())
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

        self.assertEqual(result["status"], "fail")
        self.assertIn("worker", result["components"])

    def test_component_checks_open_real_db_and_session(self) -> None:
        tmp, root, old_env = self._isolated_project()
        old_cwd = Path.cwd()
        try:
            os.chdir(root)
            (root / "data").mkdir()
            conn = sqlite3.connect(root / "data" / "bot.db")
            conn.close()
            result = run_component_checks(include_bot=False)
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["components"]["db"]["status"], "ok")
        self.assertEqual(result["components"]["telethon_session"]["status"], "ok")

    def test_sensitive_env_conflict_logs_are_redacted(self) -> None:
        tmp, root, old_env = self._isolated_project()
        try:
            os.environ["TG_BOT_TOKEN"] = "env-secret-token"
            with self.assertLogs(config_logger, level="WARNING") as logs:
                load_config()
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            tmp.cleanup()

        joined = "\n".join(logs.output)
        self.assertIn("deprecated_env_override_ignored env=TG_BOT_TOKEN", joined)
        self.assertIn("env_value=[redacted]", joined)
        self.assertIn("config_value=[redacted]", joined)
        self.assertNotIn("env-secret-token", joined)
        self.assertNotIn("cfg-token", joined)


if __name__ == "__main__":
    unittest.main()
