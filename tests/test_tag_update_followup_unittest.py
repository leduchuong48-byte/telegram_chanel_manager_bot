from __future__ import annotations

import ast
import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

from tg_media_dedupe_bot import telegram_bot
from tg_media_dedupe_bot.db import Database


class TagUpdateFollowupTest(unittest.IsolatedAsyncioTestCase):
    def load_functions(self, names, namespace):
        path = Path(telegram_bot.__file__)
        tree = ast.parse(path.read_text())
        selected = {node.name: node for node in ast.walk(tree)
                    if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name in names}
        module = ast.fix_missing_locations(ast.Module(body=[
            ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0),
            *[selected[name] for name in names],
        ], type_ignores=[]))
        exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102 - exercise the repository's nested callbacks without starting polling
        return namespace

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'bot.db'
        self.db = Database(self.path)
        self.db.create_job(job_id='tags-1', chat_id=-123, task_type='source_cleanup', payload_json='{"operation_scope":"tags"}', priority=5)

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    async def test_owned_tag_update_queues_directory_and_survives_restart_until_success(self):
        runtime = N(db=self.db, media=N(preview=lambda *args, **kwargs: 'tags-1',execute=lambda *args, **kwargs: 'tags-1'))
        async def dispatch(chat_id, callback):
            return await callback(None, None, runtime)
        namespace = self.load_functions(['_start_tag_update', '_start_tag_rebuild', '_start_tag_build'], {
            '_unified_owns': lambda chat: True, 'tag_rebuild_tasks': {}, 'tag_tasks': {},
            '_queue_tag_directory_followup': telegram_bot._queue_tag_directory_followup,
            'log': logging.getLogger(__name__),
        })
        context = N(bot=N(send_message=AsyncMock()))
        with patch('app.services.source_cleanup.dispatch_owned_session', dispatch):
            await namespace['_start_tag_update'](chat_id=-123, chat_username=None, context=context)
        key = 'tag_directory_followup:tags-1'
        self.assertEqual(json.loads(self.db.get_setting(key))['state'], 'pending')
        publish = AsyncMock()
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        publish.assert_not_awaited()
        self.db.close()
        self.db = Database(self.path)
        self.db.update_job_status('tags-1', 'completed')
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        publish.assert_awaited_once()
        self.assertEqual(publish.call_args.args[0]['chat_id'], -123)
        self.assertEqual(json.loads(self.db.get_setting(key))['state'], 'done')
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        publish.assert_awaited_once()

    async def test_cancelled_and_partially_failed_parents_do_not_publish(self):
        for status, failed in [('cancelled', 0), ('completed', 1)]:
            key = 'tag_directory_followup:tags-1'
            self.db._conn.execute('DELETE FROM settings WHERE key=?', (key,))
            telegram_bot._queue_tag_directory_followup(self.db, job_id='tags-1', chat_id=-123, chat_username=None)
            self.db.update_job_status('tags-1', status)
            self.db.update_job_progress('tags-1', scanned=1, matched=1, acted=0, failed=failed)
            publish = AsyncMock()
            await telegram_bot._process_tag_directory_followups_once(self.db, publish)
            publish.assert_not_awaited()
            self.assertEqual(json.loads(self.db.get_setting(key))['state'], 'blocked')

    async def test_uncertain_publication_is_reviewed_without_duplicate_publish(self):
        telegram_bot._queue_tag_directory_followup(self.db, job_id='tags-1', chat_id=-123, chat_username=None)
        self.db.update_job_status('tags-1', 'completed')
        publish = AsyncMock(side_effect=TimeoutError('response lost'))
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        publish.assert_awaited_once()
        self.assertEqual(json.loads(self.db.get_setting('tag_directory_followup:tags-1'))['state'], 'review')

    async def test_restart_during_dispatch_does_not_repeat_uncertain_publication(self):
        telegram_bot._queue_tag_directory_followup(self.db, job_id='tags-1', chat_id=-123, chat_username=None)
        key = 'tag_directory_followup:tags-1'
        value = json.loads(self.db.get_setting(key))
        value['state'] = 'dispatching'
        self.db.set_setting(key, json.dumps(value))
        self.db.close()
        self.db = Database(self.path)
        publish = AsyncMock()
        await telegram_bot._process_tag_directory_followups_once(self.db, publish)
        publish.assert_not_awaited()
        self.assertEqual(json.loads(self.db.get_setting(key))['state'], 'review')

    async def test_followup_waits_for_owned_runtime_after_restart(self):
        telegram_bot._queue_tag_directory_followup(self.db, job_id='tags-1', chat_id=-123, chat_username=None)
        self.db.update_job_status('tags-1', 'completed')
        publish = AsyncMock()
        await telegram_bot._process_tag_directory_followups_once(self.db, publish, lambda value: False)
        publish.assert_not_awaited()
        self.assertEqual(json.loads(self.db.get_setting('tag_directory_followup:tags-1'))['state'], 'pending')
        await telegram_bot._process_tag_directory_followups_once(self.db, publish, lambda value: True)
        publish.assert_awaited_once()

    async def test_plain_owned_tag_build_does_not_schedule_directory(self):
        runtime = N(db=self.db, submit=lambda *args, **kwargs: 'tags-1')
        async def dispatch(chat_id, callback):
            return await callback(None, None, runtime)
        namespace = self.load_functions(['_start_tag_build'], {
            '_unified_owns': lambda chat: True,
            '_queue_tag_directory_followup': telegram_bot._queue_tag_directory_followup,
            'log': logging.getLogger(__name__),
        })
        with patch('app.services.source_cleanup.dispatch_owned_session', dispatch):
            await namespace['_start_tag_build'](chat_id=-123, chat_username=None, limit=0,
                                                 context=N(bot=N(send_message=AsyncMock())))
        self.assertIsNone(self.db.get_setting('tag_directory_followup:tags-1'))

    async def test_owned_directory_uses_existing_session_and_waits_for_publication(self):
        async def messages(*args, **kwargs):
            yield N(message='#video', entities=[])
        client = N(iter_messages=messages)
        async def dispatch(chat_id, callback):
            return await callback(client, N(id=123), None)
        scan = AsyncMock()
        namespace = self.load_functions(['_start_tags_pin'], {
            'asyncio': asyncio, 'time': __import__('time'), 'tag_tasks': {}, 'tag_states': {},
            'TagSummaryState': telegram_bot.TagSummaryState, 'TagScanResult': telegram_bot.TagScanResult,
            '_unified_owns': lambda chat: True, '_extract_hashtags_telethon': telegram_bot._extract_hashtags_telethon,
            '_sync_tag_aliases': AsyncMock(return_value={}), '_apply_tag_aliases_to_counts': lambda counts, aliases: counts,
            '_sync_tag_groups': lambda **kwargs: ([], {}), '_build_group_lines': lambda **kwargs: ([], 0),
            '_build_tag_directory_texts': lambda **kwargs: (['directory'], 1), 'db': self.db,
            'db_lock': asyncio.Lock(), '_chat_setting_key': telegram_bot._chat_setting_key,
            '_send_message_with_retry': AsyncMock(), 'run_tag_scan': scan,
        })
        context = N(application=N(create_task=asyncio.create_task), bot=N(
            send_message=AsyncMock(return_value=N(message_id=80)), delete_message=AsyncMock(),
            pin_chat_message=AsyncMock(), unpin_chat_message=AsyncMock()))
        with patch('app.services.source_cleanup.dispatch_owned_session', dispatch):
            await namespace['_start_tags_pin'](chat_id=-123, chat_username=None, limit=0, max_tags=0,
                                               context=context, target_chat=None, followup=True)
        scan.assert_not_awaited()
        context.bot.pin_chat_message.assert_awaited_once()
        self.assertEqual(self.db.get_setting('chat:-123:tags_pin_directory_ids'), '80')
