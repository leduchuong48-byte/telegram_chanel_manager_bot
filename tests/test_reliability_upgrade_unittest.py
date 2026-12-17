from __future__ import annotations

import tempfile
import unittest
import inspect
from pathlib import Path
from types import SimpleNamespace

from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.health import check_queue_metrics, get_bot_runtime_state, set_bot_runtime_state
from tg_media_dedupe_bot import telegram_bot


class _RecordingBuilder:
    def __init__(self) -> None:
        self.calls: dict[str, object] = {}

    def __getattr__(self, name: str):
        def configure(value):
            self.calls[name] = value
            return self

        return configure


class ReliabilityUpgradeTest(unittest.TestCase):
    def test_runtime_state_tracks_degraded_and_recovery(self) -> None:
        set_bot_runtime_state("running", "heartbeat ok")
        healthy = get_bot_runtime_state()
        self.assertEqual(healthy["status"], "running")
        self.assertGreater(healthy["last_ok_at"], 0)
        self.assertEqual(healthy["consecutive_failures"], 0)

        set_bot_runtime_state("degraded", "bad gateway")
        degraded = get_bot_runtime_state()
        self.assertEqual(degraded["status"], "degraded")
        self.assertGreater(degraded["last_error_at"], 0)
        self.assertEqual(degraded["consecutive_failures"], 1)

        set_bot_runtime_state("running", "heartbeat recovered")
        recovered = get_bot_runtime_state()
        self.assertEqual(recovered["status"], "running")
        self.assertEqual(recovered["consecutive_failures"], 0)

    def test_delete_error_classifier_marks_permanent_errors_terminal(self) -> None:
        failure = telegram_bot._classify_delete_error(RuntimeError("Message can't be deleted"))
        self.assertEqual(failure.disposition, "terminal")
        self.assertEqual(failure.category, "message_not_deletable")

        missing = telegram_bot._classify_delete_error(RuntimeError("Message to delete not found"))
        self.assertEqual(missing.disposition, "terminal")
        self.assertEqual(missing.category, "message_not_found")

    def test_delete_error_classifier_marks_network_errors_retryable(self) -> None:
        timeout = telegram_bot._classify_delete_error(TimeoutError("Timed out"))
        self.assertEqual(timeout.disposition, "retryable")
        self.assertEqual(timeout.category, "timeout")

        gateway = telegram_bot._classify_delete_error(RuntimeError("Bad Gateway"))
        self.assertEqual(gateway.disposition, "retryable")
        self.assertEqual(gateway.category, "upstream_unavailable")

    def test_reconcile_terminal_pending_deletions_keeps_retryable_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            try:
                for message_id, error in (
                    (1, "Message can't be deleted"),
                    (2, "Message to delete not found"),
                    (3, "Timed out"),
                ):
                    db.add_pending_deletion(
                        chat_id=-1001,
                        message_id=message_id,
                        media_key=f"media:{message_id}",
                        reason="duplicate_newer",
                    )
                    db.record_deletion_attempt(
                        chat_id=-1001,
                        message_id=message_id,
                        media_key=f"media:{message_id}",
                        result="failed",
                        error=error,
                    )

                reconciled = db.reconcile_terminal_pending_deletions()
                pending = db.list_pending_deletions(chat_id=-1001, limit=10)
                events = db.list_deletion_events(chat_id=-1001, limit=10)
            finally:
                db.close()

        self.assertEqual(reconciled, 2)
        self.assertEqual([row[0] for row in pending], [3])
        terminal_events = [row for row in events if row["event_type"] == "delete_terminal_reconciled"]
        self.assertEqual(len(terminal_events), 2)

    def test_record_deletion_failure_removes_terminal_pending_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "bot.db")
            try:
                db.add_pending_deletion(
                    chat_id=-1001,
                    message_id=10,
                    media_key="media:10",
                    reason="duplicate_newer",
                )
                failure = db.record_deletion_failure(
                    chat_id=-1001,
                    message_id=10,
                    media_key="media:10",
                    reason="duplicate_newer",
                    error="Message to delete not found",
                )
                pending = db.list_pending_deletions(chat_id=-1001, limit=10)
            finally:
                db.close()

        self.assertEqual(failure.disposition, "terminal")
        self.assertEqual(pending, [])

    def test_application_builder_uses_bounded_network_settings(self) -> None:
        builder = _RecordingBuilder()
        configured = telegram_bot._configure_application_builder(builder)

        self.assertIs(configured, builder)
        self.assertEqual(builder.calls["connect_timeout"], 10)
        self.assertEqual(builder.calls["read_timeout"], 30)
        self.assertEqual(builder.calls["write_timeout"], 30)
        self.assertEqual(builder.calls["pool_timeout"], 10)
        self.assertEqual(builder.calls["connection_pool_size"], 64)
        self.assertEqual(builder.calls["get_updates_connect_timeout"], 10)
        self.assertEqual(builder.calls["get_updates_read_timeout"], 45)
        self.assertEqual(builder.calls["get_updates_pool_timeout"], 10)
        self.assertEqual(builder.calls["http_version"], "1.1")

    def test_queue_health_metrics_expose_pending_and_forwarding_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bot.db"
            db = Database(path)
            try:
                db.add_pending_deletion(
                    chat_id=-1001,
                    message_id=80,
                    media_key="media:80",
                    reason="duplicate_newer",
                )
                db.record_deletion_attempt(
                    chat_id=-1001,
                    message_id=80,
                    media_key="media:80",
                    result="failed",
                    error="Timed out",
                )
                db.claim_forwarding_batch(
                    rule_id="bot_mode:-1001:-2001",
                    source_chat_id=-1001,
                    target_chat_id=-2001,
                    source_message_ids=[81],
                    media_group_id=None,
                    worker_id="health-test",
                )
            finally:
                db.close()

            metrics = check_queue_metrics(path)

        self.assertEqual(metrics["status"], "ok")
        self.assertEqual(metrics["pending_deletions"], 1)
        self.assertEqual(metrics["forwarding_sending"], 1)

    def test_run_bot_wires_reliability_helpers(self) -> None:
        source = inspect.getsource(telegram_bot.run_bot)
        self.assertIn("_configure_application_builder", source)
        self.assertIn("application.add_error_handler(_handle_application_error)", source)
        self.assertIn("allowed_updates=_BOT_ALLOWED_UPDATES", source)


class ApplicationErrorHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_application_error_handler_marks_network_failure_degraded(self) -> None:
        set_bot_runtime_state("running", "heartbeat ok")
        context = SimpleNamespace(error=RuntimeError("Bad Gateway"))

        await telegram_bot._handle_application_error(None, context)

        state = get_bot_runtime_state()
        self.assertEqual(state["status"], "degraded")
        self.assertIn("upstream_unavailable", state["detail"])
        self.assertEqual(state["consecutive_failures"], 1)

    async def test_runtime_heartbeat_recovers_after_network_failure(self) -> None:
        class Bot:
            async def get_me(self):
                return SimpleNamespace(id=1)

        set_bot_runtime_state("degraded", "bad gateway")
        await telegram_bot._runtime_heartbeat_once(SimpleNamespace(bot=Bot()))

        state = get_bot_runtime_state()
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["consecutive_failures"], 0)

    async def test_runtime_heartbeat_marks_failure_degraded(self) -> None:
        class Bot:
            async def get_me(self):
                raise RuntimeError("Bad Gateway")

        set_bot_runtime_state("running", "ok")
        await telegram_bot._runtime_heartbeat_once(SimpleNamespace(bot=Bot()))

        state = get_bot_runtime_state()
        self.assertEqual(state["status"], "degraded")
        self.assertIn("upstream_unavailable", state["detail"])


if __name__ == "__main__":
    unittest.main()
