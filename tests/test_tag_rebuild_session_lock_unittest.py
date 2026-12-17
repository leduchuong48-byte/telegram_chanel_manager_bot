from __future__ import annotations

import ast
import asyncio
import logging
import sqlite3
import time
import types
import unittest
from pathlib import Path
from unittest import mock


class TagRebuildSessionLockTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_lock_failure_releases_client_and_reports_zero_progress(self) -> None:
        source_path = Path(__file__).resolve().parents[1] / "tg_media_dedupe_bot" / "telegram_bot.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name in {"_start_tag_rebuild", "_telethon_error_text"}
        }
        module = ast.fix_missing_locations(ast.Module(
            body=[
                ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                functions["_telethon_error_text"], functions["_start_tag_rebuild"],
            ],
            type_ignores=[],
        ))

        clients = []
        class LockedClient:
            def __init__(self, *_args):
                self.disconnected = False
                clients.append(self)

            async def connect(self):
                raise sqlite3.OperationalError("database is locked")

            async def disconnect(self):
                self.disconnected = True

        sent = []
        async def send_message(_context, *, chat_id, text):
            sent.append(text)

        bot = types.SimpleNamespace(
            send_message=mock.AsyncMock(return_value=types.SimpleNamespace(message_id=1)),
            delete_message=mock.AsyncMock(),
        )
        context = types.SimpleNamespace(
            bot=bot,
            application=types.SimpleNamespace(create_task=asyncio.create_task),
        )
        state = lambda **kw: types.SimpleNamespace(
            **kw, scanned=0, rebuilt=0, skipped=0, failed=0,
            progress_message_id=None, running=True, last_error=None,
        )
        namespace = {
            "asyncio": asyncio,
            "time": time,
            "TagRebuildState": state,
            "config": types.SimpleNamespace(tg_api_id=1, tg_api_hash="fixture", tg_session="fixture"),
            "tag_rebuild_tasks": {},
            "tag_rebuild_states": {},
            "telethon_lock": asyncio.Lock(),
            "_send_message_with_retry": send_message,
            "log": logging.getLogger(__name__),
            "_unified_owns": lambda chat: False,
        }
        exec(compile(module, str(source_path), "exec"), namespace)
        with mock.patch("telethon.TelegramClient", LockedClient):
            await namespace["_start_tag_rebuild"](
                chat_id=-1001, chat_username=None, limit=0, context=context,
            )
            await namespace["tag_rebuild_tasks"][-1001]

        self.assertTrue(clients[0].disconnected)
        self.assertIn("database is locked", sent[-1])
        self.assertIn("scanned=0 rebuilt=0 skipped=0 failed=0", sent[-1])


if __name__ == "__main__":
    unittest.main()
