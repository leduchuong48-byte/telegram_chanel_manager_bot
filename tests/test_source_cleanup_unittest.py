from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as N

from telethon import functions, types

from app.services.source_cleanup import SourceCleanupRuntime
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.source_cleanup_store import CleanupStore, encode, unit


def message(mid: int, resource: int = 9, *, forwarded=True, group=None, text="caption"):
    d = types.Document(
        id=resource,
        access_hash=1,
        file_reference=b"x",
        date=datetime(2025, 1, 1, tzinfo=timezone.utc),
        mime_type="video/mp4",
        size=100,
        dc_id=1,
        attributes=[],
    )
    return types.Message(
        id=mid,
        peer_id=types.PeerChat(123),
        date=datetime(2025, 1, 1, tzinfo=timezone.utc),
        message=text,
        media=types.MessageMediaDocument(document=d),
        grouped_id=group,
        fwd_from=types.MessageFwdHeader(date=datetime(2025, 1, 1, tzinfo=timezone.utc))
        if forwarded
        else None,
    )


class FakeClient:
    def __init__(self, messages):
        self.messages = {m.id: m for m in messages}
        self.sent = {}
        self.requests = []
        self.deletions = []
        self.copy_timeout = False
        self.delete_timeout = False
        self.delete_fail = False
        self.partial = False

    def is_connected(self):
        return True

    async def get_messages(self, peer, *, ids=None, limit=None, **kwargs):
        if ids is not None:
            return [self.messages.get(mid) for mid in ids]
        ms = sorted(
            self.messages.values(),
            key=lambda m: m.id,
            reverse=not kwargs.get("reverse", False),
        )
        ms = [
            m
            for m in ms
            if m.id > kwargs.get("min_id", 0) and m.id < kwargs.get("max_id", 10**10)
        ]
        return ms[:limit] if limit else ms

    async def __call__(self, request):
        assert isinstance(request, functions.messages.ForwardMessagesRequest)
        self.requests.append(request)
        updates = []
        for source, rid in zip(request.id, request.random_id):
            if self.partial and len(updates):
                break
            if rid not in self.sent:
                m = copy.copy(self.messages[source])
                m.id = 100000 + len(self.sent)
                m.fwd_from = None
                if m.grouped_id:
                    m.grouped_id = 999 if len(request.id) > 1 else None
                self.sent[rid] = m
                self.messages[m.id] = m
            updates.append(types.UpdateMessageID(id=self.sent[rid].id, random_id=rid))
        if self.copy_timeout:
            self.copy_timeout = False
            raise TimeoutError("response lost")
        return N(updates=updates)

    async def delete_messages(self, peer, ids, *, revoke):
        assert revoke is True
        self.deletions.append(ids)
        if self.delete_fail:
            raise OSError("delete network failure")
        for mid in ids:
            self.messages.pop(mid, None)
        if self.delete_timeout:
            self.delete_timeout = False
            raise TimeoutError("delete response lost")


class SourceCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "bot.db"
        self.db = Database(self.path)
        self.config = {
            "bot": {"dry_run": False, "delete_duplicates": True},
            "source_cleanup": {
                "enabled": True,
                "chat_ids": [-123],
                "chat_rate": 100000,
                "account_rate": 100000,
            },
        }
        self.r = SourceCleanupRuntime(self.db, N(get_config=lambda: self.config))
        self.r.account = 42
        self.r.chat_ids = [-123]
        self.r.entities = {-123: N(id=123)}
        self.r.store.chat(42, -123, capability="ready", inventory_complete=1)

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def enqueue(self, ms, account=42):
        return self.r.store.enqueue(account, -123, unit(ms))

    def clear_wait(self, action):
        self.db._conn.execute("DELETE FROM source_cleanup_schedule")
        self.db._conn.commit()
        self.r.store.update(action, next_run_at=0)

    async def drain(self, action):
        for _ in range(8):
            self.clear_wait(action)
            await self.r.work_once()
            if self.r.store.get(action)["state"] in {
                "done",
                "review",
                "blocked",
                "source_gone",
            }:
                break

    async def test_historical_basic_group_copy_then_delete_uses_user_ids(self):
        ms = [message(700)]
        self.r.client = FakeClient(ms)
        action = self.enqueue(ms)
        self.db.add_pending_deletion(
            chat_id=-123, message_id=700, media_key="bot-namespace", reason="old"
        )
        await self.drain(action)
        row = self.r.store.get(action)
        self.assertEqual(row["state"], "done")
        self.assertEqual(self.r.client.requests[0].id, [700])
        self.assertEqual(self.r.client.deletions, [[700]])
        self.assertEqual(len(self.db.list_pending_deletions(chat_id=-123, limit=5)), 1)
        self.assertIsNone(self.r.client.messages.get(700))
        self.assertFalse(next(iter(self.r.client.sent.values())).fwd_from)

    async def test_menu_text_and_video_explanations_survive_legacy_text_blacklist(self):
        self.db.set_setting('chat:-123:media_blacklist', 'text')
        for mid, text in enumerate(['/menu', '管理面板', '视频说明 https://example.org/reference'], 60):
            msg = message(mid, forwarded=False, text=text)
            msg.media = None
            msg.reply_to = types.MessageReplyHeader(reply_to_msg_id=50)
            self.r.client = FakeClient([msg])
            action = self.enqueue([msg])
            await self.drain(action)
            self.assertEqual(self.r.client.deletions, [], text)
            self.assertEqual(self.r.store.get(action)['operation'], 'keep')

    async def test_forwarded_reference_link_is_not_an_ad(self):
        msg = message(71, text='参考说明 https://example.org/manual')
        self.db.set_setting('chat:-123:hide_forward_source', '0')
        self.r.client = FakeClient([msg])
        await self.drain(self.enqueue([msg]))
        self.assertEqual(self.r.client.deletions, [])

    async def test_ad_keyword_requires_review(self):
        self.db.add_text_block_keyword('明确广告')
        msg = message(74, text='明确广告 https://example.org')
        self.r.client = FakeClient([msg])
        action = self.enqueue([msg])
        await self.drain(action)
        self.assertEqual(self.r.client.deletions, [])
        self.assertEqual(self.r.store.get(action)['state'], 'review')

    async def test_own_bot_panel_identity_protected_even_when_forwarded(self):
        self.config['bot']['bot_token'] = '777:test'
        msg = message(75)
        msg.from_id = types.PeerUser(777)
        self.db.set_setting('chat:-123:media_blacklist', 'video')
        self.r.client = FakeClient([msg])
        action = self.enqueue([msg])
        await self.drain(action)
        self.assertEqual(self.r.client.deletions, [])
        self.assertEqual(self.r.store.get(action)['note'], 'protected:own_bot')

    async def test_same_video_with_different_reply_context_is_kept(self):
        kept = message(76, forwarded=False)
        new = message(77, forwarded=False)
        kept.reply_to = types.MessageReplyHeader(reply_to_msg_id=10)
        new.reply_to = types.MessageReplyHeader(reply_to_msg_id=20)
        self.r.client = FakeClient([kept, new])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([new])
        await self.drain(action)
        self.assertEqual(self.r.client.deletions, [])
        self.assertEqual(self.r.store.get(action)['operation'], 'keep')

    async def test_text_blacklist_migration_is_idempotent(self):
        from tg_media_dedupe_bot.message_policy import migrate_text_blacklist
        self.db.set_setting('chat:-123:media_blacklist', '["audio", "text", "photo"]')
        for _ in range(2):
            self.assertEqual(migrate_text_blacklist(self.db, -123), {'audio', 'photo'})
        self.assertEqual(self.db.get_setting('migration:preserve_text_v1:-123:media_blacklist'), '["audio", "text", "photo"]')
        self.assertEqual(len(self.db.list_deletion_events(chat_id=-123)), 1)

    async def test_legacy_text_delete_reservation_is_cancelled(self):
        msg = message(72, forwarded=False, text='视频补充说明')
        msg.media = None
        self.db.set_setting('chat:-123:media_blacklist', 'text')
        self.r.client = FakeClient([msg])
        action = self.enqueue([msg])
        self.r.store.update(action, state='delete_pending', operation='delete_policy')
        await self.drain(action)
        self.assertEqual(self.r.client.deletions, [])
        self.assertEqual(self.r.store.get(action)['state'], 'cancelled')

    async def test_pause_during_source_read_prevents_delete(self):
        msg = message(73)
        self.r.client = FakeClient([msg])
        action = self.enqueue([msg])
        self.r.store.update(action, state='delete_pending', operation='delete_policy')
        self.db.set_setting('chat:-123:media_blacklist', 'video')
        read = self.r.read

        async def pause_on_read(chat, ids):
            values = await read(chat, ids)
            self.r._paused = True
            return values

        self.r.read = pause_on_read
        await self.r.work_once()
        self.assertEqual(self.r.client.deletions, [])

    async def test_stale_delete_rechecks_observation_mode_after_restart(self):
        msg = message(78, forwarded=False)
        self.r.client = FakeClient([msg])
        action = self.enqueue([msg])
        self.r.store.update(action, state='delete_pending', operation='delete_policy')
        self.db.set_setting('chat:-123:media_blacklist', 'video')
        self.db.set_setting('chat:-123:dry_run', '1')
        # The action and policy survive a fresh runtime instance.
        runtime = SourceCleanupRuntime(self.db, N(get_config=lambda: self.config))
        runtime.account = 42
        runtime.chat_ids = [-123]
        runtime.entities = self.r.entities
        runtime.client = self.r.client
        await runtime.work_once()
        self.assertEqual(runtime.client.deletions, [])
        self.db.set_setting('chat:-123:dry_run', '0')
        self.clear_wait(action)
        await runtime.work_once()
        self.assertEqual(runtime.client.deletions, [[78]])

    async def test_duplicate_updates_have_one_persisted_request_identity(self):
        ms = [message(1)]
        a = self.enqueue(ms)
        b = self.enqueue(ms)
        self.assertEqual(a, b)
        self.assertEqual(
            self.r.store.get(a)["random_ids"], self.r.store.get(b)["random_ids"]
        )
        self.enqueue(ms, account=43)
        self.assertEqual(
            self.db._conn.execute(
                "select count(*) from source_cleanup_actions"
            ).fetchone()[0],
            2,
        )

    async def test_lost_send_response_reuses_random_id_across_restart(self):
        ms = [message(1)]
        fake = FakeClient(ms)
        fake.copy_timeout = True
        self.r.client = fake
        a = self.enqueue(ms)
        await self.r.work_once()
        self.assertEqual(self.r.store.get(a)["state"], "retry_wait")
        randoms = self.r.store.get(a)["random_ids"]
        self.db.close()
        self.db = Database(self.path)
        self.r = SourceCleanupRuntime(self.db, N(get_config=lambda: self.config))
        self.r.account = 42
        self.r.chat_ids = [-123]
        self.r.entities = {-123: N(id=123)}
        self.r.client = fake
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "done")
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(json.loads(randoms), fake.requests[0].random_id)
        self.assertEqual(fake.requests[0].random_id, fake.requests[1].random_id)

    async def test_delete_failure_only_retries_delete(self):
        ms = [message(1)]
        fake = FakeClient(ms)
        fake.delete_fail = True
        self.r.client = fake
        a = self.enqueue(ms)
        await self.r.work_once()
        self.clear_wait(a)
        await self.r.work_once()
        self.assertEqual(self.r.store.get(a)["resume_state"], "delete_pending")
        fake.delete_fail = False
        await self.drain(a)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(self.r.store.get(a)["state"], "done")

    async def test_delete_timeout_but_already_deleted_completes(self):
        ms = [message(1)]
        fake = FakeClient(ms)
        fake.delete_timeout = True
        self.r.client = fake
        a = self.enqueue(ms)
        await self.r.work_once()
        self.clear_wait(a)
        await self.r.work_once()
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "done")
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(len(fake.deletions), 1)

    async def test_complete_album_preserves_group_and_all_mappings(self):
        ms = [message(1, 9, group=20), message(2, 10, group=20)]
        self.r.client = FakeClient(ms)
        a = self.enqueue(ms)
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "done")
        targets = json.loads(self.r.store.get(a)["target_ids"])
        self.assertEqual(len(targets), 2)
        self.assertTrue(self.r.store.is_output(42, -123, targets))
        self.assertEqual(self.r.client.deletions, [[1, 2]])

    async def test_partial_copy_never_deletes_original_album(self):
        ms = [message(1, 9, group=20), message(2, 10, group=20)]
        self.r.client = FakeClient(ms)
        self.r.client.partial = True
        a = self.enqueue(ms)
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "review")
        self.assertEqual(self.r.client.deletions, [])

    async def test_duplicate_checks_existing_clean_canonical(self):
        original = message(1)
        canonical = message(2, forwarded=False)
        self.r.client = FakeClient([original, canonical])
        self.r.store.observe(42, -123, unit([canonical]))
        a = self.enqueue([original])
        await self.drain(a)
        self.assertEqual(self.r.client.requests, [])
        self.assertEqual(self.r.client.deletions, [[1]])
        self.assertEqual(self.r.store.get(a)["operation"], "delete_duplicate")

    async def test_partial_album_overlap_is_retained(self):
        existing = message(1, 9, forwarded=False)
        album = [
            message(2, 9, group=20, forwarded=False),
            message(3, 10, group=20, forwarded=False),
        ]
        self.r.client = FakeClient([existing, *album])
        self.r.store.observe(42, -123, unit([existing]))
        a = self.enqueue(album)
        await self.drain(a)
        self.assertEqual(self.r.client.deletions, [])

    async def test_missing_canonical_does_not_delete_only_copy(self):
        old = message(1, forwarded=False)
        new = message(2)
        self.r.store.observe(42, -123, unit([old]))
        self.r.client = FakeClient([new])
        a = self.enqueue([new])
        await self.drain(a)
        self.assertIn(
            self.r.store.get(a)["state"], {"done", "copied", "delete_pending"}
        )
        self.assertEqual(len(self.r.client.sent), 1)

    async def test_deleted_copy_preserves_original(self):
        self.config["source_cleanup"]["account_rate"] = 1
        ms = [message(1)]
        self.r.client = FakeClient(ms)
        a = self.enqueue(ms)
        await self.r.work_once()
        for m in list(self.r.client.sent.values()):
            self.r.client.messages.pop(m.id)
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "review")
        self.assertIn(1, self.r.client.messages)

    async def test_gv_dedupe_switch_and_source_hide_are_independent(self):
        self.db.set_setting("chat:-123:delete_duplicates", "0")
        ms = [message(1)]
        self.r.client = FakeClient(ms)
        a = self.enqueue(ms)
        await self.drain(a)
        self.assertEqual(len(self.r.client.sent), 1)
        self.assertEqual(self.r.store.get(a)["state"], "done")

    async def test_floodwait_persists_account_cooldown(self):
        class FloodWaitError(Exception):
            seconds = 35

        ms = [message(1)]

        async def fail(request):
            raise FloodWaitError()

        class FloodClient(FakeClient):
            async def __call__(self, request):
                return await fail(request)

        self.r.client = FloodClient(ms)
        a = self.enqueue(ms)
        await self.r.work_once()
        self.assertEqual(self.r.store.get(a)["state"], "retry_wait")
        self.assertGreater(self.r.store.next_at("account:42"), time.time() + 34)

    async def test_permissions_block_writes_and_other_account_is_not_picked(self):
        ms = [message(1)]
        self.r.client = FakeClient(ms)
        self.enqueue(ms)
        self.r.store.chat(42, -123, capability="blocked")
        self.assertFalse(await self.r.work_once())
        self.assertEqual(self.r.client.requests, [])

    async def test_pinned_and_changed_content_are_preserved(self):
        ms = [message(1)]
        self.r.client = FakeClient(ms)
        a = self.enqueue(ms)
        ms[0].message = "edited"
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "review")
        self.assertEqual(self.r.client.deletions, [])

    async def test_deduplication_must_preserve_original_description(self):
        kept = message(1, 9, forwarded=False, text="Other description")
        original = message(2, 9, forwarded=True, text="Original description")
        self.r.client = FakeClient([kept, original])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([original])
        await self.drain(action)
        self.assertTrue(
            any(
                m.message == "Original description"
                for m in self.r.client.messages.values()
            ),
            "Deleting duplicate media must not discard its different description",
        )

    async def test_same_media_different_format_is_not_deleted_as_duplicate(self):
        kept = message(1, 9, forwarded=False)
        original = message(2, 9)
        original.entities = [types.MessageEntityBold(offset=0, length=7)]
        self.r.client = FakeClient([kept, original])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([original])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "copy")
        self.assertTrue(
            any(m.entities == original.entities for m in self.r.client.sent.values())
        )

    async def test_canonical_finds_matching_caption_beyond_other_caption(self):
        wrong = message(1, 9, forwarded=False, text="Other description")
        right = message(2, 9, forwarded=False, text="Original description")
        original = message(3, 9, text="Original description")
        self.r.client = FakeClient([wrong, right, original])
        for m in (wrong, right):
            self.r.store.observe(42, -123, unit([m]))
        action = self.enqueue([original])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "delete_duplicate")
        self.assertEqual(json.loads(self.r.store.get(action)["target_ids"]), [2])
        self.assertEqual(self.r.client.requests, [])

    async def test_legacy_duplicate_deletion_is_replanned_when_caption_differs(self):
        kept = message(1, 9, forwarded=False, text="Other description")
        original = message(2, 9, text="Original description")
        self.r.client = FakeClient([kept, original])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([original])
        randoms = self.r.store.get(action)["random_ids"]
        self.r.store.update(
            action,
            state="delete_pending",
            operation="delete_duplicate",
            canonical_key="message:1",
            target_ids="[1]",
        )
        await self.r.work_once()
        self.assertEqual(self.r.client.deletions, [])
        self.assertEqual(self.r.store.get(action)["state"], "pending")
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "copy")
        self.assertEqual(self.r.store.get(action)["random_ids"], randoms)
        self.assertTrue(
            any(
                m.message == "Original description"
                for m in self.r.client.messages.values()
            )
        )

    async def test_nonforwarded_different_description_is_kept(self):
        kept = message(1, 9, forwarded=False, text="Other description")
        original = message(2, 9, forwarded=False, text="Original description")
        self.r.client = FakeClient([kept, original])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([original])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "keep")
        self.assertIn(2, self.r.client.messages)
        self.assertEqual(self.r.client.requests, [])

    async def test_duplicate_audit_checks_original_description(self):
        kept = message(1, 9, forwarded=False, text="Other description")
        original = message(2, 9, text="Original description")
        self.r.client = FakeClient([kept])
        action = self.enqueue([original])
        self.r.store.update(
            action,
            state="done",
            operation="delete_duplicate",
            canonical_key="message:1",
            target_ids="[1]",
        )
        audit = await self.r.verify_completed(1)
        self.assertEqual(audit["passed"], 0)
        self.assertIn(
            "保留副本说明文字、格式或上下文不同", audit["results"][0]["errors"]
        )

    async def test_album_caption_variants_are_preserved_together(self):
        kept = [
            message(1, 9, group=10, forwarded=False, text="A"),
            message(2, 10, group=10, forwarded=False, text="B"),
        ]
        original = [
            message(3, 9, group=20, text="C"),
            message(4, 10, group=20, text="D"),
        ]
        self.r.client = FakeClient([*kept, *original])
        self.r.store.observe(42, -123, unit(kept))
        action = self.enqueue(original)
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "copy")
        self.assertEqual([m.message for m in self.r.client.sent.values()], ["C", "D"])
        self.assertEqual(len({m.grouped_id for m in self.r.client.sent.values()}), 1)

    async def test_same_media_in_different_forum_topic_is_not_deduplicated(self):
        kept = message(1, 9, forwarded=False)
        original = message(2, 9)
        kept.reply_to = types.MessageReplyHeader(
            reply_to_msg_id=10, reply_to_top_id=10, forum_topic=True
        )
        original.reply_to = types.MessageReplyHeader(
            reply_to_msg_id=20, reply_to_top_id=20, forum_topic=True
        )
        self.r.client = FakeClient([kept, original])
        self.r.store.observe(42, -123, unit([kept]))
        action = self.enqueue([original])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["operation"], "copy")
        self.assertEqual(self.r.client.requests[0].top_msg_id, 20)

    async def test_audit_can_isolate_new_release_from_legacy_caption_loss(self):
        kept = message(1, 9, forwarded=False, text="Other description")
        old = message(2, 9, text="Original description")
        self.r.client = FakeClient([kept, message(3, 10)])
        legacy = self.enqueue([old])
        self.r.store.update(
            legacy, state="done", operation="delete_duplicate", target_ids="[1]"
        )
        cutoff = time.time()
        fresh = self.enqueue([self.r.client.messages[3]])
        await self.drain(fresh)
        audit = await self.r.verify_completed(5, completed_after=cutoff)
        self.assertEqual(audit["checked"], 1)
        self.assertEqual(audit["passed"], 1)
        self.assertEqual(audit["results"][0]["action_id"], fresh)

    async def test_paused_parent_stops_queued_history_actions(self):
        a = self.enqueue([message(1)])
        job = self.r.submit(-123)
        self.db.update_job_status(job, "paused")
        self.db._conn.execute(
            "update source_cleanup_actions set job_id=? where action_id=?", (job, a)
        )
        self.db._conn.commit()
        self.r.client = FakeClient([message(1)])
        self.assertFalse(await self.r.work_once())
        self.assertEqual(self.r.client.requests, [])

    async def test_late_album_members_preserve_existing_random_ids(self):
        one = message(1, 9, group=20)
        two = message(2, 10, group=20)
        action = self.enqueue([one])
        before = json.loads(self.r.store.get(action)["random_ids"])
        again = self.enqueue([one, two])
        after = json.loads(self.r.store.get(action)["random_ids"])
        self.assertEqual(action, again)
        self.assertEqual(before[0], after[0])
        self.assertEqual(len(after), 2)

    async def test_album_cannot_grow_after_send_was_attempted(self):
        one = message(1, 9, group=20)
        two = message(2, 10, group=20)
        action = self.enqueue([one])
        self.r.store.update(action, state="copying")
        before = self.r.store.get(action)["random_ids"]
        self.enqueue([one, two])
        self.assertEqual(self.r.store.get(action)["random_ids"], before)

    async def test_partial_album_note_is_reported(self):
        old = message(1, 9, forwarded=False)
        album = [
            message(2, 9, group=20, forwarded=False),
            message(3, 10, group=20, forwarded=False),
        ]
        self.r.client = FakeClient([old, *album])
        self.r.store.observe(42, -123, unit([old]))
        action = self.enqueue(album)
        await self.drain(action)
        self.assertIn("局部重复", self.r.store.get(action)["note"])

    async def test_inventory_dry_run_never_creates_write_actions(self):
        self.r.client = FakeClient([message(1), message(2)])
        job = self.r.submit(-123, dry_run=True)
        for _ in range(4):
            await self.r.scan_once()
        self.assertEqual(self.db.get_job(job)["status"], "completed")
        self.assertEqual(self.r.store.report(42)["counts"], {})
        self.assertEqual(self.r.client.requests, [])
        self.assertEqual(self.r.client.deletions, [])

    async def test_inventory_cursor_survives_restart(self):
        fake = FakeClient([message(i, i) for i in range(1, 151)])
        self.r.client = fake
        job = self.r.submit(-123)
        await self.r.scan_once()
        checkpoint = self.db.get_job_checkpoint(job, "source_inventory")
        self.assertEqual(json.loads(checkpoint["cursor_json"])["cursor"], 100)
        self.db.close()
        self.db = Database(self.path)
        self.r = SourceCleanupRuntime(self.db, N(get_config=lambda: self.config))
        self.r.account = 42
        self.r.chat_ids = [-123]
        self.r.entities = {-123: N(id=123)}
        self.r.client = fake
        await self.r.scan_once()
        checkpoint = self.db.get_job_checkpoint(job, "source_inventory")
        self.assertEqual(json.loads(checkpoint["cursor_json"])["cursor"], 150)
        self.assertEqual(self.r.store.report(42)["chats"][0]["total_units"], 150)

    async def test_inventory_skips_clean_unique_but_queues_duplicate_and_forwarded(
        self,
    ):
        self.r.client = FakeClient(
            [
                message(1, 9, forwarded=False),
                message(2, 9, forwarded=False),
                message(3, 10),
            ]
        )
        job = self.r.submit(-123)
        for _ in range(3):
            await self.r.scan_once()
        rows = self.db._conn.execute(
            "SELECT source_key FROM source_cleanup_actions WHERE job_id=?", (job,)
        ).fetchall()
        self.assertEqual({r[0] for r in rows}, {"message:2", "message:3"})
        self.assertEqual(self.r.store.report(42)["chats"][0]["total_units"], 3)

    async def test_completed_audit_detects_missing_copy(self):
        self.r.client = FakeClient([message(1)])
        action = self.enqueue([self.r.client.messages[1]])
        await self.drain(action)
        audit = await self.r.verify_completed(1)
        self.assertEqual(audit["passed"], 1)
        target = json.loads(self.r.store.get(action)["target_ids"])[0]
        self.r.client.messages.pop(target)
        audit = await self.r.verify_completed(1)
        self.assertEqual(audit["passed"], 0)
        self.assertIn("保留副本不完整", audit["results"][0]["errors"])

    async def test_basic_group_album_uses_chat_history_when_account_ids_have_gaps(self):
        ms = [message(i, i, group=20) for i in (1, 50, 101)]
        self.r.client = FakeClient(ms)
        self.r.entities[-123] = types.Chat(
            id=123,
            title="test",
            photo=types.ChatPhotoEmpty(),
            participants_count=1,
            date=datetime.now(timezone.utc),
            version=1,
        )
        complete = await self.r.complete_album(-123, [ms[1]])
        self.assertEqual([m.id for m in complete], [1, 50, 101])

    async def test_single_surviving_album_member_can_be_copied_as_single(self):
        m = message(1, group=20)
        self.r.client = FakeClient([m])
        action = self.enqueue([m])
        await self.drain(action)
        self.assertEqual(self.r.store.get(action)["state"], "done")
        self.assertEqual(
            unit([m])["signature"], unit([message(2, forwarded=False)])["signature"]
        )

    async def test_account_cooldown_prevents_read_rpc_and_attempt_growth(self):
        self.r.client = FakeClient([message(1)])
        action = self.enqueue([self.r.client.messages[1]])
        self.r.store.defer_scope("account:42", time.time() + 100)
        self.assertFalse(await self.r.work_once())
        self.assertEqual(self.r.store.get(action)["state"], "pending")
        self.assertEqual(self.r.store.get(action)["attempts"], 0)
        self.assertEqual(self.r.client.requests, [])

    async def test_singleton_migration_keeps_copy_identity_and_recovered_target(self):
        m = message(1, group=20)
        action = self.enqueue([m])
        self.r.store.copied(action, [999])
        before = self.r.store.get(action)
        value = json.loads(before["payload"])
        value["signature"] = hashlib.sha256(
            encode(["album", ["document:9"]]).encode()
        ).hexdigest()
        self.db._conn.execute(
            "UPDATE source_cleanup_actions SET payload=? WHERE action_id=?",
            (encode(value), action),
        )
        self.db._conn.execute(
            "UPDATE source_cleanup_items SET payload=?,signature=?",
            (encode(value), value["signature"]),
        )
        self.db._conn.execute(
            "DELETE FROM source_cleanup_schedule WHERE scope='migration:source_cleanup_singleton_v1'"
        )
        self.db._conn.commit()
        store = CleanupStore(self.db)
        after = store.get(action)
        self.assertEqual(
            json.loads(after["payload"])["signature"], unit([m])["signature"]
        )
        self.assertEqual(after["random_ids"], before["random_ids"])
        self.assertEqual(after["target_ids"], before["target_ids"])
        self.assertEqual(store.recovered_targets(action), [999])

    async def test_read_retry_does_not_consume_canary_write_budget(self):
        self.config["source_cleanup"]["max_write_actions"] = 1
        ms = [message(1), message(2, 10)]
        self.r.client = FakeClient(ms)
        a = self.enqueue([ms[0]])
        self.r.store.update(
            a, state="retry_wait", resume_state="pending", next_run_at=time.time() + 100
        )
        self.enqueue([ms[1]])
        await self.r.work_once()
        self.assertEqual(len(self.r.client.requests), 1)

    async def test_canary_limit_prevents_new_writes(self):
        self.config["source_cleanup"]["max_write_actions"] = 1
        ms = [message(1), message(2, 10)]
        self.r.client = FakeClient(ms)
        a = self.enqueue([ms[0]])
        await self.drain(a)
        b = self.enqueue([ms[1]])
        self.assertFalse(await self.r.work_once())
        self.assertEqual(len(self.r.client.sent), 1)
        self.assertEqual(self.r.store.get(b)["state"], "pending")

    async def test_atomic_target_lock_rejects_second_owner(self):
        second = Database(self.path)
        try:
            self.assertTrue(
                self.db.acquire_target_lock(
                    lock_key="chat:-123",
                    job_id="same",
                    worker_id="first",
                    lease_seconds=30,
                )
            )
            self.assertFalse(
                second.acquire_target_lock(
                    lock_key="chat:-123",
                    job_id="same",
                    worker_id="second",
                    lease_seconds=30,
                )
            )
        finally:
            second.close()

    async def test_future_retry_is_recovered_without_new_incoming_event(self):
        ms = [message(1)]
        self.r.client = FakeClient(ms)
        a = self.enqueue(ms)
        self.r.store.update(
            a, state="retry_wait", resume_state="pending", next_run_at=time.time() + 1
        )
        self.assertFalse(await self.r.work_once())
        self.clear_wait(a)
        await self.drain(a)
        self.assertEqual(self.r.store.get(a)["state"], "done")
