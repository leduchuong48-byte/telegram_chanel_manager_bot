from __future__ import annotations

import importlib
import tempfile
import unittest
from pathlib import Path

from tg_media_dedupe_bot.db import Database


class _BatchBot:
    def __init__(self) -> None:
        self.calls: list[list[int]] = []

    async def delete_messages(self, *, chat_id: int, message_ids: list[int]):
        self.calls.append(list(message_ids))
        return True


class _FallbackBot:
    def __init__(self) -> None:
        self.batch_calls = 0
        self.single_calls: list[int] = []

    async def delete_messages(self, *, chat_id: int, message_ids: list[int]):
        self.batch_calls += 1
        raise RuntimeError("Message to delete not found")

    async def delete_message(self, *, chat_id: int, message_id: int):
        self.single_calls.append(message_id)
        if message_id == 2:
            raise RuntimeError("Message to delete not found")
        return True


async def verified(message_id, media_key, reason):
    # Transport-only fixtures have already passed live content verification.
    return True


class DeletionQueueBatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_unverifiable_legacy_rows_require_review_without_delete(self):
        from tg_media_dedupe_bot.deletion_queue import process_pending_deletions
        with tempfile.TemporaryDirectory() as root:
            db = Database(Path(root) / 'bot.db')
            try:
                pending = [(1, 'text:1', 'media_blacklist:text'), (2, 'video:2', 'duplicate_newer')]
                for mid, key, reason in pending:
                    db.add_pending_deletion(chat_id=-1001, message_id=mid, media_key=key, reason=reason)
                bot = _BatchBot()
                result = await process_pending_deletions(db=db, bot=bot, chat_id=-1001, pending=pending)
                self.assertEqual(bot.calls, [])
                self.assertEqual(result.skipped, 2)
                self.assertEqual(db.list_pending_deletions(chat_id=-1001, limit=10), [])
                self.assertEqual({e['event_type'] for e in db.list_deletion_events(chat_id=-1001)}, {'review_required'})
            finally:
                db.close()

    async def test_batch_failure_falls_back_to_single_deletes(self) -> None:
        deletion_queue = importlib.import_module("tg_media_dedupe_bot.deletion_queue")
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            try:
                pending = [(1, "media:1", "duplicate"), (2, "media:2", "duplicate")]
                for message_id, media_key, reason in pending:
                    db.add_pending_deletion(
                        chat_id=-1001, message_id=message_id, media_key=media_key, reason=reason
                    )
                bot = _FallbackBot()
                result = await deletion_queue.process_pending_deletions(
                    db=db, bot=bot, chat_id=-1001, pending=pending, verify=verified
                )
                remaining = db.list_pending_deletions(chat_id=-1001, limit=10)
            finally:
                db.close()

        self.assertEqual(bot.batch_calls, 1)
        self.assertEqual(bot.single_calls, [1, 2])
        self.assertEqual(result.deleted, 1)
        self.assertEqual(result.terminal, 1)
        self.assertEqual(remaining, [])

    async def test_processes_pending_deletions_in_batches_of_one_hundred(self) -> None:
        try:
            deletion_queue = importlib.import_module("tg_media_dedupe_bot.deletion_queue")
        except ModuleNotFoundError as exc:
            raise AssertionError("deletion queue module is missing") from exc

        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            try:
                pending = []
                for message_id in range(1, 151):
                    media_key = f"media:{message_id}"
                    reason = "duplicate_newer"
                    db.add_pending_deletion(
                        chat_id=-1001,
                        message_id=message_id,
                        media_key=media_key,
                        reason=reason,
                    )
                    pending.append((message_id, media_key, reason))
                bot = _BatchBot()

                result = await deletion_queue.process_pending_deletions(
                    db=db,
                    bot=bot,
                    chat_id=-1001,
                    pending=pending,
                    verify=verified,
                )
                remaining = db.list_pending_deletions(chat_id=-1001, limit=200)
            finally:
                db.close()

        self.assertEqual([len(call) for call in bot.calls], [100, 50])
        self.assertEqual(result.deleted, 150)
        self.assertEqual(result.failed, 0)
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
