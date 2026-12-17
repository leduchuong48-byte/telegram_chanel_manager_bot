from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

from tg_media_dedupe_bot import telegram_bot
from tg_media_dedupe_bot.config import load_config
from tg_media_dedupe_bot.db import Database


class TagListTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = self.temp.name
        Path(root, 'config.json').write_text(json.dumps({'bot': {'bot_token': '123:TEST'}}))
        self.env = patch.dict('os.environ', {'APP_ROOT': root, 'HEALTH_PORT': '0', 'ALLOW_CHAT_IDS': '-123'})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name, filename in [('_tag_groups_path', 'groups.txt'), ('_tag_aliases_path', 'aliases.txt'), ('_tag_aliases_global_path', 'global.txt')]:
            replacement = patch.object(telegram_bot, name, return_value=Path(root, filename))
            replacement.start()
            self.addCleanup(replacement.stop)
        cfg = load_config()
        self.db = Database(cfg.db_path)
        self.addCleanup(self.db.close)
        self.handlers = []
        app = MagicMock()
        app.add_handler.side_effect = lambda handler, **kw: self.handlers.append(handler)
        builder = MagicMock()
        builder.post_init.return_value = builder
        builder.post_shutdown.return_value = builder
        builder.build.return_value = app
        with patch.object(telegram_bot, 'load_config', return_value=cfg), patch.object(telegram_bot, 'Database', return_value=self.db), patch.object(telegram_bot, '_configure_application_builder', return_value=builder):
            telegram_bot.run_bot()
        self.context = N(bot=N(
            send_message=AsyncMock(return_value=N(message_id=900)),
            edit_message_text=AsyncMock(), pin_chat_message=AsyncMock(), delete_message=AsyncMock(),
            get_chat_member=AsyncMock(return_value=N(status='administrator')),
        ))
        self.update = N(effective_chat=N(id=-123), effective_user=N(id=42))

    async def command(self, name='tag_list'):
        handler = next(h for h in self.handlers if name in getattr(h, 'commands', ()))
        await handler.callback(self.update, self.context)

    async def test_existing_multipart_directory_repins_without_scan_or_rebuild(self):
        self.db.set_setting('chat:-123:tags_pin_pinned_ids', '10,11,12')
        with patch.object(telegram_bot, 'run_tag_scan', new_callable=AsyncMock) as scan:
            await self.command()
            await self.command()
            scan.assert_not_awaited()
        ids = [call.kwargs['message_id'] for call in self.context.bot.pin_chat_message.call_args_list]
        self.assertEqual(ids, [12, 11, 10, 12, 11, 10])
        self.assertTrue(all('未扫描或重写' in c.kwargs['text'] for c in self.context.bot.send_message.call_args_list))

    async def test_existing_library_publishes_once_then_reuses_message(self):
        self.db.record_tags(chat_id=-123, tags=['夏天', '风景'])
        with patch.object(telegram_bot, 'run_tag_scan', new_callable=AsyncMock) as scan:
            await self.command()
            await self.command()
            scan.assert_not_awaited()
        directory_calls = [c for c in self.context.bot.send_message.call_args_list if c.kwargs.get('parse_mode') == 'HTML']
        self.assertEqual(len(directory_calls), 1)
        self.assertIn('#夏天', directory_calls[0].kwargs['text'])
        self.assertIn('#风景', directory_calls[0].kwargs['text'])
        self.assertEqual(self.db.get_setting('chat:-123:tags_pin_directory_ids'), '900')
        self.assertEqual(self.context.bot.pin_chat_message.await_count, 2)
        self.assertEqual(self.db.get_setting('chat:-123:tags_pin_pinned_ids'), '900')

    async def test_failed_multipart_send_does_not_cache_incomplete_directory(self):
        self.db.record_tags(chat_id=-123, tags=['夏天'])
        self.context.bot.send_message.side_effect = [N(message_id=900), RuntimeError('send failed'), N(message_id=901)]
        with patch.object(telegram_bot, '_wrap_hashtags', return_value=['#夏天 ' * 800, '#夏天']):
            await self.command()
        self.assertIsNone(self.db.get_setting('chat:-123:tags_pin_directory_ids'))
        self.context.bot.delete_message.assert_awaited_once_with(chat_id=-123, message_id=900)
        self.context.bot.pin_chat_message.assert_not_awaited()
        self.assertIn('失败', self.context.bot.send_message.call_args.kwargs['text'])

    async def test_empty_library_has_no_pin(self):
        await self.command()
        self.context.bot.pin_chat_message.assert_not_awaited()
        self.assertIn('暂无', self.context.bot.send_message.call_args.kwargs['text'])

    async def test_pin_failure_retains_ids_for_retry(self):
        self.db.set_setting('chat:-123:tags_pin_directory_ids', '10,11')
        self.context.bot.pin_chat_message.side_effect = [RuntimeError('permission denied'), None]
        await self.command()
        self.assertIn('未全部成功', self.context.bot.send_message.call_args.kwargs['text'])
        self.assertEqual(self.db.get_setting('chat:-123:tags_pin_directory_ids'), '10,11')
        self.assertEqual(self.context.bot.pin_chat_message.await_count, 2)

    async def test_command_denies_non_admin_and_disallowed_chat(self):
        self.context.bot.get_chat_member.return_value = N(status='member')
        await self.command()
        self.assertIn('管理员', self.context.bot.send_message.call_args.kwargs['text'])
        self.update.effective_chat.id = -456
        self.context.bot.send_message.reset_mock()
        await self.command()
        self.context.bot.send_message.assert_not_awaited()
        self.context.bot.pin_chat_message.assert_not_awaited()

    async def test_menu_button_and_callback_use_same_action_and_authorization(self):
        await self.command('menu')
        markup = self.context.bot.send_message.call_args.kwargs['reply_markup']
        self.assertTrue(any(b.text == '置顶目录' and b.callback_data == 'cm:tag_list' for row in markup.inline_keyboard for b in row))
        callback = next(h for h in self.handlers if type(h).__name__ == 'CallbackQueryHandler')
        query = N(data='cm:tag_list', message=N(chat=N(id=-123)), answer=AsyncMock())
        self.update.callback_query = query
        self.context.bot.get_chat_member.return_value = N(status='member')
        await callback.callback(self.update, self.context)
        query.answer.assert_awaited_with('需要管理员权限', show_alert=True)
        self.db.set_setting('chat:-123:tags_pin_pinned_ids', '10')
        self.context.bot.get_chat_member.return_value = N(status='administrator')
        await callback.callback(self.update, self.context)
        self.context.bot.pin_chat_message.assert_awaited_once_with(chat_id=-123, message_id=10, disable_notification=True)
