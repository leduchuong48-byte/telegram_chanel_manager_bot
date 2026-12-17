from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.source_cleanup_store import CleanupStore

spec = importlib.util.spec_from_file_location('batch_coordinator', Path(__file__).resolve().parents[1] / 'scripts/governance_batch.py')
coordinator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coordinator)


class BatchCoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'data').mkdir()
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/governance_prepare.py').write_text('print(42)')
        self.db = Database(self.root / 'data/bot.db')
        self.store = CleanupStore(self.db)
        self.manifest = {'chat_ids': [-123], 'account_id': 42}

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def job(self, phase, status):
        job = coordinator.job_id(phase, -123)
        self.db.create_job(job_id=job, chat_id=-123, task_type='source_cleanup', payload_json='{}', priority=5)
        self.db.upsert_job_checkpoint(job_id=job, stage='source_inventory', cursor_json=json.dumps({'upper': 80, 'phase': 'draining'}))
        self.db.update_job_status(job, status)
        return job

    def test_pause_stops_before_any_promotion_or_session_command(self):
        self.job('preview', 'completed')
        with patch.object(coordinator, 'health', return_value={'paused': True}), patch.object(coordinator, 'command') as command:
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertEqual(report['phase'], 'paused_requires_review')
        command.assert_not_called()

    def test_preview_is_required_before_execution(self):
        self.job('preview', 'running')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command:
            _report, stop = coordinator.tick(self.root, self.manifest)
        self.assertFalse(stop)
        command.assert_not_called()

    def test_scope_promotion_keeps_config_valid_and_preserves_other_settings(self):
        path = self.root / 'config.json'
        path.write_text(json.dumps({'source_cleanup': {'enabled': True}, 'other': {'keep': 7}}))
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command', return_value='healthy'):
            coordinator.configure(self.root, ['job-1'], [-123])
        config = json.loads(path.read_text())
        self.assertEqual(config['other'], {'keep': 7})
        self.assertEqual(config['source_cleanup']['batch_job_ids'], ['job-1'])
        self.assertEqual(config['source_cleanup']['batch_write_chat_ids'], [-123])

    def test_scope_rollback_keeps_valid_config_and_observation_mode(self):
        path = self.root / 'config.json'
        path.write_text(json.dumps({'source_cleanup': {'enabled': True}, 'other': 7}))
        with patch.object(coordinator, 'health', return_value={'paused': True}), patch.object(coordinator, 'command', return_value='healthy'), self.assertRaisesRegex(RuntimeError, 'paused'):
            coordinator.configure(self.root, ['job-1'], [-123])
        config = json.loads(path.read_text())
        self.assertEqual(config['other'], 7)
        self.assertTrue(config['source_cleanup']['observe_only'])
        self.assertNotIn('batch_job_ids', config['source_cleanup'])

    def test_approved_preview_promotion_uses_only_its_chat(self):
        self.job('preview', 'completed')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command, patch.object(coordinator, 'configure'):
            _, stop = coordinator.tick(self.root, self.manifest)
        self.assertFalse(stop)
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[-4:], ('--chat', '-123', '--phase', 'execute'))

    def test_completed_execution_submits_readonly_recheck_with_original_upper(self):
        self.job('preview', 'completed')
        self.job('execute', 'completed')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command, patch.object(coordinator, 'configure'):
            _, stop = coordinator.tick(self.root, self.manifest)
        self.assertFalse(stop)
        self.assertEqual(command.call_args.args[-4:], ('--chat', '-123', '--phase', 'recheck'))
        self.assertEqual(command.call_args.args[-5], 'print(42)')

    def test_failed_inventory_is_reported_without_execution(self):
        self.job('preview', 'failed')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command:
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertEqual(report['terminal_chats'][-123], 'inventory_blocked')
        command.assert_not_called()

    def test_recheck_duplicate_is_not_claimed_as_zero(self):
        self.job('preview', 'completed')
        self.job('execute', 'completed')
        job = self.job('recheck', 'completed')
        with self.db._conn:
            self.db._conn.execute('INSERT INTO source_cleanup_previews VALUES(?,?,?,?,?,?)', (job, 'message:5', -123, 'duplicate', '{}', 1))
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertTrue(report['acceptance_pending'])

    def test_restart_reconciles_existing_execution_scope_without_repromoting(self):
        self.job('preview', 'completed')
        execution = self.job('execute', 'pending')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command, patch.object(coordinator, 'configure') as configure:
            report, stop = coordinator.tick(self.root, self.manifest)
        configure.assert_called_once()
        self.assertEqual(set(configure.call_args.args[1]), {execution})
        self.assertEqual(set(configure.call_args.args[2]), {-123})
        command.assert_not_called()
        self.assertFalse(stop)
        self.assertEqual(report['phase'], 'running')

    def test_partial_execution_cannot_report_acceptance_even_when_recheck_has_no_duplicate(self):
        self.job('preview', 'completed')
        execution = self.job('execute', 'completed')
        self.db.update_job_progress(execution, scanned=10, matched=2, acted=0, failed=2)
        self.job('recheck', 'completed')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertTrue(report['acceptance_pending'])
        self.assertFalse(report['accepted'])
        self.assertEqual(report['phase'], 'partial_with_blocked_chats')

    def test_scope_reconciliation_rejects_execution_outside_manifest(self):
        self.db.create_job(job_id=coordinator.job_id('execute', -999), chat_id=-999,
                           task_type='source_cleanup', payload_json='{}', priority=5)
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure') as configure, self.assertRaisesRegex(ValueError, 'outside frozen'):
            coordinator.tick(self.root, self.manifest)
        configure.assert_not_called()

    def test_scope_reconciliation_rejects_execution_without_completed_preview(self):
        self.job('preview', 'running')
        self.job('execute', 'pending')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure') as configure, self.assertRaisesRegex(ValueError, 'approved preview'):
            coordinator.tick(self.root, self.manifest)
        configure.assert_not_called()

    def test_terminal_report_separates_kept_and_review_actions(self):
        from tests.test_source_cleanup_unittest import message
        from tg_media_dedupe_bot.source_cleanup_store import unit
        self.job('preview', 'completed')
        execution = self.job('execute', 'completed')
        self.job('recheck', 'completed')
        first = self.store.enqueue(42, -123, unit([message(1)]), job_id=execution)
        second = self.store.enqueue(42, -123, unit([message(2)]), job_id=execution)
        self.store.update(first, state='done', operation='keep')
        self.store.update(second, state='review')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertEqual(report['chat_outcomes'][-123]['kept_actions'], 1)
        self.assertEqual(report['chat_outcomes'][-123]['review_actions'], 1)
        self.assertFalse(report['accepted'])

    def test_missing_inventory_is_terminal_blocked_instead_of_waiting_forever(self):
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertEqual(report['terminal_chats'][-123], 'inventory_missing')
        self.assertFalse(report['accepted'])

    def test_reconciliation_does_not_restart_an_already_matching_config(self):
        self.job('preview', 'completed')
        execution = self.job('execute', 'pending')
        (self.root / 'config.json').write_text(json.dumps({'source_cleanup': {
            'batch_job_ids': [execution], 'batch_write_chat_ids': [-123], 'observe_only': False}}))
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'command') as command:
            coordinator.tick(self.root, self.manifest)
            coordinator.tick(self.root, self.manifest)
        command.assert_not_called()

    def test_protected_and_different_content_are_reported_as_retained(self):
        self.job('preview', 'completed')
        self.job('execute', 'completed')
        job = self.job('recheck', 'completed')
        with self.db._conn:
            for key, result in [('message:1', 'protected'), ('message:2', 'different_content')]:
                self.db._conn.execute('INSERT INTO source_cleanup_previews VALUES(?,?,?,?,?,?)', (job, key, -123, result, '{}', 1))
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertTrue(report['accepted'])
        self.assertEqual(report['chat_outcomes'][-123]['retained_protected'], 1)
        self.assertEqual(report['chat_outcomes'][-123]['retained_different_content'], 1)

    def test_nonempty_recheck_without_candidate_coverage_requires_review(self):
        self.job('preview', 'completed')
        self.job('execute', 'completed')
        job = self.job('recheck', 'completed')
        self.db.update_job_progress(job, scanned=10, matched=0, acted=0, failed=0)
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure'):
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertFalse(report['accepted'])
        self.assertTrue(report['chat_outcomes'][-123]['coverage_unknown'])

    def test_confirmed_rule_removal_is_terminal_without_repromoting_or_reenabling_chat(self):
        from tg_media_dedupe_bot import access_review
        access_review.initialize(self.db)
        access_review.record_access(self.db, 42, -123, inaccessible=True, reason='blocked')
        token = self.db._conn.execute('SELECT token FROM chat_access_reviews').fetchone()[0]
        access_review.update(self.db, token, state='deleted', confirmed_by=99)
        self.job('preview', 'completed')
        self.job('execute', 'paused')
        with patch.object(coordinator, 'health', return_value={'paused': False}), patch.object(coordinator, 'configure') as configure, patch.object(coordinator, 'command') as command:
            report, stop = coordinator.tick(self.root, self.manifest)
        self.assertTrue(stop)
        self.assertFalse(report['accepted'])
        self.assertEqual(report['terminal_chats'][-123], 'rules_removed_or_excluded')
        self.assertEqual(dict(configure.call_args.args[1]), {})
        command.assert_not_called()
