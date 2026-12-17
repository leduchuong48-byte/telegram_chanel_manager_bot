from __future__ import annotations

import json
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

from app.services.media_governance import enrollment, tag_caption
from tests import test_source_cleanup_unittest as fixtures
from tests.test_source_cleanup_unittest import FakeClient, message


class GovernanceTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.SourceCleanupTest.asyncSetUp
    asyncTearDown = fixtures.SourceCleanupTest.asyncTearDown
    enqueue = fixtures.SourceCleanupTest.enqueue
    clear_wait = fixtures.SourceCleanupTest.clear_wait
    drain = fixtures.SourceCleanupTest.drain

    async def test_auto_enrollment_is_explicit_and_exclusions_win(self):
        managed = [{'chat_id': -1, 'chat_type': 'supergroup', 'is_active': True, 'bot_can_manage': True},
                   {'chat_id': -2, 'chat_type': 'channel', 'is_active': True, 'bot_can_manage': True},
                   {'chat_id': 3, 'chat_type': 'private', 'is_active': True, 'bot_can_manage': True}]
        config = {'source_cleanup': {'chat_ids': [-9], 'exclude_chat_ids': [-2]}}
        self.assertEqual(enrollment(config, managed), {-9: 'pending_verification', -1: 'pending_enrollment', -2: 'excluded'})
        config['source_cleanup']['auto_enroll_managed'] = True
        self.assertEqual(enrollment(config, managed)[-1], 'pending_verification')

    async def test_discovered_bot_admin_without_user_delete_permission_is_read_only(self):
        self.db.upsert_managed_chat(chat_id=-456, title='new', chat_type='supergroup', source='test', username='', is_active=True, bot_can_manage=True)
        self.config['source_cleanup']['auto_enroll_managed'] = True
        self.r.client = N(get_dialogs=AsyncMock(return_value=[N(id=-456, entity=N(id=456))]),
                          get_permissions=AsyncMock(return_value=N(is_creator=False, is_admin=False)))
        await self.r.check_capabilities()
        self.assertIn(-456, self.r.chat_ids)
        self.assertEqual(self.r.store.chat(42, -456)['capability'], 'read_only')
        self.assertFalse(self.r._write_allowed({'chat_id': -456, 'job_id': ''}))

    async def test_dedupe_scope_does_not_hide_unique_forward_or_delete_policy(self):
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        self.db.set_setting('chat:-123:media_blacklist', 'video')
        self.r.client = FakeClient([message(1)])
        action = self.enqueue([self.r.client.messages[1]])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['operation'], 'keep')
        self.assertFalse(self.r.client.requests)
        self.assertFalse(self.r.client.deletions)

    async def test_preview_persists_candidates_without_telegram_write(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2)])
        job = self.r.submit(-123, dry_run=True, operation_scope='dedupe')
        for _ in range(3):
            await self.r.scan_once()
        rows = self.db._conn.execute('SELECT result,payload FROM source_cleanup_previews WHERE job_id=?', (job,)).fetchall()
        self.assertEqual(len(rows), 2)
        duplicate = next(r for r in rows if r['result'] == 'duplicate')
        self.assertEqual(json.loads(duplicate['payload'])['canonical_ids'], [1])
        self.assertEqual(self.db._conn.execute('SELECT count(*) FROM source_cleanup_actions').fetchone()[0], 0)
        self.assertFalse(self.r.client.requests)

    async def test_alias_only_rewrite_is_a_real_decision(self):
        self.assertEqual(tag_caption('#old', [], aliases={'old': 'new'}, counts=[], count=1), '#new')
        self.assertIsNone(tag_caption('unmatched', [], aliases={}, counts=[], count=3))

    async def test_tags_scope_registers_unchanged_media_without_sending(self):
        self.r.client = FakeClient([message(1, text='')])
        job = self.r.submit(-123, operation_scope='tags')
        for _ in range(2):
            await self.r.scan_once()
        row = self.db._conn.execute('SELECT action_id FROM source_cleanup_actions WHERE job_id=?', (job,)).fetchone()
        await self.drain(row[0])
        observation = self.db._conn.execute('SELECT outcome FROM source_cleanup_observations WHERE source_key=?', ('message:1',)).fetchone()
        self.assertEqual(observation[0], 'unchanged')
        self.assertFalse(self.r.client.requests)

    async def test_tags_copy_edit_verify_before_original_delete_and_retry_is_idempotent(self):
        self.r.client = FakeClient([message(1, text='video')])
        self.db.record_tags(chat_id=-123, tags=['video'])
        async def edit(peer, mid, text, **kwargs):
            self.r.client.messages[mid].message = text
            self.r.client.messages[mid].entities = kwargs['formatting_entities']
            raise TimeoutError('response lost after edit')
        self.r.client.edit_message = AsyncMock(side_effect=edit)
        job = self.r.submit(-123, operation_scope='tags')
        for _ in range(2):
            await self.r.scan_once()
        action = self.db._conn.execute('SELECT action_id FROM source_cleanup_actions WHERE job_id=?', (job,)).fetchone()[0]
        await self.r.work_once()
        self.assertEqual(self.r.store.get(action)['state'], 'retry_wait')
        self.assertIn(1, self.r.client.messages)
        await self.drain(action)
        self.assertEqual(len(self.r.client.requests), 1)
        self.assertEqual(self.r.client.edit_message.await_count, 1)
        self.assertEqual(self.r.store.get(action)['operation'], 'tag')
        self.assertNotIn(1, self.r.client.messages)
        self.assertIn('#video', next(iter(self.r.client.messages.values())).message)

    async def test_tag_copy_corruption_preserves_original(self):
        self.r.client = FakeClient([message(1, text='video')])
        self.db.record_tags(chat_id=-123, tags=['video'])
        self.r.client.edit_message = AsyncMock()  # Does not actually persist the desired caption.
        self.r.settings['auto_tag'] = True
        action = self.enqueue([self.r.client.messages[1]])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'review')
        self.assertIn(1, self.r.client.messages)
        self.assertFalse(self.r.client.deletions)

    async def test_verification_pages_are_stable_and_persist_each_result(self):
        self.r.client = FakeClient([message(i, i, forwarded=False) for i in range(1, 4)])
        actions = []
        for i in range(1, 4):
            action = self.enqueue([message(i + 10, i)])
            self.r.store.update(action, state='done', operation='delete_duplicate', target_ids=json.dumps([i]))
            actions.append(action)
        with patch('app.services.source_cleanup.asyncio.sleep', new=AsyncMock()):
            first = await self.r.verify_completed(2)
            second = await self.r.verify_completed(2, after_action_id=first['next_action_id'])
        self.assertEqual([r['action_id'] for r in first['results'] + second['results']], actions)
        self.assertEqual(first['passed'] + second['passed'], 3)
        self.assertEqual(self.db._conn.execute('SELECT count(*) FROM source_cleanup_verifications').fetchone()[0], 3)

    async def test_inspect_persists_resource_matches_without_caption_disclosure(self):
        self.r.client = FakeClient([message(1), message(2, text='different')])
        self.r.observe_messages(-123, [self.r.client.messages[2]])
        result = await self.r.inspect_message(-123, 1)
        self.assertTrue(result['exists'])
        self.assertEqual({tuple(m['ids']) for m in result['matches']}, {(1,), (2,)})
        self.assertNotIn('caption', json.dumps(result))
        self.assertTrue(self.db.get_setting('source_cleanup:inspection:42:-123:1'))

    async def test_inventory_retires_missing_record_and_resume_keeps_enqueue_range(self):
        self.r.client = FakeClient([message(i, i, forwarded=False) for i in range(1, 152)])
        self.r.observe_messages(-123, [message(999, 888)])
        job = self.r.submit(-123, operation_scope='dedupe')
        for _ in range(2):
            await self.r.scan_once()
        self.assertEqual(self.db._conn.execute("SELECT alive FROM source_cleanup_items WHERE source_key='message:999'").fetchone()[0], 1)
        # Missing rows below the fixed upper bound are retired, later observations are retained.
        self.r.observe_messages(-123, [message(120, 777)])
        self.r.client.messages.pop(120)
        self.db.update_job_status(job, 'cancelled')
        next_job = self.r.submit(-123, operation_scope='dedupe')
        for _ in range(3):
            await self.r.scan_once()
        self.assertEqual(self.db._conn.execute("SELECT alive FROM source_cleanup_items WHERE source_key='message:120'").fetchone()[0], 0)
        self.assertTrue(self.db.get_job_checkpoint(next_job, 'source_inventory'))

    async def test_dedupe_scope_blocks_legacy_inflight_source_copy(self):
        self.r.client = FakeClient([message(1)])
        action = self.enqueue([self.r.client.messages[1]])
        self.r.store.update(action, state='copying', operation='copy')
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'review')
        self.assertFalse(self.r.client.requests)

    async def test_second_tags_run_does_not_copy_or_count_tags_again(self):
        self.r.client = FakeClient([message(1, text='video #old')])
        self.db.set_tag_alias(chat_id=-123, old_tag='old', new_tag='new')
        self.db.set_setting('chat:-123:tag_count', '1')
        async def edit(peer, mid, text, **kwargs):
            self.r.client.messages[mid].message = text
            self.r.client.messages[mid].entities = kwargs['formatting_entities']
        self.r.client.edit_message = AsyncMock(side_effect=edit)
        first = self.r.submit(-123, operation_scope='tags')
        for _ in range(2):
            await self.r.scan_once()
        action = self.db._conn.execute('SELECT action_id FROM source_cleanup_actions WHERE job_id=?', (first,)).fetchone()[0]
        await self.drain(action)
        self.db.update_job_status(first, 'completed')
        second = self.r.submit(-123, operation_scope='tags')
        for _ in range(2):
            await self.r.scan_once()
        await self.r.work_once()
        self.assertEqual(len(self.r.client.requests), 1)
        self.assertEqual(self.r.client.edit_message.await_count, 1)
        self.assertEqual(self.db._conn.execute('SELECT count(*) FROM source_cleanup_observations').fetchone()[0], 2)
        self.assertTrue(second)

    async def test_tags_scope_never_deletes_an_existing_equivalent_message(self):
        self.r.client = FakeClient([message(1, forwarded=False, text='no matching tags'), message(2, text='no matching tags')])
        job = self.r.submit(-123, operation_scope='tags')
        for _ in range(2):
            await self.r.scan_once()
        actions = self.db._conn.execute('SELECT action_id FROM source_cleanup_actions WHERE job_id=?', (job,)).fetchall()
        for action in actions:
            await self.drain(action[0])
        self.assertFalse(self.r.client.deletions)
        self.assertFalse(self.r.client.requests)

    async def test_canary_budget_can_start_after_existing_completed_actions(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2)])
        old = self.enqueue([message(50)])
        self.r.store.update(old, state='done', operation='copy')
        self.config['source_cleanup'].update({'operation_scope': 'dedupe', 'max_write_actions': 1, 'max_write_after_action_id': old})
        self.r.observe_messages(-123, [self.r.client.messages[1]])
        action = self.enqueue([self.r.client.messages[2]])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['operation'], 'delete_duplicate')
        self.assertEqual(self.r.client.deletions, [[2]])

    async def test_verify_floodwait_does_not_advance_past_unchecked_action(self):
        from telethon.errors import FloodWaitError
        self.r.client = FakeClient([])
        action = self.enqueue([message(10)])
        self.r.store.update(action, state='done', operation='delete_duplicate', target_ids='[1]')
        self.r.client.get_messages = AsyncMock(side_effect=FloodWaitError(request=None, capture=2))
        page = await self.r.verify_completed(50)
        self.assertEqual(page['next_action_id'], 0)
        self.assertEqual(page['checked'], 0)
        self.assertTrue(page['has_more'])
        self.assertGreater(self.r.store.next_at('account:42'), 0)

    async def test_legacy_review_pending_can_replan_without_new_send_identity(self):
        original = message(2)
        self.r.client = FakeClient([message(1, forwarded=False), original])
        action = self.enqueue([original])
        identity = self.r.store.get(action)['random_ids']
        self.r.store.update(action, state='review', resume_state='pending')
        self.r.store.enqueue(42, -123, fixtures.unit([original]), replan_keep=True)
        self.assertEqual(self.r.store.get(action)['state'], 'pending')
        self.assertEqual(self.r.store.get(action)['random_ids'], identity)

    async def test_dedupe_inventory_includes_previous_copy_output(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2, forwarded=False)])
        old = self.enqueue([message(50)])
        self.r.store.copied(old, [2])
        self.r.store.update(old, state='done', operation='copy')
        job = self.r.submit(-123, operation_scope='dedupe')
        for _ in range(2):
            await self.r.scan_once()
        row = self.db._conn.execute("SELECT action_id FROM source_cleanup_actions WHERE job_id=? AND source_key='message:2'", (job,)).fetchone()
        self.assertIsNotNone(row)
        await self.drain(row[0])
        self.assertEqual(self.r.store.get(row[0])['operation'], 'delete_duplicate')
        self.assertEqual(self.r.client.deletions, [[2]])

    async def test_each_duplicate_deletion_persists_successful_post_delete_verification(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2)])
        self.r.observe_messages(-123, [self.r.client.messages[1]])
        action = self.enqueue([self.r.client.messages[2]])
        await self.drain(action)
        row = self.db._conn.execute('SELECT * FROM source_cleanup_verifications WHERE action_id=?', (action,)).fetchone()
        self.assertEqual(row['ok'], 1)
        result = json.loads(row['payload'])
        self.assertEqual(result['stage'], 'duplicate_post_delete')
        self.assertTrue(result['source_absent'])
        self.assertEqual(result['kept_ids'], [1])
        self.assertEqual(self.r.store.get(action)['state'], 'done')
        self.assertFalse(self.r._paused)

    async def test_changed_retained_content_after_delete_preserves_done_and_persistently_pauses(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2), message(3)])
        self.r.observe_messages(-123, [self.r.client.messages[1]])
        action = self.enqueue([self.r.client.messages[2]])
        another = self.enqueue([self.r.client.messages[3]])
        delete = self.r.client.delete_messages
        async def mutate_after_delete(*args, **kwargs):
            await delete(*args, **kwargs)
            self.r.client.messages[1].message = 'changed after delete'
        self.r.client.delete_messages = mutate_after_delete
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'done')
        self.assertNotIn(2, self.r.client.messages)
        self.assertTrue(self.r._paused)
        result = json.loads(self.db._conn.execute('SELECT payload FROM source_cleanup_verifications WHERE action_id=?', (action,)).fetchone()[0])
        self.assertFalse(result['ok'])
        self.assertTrue(result['source_absent'])
        self.assertGreater(self.r.store.next_at('pause:source_cleanup'), 0)
        self.r._paused = False  # Manual in-memory resume must not bypass unresolved verification.
        self.assertFalse(await self.r.work_once())
        self.assertEqual(self.r.store.get(another)['state'], 'pending')

    async def test_post_delete_floodwait_recovers_through_audit_without_repeating_deletion(self):
        from telethon.errors import FloodWaitError
        self.r.client = FakeClient([message(1, forwarded=False), message(2)])
        self.r.observe_messages(-123, [self.r.client.messages[1]])
        action = self.enqueue([self.r.client.messages[2]])
        get_messages = self.r.client.get_messages
        async def rate_limit_retained_after_delete(peer, **kwargs):
            if kwargs.get('ids') == [1] and 2 not in self.r.client.messages:
                raise FloodWaitError(request=None, capture=2)
            return await get_messages(peer, **kwargs)
        self.r.client.get_messages = rate_limit_retained_after_delete
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'done')
        row = self.db._conn.execute('SELECT payload FROM source_cleanup_verifications WHERE action_id=?', (action,)).fetchone()
        result = json.loads(row[0])
        self.assertEqual(result['status'], 'retry_wait')
        self.assertTrue(result['source_absent'])
        self.assertTrue(result['retry_after'])
        self.assertTrue(self.r._paused)
        self.r.client.get_messages = get_messages
        with patch('app.services.source_cleanup.asyncio.sleep', new=AsyncMock()):
            audit = await self.r.verify_completed()
        self.assertEqual(audit['passed'], 1)
        self.assertEqual(self.r._unresolved_post_delete_verifications(), [])
        self.assertEqual(json.loads(self.db.get_setting('source_cleanup:verification_pause:42'))['state'], 'resolved')
        self.assertTrue(self.r._paused)  # Explicit operator resume remains necessary.
        self.assertEqual(self.r.client.deletions, [[2]])

    async def test_post_delete_missing_album_member_fails_full_unit_verification(self):
        kept = [message(1, 9, forwarded=False, group=50), message(2, 10, forwarded=False, group=50)]
        removed = [message(3, 9, group=60), message(4, 10, group=60)]
        self.r.client = FakeClient([*kept, *removed])
        self.r.observe_messages(-123, kept)
        action = self.enqueue(removed)
        delete = self.r.client.delete_messages
        async def drop_retained_member(*args, **kwargs):
            await delete(*args, **kwargs)
            self.r.client.messages.pop(2)
        self.r.client.delete_messages = drop_retained_member
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'done')
        self.assertTrue(self.r._paused)
        self.assertEqual(self.db._conn.execute('SELECT ok FROM source_cleanup_verifications WHERE action_id=?', (action,)).fetchone()[0], 0)

    async def test_restart_after_done_before_post_delete_read_blocks_new_writes(self):
        from app.services.source_cleanup import SourceCleanupRuntime
        from tg_media_dedupe_bot.source_cleanup_store import encode
        self.r.client = FakeClient([message(1, forwarded=False), message(3)])
        action = self.enqueue([message(2)])
        self.r.store.update(action, state='done', operation='delete_duplicate', target_ids='[1]')
        self.db._conn.execute('INSERT INTO source_cleanup_verifications VALUES(?,?,?,?)',
                              (action, 0, encode({'stage': 'duplicate_post_delete', 'source_absent': True, 'status': 'pending'}), 1))
        self.db._conn.commit()
        self.r = SourceCleanupRuntime(self.db, N(get_config=lambda: self.config))
        self.r.account = 42
        self.r.chat_ids = [-123]
        self.r.entities = {-123: N(id=123)}
        self.r.client = FakeClient([message(1, forwarded=False), message(3)])
        self.enqueue([self.r.client.messages[3]])
        self.assertFalse(await self.r.work_once())
        self.assertTrue(self.r._paused)
        self.assertFalse(self.r.client.deletions)
        with patch('app.services.source_cleanup.asyncio.sleep', new=AsyncMock()):
            result = await self.r.verify_completed()
        self.assertEqual(result['passed'], 1)
        self.assertEqual(self.r.store.get(action)['state'], 'done')

    async def test_dedupe_can_remove_verified_plain_media_sent_by_own_bot(self):
        from telethon import types
        self.config['bot']['bot_token'] = '777:test'
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        kept = message(1, forwarded=False)
        duplicate = message(2, forwarded=False)
        kept.from_id = types.PeerUser(777)
        duplicate.from_id = types.PeerUser(777)
        self.r.client = FakeClient([kept, duplicate])
        self.r.observe_messages(-123, [kept])
        action = self.enqueue([duplicate])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['operation'], 'delete_duplicate')
        self.assertEqual(self.r.client.deletions, [[2]])
        self.assertIn(1, self.r.client.messages)
        self.assertEqual(self.db._conn.execute('SELECT ok FROM source_cleanup_verifications WHERE action_id=?', (action,)).fetchone()[0], 1)

    async def test_bot_menu_with_media_is_still_protected_in_dedupe_scope(self):
        from telethon import types
        self.config['bot']['bot_token'] = '777:test'
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        kept = message(1, forwarded=False)
        duplicate = message(2, forwarded=False)
        duplicate.from_id = types.PeerUser(777)
        duplicate.reply_markup = types.ReplyInlineMarkup(rows=[types.KeyboardButtonRow(buttons=[types.KeyboardButtonCallback(text='menu', data=b'menu')])])
        self.r.client = FakeClient([kept, duplicate])
        self.r.observe_messages(-123, [kept])
        action = self.enqueue([duplicate])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['operation'], 'keep')
        self.assertIn(2, self.r.client.messages)
        self.assertFalse(self.r.client.deletions)

    async def test_own_bot_media_command_pin_and_protected_flags_remain_protected(self):
        from telethon import types
        self.config['bot']['bot_token'] = '777:test'
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        for flag in ('command', 'pinned', 'noforwards'):
            with self.subTest(flag=flag):
                mid = 10 + len(self.r.store.report(42)['actions'])
                kept = message(mid, resource=mid, forwarded=False)
                duplicate = message(mid + 100, resource=mid, forwarded=False)
                duplicate.from_id = types.PeerUser(777)
                if flag == 'command':
                    duplicate.entities = [types.MessageEntityBotCommand(offset=0, length=4)]
                    duplicate.message = kept.message = '/menu'
                    kept.entities = list(duplicate.entities)
                else:
                    setattr(duplicate, flag, True)
                self.r.client = FakeClient([kept, duplicate])
                self.r.observe_messages(-123, [kept])
                action = self.enqueue([duplicate])
                await self.drain(action)
                self.assertEqual(self.r.store.get(action)['operation'], 'keep')
                self.assertFalse(self.r.client.deletions)

    async def test_own_bot_media_identity_protection_is_unchanged_outside_dedupe(self):
        from telethon import types
        self.config['bot']['bot_token'] = '777:test'
        for scope in ('cleanup', 'tags'):
            with self.subTest(scope=scope):
                self.config['source_cleanup']['operation_scope'] = scope
                mid = 20 if scope == 'cleanup' else 30
                kept = message(mid, forwarded=False)
                duplicate = message(mid + 1, forwarded=False)
                duplicate.from_id = types.PeerUser(777)
                self.r.client = FakeClient([kept, duplicate])
                self.r.observe_messages(-123, [kept])
                action = self.enqueue([duplicate])
                await self.drain(action)
                self.assertEqual(self.r.store.get(action)['operation'], 'keep')
                self.assertFalse(self.r.client.deletions)

    async def test_dedupe_final_read_rechecks_own_bot_menu_protection(self):
        from telethon import types
        self.config['bot']['bot_token'] = '777:test'
        self.config['source_cleanup']['operation_scope'] = 'dedupe'
        kept = message(1, forwarded=False)
        duplicate = message(2, forwarded=False)
        duplicate.from_id = types.PeerUser(777)
        self.r.client = FakeClient([kept, duplicate])
        self.r.observe_messages(-123, [kept])
        action = self.enqueue([duplicate])
        read = self.r.client.get_messages
        source_reads = 0
        async def add_menu_on_final_read(peer, **kwargs):
            nonlocal source_reads
            if kwargs.get('ids') == [2]:
                source_reads += 1
                if source_reads > 1:
                    duplicate.reply_markup = types.ReplyInlineMarkup(rows=[])
            return await read(peer, **kwargs)
        self.r.client.get_messages = add_menu_on_final_read
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)['state'], 'cancelled')
        self.assertFalse(self.r.client.deletions)
