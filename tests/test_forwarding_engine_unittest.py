from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot import telegram_bot
import web_app
from app import main as app_main
from app.routers import forwarding as forwarding_router


def _load_forwarding_module():
    try:
        return importlib.import_module("tg_media_dedupe_bot.forwarding")
    except ModuleNotFoundError as exc:
        raise AssertionError("forwarding engine module is missing") from exc


class _FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def copy_message(self, **kwargs):
        self.calls.append(("copy_message", kwargs))
        return SimpleNamespace(message_id=9001)

    async def forward_message(self, **kwargs):
        self.calls.append(("forward_message", kwargs))
        return SimpleNamespace(message_id=9002)

    async def copy_messages(self, **kwargs):
        self.calls.append(("copy_messages", kwargs))
        return [SimpleNamespace(message_id=9101), SimpleNamespace(message_id=9102)]

    async def forward_messages(self, **kwargs):
        self.calls.append(("forward_messages", kwargs))
        return [SimpleNamespace(message_id=9201), SimpleNamespace(message_id=9202)]


class _FakeTelethonClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object, object]] = []

    async def forward_messages(self, entity, messages, from_peer=None):
        self.calls.append(("forward_messages", entity, list(messages), from_peer))
        return [SimpleNamespace(id=9301), SimpleNamespace(id=9302)]

    async def send_message(self, entity, message, **kwargs):
        self.calls.append(("send_message", entity, message, kwargs))
        return SimpleNamespace(id=9401)

    async def send_file(self, entity, file, **kwargs):
        self.calls.append(("send_file", entity, file, kwargs))
        return SimpleNamespace(id=9501)


class _PartialCopyClient(_FakeTelethonClient):
    async def send_message(self, entity, message, **kwargs):
        self.calls.append(("send_message", entity, message, kwargs))
        if len(self.calls) == 2:
            raise OSError("response lost")
        return SimpleNamespace(id=9400 + len(self.calls))


class _AmbiguousBot(_FakeBot):
    async def copy_message(self, **kwargs):
        self.calls.append(("copy_message", kwargs))
        raise OSError("response lost")


def _message(message_id: int, *, group_id: str | None = None, video: bool = False):
    return SimpleNamespace(
        message_id=message_id,
        media_group_id=group_id,
        chat=SimpleNamespace(id=-1001),
        video=SimpleNamespace() if video else None,
        animation=None,
        video_note=None,
    )


def _telethon_message(message_id: int, *, grouped_id: int | None = None):
    return SimpleNamespace(
        id=message_id,
        message=f"message-{message_id}",
        grouped_id=grouped_id,
        media=None,
        video=None,
        gif=None,
        video_note=None,
        entities=None,
    )


class ForwardingRulesTest(unittest.TestCase):
    def test_parse_rules_normalizes_options_and_modes(self) -> None:
        forwarding = _load_forwarding_module()
        rules = forwarding.parse_forwarding_rules(
            [
                {
                    "source_id": -1001,
                    "target_id": -2001,
                    "type": "bot_mode",
                    "options": {"copy": True, "filter_video": True},
                },
                {"source_id": -1002, "target_id": -2002, "type": "invalid"},
            ]
        )

        self.assertEqual(len(rules), 1)
        self.assertTrue(rules[0].copy)
        self.assertTrue(rules[0].filter_video)
        self.assertEqual(rules[0].rule_id, "bot_mode:-1001:-2001")

    def test_runtime_rule_reload_and_bot_wiring_are_present(self) -> None:
        telegram_bot.apply_forwarding_rules(
            [{"source_id": -1001, "target_id": -2001, "type": "bot_mode", "options": {"copy": True}}]
        )
        rules = telegram_bot.get_forwarding_rules()
        self.assertEqual([rule.rule_id for rule in rules], ["bot_mode:-1001:-2001"])

        run_bot_source = inspect.getsource(telegram_bot.run_bot)
        self.assertIn("BotForwardingEngine", run_bot_source)
        self.assertIn("group=1", run_bot_source)
        self.assertIn("forwarding_engine.shutdown", run_bot_source)

        reload_source = inspect.getsource(web_app.reload_services)
        self.assertIn("apply_forwarding_rules", reload_source)

    def test_bot_forwarding_source_is_exempt_from_cleanup_handlers(self) -> None:
        telegram_bot.apply_forwarding_rules(
            [{"source_id": -1001, "target_id": -2001, "type": "bot_mode", "options": {}}]
        )

        self.assertTrue(telegram_bot.is_bot_forwarding_source(-1001))
        self.assertFalse(telegram_bot.is_bot_forwarding_source(-2001))
        self.assertIn("is_bot_forwarding_source(chat_id)", inspect.getsource(telegram_bot.run_bot))

    def test_user_runtime_is_wired_to_app_lifecycle_and_status_api(self) -> None:
        app_source = inspect.getsource(app_main.create_app)
        self.assertIn("UserForwardingRuntime", app_source)
        self.assertIn("forwarding_user_runtime.reload", app_source)
        self.assertIn("forwarding_user_runtime.shutdown", app_source)
        self.assertIn('result["components"]["forwarding_user"]', app_source)

        router_source = inspect.getsource(forwarding_router)
        self.assertIn('/status', router_source)
        self.assertIn("set_runtime", router_source)

    def test_forwarding_rule_graph_rejects_self_and_indirect_cycles(self) -> None:
        with self.assertRaisesRegex(ValueError, "source_and_target_must_differ"):
            forwarding_router._validate_rule_graph(
                [{"source_id": -1001, "target_id": -1001, "type": "bot_mode", "options": {}}]
            )

    def test_upsert_keeps_multiple_targets_for_the_same_source(self) -> None:
        rules = forwarding_router._upsert_rule_data(
            [
                {
                    "rule_id": "bot_mode:-1001:-2001",
                    "source_id": -1001,
                    "target_id": -2001,
                    "type": "bot_mode",
                    "options": {"copy": True},
                }
            ],
            {
                "source_id": -1001,
                "target_id": -2002,
                "type": "bot_mode",
                "options": {"copy": False},
            },
        )

        self.assertEqual(len(rules), 2)
        self.assertEqual(
            {rule["rule_id"] for rule in rules},
            {"bot_mode:-1001:-2001", "bot_mode:-1001:-2002"},
        )

        with self.assertRaisesRegex(ValueError, "forwarding_cycle_detected"):
            forwarding_router._validate_rule_graph(
                [
                    {"source_id": -1001, "target_id": -1002, "type": "bot_mode", "options": {}},
                    {"source_id": -1002, "target_id": -1001, "type": "bot_mode", "options": {}},
                ]
            )


class BotForwardingEngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_retryable_send_error_becomes_delivery_unknown_without_retry(self) -> None:
        bot = _AmbiguousBot()
        await self.engine.handle(_message(11), bot)
        row = self.db._conn.execute(
            "SELECT status FROM forwarded_messages WHERE source_message_id=11"
        ).fetchone()

        self.assertEqual(len(bot.calls), 1)
        self.assertEqual(row["status"], "delivery_unknown")

    async def asyncSetUp(self) -> None:
        forwarding = _load_forwarding_module()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmpdir.name) / "bot.db")
        self.rules = forwarding.parse_forwarding_rules(
            [{"source_id": -1001, "target_id": -2001, "type": "bot_mode", "options": {"copy": True}}]
        )
        self.engine = forwarding.BotForwardingEngine(self.db, lambda: self.rules, album_wait_seconds=0.01)
        self.bot = _FakeBot()

    async def asyncTearDown(self) -> None:
        await self.engine.shutdown()
        self.db.close()
        self.tmpdir.cleanup()

    async def test_single_message_uses_copy_message(self) -> None:
        await self.engine.handle(_message(10), self.bot)

        self.assertEqual([name for name, _ in self.bot.calls], ["copy_message"])
        call = self.bot.calls[0][1]
        self.assertEqual(call["chat_id"], -2001)
        self.assertEqual(call["from_chat_id"], -1001)
        self.assertEqual(call["message_id"], 10)

    async def test_album_is_buffered_and_copied_as_one_batch(self) -> None:
        await self.engine.handle(_message(20, group_id="album-a"), self.bot)
        await self.engine.handle(_message(21, group_id="album-a"), self.bot)
        await asyncio.sleep(0.04)

        self.assertEqual([name for name, _ in self.bot.calls], ["copy_messages"])
        self.assertEqual(self.bot.calls[0][1]["message_ids"], [20, 21])

    async def test_completed_message_is_not_forwarded_twice(self) -> None:
        await self.engine.handle(_message(30), self.bot)
        await self.engine.handle(_message(30), self.bot)

        self.assertEqual([name for name, _ in self.bot.calls], ["copy_message"])

    async def test_video_filter_skips_video_messages(self) -> None:
        forwarding = _load_forwarding_module()
        self.rules = forwarding.parse_forwarding_rules(
            [
                {
                    "source_id": -1001,
                    "target_id": -2001,
                    "type": "bot_mode",
                    "options": {"copy": True, "filter_video": True},
                }
            ]
        )

        await self.engine.handle(_message(40, video=True), self.bot)

        self.assertEqual(self.bot.calls, [])

    async def test_video_filter_skips_entire_album_instead_of_sending_partial_album(self) -> None:
        forwarding = _load_forwarding_module()
        self.rules = forwarding.parse_forwarding_rules(
            [
                {
                    "source_id": -1001,
                    "target_id": -2001,
                    "type": "bot_mode",
                    "options": {"copy": True, "filter_video": True},
                }
            ]
        )

        await self.engine.handle(_message(41, group_id="album-video"), self.bot)
        await self.engine.handle(_message(42, group_id="album-video", video=True), self.bot)
        await asyncio.sleep(0.04)

        self.assertEqual(self.bot.calls, [])

    async def test_shutdown_flushes_buffered_album(self) -> None:
        await self.engine.handle(_message(43, group_id="album-shutdown"), self.bot)
        await self.engine.shutdown()

        self.assertEqual([name for name, _ in self.bot.calls], ["copy_message"])


class UserForwardingEngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_copy_messages_are_committed_individually_after_partial_failure(self) -> None:
        forwarding = _load_forwarding_module()
        self.rules = forwarding.parse_forwarding_rules(
            [{"source_id": -1001, "target_id": -2001, "type": "user_mode", "options": {"copy": True}}]
        )
        client = _PartialCopyClient()
        messages = [_telethon_message(52), _telethon_message(53)]

        await self.engine.handle(-1001, messages, client)
        rows = self.db._conn.execute(
            "SELECT source_message_id, status FROM forwarded_messages ORDER BY source_message_id"
        ).fetchall()

        self.assertEqual([(row["source_message_id"], row["status"]) for row in rows], [(52, "completed"), (53, "delivery_unknown")])
        self.assertEqual(len(client.calls), 2)

    async def asyncSetUp(self) -> None:
        forwarding = _load_forwarding_module()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmpdir.name) / "bot.db")
        self.rules = forwarding.parse_forwarding_rules(
            [{"source_id": -1001, "target_id": -2001, "type": "user_mode", "options": {"copy": False}}]
        )
        self.engine = forwarding.UserForwardingEngine(self.db, lambda: self.rules)
        self.client = _FakeTelethonClient()

    async def asyncTearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    async def test_album_is_forwarded_in_one_telethon_call_and_is_idempotent(self) -> None:
        messages = [_telethon_message(50, grouped_id=777), _telethon_message(51, grouped_id=777)]

        await self.engine.handle(-1001, messages, self.client)
        await self.engine.handle(-1001, messages, self.client)

        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.client.calls[0], ("forward_messages", -2001, [50, 51], -1001))


class ForwardingLedgerTest(unittest.TestCase):
    def test_stale_worker_cannot_complete_another_workers_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            try:
                db.claim_forwarding_batch(
                    rule_id="bot_mode:-1001:-2001", source_chat_id=-1001,
                    target_chat_id=-2001, source_message_ids=[69], media_group_id=None,
                    worker_id="worker-new",
                )
                updated = db.complete_forwarding_batch(
                    rule_id="bot_mode:-1001:-2001", source_chat_id=-1001,
                    target_chat_id=-2001, source_message_ids=[69], target_message_ids=[99],
                    worker_id="worker-stale",
                )
                status = db._conn.execute(
                    "SELECT status FROM forwarded_messages WHERE source_message_id=69"
                ).fetchone()["status"]
            finally:
                db.close()

        self.assertEqual(updated, 0)
        self.assertEqual(status, "sending")

    def test_existing_forwarding_ledger_is_migrated_with_lease_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bot.db"
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE forwarded_messages (
                  rule_id TEXT NOT NULL,
                  source_chat_id INTEGER NOT NULL,
                  source_message_id INTEGER NOT NULL,
                  target_chat_id INTEGER NOT NULL,
                  media_group_id TEXT NOT NULL DEFAULT '',
                  status TEXT NOT NULL,
                  attempt_count INTEGER NOT NULL DEFAULT 0,
                  target_message_ids_json TEXT NOT NULL DEFAULT '[]',
                  last_error TEXT,
                  created_at INTEGER NOT NULL,
                  updated_at INTEGER NOT NULL,
                  PRIMARY KEY(rule_id, source_chat_id, source_message_id, target_chat_id)
                )
                """
            )
            connection.commit()
            connection.close()

            db = Database(path)
            try:
                columns = {
                    row[1]
                    for row in db._conn.execute("PRAGMA table_info(forwarded_messages)").fetchall()
                }
            finally:
                db.close()

        self.assertIn("lease_owner", columns)
        self.assertIn("lease_expires_at", columns)

    def test_claim_is_exclusive_across_database_connections(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bot.db"
            first = Database(path)
            second = Database(path)
            try:
                claimed_first = first.claim_forwarding_batch(
                    rule_id="bot_mode:-1001:-2001",
                    source_chat_id=-1001,
                    target_chat_id=-2001,
                    source_message_ids=[70, 71],
                    media_group_id="album-exclusive",
                    worker_id="worker-a",
                )
                claimed_second = second.claim_forwarding_batch(
                    rule_id="bot_mode:-1001:-2001",
                    source_chat_id=-1001,
                    target_chat_id=-2001,
                    source_message_ids=[70, 71],
                    media_group_id="album-exclusive",
                    worker_id="worker-b",
                )
            finally:
                second.close()
                first.close()

        self.assertTrue(claimed_first)
        self.assertFalse(claimed_second)


class UserForwardingRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_cloned_session_is_owner_read_write_only(self) -> None:
        runtime_module = importlib.import_module("app.services.forwarding_runtime")
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "web.session"
            target = Path(tmpdir) / "forwarding.session"
            connection = sqlite3.connect(source)
            connection.execute("CREATE TABLE auth (id INTEGER PRIMARY KEY)")
            connection.commit()
            connection.close()

            runtime_module._clone_session_if_needed(source, target)

            self.assertTrue(target.exists())
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    async def test_no_user_rules_keeps_runtime_disabled_without_connecting(self) -> None:
        try:
            runtime_module = importlib.import_module("app.services.forwarding_runtime")
        except ModuleNotFoundError as exc:
            raise AssertionError("user forwarding runtime module is missing") from exc

        runtime = runtime_module.UserForwardingRuntime(client_factory=lambda *_args, **_kwargs: self.fail("must not connect"))
        await runtime.reload({"forwarding_rules": []})

        self.assertEqual(runtime.status()["status"], "disabled")
        await runtime.shutdown()

    async def test_runtime_supervisor_restarts_after_transient_failure(self) -> None:
        runtime_module = importlib.import_module("app.services.forwarding_runtime")

        class Runtime(runtime_module.UserForwardingRuntime):
            def __init__(self, db):
                super().__init__(db, retry_delay_seconds=0.01)
                self.attempts = 0
                self.recovered = asyncio.Event()

            async def _run_once(self, config):
                self.attempts += 1
                if self.attempts == 1:
                    raise OSError("temporary disconnect")
                self._status = "running"
                self._detail = "recovered"
                self.recovered.set()
                await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            runtime = Runtime(db)
            try:
                await runtime.reload(
                    {
                        "forwarding_rules": [
                            {"source_id": -1001, "target_id": -2001, "type": "user_mode", "options": {}}
                        ]
                    }
                )
                await asyncio.wait_for(runtime.recovered.wait(), timeout=0.5)
                self.assertEqual(runtime.attempts, 2)
                self.assertEqual(runtime.status()["status"], "running")
            finally:
                await runtime.shutdown()
                runtime.close()


if __name__ == "__main__":
    unittest.main()
