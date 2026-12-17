from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tg_media_dedupe_bot.db import Database, MediaItem


class ReplaceMessageIdIdempotentTest(unittest.TestCase):
    def test_message_tag_backfill_is_idempotent_with_legacy_counts(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / 'bot.db')
            try:
                db.record_tags(chat_id=123, tags=['video'] * 5)
                for _ in range(2):
                    db.record_message_tags(account_id=42, chat_id=123, message_id=1, tags=['video'])
                    db.record_message_tags(account_id=42, chat_id=123, message_id=2, tags=['video'])
                self.assertEqual(dict(db.list_tag_counts(chat_id=123))['video'], 5)
                self.assertEqual(db._conn.execute('select count(*) from message_tag_contributions').fetchone()[0], 2)
                db.record_message_tags(account_id=42, chat_id=123, message_id=1, tags=['renamed'])
                self.assertEqual(db._conn.execute('select count(*) from message_tag_contributions where tag=?', ('video',)).fetchone()[0], 1)
            finally:
                db.close()

    def test_replace_message_id_when_new_id_already_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'bot.db'
            db = Database(str(db_path))

            old_item = MediaItem(
                chat_id=123,
                message_id=1001,
                media_key='mk-old',
                media_type='photo',
                file_unique_id='fu-old',
                file_id='fid-old',
                message_date=1,
            )
            new_item = MediaItem(
                chat_id=123,
                message_id=2002,
                media_key='mk-new',
                media_type='photo',
                file_unique_id='fu-new',
                file_id='fid-new',
                message_date=2,
            )

            db.process_media(old_item)
            db.process_media(new_item)

            # This currently raises sqlite3.IntegrityError; desired behavior is idempotent merge.
            db.replace_message_id(chat_id=123, old_message_id=1001, new_message_id=2002)

            rows = db._conn.execute(
                'SELECT message_id, media_key FROM media_messages WHERE chat_id=? ORDER BY message_id',
                (123,),
            ).fetchall()
            as_pairs = [(int(r['message_id']), str(r['media_key'])) for r in rows]
            self.assertEqual([(2002, 'mk-new')], as_pairs)


if __name__ == '__main__':
    unittest.main()
