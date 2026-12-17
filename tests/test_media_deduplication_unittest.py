from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from telethon import types

from tests.test_source_cleanup_unittest import message
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.media_deduplication import MediaDeduplication
from tg_media_dedupe_bot.source_cleanup_store import unit


class Adapter:
    account = 42

    def __init__(self, messages, data=None):
        self.messages = {m.id: m for m in messages}
        self.data = data or {m.document.id: b"video" for m in messages if m.document}
        for m in messages:
            if m.document:
                m.document.size = len(self.data[m.document.id])
        self.deletions = []
        self.edits = []
        self.write = True
        self.allowed = True
        self.fail_edit = False
        self.truncated = False
        self.reads = 0

    def enabled(self, chat):
        return self.allowed

    def writable(self, chat):
        return self.write and self.allowed

    def protection(self, messages):
        return "protected" if any(m.pinned or m.noforwards for m in messages) else ""

    def tags(self, chat, value, messages):
        return None

    def observe(self, chat, messages):
        pass

    async def latest(self, chat):
        return max(self.messages, default=0)

    async def scan(self, chat, cursor, upper):
        return [m for i, m in sorted(self.messages.items()) if cursor < i <= upper][
            :100
        ]

    async def complete(self, chat, messages):
        return messages

    async def read(self, chat, ids):
        self.reads += 1
        return [self.messages[i] for i in ids if i in self.messages]

    async def stream(self, message):
        value = self.data[message.document.id]
        yield value[:1] if self.truncated else value

    async def edit(self, chat, mid, text, entities):
        if self.fail_edit:
            raise PermissionError("cannot edit")
        self.messages[mid].message = text
        self.messages[mid].entities = [
            getattr(types, e["_"])(**{k: v for k, v in e.items() if k != "_"})
            for e in entities
        ]
        self.edits.append(mid)

    async def delete(self, chat, ids):
        self.deletions.append(ids)
        for mid in ids:
            self.messages.pop(mid, None)

    async def reserve(self, chat, count):
        pass


class MediaDeduplicationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.db = Database(self.path)

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    async def finish(self, engine, rid, limit=300):
        for _ in range(limit):
            await engine.tick()
            report = engine.report(rid)
            if report["status"] not in {"running", "pending"}:
                return report
        self.fail("run did not settle")

    def make(self, messages, data=None):
        adapter = Adapter(messages, data)
        return MediaDeduplication(self.db, adapter), adapter

    async def test_same_resource_tag_variant_1105_1277_is_merged_and_rescanned(self):
        e, a = self.make(
            [message(1105, text="示例正文\n\n#剧情"), message(1277, text="示例正文")]
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[1277]])
        self.assertIn(1105, a.messages)
        self.assertEqual(report["verified_deletions"], 1)
        self.assertTrue(report["accepted"])
        self.assertEqual(report["phase"], "accepted")
        self.assertGreater(report["rescan_scanned"], 0)

    async def test_different_resource_same_bytes_1318_is_matched(self):
        e, a = self.make(
            [message(1105, 9, text="正文"), message(1318, 10, text="正文")],
            {9: b"same-content", 10: b"same-content"},
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[1318]])
        self.assertEqual(report["fingerprinted"], 2)

    async def test_same_caption_different_bytes_never_automatically_deleted(self):
        e, a = self.make(
            [message(1, 9, text="正文"), message(2, 10, text="正文")],
            {9: b"one", 10: b"two"},
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertGreater(report["similar_candidates"], 0)
        self.assertFalse(report["accepted"])

    async def test_metadata_union_is_written_and_verified_before_delete(self):
        e, a = self.make(
            [message(1, text="正文\n\n#甲"), message(2, text="正文\n\n#乙")]
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[2]])
        self.assertEqual(set(a.messages[1].message.split()), {"正文", "#甲", "#乙"})
        self.assertTrue(report["accepted"])

    async def test_edit_denied_preserves_every_source(self):
        e, a = self.make(
            [message(1, text="正文\n\n#甲"), message(2, text="正文\n\n#乙")]
        )
        a.fail_edit = True
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertFalse(report["accepted"])

    async def test_preview_never_writes(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        report = await self.finish(e, rid)
        self.assertEqual(report["status"], "preview_ready")
        self.assertEqual(a.deletions, [])
        self.assertEqual(a.edits, [])

    async def test_truncated_download_cannot_be_accepted(self):
        e, a = self.make([message(1, 9), message(2, 10)], {9: b"first", 10: b"other"})
        a.truncated = True
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertFalse(report["accepted"])
        self.assertEqual(a.deletions, [])
        self.assertEqual(report["fingerprinted"], 0)

    async def test_restart_preserves_plan_and_does_not_repeat_delete(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        e.execute(rid)
        for _ in range(100):
            await e.tick()
            if a.deletions:
                break
        self.db.close()
        self.db = Database(self.path)
        e = MediaDeduplication(self.db, a)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[2]])
        self.assertTrue(report["accepted"])

    async def test_group_disabled_stops_writes(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        e.execute(rid)
        a.allowed = False
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertFalse(report["accepted"])

    async def test_original_changed_after_preview_invalidates_delete(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        await self.finish(e, rid)
        a.messages[2].message = "edited after preview"
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertFalse(report["accepted"])

    async def test_body_changes_are_reported_as_exceptions(self):
        e, a = self.make([message(1, text="不同正文甲"), message(2, text="不同正文乙")])
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertGreater(report["metadata_conflicts"], 0)

    async def test_protected_message_is_never_deleted(self):
        one, two = message(1), message(2)
        two.pinned = True
        e, a = self.make([one, two])
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertFalse(report["accepted"])

    async def test_duplicate_start_is_idempotent_and_wrong_chat_control_rejected(self):
        e, _a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        self.assertEqual(rid, e.preview(-123))
        with self.assertRaises(ValueError):
            e.execute(rid, chat_id=-999)

    async def test_paused_run_does_not_write(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        e.execute(rid)
        e.control(rid, "pause")
        for _ in range(5):
            await e.tick()
        self.assertEqual(e.report(rid)["status"], "paused")
        self.assertEqual(a.deletions, [])

    async def test_canary_requires_explicit_continuation(self):
        e, a = self.make([message(1), message(2), message(3)])
        rid = e.preview(-123, {"write_limit": 1})
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(report["status"], "canary_paused")
        self.assertEqual(len(a.deletions), 1)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertTrue(report["accepted"])
        self.assertEqual(len(a.deletions), 2)

    async def test_utf16_body_format_is_retained_when_tags_are_merged(self):
        one, two = message(1, text="😀正文\n\n#甲"), message(2, text="😀正文\n\n#乙")
        for m in (one, two):
            m.entities = [
                types.MessageEntityBold(offset=2, length=2),
                types.MessageEntityHashtag(offset=6, length=2),
            ]
        e, a = self.make([one, two])
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertTrue(report["accepted"])
        self.assertEqual(
            a.messages[1].entities[0].to_dict(),
            {"_": "MessageEntityBold", "offset": 2, "length": 2},
        )
        self.assertIn("#乙", a.messages[1].message)

    async def test_partial_fingerprint_restart_rehashes_complete_file(self):
        e, a = self.make(
            [message(1, 9), message(2, 10)],
            {9: b"abcdefghijklmnopqrst", 10: b"abcdefghijklmnopqrst"},
        )

        async def slow_stream(m):
            for part in a.data[m.document.id]:
                yield bytes([part])

        a.stream = slow_stream
        rid = e.preview(-123)
        e.execute(rid)
        for _ in range(100):
            await e.tick()
            if e.report(rid)["downloaded_bytes"] > 0:
                break
        self.assertEqual(e.report(rid)["fingerprinted"], 0)
        self.assertGreater(e.report(rid)["downloaded_bytes"], 0)
        await e.close()
        self.db.close()
        self.db = Database(self.path)
        e = MediaDeduplication(self.db, a)
        report = await self.finish(e, rid)
        self.assertTrue(report["accepted"])
        self.assertEqual(report["fingerprinted"], 2)
        self.assertEqual(report["verified_deletions"], 1)
        self.assertEqual(a.deletions, [[2]])

    async def test_rescan_is_required_before_acceptance(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        e.execute(rid)
        for _ in range(100):
            await e.tick()
            if a.deletions:
                break
        self.assertFalse(e.report(rid)["accepted"])
        self.assertNotEqual(e.report(rid)["phase"], "accepted")
        a.messages[1].document.id = 99
        report = await self.finish(e, rid)
        self.assertFalse(report["accepted"])
        self.assertGreater(report["unknown_fingerprints_or_metadata"], 0)

    async def test_persistent_directory_followup_waits_for_media_acceptance(self):
        from unittest.mock import AsyncMock

        from tg_media_dedupe_bot.telegram_bot import (
            _process_tag_directory_followups_once,
            _queue_tag_directory_followup,
        )

        e, _a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        _queue_tag_directory_followup(
            self.db, job_id=rid, chat_id=-123, chat_username=None
        )
        publish = AsyncMock()
        await _process_tag_directory_followups_once(self.db, publish)
        publish.assert_not_awaited()
        e.execute(rid)
        await self.finish(e, rid)
        await _process_tag_directory_followups_once(self.db, publish)
        publish.assert_awaited_once()

    async def test_changed_survivor_blocks_source_deletion(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        await self.finish(e, rid)
        a.messages[1].message = "changed target"
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertFalse(report["accepted"])
        self.assertEqual(a.deletions, [])

    async def test_oversized_metadata_union_cannot_delete(self):
        tags1 = " ".join("#" + ("甲" * 60) + str(i) for i in range(9))
        tags2 = " ".join("#" + ("乙" * 60) + str(i) for i in range(9))
        e, a = self.make(
            [message(1, text="说明\n\n" + tags1), message(2, text="说明\n\n" + tags2)]
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertFalse(report["accepted"])
        self.assertEqual(a.deletions, [])

    async def test_inbound_reply_preserves_media(self):
        one, two, reply = message(1), message(2), message(3)
        reply.media = None
        reply.reply_to = types.MessageReplyHeader(reply_to_msg_id=2)
        e, a = self.make([one, two, reply])
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertIn(2, a.messages)
        self.assertGreater(report["protected_units"], 0)

    async def test_partial_album_edit_retries_without_losing_sources(self):
        ms = [
            message(1, group=10, text="正文\n\n#甲"),
            message(2, group=10, text="正文\n\n#甲"),
            message(3, group=20, text="正文\n\n#乙"),
            message(4, group=20, text="正文\n\n#乙"),
        ]
        e, a = self.make(ms)
        edit = a.edit
        failed = False

        async def flaky(chat, mid, text, entities):
            nonlocal failed
            if mid == 2 and not failed:
                failed = True
                raise TimeoutError("response lost")
            await edit(chat, mid, text, entities)

        a.edit = flaky
        rid = e.preview(-123)
        e.execute(rid)
        for _ in range(100):
            await e.tick()
            if e.report(rid)["status"] == "retry_wait":
                break
        self.assertEqual(a.deletions, [])
        self.assertEqual(a.edits, [1])
        e.control(rid, "resume")
        report = await self.finish(e, rid)
        self.assertEqual(a.edits, [1, 2])
        self.assertEqual(a.deletions, [[3, 4]])
        self.assertTrue(report["accepted"])

    async def test_new_text_reply_after_preview_blocks_deletion(self):
        e, a = self.make([message(1), message(2)])
        rid = e.preview(-123)
        await self.finish(e, rid)
        reply = message(3)
        reply.media = None
        reply.reply_to = types.MessageReplyHeader(reply_to_msg_id=2)
        e.observe(-123, unit([reply]))
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertFalse(report["accepted"])
        self.assertEqual(a.deletions, [])
        self.assertIn("入站回复", report["last_error"])

    async def test_plain_text_does_not_create_dirty_media_observation(self):
        e, _ = self.make([message(1)])
        text = message(5)
        text.media = None
        e.observe(-123, unit([text]))
        count = self.db._conn.execute(
            "SELECT count(*) FROM media_dedup_observed"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_concurrent_control_requests_share_one_run(self):
        barrier = threading.Barrier(2)

        def request():
            db = Database(self.path)
            try:
                module = MediaDeduplication(db, Adapter([message(1)]))
                barrier.wait(timeout=10)
                return module.preview(-123)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(lambda _: request(), range(2)))
        self.assertEqual(a, b)
        self.assertEqual(
            self.db._conn.execute("SELECT count(*) FROM media_dedup_runs").fetchone()[
                0
            ],
            1,
        )
