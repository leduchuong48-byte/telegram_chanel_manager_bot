from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

from app.core.config_manager import ConfigManager
from app.routers import tag_cleanup as tag_cleanup_router


class TagCleanupApiTest(unittest.TestCase):
    def test_preview_persists_session_and_items_to_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[
                            {"tag": "AI绘图", "aliases": ["AI作图"]},
                            {"tag": "NTR", "aliases": []},
                        ],
                    ),
                    _="admin",
                )
            )

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM tag_cleanup_sessions WHERE session_id=?", (preview.session_id,))
            self.assertEqual(int(cur.fetchone()[0]), 1)
            cur.execute("SELECT COUNT(*) FROM tag_cleanup_items WHERE session_id=?", (preview.session_id,))
            self.assertGreaterEqual(int(cur.fetchone()[0]), 1)
            conn.close()

    def test_write_mode_applies_alias_and_merges_tag_counts_to_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_library (chat_id INTEGER NOT NULL, tag TEXT NOT NULL, count INTEGER NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id, tag))"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_aliases (chat_id INTEGER NOT NULL, old_tag TEXT NOT NULL, new_tag TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id, old_tag))"
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_library(chat_id, tag, count, updated_at) VALUES(?,?,?,?)",
                (-1003000143874, "foo_old", 3, 1),
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_library(chat_id, tag, count, updated_at) VALUES(?,?,?,?)",
                (-1003000143874, "foo_new", 5, 1),
            )
            conn.commit()
            conn.close()

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "foo_old", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            write_ok = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="foo_new",
                            )
                        ],
                        apply_mode="write",
                        confirm_token="APPLY",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(write_ok.success)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "SELECT new_tag FROM tag_aliases WHERE chat_id=? AND old_tag=?",
                (-1003000143874, "foo_old"),
            )
            alias_row = cur.fetchone()
            self.assertIsNotNone(alias_row)
            self.assertEqual(alias_row[0], "foo_new")

            cur.execute(
                "SELECT count FROM tag_library WHERE chat_id=? AND tag=?",
                (-1003000143874, "foo_new"),
            )
            merged_row = cur.fetchone()
            self.assertIsNotNone(merged_row)
            self.assertEqual(int(merged_row[0]), 8)
            cur.execute(
                "SELECT COUNT(*) FROM tag_library WHERE chat_id=? AND tag=?",
                (-1003000143874, "foo_old"),
            )
            self.assertEqual(int(cur.fetchone()[0]), 0)
            conn.close()

    def test_write_mode_persists_tag_definitions_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_library (chat_id INTEGER NOT NULL, tag TEXT NOT NULL, count INTEGER NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id, tag))"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_aliases (chat_id INTEGER NOT NULL, old_tag TEXT NOT NULL, new_tag TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id, old_tag))"
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_library(chat_id, tag, count, updated_at) VALUES(?,?,?,?)",
                (-1003000143874, "def_old", 2, 1),
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_library(chat_id, tag, count, updated_at) VALUES(?,?,?,?)",
                (-1003000143874, "def_new", 4, 1),
            )
            conn.commit()
            conn.close()

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "def_old", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]
            asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="def_new",
                            )
                        ],
                        apply_mode="write",
                        confirm_token="APPLY",
                    ),
                    _="admin",
                )
            )

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "SELECT canonical_tag, status FROM tag_definitions WHERE chat_id=? AND tag=?",
                (-1003000143874, "def_old"),
            )
            row = cur.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "def_new")
            self.assertEqual(row[1], "alias")
            cur.execute(
                "SELECT COUNT(*) FROM tag_governance_audit WHERE chat_id=? AND source_tag=? AND target_tag=?",
                (-1003000143874, "def_old", "def_new"),
            )
            self.assertGreaterEqual(int(cur.fetchone()[0]), 1)
            conn.close()

    def test_governance_resolve_returns_canonical_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_aliases (chat_id INTEGER NOT NULL, old_tag TEXT NOT NULL, new_tag TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id, old_tag))"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS tag_definitions (chat_id INTEGER NOT NULL, tag TEXT NOT NULL, canonical_tag TEXT NOT NULL, category_l1 TEXT, category_l2 TEXT, status TEXT NOT NULL DEFAULT 'active', source TEXT NOT NULL DEFAULT 'manual', confidence REAL, updated_at INTEGER NOT NULL, deprecated_reason TEXT, PRIMARY KEY(chat_id, tag))"
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_aliases(chat_id, old_tag, new_tag, updated_at) VALUES(?,?,?,?)",
                (-1003000143874, "aaa", "bbb", 1),
            )
            cur.execute(
                "INSERT OR REPLACE INTO tag_definitions(chat_id, tag, canonical_tag, category_l1, category_l2, status, source, confidence, updated_at, deprecated_reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (-1003000143874, "bbb", "bbb", "演员/角色特征", "熟女", "active", "manual", 1.0, 1, None),
            )
            conn.commit()
            conn.close()

            resolved = asyncio.run(
                tag_cleanup_router.resolve_tag_governance(
                    chat_id=-1003000143874,
                    tag="aaa",
                    _="admin",
                )
            )
            self.assertEqual(resolved.canonical_tag, "bbb")
            self.assertEqual(resolved.alias_chain, ["aaa", "bbb"])

    def test_create_get_cancel_retry_tag_governance_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_1",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(created.success)
            self.assertEqual(created.status, "queued")
            self.assertTrue(created.job_id)

            got = asyncio.run(
                tag_cleanup_router.get_tag_governance_job(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertEqual(got.job_id, created.job_id)
            self.assertEqual(got.job_type, "backfill_entity_tags")
            self.assertEqual(got.status, "queued")

            cancelled = asyncio.run(
                tag_cleanup_router.cancel_tag_governance_job(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertTrue(cancelled.success)
            self.assertEqual(cancelled.status, "cancelled")

            retried = asyncio.run(
                tag_cleanup_router.retry_tag_governance_job(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertTrue(retried.success)
            self.assertEqual(retried.status, "queued")
            self.assertEqual(retried.retry_count, 1)

    def test_run_once_tag_governance_job_updates_progress_and_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 10, "k1", "photo", "u1", "f1", 1, 1),
                    (-1003000143874, 11, "k2", "photo", "u2", "f2", 1, 1),
                    (-1003000143874, 12, "k3", "video", "u3", "f3", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_backfill",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                    ),
                    _="admin",
                )
            )

            first_run = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=2,
                    _="admin",
                )
            )
            self.assertEqual(first_run.status, "running")
            self.assertEqual(first_run.total_items, 3)
            self.assertEqual(first_run.processed_items, 2)

            second_run = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=2,
                    _="admin",
                )
            )
            self.assertEqual(second_run.status, "completed")
            self.assertEqual(second_run.total_items, 3)
            self.assertEqual(second_run.processed_items, 3)

    def test_start_tag_governance_job_completes_in_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 20, "k20", "photo", "u20", "f20", 1, 1),
                    (-1003000143874, 21, "k21", "photo", "u21", "f21", 1, 1),
                    (-1003000143874, 22, "k22", "video", "u22", "f22", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_bg",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                    ),
                    _="admin",
                )
            )

            started = asyncio.run(
                tag_cleanup_router.start_tag_governance_job(
                    job_id=created.job_id,
                    batch_size=2,
                    _="admin",
                )
            )
            self.assertIn(started.status, {"running", "completed"})

            final = started
            for _ in range(20):
                if final.status == "completed":
                    break
                final = asyncio.run(
                    tag_cleanup_router.get_tag_governance_job(
                        job_id=created.job_id,
                        _="admin",
                    )
                )
                if final.status == "completed":
                    break
                asyncio.run(asyncio.sleep(0.05))

            self.assertEqual(final.status, "completed")
            self.assertEqual(final.total_items, 3)
            self.assertEqual(final.processed_items, 3)

    def test_run_once_job_records_failures_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 31, "k31", "photo", "u31", "f31", 1, 1),
                    (-1003000143874, 32, "k32", "photo", "u32", "f32", 1, 1),
                    (-1003000143874, 33, "k33", "video", "u33", "f33", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_fail",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [31]},
                    ),
                    _="admin",
                )
            )

            result = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.total_items, 3)
            self.assertEqual(result.processed_items, 2)
            self.assertEqual(result.failed_items, 1)
            self.assertIn("forced_fail_message", result.error)

    def test_run_once_job_tracks_deprecated_replacement_checks_in_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 41, "k41", "photo", "u41", "f41", 1, 1),
                    (-1003000143874, 42, "k42", "photo", "u42", "f42", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_rep",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"deprecated_replacements": {"old_a": "new_a"}},
                    ),
                    _="admin",
                )
            )

            result = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.processed_items, 2)
            self.assertEqual(result.replacements_checked, 2)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute("SELECT cursor_json FROM tag_governance_jobs WHERE job_id=?", (created.job_id,))
            row = cur.fetchone()
            conn.close()
            self.assertIsNotNone(row)
            cursor = json.loads(str(row[0] or "{}"))
            self.assertEqual(int(cursor.get("replacements_checked") or 0), 2)

    def test_get_tag_governance_job_failures_returns_failed_message_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 51, "k51", "photo", "u51", "f51", 1, 1),
                    (-1003000143874, 52, "k52", "photo", "u52", "f52", 1, 1),
                    (-1003000143874, 53, "k53", "video", "u53", "f53", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_fail_list",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [51, 53]},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )

            failures = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_failures(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertEqual(failures.job_id, created.job_id)
            self.assertEqual(failures.count, 2)
            ids = sorted([x.message_id for x in failures.items])
            self.assertEqual(ids, [51, 53])
            self.assertIn("forced_fail_message", failures.items[0].error)
            self.assertEqual(failures.items[0].error_code, "forced_fail_message")
            self.assertEqual(failures.items[0].stage, "scan_batch")
            self.assertGreater(failures.items[0].failed_at, 0)

    def test_get_failures_supports_pagination_and_desc_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 61, "k61", "photo", "u61", "f61", 1, 1),
                    (-1003000143874, 62, "k62", "photo", "u62", "f62", 1, 1),
                    (-1003000143874, 63, "k63", "video", "u63", "f63", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_fail_page",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [61, 62]},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=1, _="admin"))
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=1, _="admin"))

            failures = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_failures(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertEqual(failures.count, 2)
            self.assertEqual(failures.items[0].message_id, 62)
            self.assertEqual(failures.items[1].message_id, 61)

            failures_page = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_failures(
                    job_id=created.job_id,
                    limit=1,
                    offset=1,
                    _="admin",
                )
            )
            self.assertEqual(failures_page.count, 2)
            self.assertEqual(len(failures_page.items), 1)
            self.assertEqual(failures_page.items[0].message_id, 61)

            forced_only = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_failures(
                    job_id=created.job_id,
                    error_code="forced_fail_message",
                    _="admin",
                )
            )
            self.assertEqual(forced_only.count, 2)

            none_code = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_failures(
                    job_id=created.job_id,
                    error_code="other_error",
                    _="admin",
                )
            )
            self.assertEqual(none_code.count, 0)
            self.assertEqual(len(none_code.items), 0)

    def test_run_once_job_fails_when_fail_ratio_exceeds_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 71, "k71", "photo", "u71", "f71", 1, 1),
                    (-1003000143874, 72, "k72", "photo", "u72", "f72", 1, 1),
                    (-1003000143874, 73, "k73", "video", "u73", "f73", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_ratio",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [71, 72], "max_fail_ratio": 0.5},
                    ),
                    _="admin",
                )
            )

            result = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=2,
                    _="admin",
                )
            )
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.failed_items, 2)
            self.assertEqual(result.processed_items, 0)
            self.assertIn("fail_ratio_exceeded", result.error)

    def test_run_once_job_fails_when_fail_streak_exceeds_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 81, "k81", "photo", "u81", "f81", 1, 1),
                    (-1003000143874, 82, "k82", "photo", "u82", "f82", 1, 1),
                    (-1003000143874, 83, "video", "video", "u83", "f83", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_streak",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [81, 82], "max_fail_streak": 2},
                    ),
                    _="admin",
                )
            )

            first = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=1,
                    _="admin",
                )
            )
            self.assertEqual(first.status, "running")

            second = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=1,
                    _="admin",
                )
            )
            self.assertEqual(second.status, "failed")
            self.assertIn("fail_streak_exceeded", second.error)

    def test_run_once_persists_failure_details_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.execute(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (-1003000143874, 91, "k91", "photo", "u91", "f91", 1, 1),
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_fail_tbl",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [91]},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM tag_governance_job_failures WHERE job_id=?",
                (created.job_id,),
            )
            count = int(cur.fetchone()[0])
            conn.close()
            self.assertEqual(count, 1)

    def test_job_events_record_lifecycle_and_failure_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 101, "k101", "photo", "u101", "f101", 1, 1),
                    (-1003000143874, 102, "k102", "photo", "u102", "f102", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_evt",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [101], "max_fail_ratio": 0.0},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.start_tag_governance_job(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )
            final = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )
            self.assertEqual(final.status, "failed")

            events = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_events(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertGreaterEqual(events.count, 2)
            types = [x.event_type for x in events.items]
            self.assertIn("job_created", types)
            self.assertIn("job_failed", types)
            self.assertIn("fail_ratio_exceeded", json.dumps([x.detail for x in events.items], ensure_ascii=False))

    def test_job_events_support_event_type_filter_and_stable_detail_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 111, "k111", "photo", "u111", "f111", 1, 1),
                    (-1003000143874, 112, "k112", "photo", "u112", "f112", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_evt_filter",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.start_tag_governance_job(
                    job_id=created.job_id,
                    batch_size=1,
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=1,
                    _="admin",
                )
            )

            progress_events = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_events(
                    job_id=created.job_id,
                    event_type="job_progress",
                    _="admin",
                )
            )
            self.assertGreaterEqual(progress_events.count, 1)
            self.assertGreaterEqual(len(progress_events.items), 1)
            for ev in progress_events.items:
                self.assertEqual(ev.event_type, "job_progress")
                for key in ["status", "processed", "failed", "total", "error", "phase", "batch_size"]:
                    self.assertIn(key, ev.detail)

    def test_job_stats_aggregates_event_types_and_error_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 121, "k121", "photo", "u121", "f121", 1, 1),
                    (-1003000143874, 122, "k122", "photo", "u122", "f122", 1, 1),
                    (-1003000143874, 123, "k123", "video", "u123", "f123", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_stats",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [121], "max_fail_ratio": 0.0},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.start_tag_governance_job(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )

            stats = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            self.assertEqual(stats.job_id, created.job_id)
            self.assertGreaterEqual(stats.event_count, 2)
            self.assertGreaterEqual(stats.failure_count, 1)
            ev = {x.key: x.count for x in stats.event_types}
            self.assertIn("job_created", ev)
            self.assertIn("job_failed", ev)
            errs = {x.key: x.count for x in stats.error_codes}
            self.assertGreaterEqual(int(errs.get("forced_fail_message", 0)), 1)

    def test_job_stats_supports_window_and_stage_distribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 131, "k131", "photo", "u131", "f131", 1, 1),
                    (-1003000143874, 132, "photo", "photo", "u132", "f132", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_stats_window",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [131], "max_fail_ratio": 0.0},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )

            # Insert an old failure detail that should be filtered by window
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO tag_governance_job_failures(job_id,chat_id,message_id,error,error_code,stage,failed_at) VALUES(?,?,?,?,?,?,?)",
                (created.job_id, -1003000143874, 999999, "old_error", "old_code", "scan_batch", 1),
            )
            conn.commit()
            conn.close()

            stats_all = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    _="admin",
                )
            )
            stage_all = {x.key: x.count for x in stats_all.stage_counts}
            self.assertGreaterEqual(int(stage_all.get("scan_batch", 0)), 2)

            stats_recent = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    window_seconds=60,
                    _="admin",
                )
            )
            stage_recent = {x.key: x.count for x in stats_recent.stage_counts}
            self.assertEqual(int(stage_recent.get("scan_batch", 0)), 1)

    def test_job_stats_supports_predefined_windows_and_top_failed_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 141, "k141", "photo", "u141", "f141", 1, 1),
                    (-1003000143874, 142, "k142", "photo", "u142", "f142", 1, 1),
                    (-1003000143874, 143, "k143", "video", "u143", "f143", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_stats_windows",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [141, 142]},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=1, _="admin"))
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=1, _="admin"))

            # Add one more failure for 141 to make it top failed message.
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO tag_governance_job_failures(job_id,chat_id,message_id,error,error_code,stage,failed_at) VALUES(?,?,?,?,?,?,?)",
                (created.job_id, -1003000143874, 141, "forced_fail_message:141", "forced_fail_message", "scan_batch", int(time.time())),
            )
            conn.commit()
            conn.close()

            stats = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    include_windows=True,
                    _="admin",
                )
            )
            buckets = {x.window_key: x.failure_count for x in stats.window_buckets}
            self.assertIn("1h", buckets)
            self.assertIn("24h", buckets)
            self.assertIn("7d", buckets)
            self.assertGreaterEqual(int(buckets["1h"]), 1)

            self.assertGreaterEqual(len(stats.top_failed_messages), 1)
            self.assertEqual(stats.top_failed_messages[0].message_id, 141)
            self.assertGreaterEqual(stats.top_failed_messages[0].count, 2)

    def test_job_stats_supports_event_and_error_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 151, "k151", "photo", "u151", "f151", 1, 1),
                    (-1003000143874, 152, "k152", "photo", "u152", "f152", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_stats_filters",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [151], "max_fail_ratio": 0.0},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(
                tag_cleanup_router.run_tag_governance_job_once(
                    job_id=created.job_id,
                    batch_size=10,
                    _="admin",
                )
            )

            stats_event = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    event_type="job_failed",
                    _="admin",
                )
            )
            self.assertGreaterEqual(stats_event.event_count, 1)
            ev_keys = [x.key for x in stats_event.event_types]
            self.assertEqual(ev_keys, ["job_failed"])

            stats_error = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_stats(
                    job_id=created.job_id,
                    error_code="forced_fail_message",
                    _="admin",
                )
            )
            self.assertGreaterEqual(stats_error.failure_count, 1)
            err_keys = [x.key for x in stats_error.error_codes]
            self.assertEqual(err_keys, ["forced_fail_message"])

            self.assertGreaterEqual(len(stats_error.stage_error_matrix), 1)
            combo = {(x.stage, x.error_code): x.count for x in stats_error.stage_error_matrix}
            self.assertGreaterEqual(int(combo.get(("scan_batch", "forced_fail_message"), 0)), 1)

    def test_job_overview_combines_job_stats_events_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 171, "k171", "photo", "u171", "f171", 1, 1),
                    (-1003000143874, 172, "k172", "photo", "u172", "f172", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_overview",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={"force_fail_message_ids": [171], "max_fail_ratio": 0.0},
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(tag_cleanup_router.start_tag_governance_job(job_id=created.job_id, batch_size=10, _="admin"))
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=10, _="admin"))

            overview = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_overview(
                    job_id=created.job_id,
                    stats_window_seconds=3600,
                    stats_include_windows=True,
                    events_limit=5,
                    failures_limit=5,
                    _="admin",
                )
            )
            self.assertEqual(overview.job.job_id, created.job_id)
            self.assertGreaterEqual(overview.stats.failure_count, 1)
            self.assertGreaterEqual(overview.events.count, 1)
            self.assertGreaterEqual(overview.failures.count, 1)

    def test_job_overview_compact_mode_applies_compact_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_overview_compact",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                        payload={},
                    ),
                    _="admin",
                )
            )

            fake_stats = tag_cleanup_router.TagGovernanceJobStatsResponse(
                job_id=created.job_id,
                window_seconds=0,
                event_count=0,
                failure_count=0,
            )
            fake_events = tag_cleanup_router.TagGovernanceJobEventsResponse(job_id=created.job_id, count=0, items=[])
            fake_failures = tag_cleanup_router.TagGovernanceJobFailuresResponse(job_id=created.job_id, count=0, items=[])

            stats_mock = AsyncMock(return_value=fake_stats)
            events_mock = AsyncMock(return_value=fake_events)
            failures_mock = AsyncMock(return_value=fake_failures)

            with (
                patch.object(tag_cleanup_router, "get_tag_governance_job_stats", stats_mock),
                patch.object(tag_cleanup_router, "get_tag_governance_job_events", events_mock),
                patch.object(tag_cleanup_router, "get_tag_governance_job_failures", failures_mock),
            ):
                overview = asyncio.run(
                    tag_cleanup_router.get_tag_governance_job_overview(
                        job_id=created.job_id,
                        compact=True,
                        stats_include_windows=True,
                        stats_top_limit=99,
                        events_limit=99,
                        failures_limit=99,
                        _="admin",
                    )
                )

            self.assertEqual(overview.job.job_id, created.job_id)
            self.assertFalse(stats_mock.await_args.kwargs["include_windows"])
            self.assertEqual(int(stats_mock.await_args.kwargs["top_limit"]), 3)
            self.assertEqual(int(events_mock.await_args.kwargs["limit"]), 10)
            self.assertEqual(int(failures_mock.await_args.kwargs["limit"]), 10)

    def test_job_events_support_since_event_id_incremental_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_messages (
                  chat_id INTEGER NOT NULL,
                  message_id INTEGER NOT NULL,
                  media_key TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  file_unique_id TEXT,
                  file_id TEXT,
                  message_date INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            cur.executemany(
                "INSERT OR REPLACE INTO media_messages(chat_id,message_id,media_key,media_type,file_unique_id,file_id,message_date,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (-1003000143874, 161, "k161", "photo", "u161", "f161", 1, 1),
                    (-1003000143874, 162, "k162", "photo", "u162", "f162", 1, 1),
                ],
            )
            conn.commit()
            conn.close()

            created = asyncio.run(
                tag_cleanup_router.create_tag_governance_job(
                    tag_cleanup_router.TagGovernanceJobCreateRequest(
                        session_id="sess_events_since",
                        chat_id=-1003000143874,
                        job_type="backfill_entity_tags",
                    ),
                    _="admin",
                )
            )
            _ = asyncio.run(tag_cleanup_router.start_tag_governance_job(job_id=created.job_id, batch_size=1, _="admin"))
            _ = asyncio.run(tag_cleanup_router.run_tag_governance_job_once(job_id=created.job_id, batch_size=1, _="admin"))

            all_events = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_events(
                    job_id=created.job_id,
                    limit=100,
                    _="admin",
                )
            )
            self.assertGreaterEqual(all_events.count, 2)
            ids_desc = [x.event_id for x in all_events.items]
            self.assertGreaterEqual(len(ids_desc), 2)
            since = min(ids_desc)

            inc = asyncio.run(
                tag_cleanup_router.get_tag_governance_job_events(
                    job_id=created.job_id,
                    since_event_id=since,
                    limit=100,
                    _="admin",
                )
            )
            self.assertGreaterEqual(inc.count, 1)
            self.assertTrue(all(x.event_id > since for x in inc.items))
            # The API starts a background thread; finish it before removing its DB.
            with tag_cleanup_router._TAG_GOV_JOB_THREADS_LOCK:
                worker = tag_cleanup_router._TAG_GOV_JOB_THREADS.get(created.job_id)
            if worker is not None:
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_preview_apply_export_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[
                            {"tag": "AI绘图", "count": 3, "samples": ["mj"], "aliases": ["AI作图"]},
                            {"tag": "AI作图", "count": 5, "samples": ["sd"], "aliases": []},
                        ],
                    ),
                    _="admin",
                )
            )
            self.assertEqual(preview.status, "preview_ready")
            self.assertGreater(preview.summary.total_suggestions, 0)

            first = preview.items[0]
            apply_resp = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="accept",
                                final_action=first.suggested_action,
                                final_target_tag=first.suggested_target_tag,
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(apply_resp.success)

            export_resp = asyncio.run(
                tag_cleanup_router.export_cleanup(
                    tag_cleanup_router.TagCleanupExportRequest(
                        session_id=preview.session_id,
                        format="json",
                        export_type="final_mapping",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(export_resp.success)
            self.assertEqual(export_resp.format, "json")


    def test_get_cleanup_session_after_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[
                            {"tag": "A", "aliases": ["B"]},
                            {"tag": "C", "aliases": []},
                        ],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]
            asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="accept",
                                final_action=first.suggested_action,
                                final_target_tag=first.suggested_target_tag,
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )

            session = asyncio.run(
                tag_cleanup_router.get_cleanup_session(
                    session_id=preview.session_id,
                    _="admin",
                )
            )
            self.assertEqual(session.session_id, preview.session_id)
            self.assertEqual(session.status, "dry_run_ready")
            self.assertEqual(session.summary.accepted, 1)
            self.assertGreaterEqual(session.summary.pending, 0)


    def test_dry_run_summary_and_export_fields_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[
                            {"tag": "AI绘图", "aliases": ["AI作图"]},
                            {"tag": "old_tag", "aliases": []},
                        ],
                    ),
                    _="admin",
                )
            )
            decisions = []
            for item in preview.items:
                if item.suggested_action in {"rename", "deprecate"}:
                    decisions.append(
                        tag_cleanup_router.TagCleanupDecision(
                            item_id=item.item_id,
                            decision="accept",
                            final_action=item.suggested_action,
                            final_target_tag=item.suggested_target_tag,
                        )
                    )

            apply_resp = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=decisions,
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )

            self.assertEqual(apply_resp.status, "dry_run_ready")
            self.assertGreaterEqual(apply_resp.summary.accepted, 1)
            self.assertEqual(
                apply_resp.summary.accepted + apply_resp.summary.rejected,
                len(decisions),
            )

            export_resp = asyncio.run(
                tag_cleanup_router.export_cleanup(
                    tag_cleanup_router.TagCleanupExportRequest(
                        session_id=preview.session_id,
                        format="json",
                        export_type="final_mapping",
                    ),
                    _="admin",
                )
            )

            self.assertTrue(export_resp.success)
            self.assertTrue(export_resp.filename.endswith('.json'))
            self.assertGreaterEqual(len(export_resp.content), 1)
            row = export_resp.content[0]
            self.assertIn('source_tag', row)
            self.assertIn('final_action', row)
            self.assertIn('final_target_tag', row)


    def test_edit_accept_updates_final_target_in_session_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "AI绘图", "aliases": ["AI作图"]}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="ai图片",
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )

            session = asyncio.run(tag_cleanup_router.get_cleanup_session(session_id=preview.session_id, _="admin"))
            self.assertEqual(session.summary.accepted, 1)
            self.assertEqual(session.items[0].final_target_tag, "ai图片")

            exported = asyncio.run(
                tag_cleanup_router.export_cleanup(
                    tag_cleanup_router.TagCleanupExportRequest(
                        session_id=preview.session_id,
                        format="json",
                        export_type="final_mapping",
                    ),
                    _="admin",
                )
            )
            self.assertEqual(exported.content[0]["final_target_tag"], "ai图片")

    def test_csv_export_stable_field_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "AI绘图", "aliases": ["AI作图"]}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]
            asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="accept",
                                final_action=first.suggested_action,
                                final_target_tag=first.suggested_target_tag,
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )

            exported = asyncio.run(
                tag_cleanup_router.export_cleanup(
                    tag_cleanup_router.TagCleanupExportRequest(
                        session_id=preview.session_id,
                        format="csv",
                        export_type="final_mapping",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(exported.filename.endswith('.csv'))
            self.assertGreaterEqual(len(exported.content), 1)
            self.assertEqual(
                list(exported.content[0].keys()),
                ["source_tag", "final_action", "final_target_tag", "final_category"],
            )


    def test_write_mode_requires_confirm_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "AI绘图", "aliases": ["AI作图"]}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            with self.assertRaises(Exception):
                asyncio.run(
                    tag_cleanup_router.apply_cleanup(
                        tag_cleanup_router.TagCleanupApplyRequest(
                            session_id=preview.session_id,
                            decisions=[
                                tag_cleanup_router.TagCleanupDecision(
                                    item_id=first.item_id,
                                    decision="accept",
                                    final_action=first.suggested_action,
                                    final_target_tag=first.suggested_target_tag,
                                )
                            ],
                            apply_mode="write",
                        ),
                        _="admin",
                    )
                )

            write_ok = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="accept",
                                final_action=first.suggested_action,
                                final_target_tag=first.suggested_target_tag,
                            )
                        ],
                        apply_mode="write",
                        confirm_token="APPLY",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(write_ok.success)
            self.assertEqual(write_ok.status, "applied")


    def test_preview_includes_category_and_rule_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[
                            {"tag": "MILF", "aliases": []},
                            {"tag": "Blowjob", "aliases": []},
                            {"tag": "NTR", "aliases": []},
                        ],
                    ),
                    _="admin",
                )
            )

            self.assertGreater(preview.summary.total_suggestions, 0)
            first = preview.items[0]
            self.assertTrue(hasattr(first, 'normalized_tag'))
            self.assertTrue(hasattr(first, 'category_l1'))
            self.assertTrue(hasattr(first, 'category_l2'))
            self.assertTrue(hasattr(first, 'rule_source'))
            self.assertIn(first.category_l1, ["演员/角色特征", "性行为/玩法", "剧情/主题", "JAV特有子类"])


    def test_apply_and_export_include_new_rename_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "foo_newtag", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            applied = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="accept",
                                final_action="rename",
                                final_target_tag="人妻",
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )

            self.assertTrue(hasattr(applied, 'new_rename_rules'))
            self.assertGreaterEqual(len(applied.new_rename_rules), 1)

            exported = asyncio.run(
                tag_cleanup_router.export_cleanup(
                    tag_cleanup_router.TagCleanupExportRequest(
                        session_id=preview.session_id,
                        format="json",
                        export_type="final_mapping",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(hasattr(exported, 'new_rename_rules'))
            self.assertGreaterEqual(len(exported.new_rename_rules), 1)

    @patch("app.services.tag_cleanup._RULES_CACHE", {"milf": "人妻", "熟女": "人妻"})
    def test_conflicting_rename_rules_not_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "milf", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            applied = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="老师",
                            )
                        ],
                        apply_mode="dry_run",
                    ),
                    _="admin",
                )
            )
            self.assertEqual(len(applied.new_rename_rules), 0)


    def test_write_mode_persists_new_rules_to_global_alias_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            (root / "data" / "tag_aliases").mkdir(parents=True, exist_ok=True)
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "foo_write_case", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            write_ok = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="foo_write_target",
                            )
                        ],
                        apply_mode="write",
                        confirm_token="APPLY",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(write_ok.success)

            alias_path = root / "data" / "tag_aliases" / "global.txt"
            self.assertTrue(alias_path.exists())
            content = alias_path.read_text(encoding='utf-8')
            self.assertIn("#foo_write_case=#foo_write_target", content)



    def test_write_mode_preserves_existing_alias_file_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            alias_dir = root / "data" / "tag_aliases"
            alias_dir.mkdir(parents=True, exist_ok=True)
            alias_path = alias_dir / "global.txt"
            alias_path.write_text("// keep comment\n#CamelCase=#TargetOld\n", encoding="utf-8")
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            preview = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "foo_write_case_2", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            first = preview.items[0]

            write_ok = asyncio.run(
                tag_cleanup_router.apply_cleanup(
                    tag_cleanup_router.TagCleanupApplyRequest(
                        session_id=preview.session_id,
                        decisions=[
                            tag_cleanup_router.TagCleanupDecision(
                                item_id=first.item_id,
                                decision="edit_accept",
                                final_action="rename",
                                final_target_tag="foo_write_target_2",
                            )
                        ],
                        apply_mode="write",
                        confirm_token="APPLY",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(write_ok.success)

            content = alias_path.read_text(encoding='utf-8')
            self.assertIn("// keep comment", content)
            self.assertIn("#CamelCase=#TargetOld", content)
            self.assertIn("#foo_write_case_2=#foo_write_target_2", content)



    def test_list_cleanup_sessions_returns_recent_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            tag_cleanup_router.set_config_manager(manager)

            first = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "first_tag", "aliases": []}],
                    ),
                    _="admin",
                )
            )
            second = asyncio.run(
                tag_cleanup_router.preview_cleanup(
                    tag_cleanup_router.TagCleanupPreviewRequest(
                        source_type="manual_input",
                        tags=[{"tag": "second_tag", "aliases": []}],
                    ),
                    _="admin",
                )
            )

            listed = asyncio.run(tag_cleanup_router.list_cleanup_sessions(limit=10, _="admin"))
            self.assertGreaterEqual(listed.count, 2)
            self.assertEqual(listed.items[0].session_id, second.session_id)
            ids = [item.session_id for item in listed.items]
            self.assertIn(first.session_id, ids)
            self.assertIn(second.session_id, ids)



if __name__ == "__main__":
    unittest.main()
