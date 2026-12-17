from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from app.core.config_manager import ConfigManager
from app.services.source_cleanup import SourceCleanupRuntime
from tg_media_dedupe_bot import access_review as ar
from tg_media_dedupe_bot.db import Database


class AccessReviewTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = {'bot': {'admin_id': 99}, 'source_cleanup': {'enabled': True, 'chat_ids': [-123, -456], 'write_chat_ids': [-123], 'batch_job_ids': ['old']},
                       'forwarding_rules': [{'source_id': -123, 'target_id': -456, 'type': 'bot'}, {'source_id': -789, 'target_id': -456, 'type': 'bot'}], 'database': {'path': str(self.root / 'bot.db')}, 'unrelated': {'preserve': True}}
        (self.root / 'config.json').write_text(json.dumps(self.config))
        self.manager = ConfigManager(self.root / 'config.json')
        self.db = Database(self.root / 'bot.db')
        self.runtime = SourceCleanupRuntime(self.db, self.manager)
        self.runtime.account = 42
        self.runtime.client = N(get_dialogs=AsyncMock(return_value=[]))
        self.bot = N(send_message=AsyncMock(return_value=N(message_id=10)))
        await self.runtime.check_capabilities()

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def row(self):
        return self.db._conn.execute('SELECT * FROM chat_access_reviews WHERE chat_id=-123 ORDER BY created_at DESC LIMIT 1').fetchone()

    async def notify(self):
        await ar.notify_once(self.db, self.bot, self.manager.get_config())

    def query(self, *, user=99, private=True, message_id=10, action='delete'):
        return N(data=f'cm:access:{action}:{self.row()["token"]}', from_user=N(id=user),
                 message=N(message_id=message_id, chat=N(type='private' if private else 'supergroup', id=user if private else -123)),
                 answer=AsyncMock(), edit_message_text=AsyncMock())

    async def apply(self, token, user):
        return await ar.apply_confirmed(self.runtime, token, user)

    async def test_access_loss_is_notified_once_across_restart_checks(self):
        await self.notify()
        count = self.bot.send_message.await_count
        self.assertEqual(count, 2)  # Both inaccessible configured groups.
        await self.runtime.check_capabilities()
        await self.notify()
        self.assertEqual(self.bot.send_message.await_count, count)
        self.assertEqual(self.manager.get_config(), self.config)

    async def test_delete_requires_explicit_authorized_private_bound_message(self):
        await self.notify()
        for kwargs in ({'user': 1}, {'private': False}, {'message_id': 11}):
            decide = AsyncMock()
            await ar.handle_callback(self.db, self.query(**kwargs), self.config, decide)
            decide.assert_not_awaited()
            self.assertEqual(self.row()['state'], 'pending')
        self.assertEqual(self.manager.get_config(), self.config)

    async def test_explicit_confirmation_removes_only_related_rules_and_pauses_jobs(self):
        self.db.create_job(job_id='test', chat_id=-123, task_type='source_cleanup', payload_json='{}', priority=1)
        await self.notify()
        await ar.handle_callback(self.db, self.query(), self.config, self.apply)
        config = self.manager.get_config()
        self.assertEqual(config['source_cleanup']['chat_ids'], [-456])
        self.assertEqual(config['source_cleanup']['exclude_chat_ids'], [-123])
        self.assertEqual(config['source_cleanup']['batch_job_ids'], ['old'])
        self.assertEqual(config['forwarding_rules'], self.config['forwarding_rules'][1:])
        self.assertEqual(config['unrelated'], {'preserve': True})
        self.assertEqual(self.db.get_job('test')['status'], 'paused')
        self.assertEqual(self.row()['state'], 'deleted')
        before = json.dumps(config)
        await ar.handle_callback(self.db, self.query(), self.config, self.apply)
        self.assertEqual(json.dumps(self.manager.get_config()), before)

    async def test_keep_does_not_remove_rules_or_repeat_notices(self):
        await self.notify()
        await ar.handle_callback(self.db, self.query(action='keep'), self.config, self.apply)
        await self.runtime.check_capabilities()
        await self.notify()
        self.assertEqual(self.manager.get_config(), self.config)
        self.assertEqual(self.row()['state'], 'kept')
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_recovered_access_invalidates_old_delete_button(self):
        await self.notify()
        old_token = self.row()['token']
        ar.record_access(self.db, 42, -123, inaccessible=False)
        decide = AsyncMock()
        await ar.handle_callback(self.db, self.query(), self.config, decide)
        decide.assert_not_awaited()
        self.assertEqual(self.row()['state'], 'resolved')
        ar.record_access(self.db, 42, -123, inaccessible=True, reason='lost again')
        self.assertNotEqual(self.row()['token'], old_token)
        self.assertEqual(self.row()['state'], 'pending')

    async def test_changed_rules_require_new_confirmation(self):
        await self.notify()
        changed = json.loads(json.dumps(self.config))
        changed['forwarding_rules'].append({'source_id': -123, 'target_id': -789})
        self.manager.update_config(changed)
        old = self.row()['token']
        await ar.handle_callback(self.db, self.query(), changed, self.apply)
        self.assertEqual(self.db._conn.execute('SELECT state FROM chat_access_reviews WHERE token=?', (old,)).fetchone()[0], 'stale')
        self.assertEqual(self.manager.get_config(), changed)
        self.assertEqual(self.row()['state'], 'pending')

    async def test_readonly_and_disabled_controllers_cannot_confirm_or_receive(self):
        self.db.upsert_telegram_controller(user_id=99, display_name='', enabled=True, is_primary=True, role='readonly', source='test')
        self.assertEqual(ar.administrators(self.db, self.config), set())
        await self.notify()
        self.bot.send_message.assert_not_awaited()

    async def test_transient_failure_during_final_check_never_deletes_rules(self):
        await self.notify()
        self.runtime.client = N(get_dialogs=AsyncMock(return_value=[N(id=-123, entity=N(id=123))]), get_permissions=AsyncMock(side_effect=TimeoutError()))
        await ar.handle_callback(self.db, self.query(), self.config, self.apply)
        self.assertEqual(self.manager.get_config(), self.config)
        self.assertEqual(self.row()['state'], 'deleting')

    async def test_recovery_after_config_commit_finishes_idempotently(self):
        await self.notify()
        row = self.row()
        after = ar.remove_rules(self.config, -123)
        ar.update(self.db, row['token'], state='reload_pending', confirmed_by=99)
        await ar.apply_confirmed(self.runtime, row['token'], 99)
        self.assertEqual(self.row()['state'], 'deleted')
        self.assertEqual(self.manager.get_config(), after)

    async def test_two_admin_decisions_only_claim_once(self):
        await self.notify()
        q1, q2 = self.query(), self.query(action='keep')
        decide = AsyncMock(return_value='done')
        await asyncio.gather(ar.handle_callback(self.db, q1, self.config, decide), ar.handle_callback(self.db, q2, self.config, decide))
        decide.assert_awaited_once()
        self.assertEqual(self.row()['state'], 'deleting')

    async def test_failed_delivery_keeps_rules_and_is_backed_off(self):
        self.bot.send_message.side_effect = TimeoutError()
        await self.notify()
        await self.notify()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.manager.get_config(), self.config)

    async def test_final_recheck_recovery_preserves_rules(self):
        await self.notify()
        self.runtime.client = N(get_dialogs=AsyncMock(return_value=[N(id=-123, entity=N(id=123))]), get_permissions=AsyncMock(return_value=N(is_creator=True)))
        await ar.handle_callback(self.db, self.query(), self.config, self.apply)
        self.assertEqual(self.row()['state'], 'resolved')
        self.assertEqual(self.manager.get_config(), self.config)

    async def test_revoked_administrator_and_changed_account_preserve_rules(self):
        await self.notify()
        row = self.row()
        ar.update(self.db, row['token'], state='deleting', confirmed_by=99)
        self.runtime.account = 7
        with self.assertRaisesRegex(RuntimeError, '身份'):
            await ar.apply_confirmed(self.runtime, row['token'], 99)
        self.runtime.account = 42
        self.db.upsert_telegram_controller(user_id=99, display_name='', enabled=False, is_primary=True, role='owner', source='test')
        await ar.apply_confirmed(self.runtime, row['token'], 99)
        self.assertEqual(self.manager.get_config(), self.config)
        self.assertEqual(self.row()['state'], 'kept')


    async def test_readonly_config_is_preserved_and_removal_survives_restart(self):
        await self.notify()
        original = self.manager.config_path.read_bytes()
        self.manager.update_config = lambda *_: self.fail('Read-only config must not be written')
        await ar.handle_callback(self.db, self.query(), self.config, self.apply)
        self.assertEqual(self.manager.config_path.read_bytes(), original)
        restarted = ConfigManager(self.manager.config_path)
        self.assertNotIn(-123, restarted.get_config()['source_cleanup']['chat_ids'])
        self.assertIn(-123, restarted.get_config()['source_cleanup']['exclude_chat_ids'])
        self.assertEqual(self.db.get_setting('chat:-123:dry_run'), '1')
        self.assertEqual(self.db.get_setting('chat:-123:delete_duplicates'), '0')
        self.assertEqual(self.db.get_setting('chat:-123:hide_forward_source'), '0')

    async def test_confirmed_old_applying_intent_recovers_without_writable_mount(self):
        await self.notify()
        row = self.row()
        ar.update(self.db, row['token'], state='applying', confirmed_by=99)
        await self.apply(row['token'], 99)
        self.assertEqual(self.row()['state'], 'deleted')
