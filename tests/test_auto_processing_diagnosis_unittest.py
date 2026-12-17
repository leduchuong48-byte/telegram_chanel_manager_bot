"""Diagnostic coverage of current routing; passing does not mean tagging is fixed."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Message

from tg_media_dedupe_bot import telegram_bot
from tg_media_dedupe_bot.config import load_config
from tg_media_dedupe_bot.db import Database


class AutomaticProcessingRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_ownership_bypasses_legacy_automatic_tagging(self):
        """One owner prevents double writes, but its tag replacement is absent."""
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "config.json")
            config = {
                "bot": {"bot_token": "777:test", "dry_run": False, "delete_duplicates": True},
                "database": {"path": "bot.db"},
                "source_cleanup": {"enabled": False, "chat_ids": [-123]},
            }
            path.write_text(json.dumps(config))
            with patch.dict(os.environ, {"APP_ROOT": root, "HEALTH_PORT": "0"}):
                cfg = load_config()
                db = Database(cfg.db_path)
                cwd = Path.cwd()
                try:
                    # The legacy runtime reads config.json from the working directory.
                    os.chdir(root)
                    db.record_tags(chat_id=-123, tags=["video"])
                    handlers = []
                    application = MagicMock()
                    application.add_handler.side_effect = lambda handler, **kw: handlers.append(handler)
                    builder = MagicMock()
                    builder.post_init.return_value = builder
                    builder.post_shutdown.return_value = builder
                    builder.build.return_value = application
                    with (
                        patch.object(telegram_bot, "load_config", return_value=cfg),
                        patch.object(telegram_bot, "Database", return_value=db),
                        patch.object(telegram_bot, "_configure_application_builder", return_value=builder),
                    ):
                        telegram_bot.run_bot()
                    handler = next(h for h in handlers if h.callback.__name__ == "on_media")
                    bot = N(
                        id=777, username="OurBot",
                        copy_message=AsyncMock(return_value=N(message_id=500)),
                        delete_message=AsyncMock(),
                    )
                    context = N(bot=bot)

                    def update(mid):
                        message = Message.de_json({
                            "message_id": mid, "date": 1700000000,
                            "chat": {"id": -123, "type": "supergroup", "title": "test"},
                            "from": {"id": 42, "is_bot": False, "first_name": "human"},
                            "video": {"file_id": f"file-{mid}", "file_unique_id": f"unique-{mid}", "width": 1, "height": 1, "duration": 1},
                            "caption": "video description",
                        }, bot=None)
                        return N(effective_message=message)

                    await handler.callback(update(100), context)
                    bot.copy_message.assert_awaited_once()
                    self.assertIn("#video", bot.copy_message.call_args.kwargs["caption"])
                    config["source_cleanup"]["enabled"] = True
                    path.write_text(json.dumps(config))
                    await handler.callback(update(101), context)
                    self.assertEqual(bot.copy_message.await_count, 1)
                    self.assertEqual(db.get_chat_stats(-123)["media_messages"], 1)
                finally:
                    os.chdir(cwd)
                    db.close()
