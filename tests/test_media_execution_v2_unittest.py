from __future__ import annotations

import copy
import logging
from collections import defaultdict
from types import SimpleNamespace as N

from telethon import errors, types
from telethon.client.downloads import DownloadMethods

from app.services.media_dedup_adapter import RuntimeMediaAdapter
from tests.test_media_deduplication_unittest import MediaDeduplicationTest
from tests.test_source_cleanup_unittest import message


class ExecutionV2Test(MediaDeduplicationTest):
    async def test_same_object_does_not_download(self):
        e, a = self.make(
            [message(1105, text="正文\n\n#剧情"), message(1277, text="正文")]
        )

        async def forbidden(m):
            raise AssertionError("same object must not download")
            yield b""

        a.stream = forbidden
        rid = e.preview(-123)
        e.execute(rid)
        result = await self.finish(e, rid)
        self.assertTrue(result["accepted"])
        self.assertEqual(a.deletions, [[1277]])

    async def test_sample_difference_excludes_full_download(self):
        e, a = self.make([message(1, 9), message(2, 10)], {9: b"aaa", 10: b"bbb"})

        async def sample(m):
            return str(m.document.id)

        async def forbidden(m):
            raise AssertionError("excluded candidate downloaded")
            yield b""

        a.sample = sample
        a.stream = forbidden
        rid = e.preview(-123)
        e.execute(rid)
        result = await self.finish(e, rid)
        self.assertEqual(a.deletions, [])
        self.assertEqual(result["failed"], 0)

    async def test_same_samples_different_middle_requires_full_hash(self):
        e, a = self.make([message(1, 9), message(2, 10)], {9: b"aXa", 10: b"aYa"})

        async def sample(m):
            return "same-head-and-tail"

        a.sample = sample
        rid = e.preview(-123)
        e.execute(rid)
        result = await self.finish(e, rid)
        self.assertEqual(result["fingerprinted"], 2)
        self.assertEqual(a.deletions, [])

    async def test_real_download_adapter_refreshes_reference(self):
        m = message(1)
        m.document.size = 5

        class Client(DownloadMethods):
            session = N(dc_id=1)
            _sender = N()

            def __init__(self):
                self._log = defaultdict(lambda: logging.getLogger("test"))

            calls = 0
            refreshes = 0

            async def _call(self, sender, request):
                self.calls += 1
                if self.calls == 1:
                    raise errors.FileReferenceExpiredError(request=request)
                return types.upload.File(
                    type=types.storage.FileMp4(), mtime=0, bytes=b"video"
                )

            async def get_messages(self, peer, ids):
                self.refreshes += 1
                fresh = copy.deepcopy(m)
                fresh.document.file_reference = b"fresh"
                return fresh

        c = Client()
        a = RuntimeMediaAdapter(N(client=c))
        data = b"".join([part async for part in a.stream(m)])
        self.assertEqual(data, b"video")
        self.assertEqual(c.refreshes, 1)

    async def test_recovery_preserves_run_scope_and_failure_audit(self):
        e, _ = self.make([message(1)])
        rid = e.preview(-123)
        e._update(
            rid,
            status="needs_review",
            phase="fingerprinting",
            upper_id=100,
            failures=1,
            last_error="expired",
        )
        e.recover(rid, chat_id=-123)
        self.assertEqual(e.report(rid)["upper_id"], 100)
        self.assertEqual(e.report(rid)["phase"], "inventory")
        saved = self.db._conn.execute(
            "SELECT value FROM settings WHERE key LIKE ?",
            ("media_recovery:" + rid + ":%",),
        ).fetchone()
        self.assertIn("expired", saved[0])

    async def test_download_refresh_keeps_delivered_offset(self):
        m = message(1)
        m.document.size = 1048576
        offsets = []

        class Client(DownloadMethods):
            session = N(dc_id=1)
            _sender = N()

            def __init__(self):
                self._log = defaultdict(lambda: logging.getLogger("test"))
                self.expired = False

            async def _call(self, sender, request):
                offsets.append(request.offset)
                if request.offset == 524288 and not self.expired:
                    self.expired = True
                    raise errors.FileReferenceExpiredError(request=request)
                return types.upload.File(
                    type=types.storage.FileMp4(),
                    mtime=0,
                    bytes=b""
                    if request.offset >= 1048576
                    else (b"a" if request.offset == 0 else b"b") * 524288,
                )

            async def get_messages(self, peer, ids):
                fresh = copy.deepcopy(m)
                fresh.document.file_reference = b"fresh"
                return fresh

        a = RuntimeMediaAdapter(N(client=Client()))
        data = b"".join([part async for part in a.stream(m)])
        self.assertEqual(offsets, [0, 524288, 524288, 1048576])
        self.assertEqual(data, b"a" * 524288 + b"b" * 524288)

    async def test_unparsed_metadata_does_not_block_other_cross_object_candidates(self):
        bad = message(3, 11, text="正文 #标签")
        bad.entities = [types.MessageEntityBold(offset=0, length=6)]
        e, a = self.make(
            [message(1, 9), message(2, 10), bad],
            {9: b"video", 10: b"video", 11: b"protected"},
        )
        rid = e.preview(-123)
        e.execute(rid)
        report = await self.finish(e, rid)
        self.assertEqual(report["execution_stage"], "content")
        self.assertEqual(report["fingerprinted"], 2)
        self.assertEqual(a.deletions, [[2]])
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(3, a.messages)
