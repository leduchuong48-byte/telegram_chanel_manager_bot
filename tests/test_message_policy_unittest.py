from datetime import datetime, timezone
from types import SimpleNamespace as N
import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Chat, Message, MessageEntity, User
from telethon import types

from tg_media_dedupe_bot.message_policy import protection_reason
from tg_media_dedupe_bot.telegram_bot import _contains_ad_text
from tg_media_dedupe_bot.telethon_scan import _contains_ad_text as scan_ad_text
from tg_media_dedupe_bot import telegram_bot
from tg_media_dedupe_bot.config import load_config
from tg_media_dedupe_bot.db import Database


class MessagePolicyTest(unittest.TestCase):
    def test_command_entities_target_this_bot(self):
        for text, protected in [('/menu', True), ('/menu@OurBot', True), ('/menu@OtherBot', False)]:
            msg = Message(
                message_id=1, date=datetime.now(timezone.utc), chat=Chat(-123, 'supergroup'),
                from_user=User(42, 'human', False), text=text,
                entities=[MessageEntity('bot_command', 0, len(text))],
            )
            self.assertEqual(bool(protection_reason(msg, bot_id=777, bot_username='OurBot')), protected)

    def test_menu_looking_text_is_not_identity_protection(self):
        msg = N(sender_id=42, message='管理面板 /menu', entities=[], reply_markup=True)
        self.assertEqual(protection_reason(msg, bot_id=777), '')
        msg.sender_id = 777
        self.assertEqual(protection_reason(msg, bot_id=777), 'protected:own_bot')

    def test_telethon_command_entity(self):
        msg = N(sender_id=42, message='/menu@OurBot', entities=[types.MessageEntityBotCommand(0, 12)])
        self.assertEqual(protection_reason(msg, bot_id=777, bot_username='ourbot'), 'protected:bot_command')

    def test_link_alone_is_not_ad_but_explicit_keyword_still_matches(self):
        for predicate in (_contains_ad_text, scan_ad_text):
            self.assertFalse(predicate('参考 https://example.org/manual', ['广告']))
            self.assertTrue(predicate('明确广告 https://example.org', ['广告']))


class MenuHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_menu_and_callback_render_with_legacy_text_blacklist(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, 'config.json').write_text(json.dumps({'bot': {'bot_token': '777:test'}, 'database': {'path': 'bot.db'}}))
            with patch.dict('os.environ', {'APP_ROOT': root, 'HEALTH_PORT': '0'}):
                cfg = load_config()
                db = Database(cfg.db_path)
                try:
                    db.set_setting('chat:-123:media_blacklist', 'text,photo')
                    handlers = []
                    application = MagicMock()
                    application.add_handler.side_effect = lambda handler, **kw: handlers.append(handler)
                    builder = MagicMock()
                    builder.post_init.return_value = builder
                    builder.post_shutdown.return_value = builder
                    builder.build.return_value = application
                    with patch.object(telegram_bot, 'load_config', return_value=cfg), patch.object(telegram_bot, 'Database', return_value=db), patch.object(telegram_bot, '_configure_application_builder', return_value=builder):
                        telegram_bot.run_bot()
                    context = N(bot=N(username='OurBot', send_message=AsyncMock(), edit_message_text=AsyncMock(), delete_message=AsyncMock()))
                    update = N(effective_chat=N(id=-123))
                    menu = next(h for h in handlers if getattr(h, 'commands', None) and 'menu' in h.commands)
                    await menu.callback(update, context)
                    context.bot.send_message.assert_awaited_once()
                    markup = context.bot.send_message.call_args.kwargs['reply_markup']
                    self.assertTrue(markup.inline_keyboard)
                    query = N(data='cm:menu', message=N(message_id=88, chat=N(id=-123)), answer=AsyncMock())
                    update.callback_query = query
                    callback = next(h for h in handlers if type(h).__name__ == 'CallbackQueryHandler')
                    await callback.callback(update, context)
                    query.answer.assert_awaited_once()
                    context.bot.edit_message_text.assert_awaited_once()
                    self.assertEqual(db.get_setting('chat:-123:media_blacklist'), 'photo')
                    db.set_setting('chat:-123:dry_run', '0')
                    db.set_setting('chat:-123:delete_duplicates', '1')
                    media_handler = next(h for h in handlers if h.callback.__name__ == 'on_media')
                    for mid, caption in [(100, None), (101, '新增的视频说明')]:
                        msg = Message.de_json({
                            'message_id': mid, 'date': 1700000000,
                            'chat': {'id': -123, 'type': 'supergroup', 'title': 'test'},
                            'from': {'id': 42, 'is_bot': False, 'first_name': 'human'},
                            'video': {'file_id': 'file', 'file_unique_id': 'same-video', 'width': 1, 'height': 1, 'duration': 1},
                            'caption': caption,
                        }, bot=None)
                        await media_handler.callback(N(effective_message=msg), context)
                    context.bot.delete_message.assert_not_awaited()
                    self.assertEqual(db.list_deletion_events(chat_id=-123)[0]['event_type'], 'review_required')
                finally:
                    db.close()
