from __future__ import annotations

import unittest

from tests import test_source_cleanup_unittest as fixtures
from tests.test_source_cleanup_unittest import FakeClient, message


class BatchBoundaryTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.SourceCleanupTest.asyncSetUp
    asyncTearDown = fixtures.SourceCleanupTest.asyncTearDown

    async def test_frozen_batch_does_not_process_old_or_unowned_actions(self):
        self.r.client = FakeClient([message(1), message(2, 10)])
        old = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[1]]), priority=100)
        job = self.r.submit(-123, operation_scope='dedupe')
        new = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[2]]), job_id=job, priority=1)
        self.config['source_cleanup']['batch_job_ids'] = [job]
        self.assertFalse(self.r._write_allowed(self.r.store.get(old)))
        await self.r.work_once()
        self.assertEqual(self.r.store.get(old)['state'], 'pending')
        self.assertEqual(self.r.store.get(new)['operation'], 'keep')
        self.assertFalse(self.r.client.requests)

    async def test_empty_frozen_batch_blocks_all_writes(self):
        self.r.client = FakeClient([message(1)])
        action = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[1]]))
        self.config['source_cleanup']['batch_job_ids'] = []
        self.assertFalse(self.r._write_allowed(self.r.store.get(action)))
        self.assertFalse(await self.r.work_once())
        self.assertFalse(self.r.client.requests)

    async def test_paused_old_job_does_not_starve_approved_batch(self):
        self.r.client = FakeClient([message(1), message(2, 10)])
        old = self.r.submit(-123, operation_scope='dedupe')
        first = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[1]]), job_id=old, priority=100)
        self.db.update_job_status(old, 'paused')
        self.config['source_cleanup']['batch_job_ids'] = ['approved-batch']
        self.db.create_job(job_id='approved-batch', chat_id=-123, task_type='source_cleanup',
                           payload_json=fixtures.encode({'operation_scope': 'dedupe'}), priority=1)
        second = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[2]]), job_id='approved-batch')
        await self.r.work_once()
        self.assertEqual(self.r.store.get(first)['state'], 'pending')
        self.assertEqual(self.r.store.get(second)['operation'], 'keep')

    async def test_canary_counts_replanned_old_action_in_approved_job(self):
        self.r.client = FakeClient([message(1, forwarded=False), message(2), message(3)])
        self.config['source_cleanup'].update(operation_scope='dedupe', max_write_actions=1, max_write_after_action_id=9999)
        self.r.observe_messages(-123, [self.r.client.messages[1]])
        job = self.r.submit(-123, operation_scope='dedupe')
        self.config['source_cleanup']['batch_job_ids'] = [job]
        first = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[2]]), job_id=job)
        second = self.r.store.enqueue(42, -123, fixtures.unit([self.r.client.messages[3]]), job_id=job)
        for _ in range(6):
            self.db._conn.execute('DELETE FROM source_cleanup_schedule')
            self.db._conn.commit()
            await self.r.work_once()
        self.assertEqual(self.r.store.get(first)['state'], 'done')
        self.assertEqual(self.r.store.get(second)['state'], 'pending')
        self.assertEqual(self.r.client.deletions, [[2]])
