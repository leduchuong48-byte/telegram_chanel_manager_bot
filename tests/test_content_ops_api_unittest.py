from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.core.config_manager import ConfigManager
from app.routers import content_ops as content_ops_router


class ContentOpsApiTest(unittest.TestCase):
    def test_blacklist_add_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            added = asyncio.run(
                content_ops_router.add_blacklist_keyword(
                    content_ops_router.BlacklistAddRequest(keyword="博彩"),
                    _="admin",
                )
            )
            self.assertTrue(added.success)

            listed = asyncio.run(content_ops_router.list_blacklist_keywords(_="admin"))
            self.assertGreaterEqual(listed.count, 1)
            values = [item.keyword for item in listed.items]
            self.assertIn("博彩", values)

    def test_ad_screen_rule_hit_and_ai_analyze(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            asyncio.run(
                content_ops_router.add_blacklist_keyword(
                    content_ops_router.BlacklistAddRequest(keyword="博彩"),
                    _="admin",
                )
            )

            screened = asyncio.run(
                content_ops_router.ad_screen(
                    content_ops_router.AdScreenRequest(
                        messages=[
                            content_ops_router.AdMessageInput(message_id="m1", text="正规内容"),
                            content_ops_router.AdMessageInput(message_id="m2", text="博彩送彩金，联系vx123"),
                        ]
                    ),
                    _="admin",
                )
            )
            self.assertEqual(screened.summary.total, 2)
            self.assertGreaterEqual(screened.summary.rule_hit, 1)

            analyzed = asyncio.run(
                content_ops_router.ad_analyze(
                    content_ops_router.AdAnalyzeRequest(items=screened.items),
                    _="admin",
                )
            )
            self.assertEqual(analyzed.summary.total, 2)
            self.assertGreaterEqual(analyzed.summary.block, 1)


    def test_ad_screen_hits_channel_list_join_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            sample = (
                "多个神秘邪恶的频道👇特殊的频道，小朋友禁止观看\n"
                "😭 频道 2：点此加入\n"
                "♨️ 频道 3：点此加入\n"
                "🍭 频道 4：点此加入"
            )
            screened = asyncio.run(
                content_ops_router.ad_screen(
                    content_ops_router.AdScreenRequest(
                        messages=[content_ops_router.AdMessageInput(message_id="m3", text=sample)]
                    ),
                    _="admin",
                )
            )
            self.assertEqual(screened.summary.total, 1)
            self.assertEqual(screened.summary.rule_hit, 1)
            reasons = screened.items[0].rule_reasons
            self.assertIn("channel_list_pattern", reasons)
            self.assertIn("repeated_join_cta", reasons)

    def test_ad_screen_hits_adult_channel_matrix_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            sample = (
                "成人大学频道 感谢支持\n\n"
                "成人大学（福利版）\n\n"
                "成人大学（求片版）\n\n"
                "成人大学共创版\n\n"
                "动漫里番频道"
            )
            screened = asyncio.run(
                content_ops_router.ad_screen(
                    content_ops_router.AdScreenRequest(
                        messages=[content_ops_router.AdMessageInput(message_id="adult_matrix_1", text=sample)]
                    ),
                    _="admin",
                )
            )
            self.assertEqual(screened.summary.total, 1)
            self.assertEqual(screened.summary.rule_hit, 1)
            reasons = screened.items[0].rule_reasons
            self.assertTrue("adult_channel_matrix" in reasons or "adult_variant_lure" in reasons)

    def test_ad_screen_does_not_hit_generic_channel_intro(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            sample = "本频道分享编程学习资料与每周技术周报，欢迎交流。"
            screened = asyncio.run(
                content_ops_router.ad_screen(
                    content_ops_router.AdScreenRequest(
                        messages=[content_ops_router.AdMessageInput(message_id="safe_intro_1", text=sample)]
                    ),
                    _="admin",
                )
            )
            self.assertEqual(screened.summary.total, 1)
            self.assertEqual(screened.summary.rule_hit, 0)


    def test_ad_analyze_prefers_provider_second_pass_when_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            item = content_ops_router.AdScreenItem(
                message_id="m_provider",
                text="边缘内容，待模型判定",
                chat_id="-10012345",
                has_media=False,
                rule_hit=False,
                rule_reasons=[],
                state="needs_ai",
                suggested_action="needs_ai",
                confidence=0.4,
            )

            with patch.object(
                content_ops_router,
                '_try_provider_second_pass',
                return_value={
                    'state': 'review',
                    'suggested_action': 'review',
                    'confidence': 0.88,
                    'ai_reason': 'provider_second_pass',
                },
            ) as mocked:
                analyzed = asyncio.run(
                    content_ops_router.ad_analyze(
                        content_ops_router.AdAnalyzeRequest(items=[item]),
                        _="admin",
                    )
                )

            self.assertEqual(analyzed.summary.review, 1)
            self.assertEqual(analyzed.items[0].suggested_action, "review")
            self.assertEqual(analyzed.items[0].ai_reason, "provider_second_pass")
            self.assertEqual(mocked.call_count, 1)

    def test_blacklist_add_with_source_and_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            added = asyncio.run(
                content_ops_router.add_blacklist_keyword(
                    content_ops_router.BlacklistAddRequest(keyword="兼职", source="ai_suggested", note="from ad pipeline"),
                    _="admin",
                )
            )
            self.assertTrue(added.success)

            listed = asyncio.run(content_ops_router.list_blacklist_keywords(_="admin"))
            row = next((x for x in listed.items if x.keyword == "兼职"), None)
            self.assertIsNotNone(row)
            self.assertEqual(row.source, "ai_suggested")
            self.assertEqual(row.note, "from ad pipeline")

    def test_blacklist_import_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            imported = asyncio.run(
                content_ops_router.import_blacklist_keywords(
                    content_ops_router.BlacklistImportRequest(
                        entries=[
                            content_ops_router.BlacklistAddRequest(keyword="推广", source="manual", note="seed"),
                            content_ops_router.BlacklistAddRequest(keyword="返利", source="ai_suggested", note="model"),
                        ],
                        replace=True,
                    ),
                    _="admin",
                )
            )
            self.assertTrue(imported.success)

            exported = asyncio.run(content_ops_router.export_blacklist_keywords(_="admin"))
            self.assertGreaterEqual(exported.count, 2)
            rows = {item.keyword: item for item in exported.items}
            self.assertIn("推广", rows)
            self.assertEqual(rows["返利"].source, "ai_suggested")

    def test_ad_decision_create_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            created = asyncio.run(
                content_ops_router.create_ad_decision(
                    content_ops_router.AdDecisionCreateRequest(
                        message_id="m1",
                        text="博彩送彩金",
                        action="block",
                        state="blocked",
                        reason="manual confirm",
                    ),
                    _="admin",
                )
            )
            self.assertTrue(created.success)

            listed = asyncio.run(content_ops_router.list_ad_decisions(limit=20, _="admin"))
            self.assertGreaterEqual(listed.count, 1)
            self.assertEqual(listed.items[0].message_id, "m1")
            self.assertEqual(listed.items[0].action, "block")

    def test_ad_decision_list_filters_action_and_since(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            asyncio.run(
                content_ops_router.create_ad_decision(
                    content_ops_router.AdDecisionCreateRequest(
                        message_id="m_block",
                        text="ad text",
                        action="block",
                        state="blocked",
                        reason="r1",
                    ),
                    _="admin",
                )
            )
            asyncio.run(
                content_ops_router.create_ad_decision(
                    content_ops_router.AdDecisionCreateRequest(
                        message_id="m_review",
                        text="ad text",
                        action="review",
                        state="review",
                        reason="r2",
                    ),
                    _="admin",
                )
            )

            only_block = asyncio.run(content_ops_router.list_ad_decisions(limit=20, action="block", _="admin"))
            self.assertGreaterEqual(only_block.count, 1)
            self.assertTrue(all(item.action == "block" for item in only_block.items))

            none_future = asyncio.run(content_ops_router.list_ad_decisions(limit=20, since_ts=4102444800, _="admin"))
            self.assertEqual(none_future.count, 0)

    def test_blacklist_import_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            asyncio.run(
                content_ops_router.add_blacklist_keyword(
                    content_ops_router.BlacklistAddRequest(keyword="推广", source="manual", note="old"),
                    _="admin",
                )
            )

            preview = asyncio.run(
                content_ops_router.preview_blacklist_import(
                    content_ops_router.BlacklistImportRequest(
                        entries=[
                            content_ops_router.BlacklistAddRequest(keyword="推广", source="ai_suggested", note="new"),
                            content_ops_router.BlacklistAddRequest(keyword="返利", source="manual", note="add"),
                        ],
                        replace=False,
                    ),
                    _="admin",
                )
            )
            self.assertEqual(preview.to_add, 1)
            self.assertEqual(preview.to_update, 1)
            self.assertGreaterEqual(preview.total_after_import, 2)

    def test_rule_candidate_generated_and_can_be_approved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_chats (
                  chat_id INTEGER PRIMARY KEY,
                  title TEXT NOT NULL,
                  username TEXT,
                  chat_type TEXT,
                  source TEXT,
                  bot_status TEXT,
                  bot_can_manage INTEGER NOT NULL DEFAULT 0,
                  updated_at INTEGER,
                  first_seen_at INTEGER,
                  verified_at INTEGER,
                  verified_by TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO managed_chats(chat_id,title,bot_can_manage) VALUES(?,?,?)",
                (-10012345, '测试群', 1),
            )
            conn.commit()
            conn.close()

            sample_msgs = [
                content_ops_router.AdMessageInput(
                    message_id="102",
                    text="/bind@RewardzfBot https://t.me/GuyBuok #导流",
                    chat_id="-10012345",
                    has_media=False,
                ),
            ]

            with patch.object(content_ops_router, '_is_async_scan_mode', return_value=False):
                with patch.object(content_ops_router.tools_router, '_send_command', new=AsyncMock(return_value=1)):
                    with patch.object(content_ops_router, '_fetch_recent_messages', new=AsyncMock(return_value=sample_msgs)):
                        with patch.object(content_ops_router, '_apply_result_action', new=AsyncMock(return_value=("blocked", "已执行拦截"))):
                            started = asyncio.run(
                                content_ops_router.start_scan_job(
                                    content_ops_router.ScanJobStartRequest(group_id="-10012345", scan_range="latest_20"),
                                    _="admin",
                                )
                            )
                            acted = asyncio.run(
                            content_ops_router.apply_result_action(
                                content_ops_router.ScanResultActionRequest(
                                    job_id=started.job_id,
                                    item_id=started.items[0].item_id,
                                    action="block",
                                    reason="test candidate",
                                ),
                                _="admin",
                            )
                        )
                        self.assertTrue(acted.success)

            candidates = asyncio.run(content_ops_router.list_rule_candidates(limit=20, _="admin"))
            self.assertGreaterEqual(candidates.count, 1)
            cid = candidates.items[0].candidate_id
            approved = asyncio.run(content_ops_router.approve_rule_candidate(candidate_id=cid, _="admin"))
            self.assertTrue(approved.success)
            self.assertEqual(approved.message, "候选规则已批准并写入屏蔽词")

            listed_blacklist = asyncio.run(content_ops_router.list_blacklist_keywords(_="admin"))
            values = [x.keyword for x in listed_blacklist.items]
            self.assertTrue(any(v in values for v in ["@RewardzfBot", "https://t.me/GuyBuok", "/bind@RewardzfBot", "#导流"]))

    def test_approve_rule_candidate_returns_already_exists_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"database": {"path": str(root / 'bot.db')}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            asyncio.run(
                content_ops_router.add_blacklist_keyword(
                    content_ops_router.BlacklistAddRequest(keyword="@RewardzfBot", source="manual", note="seed"),
                    _="admin",
                )
            )

            candidate_path = root / "data" / "content_ops" / "rule_candidates.jsonl"
            candidate_path.parent.mkdir(parents=True, exist_ok=True)
            candidate_path.write_text(
                json.dumps(
                    {
                        "candidate_id": "cand_exists",
                        "created_at": 123,
                        "status": "pending",
                        "candidate_type": "mention",
                        "value": "@RewardzfBot",
                        "source_decision_id": "dec_1",
                        "message_id": "m1",
                        "chat_id": "-10012345",
                        "note": "existing",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            approved = asyncio.run(content_ops_router.approve_rule_candidate(candidate_id="cand_exists", _="admin"))
            self.assertTrue(approved.success)
            self.assertEqual(approved.message, "候选规则已批准，屏蔽词已存在")

    def test_false_positive_result_action_generates_feedback_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_chats (
                  chat_id INTEGER PRIMARY KEY,
                  title TEXT NOT NULL,
                  username TEXT,
                  chat_type TEXT,
                  source TEXT,
                  bot_status TEXT,
                  bot_can_manage INTEGER NOT NULL DEFAULT 0,
                  updated_at INTEGER,
                  first_seen_at INTEGER,
                  verified_at INTEGER,
                  verified_by TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO managed_chats(chat_id,title,bot_can_manage) VALUES(?,?,?)",
                (-10012345, '测试群', 1),
            )
            conn.commit()
            conn.close()

            sample_msgs = [
                content_ops_router.AdMessageInput(
                    message_id="901",
                    text="成人大学频道 感谢支持 成人大学（福利版） 动漫里番频道",
                    chat_id="-10012345",
                    has_media=False,
                ),
            ]

            with patch.object(content_ops_router, '_is_async_scan_mode', return_value=False):
                with patch.object(content_ops_router.tools_router, '_send_command', new=AsyncMock(return_value=1)):
                    with patch.object(content_ops_router, '_fetch_recent_messages', new=AsyncMock(return_value=sample_msgs)):
                        with patch.object(content_ops_router, '_apply_result_action', new=AsyncMock(return_value=("review", "已加入人工复核"))):
                            started = asyncio.run(
                                content_ops_router.start_scan_job(
                                    content_ops_router.ScanJobStartRequest(group_id="-10012345", scan_range="latest_20"),
                                    _="admin",
                                )
                            )
                            acted = asyncio.run(
                                content_ops_router.apply_result_action(
                                    content_ops_router.ScanResultActionRequest(
                                        job_id=started.job_id,
                                        item_id=started.items[0].item_id,
                                        action="false_positive",
                                        reason="false_positive_feedback",
                                    ),
                                    _="admin",
                                )
                            )

            self.assertTrue(acted.success)
            self.assertEqual(acted.action, "false_positive")
            self.assertEqual(acted.status, "review")

            jobs = content_ops_router._load_scan_jobs()
            row = jobs.get(started.job_id) or {}
            raw_items = row.get('items')
            items = list(raw_items) if isinstance(raw_items, list) else []
            self.assertGreaterEqual(len(items), 1)
            self.assertEqual(str(items[0].get('suggested_action') or ''), 'review')

            candidates = asyncio.run(content_ops_router.list_rule_candidates(limit=50, _="admin"))
            matched = [x for x in candidates.items if x.candidate_type == "false_positive_text"]
            self.assertGreaterEqual(len(matched), 1)
            self.assertIn("成人大学频道", matched[0].value)

    def test_scan_range_supports_full_accessible(self) -> None:
        self.assertEqual(content_ops_router._scan_range_to_limit('latest_300'), 300)
        self.assertEqual(content_ops_router._scan_range_to_limit('full_accessible'), 3000)
        self.assertEqual(content_ops_router._scan_range_to_limit('all'), 3000)

    def test_start_scan_job_full_accessible_runs_async_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_chats (
                  chat_id INTEGER PRIMARY KEY,
                  title TEXT NOT NULL,
                  username TEXT,
                  chat_type TEXT,
                  source TEXT,
                  bot_status TEXT,
                  bot_can_manage INTEGER NOT NULL DEFAULT 0,
                  updated_at INTEGER,
                  first_seen_at INTEGER,
                  verified_at INTEGER,
                  verified_by TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO managed_chats(chat_id,title,bot_can_manage) VALUES(?,?,?)",
                (-10012345, '测试群', 1),
            )
            conn.commit()
            conn.close()

            with patch.object(content_ops_router.tools_router, '_send_command', new=AsyncMock(return_value=1)):
                with patch.object(content_ops_router, '_spawn_scan_job_thread') as spawn_mock:
                    started = asyncio.run(
                        content_ops_router.start_scan_job(
                            content_ops_router.ScanJobStartRequest(group_id='-10012345', scan_range='full_accessible'),
                            _='admin',
                        )
                    )

            self.assertEqual(started.stage, 'running')
            self.assertEqual(started.scan_range, 'full_accessible')
            self.assertEqual(started.pending_human_review_count, 0)
            self.assertEqual(started.progress_percent, 0)
            self.assertEqual(len(started.items), 0)
            self.assertEqual(spawn_mock.call_count, 1)

    def test_cancel_running_scan_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_chats (
                  chat_id INTEGER PRIMARY KEY,
                  title TEXT NOT NULL,
                  username TEXT,
                  chat_type TEXT,
                  source TEXT,
                  bot_status TEXT,
                  bot_can_manage INTEGER NOT NULL DEFAULT 0,
                  updated_at INTEGER,
                  first_seen_at INTEGER,
                  verified_at INTEGER,
                  verified_by TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO managed_chats(chat_id,title,bot_can_manage) VALUES(?,?,?)",
                (-10012345, '测试群', 1),
            )
            conn.commit()
            conn.close()

            with patch.object(content_ops_router, '_spawn_scan_job_thread'):
                started = asyncio.run(
                    content_ops_router.start_scan_job(
                        content_ops_router.ScanJobStartRequest(group_id='-10012345', scan_range='full_accessible'),
                        _='admin',
                    )
                )

            resp = asyncio.run(content_ops_router.cancel_scan_job(started.job_id, _='admin'))
            self.assertTrue(resp.success)
            jobs = content_ops_router._load_scan_jobs()
            self.assertTrue(bool(jobs.get(started.job_id, {}).get('cancel_requested')))

    def test_load_scan_jobs_trims_history_and_old_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            jobs_path = root / "data" / "content_ops" / "scan_jobs.json"
            jobs_path.parent.mkdir(parents=True, exist_ok=True)

            rows = {}
            for i in range(8):
                created_at = 1000 + i
                rows[f"scan_{i}"] = {
                    "job_id": f"scan_{i}",
                    "group_id": "-10012345",
                    "scan_range": "latest_20",
                    "stage": "completed",
                    "phase": "completed",
                    "model": "global-default",
                    "model_mode": "shared",
                    "auto_processed_summary": {"block": 0, "allow": 0, "total_auto_processed": 0},
                    "pending_human_review_count": 0,
                    "scanned_count": 1,
                    "progress_percent": 100,
                    "eta_seconds": 0,
                    "error": "",
                    "created_at": created_at,
                    "updated_at": created_at,
                    "items": [{"item_id": str(i), "chat_id": "-10012345", "text": "x", "rule_hit": False, "rule_reasons": [], "suggested_action": "allow", "confidence": 0.9, "ai_reason": "", "state": "done"}],
                }
            jobs_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

            with patch.object(content_ops_router, '_SCAN_JOBS_KEEP_TOTAL', 5):
                with patch.object(content_ops_router, '_SCAN_JOBS_KEEP_WITH_ITEMS', 2):
                    loaded = content_ops_router._load_scan_jobs()

            self.assertEqual(len(loaded), 5)
            ordered = sorted(loaded.items(), key=lambda kv: int(kv[1].get('created_at') or 0), reverse=True)
            self.assertEqual([jid for jid, _ in ordered], ["scan_7", "scan_6", "scan_5", "scan_4", "scan_3"])
            self.assertEqual(len(ordered[0][1].get('items') or []), 1)
            self.assertEqual(len(ordered[1][1].get('items') or []), 1)
            self.assertEqual(len(ordered[2][1].get('items') or []), 0)
            self.assertEqual(len(ordered[3][1].get('items') or []), 0)
            self.assertEqual(len(ordered[4][1].get('items') or []), 0)

    def test_load_scan_jobs_marks_stale_running_job_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            jobs_path = root / "data" / "content_ops" / "scan_jobs.json"
            jobs_path.parent.mkdir(parents=True, exist_ok=True)
            jobs_path.write_text(
                json.dumps(
                    {
                        "scan_stale": {
                            "job_id": "scan_stale",
                            "group_id": "-10012345",
                            "scan_range": "latest_50",
                            "stage": "running",
                            "phase": "running",
                            "created_at": 1,
                            "updated_at": 1,
                            "items": [],
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            with patch.object(content_ops_router.time, 'time', return_value=2000):
                loaded = content_ops_router._load_scan_jobs()

            row = loaded["scan_stale"]
            self.assertEqual(row.get("stage"), "failed")
            self.assertEqual(row.get("phase"), "failed")
            self.assertEqual(row.get("error"), "scan_worker_stale_timeout")
            self.assertEqual(int(row.get("eta_seconds", -1)), 0)
            self.assertEqual(int(row.get("updated_at") or 0), 2000)

    def test_scan_targets_and_start_job_and_row_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "config.json"
            db_path = root / "bot.db"
            config_path.write_text(json.dumps({"database": {"path": str(db_path)}, "bot": {}}), encoding="utf-8")
            manager = ConfigManager(config_path)
            content_ops_router.set_config_manager(manager)

            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_chats (
                  chat_id INTEGER PRIMARY KEY,
                  title TEXT NOT NULL,
                  username TEXT,
                  chat_type TEXT,
                  source TEXT,
                  bot_status TEXT,
                  bot_can_manage INTEGER NOT NULL DEFAULT 0,
                  updated_at INTEGER,
                  first_seen_at INTEGER,
                  verified_at INTEGER,
                  verified_by TEXT
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO managed_chats(chat_id,title,bot_can_manage) VALUES(?,?,?)",
                (-10012345, '测试群', 1),
            )
            conn.commit()
            conn.close()

            targets = asyncio.run(content_ops_router.list_scan_targets(_="admin"))
            self.assertTrue(targets.success)
            self.assertEqual(targets.count, 1)
            self.assertEqual(targets.targets[0].token, "-10012345")

            sample_msgs = [
                content_ops_router.AdMessageInput(message_id="101", text="正规内容", chat_id="-10012345"),
                content_ops_router.AdMessageInput(message_id="102", text="推广送彩金 联系vx123", chat_id="-10012345"),
            ]

            with patch.object(content_ops_router, '_is_async_scan_mode', return_value=False):
                with patch.object(content_ops_router.tools_router, '_send_command', new=AsyncMock(return_value=1)):
                    with patch.object(content_ops_router, '_fetch_recent_messages', new=AsyncMock(return_value=sample_msgs)):
                        with patch.object(content_ops_router, '_apply_result_action', new=AsyncMock(return_value=("blocked", "已执行拦截"))):
                            started = asyncio.run(
                                content_ops_router.start_scan_job(
                                    content_ops_router.ScanJobStartRequest(group_id="-10012345", scan_range="latest_20"),
                                    _="admin",
                                )
                            )
                            self.assertTrue(started.success)
                            self.assertEqual(started.group_id, "-10012345")
                            self.assertEqual(started.model_mode, "shared")
                            self.assertGreaterEqual(len(started.items), 1)

                            acted = asyncio.run(
                            content_ops_router.apply_result_action(
                                content_ops_router.ScanResultActionRequest(
                                    job_id=started.job_id,
                                    item_id=started.items[0].item_id,
                                    action="block",
                                ),
                                _="admin",
                            )
                        )
                        self.assertTrue(acted.success)
                        self.assertEqual(acted.action, "block")
                        self.assertEqual(acted.status, "blocked")


if __name__ == "__main__":
    unittest.main()
