from telethon import types

from tests.test_media_deduplication_unittest import MediaDeduplicationTest
from tests.test_source_cleanup_unittest import message


class ApproximateMediaTest(MediaDeduplicationTest):
    async def test_incomplete_or_conflicting_features_preserve_sources(self):
        for variant in ("missing", "dimensions", "duration", "body"):
            with self.subTest(variant=variant):
                first, second = message(1, 9), message(2, 10)
                first.document.attributes = [
                    types.DocumentAttributeVideo(duration=120.2, w=1280, h=720)
                ]
                second.document.attributes = [
                    types.DocumentAttributeVideo(
                        duration=130 if variant == "duration" else 120.3,
                        w=1920 if variant == "dimensions" else 1280,
                        h=720,
                    )
                ]
                if variant == "missing":
                    second.document.attributes = []
                if variant == "body":
                    second.message = "different caption"
                e, a = self.make([first, second], {9: b"aaa", 10: b"bbb"})
                rid = e.preview(-123, {"match_mode": "approximate"})
                e.execute(rid)
                await self.finish(e, rid)
                self.assertEqual(a.deletions, [])

    async def test_paused_content_run_can_switch_without_losing_verified_history(self):
        first, duplicate, other = message(1, 9), message(2, 9), message(3, 10)
        for m in (first, duplicate, other):
            m.document.attributes = [
                types.DocumentAttributeVideo(duration=120.2, w=1280, h=720)
            ]
        e, a = self.make([first, duplicate, other], {9: b"aaa", 10: b"bbb"})
        rid = e.preview(-123)
        e.execute(rid)
        for _ in range(100):
            await e.tick()
            if e.report(rid)["execution_stage"] == "content":
                break
        e.control(rid, "pause")
        upper = e.report(rid)["upper_id"]
        e.control(rid, "approximate", chat_id=-123)
        self.assertEqual(e.report(rid)["status"], "paused")
        self.assertEqual(e.report(rid)["upper_id"], upper)
        e.control(rid, "resume")
        result = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[2], [3]])
        self.assertEqual(result["verified_deletions"], 2)
        self.assertEqual(result["run_id"], rid)

    async def test_metadata_match_deduplicates_without_reading_media_bytes(self):
        first, second = message(1105, 9), message(1318, 10)
        for m in (first, second):
            m.document.attributes = [
                types.DocumentAttributeVideo(duration=120.2, w=1280, h=720)
            ]
        e, a = self.make([first, second], {9: b"aaa", 10: b"bbb"})

        async def forbidden(m):
            raise AssertionError("approximate matching must not download media")
            yield b""

        a.stream = forbidden
        a.sample = forbidden
        rid = e.preview(-123, {"match_mode": "approximate"})
        e.execute(rid)
        result = await self.finish(e, rid)
        self.assertEqual(a.deletions, [[1318]])
        self.assertTrue(result["accepted"])
        self.assertEqual(
            result["identity_level"], "telegram_object_or_metadata_approximate"
        )
        self.assertEqual(result["downloaded_bytes"], 0)
