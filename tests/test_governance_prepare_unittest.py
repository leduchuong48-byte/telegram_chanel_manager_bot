from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.governance_prepare import prepare
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.source_cleanup_store import CleanupStore


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'bot.db'
        self.value = Database(self.path)
        self.db = self.value._conn
        self.store = CleanupStore(self.value)
        self.store.chat(42, -123, capability='ready')
        self.preview = 'source-preview-20261022-123'
        self.value.create_job(job_id=self.preview, chat_id=-123, task_type='source_cleanup',
                              payload_json=json.dumps({'account_id': 42}), priority=5)
        self.value.update_job_status(self.preview, 'completed')
        self.value.upsert_job_checkpoint(job_id=self.preview, stage='source_inventory',
                                         cursor_json=json.dumps({'upper': 80, 'cursor': 80, 'phase': 'draining', 'scanned': 10}))

    def tearDown(self):
        self.value.close()
        self.tmp.cleanup()

    def test_execution_and_checkpoint_commit_together_and_rerun_preserves_progress(self):
        reader = sqlite3.connect(self.path)
        seen = []
        self.db.create_function('observe_uncommitted', 0, lambda: seen.append(reader.execute("SELECT count(*) FROM jobs WHERE job_id LIKE 'source-execute-%'").fetchone()[0]) or 0)
        self.db.execute("CREATE TEMP TRIGGER inspect_new_job AFTER INSERT ON jobs BEGIN SELECT observe_uncommitted(); END")
        job = prepare(self.db, chat=-123, account=42, phase='execute')
        self.assertEqual(seen, [0])
        self.assertEqual(reader.execute('SELECT count(*) FROM job_checkpoints WHERE job_id=?', (job,)).fetchone()[0], 1)
        reader.close()
        self.value.upsert_job_checkpoint(job_id=job, stage='source_inventory', cursor_json=json.dumps({'upper': 80, 'phase': 'draining', 'scanned': 10}))
        self.assertEqual(prepare(self.db, chat=-123, account=42, phase='execute'), job)
        self.assertEqual(json.loads(self.value.get_job_checkpoint(job, 'source_inventory')['cursor_json'])['phase'], 'draining')

    def test_recheck_readonly_uses_original_upper_and_starts_at_zero(self):
        execution = prepare(self.db, chat=-123, account=42, phase='execute')
        self.value.update_job_status(execution, 'completed')
        job = prepare(self.db, chat=-123, account=42, phase='recheck')
        self.assertTrue(json.loads(self.value.get_job(job)['payload_json'])['dry_run'])
        cursor = json.loads(self.value.get_job_checkpoint(job, 'source_inventory')['cursor_json'])
        self.assertEqual((cursor['upper'], cursor['cursor'], cursor['scanned']), (80, 0, 0))

    def test_failure_rolls_back_job_and_checkpoint(self):
        self.db.execute("CREATE TEMP TRIGGER reject_checkpoint BEFORE INSERT ON job_checkpoints BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            prepare(self.db, chat=-123, account=42, phase='execute')
        self.assertIsNone(self.value.get_job('source-execute-20261022-123'))

    def test_wrong_account_and_missing_permission_do_not_create_execution(self):
        with self.assertRaisesRegex(ValueError, 'account'):
            prepare(self.db, chat=-123, account=99, phase='execute')
        self.store.chat(42, -123, capability='read_only')
        with self.assertRaisesRegex(ValueError, 'permission'):
            prepare(self.db, chat=-123, account=42, phase='execute')
        self.assertIsNone(self.value.get_job('source-execute-20261022-123'))

    def test_recheck_requires_completed_execution(self):
        with self.assertRaisesRegex(ValueError, 'execution'):
            prepare(self.db, chat=-123, account=42, phase='recheck')

    def test_existing_wrong_upper_is_rejected_without_reset(self):
        job = prepare(self.db, chat=-123, account=42, phase='execute')
        self.value.upsert_job_checkpoint(job_id=job, stage='source_inventory', cursor_json='{"upper": 999}')
        with self.assertRaisesRegex(ValueError, 'upper'):
            prepare(self.db, chat=-123, account=42, phase='execute')
        self.assertEqual(json.loads(self.value.get_job_checkpoint(job, 'source_inventory')['cursor_json'])['upper'], 999)
