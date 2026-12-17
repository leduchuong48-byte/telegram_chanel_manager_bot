from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from telethon import types

from app.core.dependencies import get_current_user
from app.routers import media_dedup
from app.services.media_dedup_adapter import RuntimeMediaAdapter
from tests.test_media_deduplication_unittest import Adapter
from tests.test_source_cleanup_unittest import message
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.media_deduplication import MediaDeduplication


class MediaRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.module = MediaDeduplication(self.db, Adapter([message(1), message(2)]))
        self.runtime = N(
            account=42,
            media=self.module,
            chat_ids=[-123],
            status=lambda: {"connected": True},
            store=N(chat=lambda *a: {"capability": "ready"}),
        )
        self.app = FastAPI()
        self.app.include_router(media_dedup.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://local.test"
        )
        self.p = patch.object(media_dedup, "current_runtime", lambda: self.runtime)
        self.p.start()

    async def asyncTearDown(self):
        self.p.stop()
        await self.client.aclose()
        self.db.close()
        self.tmp.cleanup()

    async def test_unauthenticated_requests_are_rejected(self):
        response = await self.client.post(
            "/api/media-dedup/runs", json={"chat_id": -123}
        )
        self.assertEqual(response.status_code, 401)

    async def test_preview_execute_progress_and_pause_use_same_durable_run(self):
        self.app.dependency_overrides[get_current_user] = lambda: "admin"
        response = await self.client.post(
            "/api/media-dedup/runs", json={"chat_id": -123}
        )
        self.assertEqual(response.status_code, 200)
        rid = response.json()["run_id"]
        self.assertEqual(
            (
                await self.client.post("/api/media-dedup/runs/" + rid + "/execute")
            ).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/media-dedup/runs/" + rid + "/control",
                    json={"operation": "pause"},
                )
            ).json()["status"],
            "paused",
        )
        report = (await self.client.get("/api/media-dedup")).json()
        self.assertEqual(report["runs"][0]["run_id"], rid)

    async def test_unmanaged_chat_cannot_create_run(self):
        self.app.dependency_overrides[get_current_user] = lambda: "admin"
        self.module.io.allowed = False
        r = await self.client.post("/api/media-dedup/runs", json={"chat_id": -999})
        self.assertEqual(r.status_code, 409)

    async def test_runtime_adapter_respects_observation_and_frozen_write_scope(self):
        settings = {"enabled": True, "observe_only": True}
        r = N(
            settings=settings,
            chat_ids=[-123],
            entities={-123: object()},
            manager=N(
                get_config=lambda: {
                    "bot": {"dry_run": False, "delete_duplicates": True}
                }
            ),
            db=self.db,
            _paused=False,
            account=42,
            store=N(next_at=lambda _: 0, chat=lambda *a: {"capability": "ready"}),
            _write_chats=lambda: [-123],
        )
        a = RuntimeMediaAdapter(r)
        self.assertFalse(a.writable(-123))
        settings["observe_only"] = False
        self.assertTrue(a.writable(-123))
        r._write_chats = list
        self.assertFalse(a.writable(-123))

    async def test_service_message_does_not_truncate_full_inventory_page(self):
        values = [message(i) for i in range(1, 101)]
        values[0] = types.MessageService(
            id=1,
            peer_id=values[0].peer_id,
            date=values[0].date,
            action=types.MessageActionChatCreate(title="test", users=[]),
        )
        client = N(get_messages=AsyncMock(return_value=values))
        adapter = RuntimeMediaAdapter(N(client=client, entities={-123: object()}))
        page = await adapter.scan(-123, 0, 200)
        self.assertEqual(len(page), 100)
        self.assertEqual(page[-1].id, 100)
        fake = self.module.io
        fake.messages = {m.id: m for m in values}
        fake.latest = AsyncMock(return_value=200)

        async def scan(chat, cursor, upper):
            return page if not cursor else [message(101)]

        fake.scan = scan
        rid = self.module.preview(-123)
        await self.module.tick()
        self.assertEqual(self.module.report(rid)["phase"], "inventory")
        await self.module.tick()
        self.assertEqual(self.module.report(rid)["scanned"], 101)


class MediaBotCommandTest(unittest.IsolatedAsyncioTestCase):
    def callback(self, namespace):
        source = Path("tg_media_dedupe_bot/telegram_bot.py").read_text()
        fn = next(
            n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_cmd_media_dedupe"
        )
        exec(  # noqa: S102 - test the actual nested handler without starting Bot polling
            compile(ast.Module(body=[fn], type_ignores=[]), "<media command>", "exec"),
            namespace,
        )
        return namespace["_cmd_media_dedupe"]

    async def test_non_admin_never_dispatches(self):
        namespace = {
            "Update": object,
            "ContextTypes": N(DEFAULT_TYPE=object),
            "_require_admin": AsyncMock(return_value=False),
        }
        cb = self.callback(namespace)
        context = N(args=["run"], bot=N(send_message=AsyncMock()))
        update = N(effective_chat=N(id=-123, type="supergroup"))
        with patch(
            "app.services.media_dedup_adapter.media_command", new_callable=AsyncMock
        ) as call:
            await cb(update, context)
            call.assert_not_awaited()

    async def test_admin_run_dispatches_current_group_only(self):
        namespace = {
            "Update": object,
            "ContextTypes": N(DEFAULT_TYPE=object),
            "_require_admin": AsyncMock(return_value=True),
            "_chat_allowed": lambda *a: True,
            "config": N(),
        }
        cb = self.callback(namespace)
        context = N(args=["run"], bot=N(send_message=AsyncMock()))
        update = N(effective_chat=N(id=-123, type="supergroup"))
        with patch(
            "app.services.media_dedup_adapter.media_command",
            new_callable=AsyncMock,
            return_value={"status": "running", "run_id": "media-test"},
        ) as call:
            await cb(update, context)
            call.assert_awaited_once_with(-123, "run", None)
