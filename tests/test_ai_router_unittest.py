from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tg_media_dedupe_bot.db import Database


class _FakeAdapter:
    def __init__(self, outcomes: dict[str, list[object]]) -> None:
        self._outcomes = outcomes

    def generate(self, *, provider_key: str, model_key: str, prompt: str, timeout_ms: int) -> dict[str, object]:
        queue = self._outcomes.get(provider_key, [])
        if not queue:
            raise RuntimeError(f"no outcome for {provider_key}")
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class AiRouterTest(unittest.TestCase):
    def test_route_retries_and_fallbacks_then_records_event(self) -> None:
        from app.services.ai_router import route_ai_request

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "bot.db"
            db = Database(db_path)
            try:
                adapter = _FakeAdapter(
                    outcomes={
                        "main": [TimeoutError("timeout"), TimeoutError("retry timeout")],
                        "backup": [{"text": "ok", "latency_ms": 140}],
                    }
                )
                result = route_ai_request(
                    db=db,
                    adapter=adapter,
                    provider_chain=["main", "backup"],
                    model_key="main:m1",
                    prompt="ping",
                    retry_count=1,
                    timeout_ms=9000,
                )

                self.assertEqual(result["provider_key"], "backup")
                self.assertEqual(result["text"], "ok")

                metrics = db.get_ai_request_metrics_by_provider(since_ts=0)
                self.assertEqual(metrics["main"]["request_count"], 2)
                self.assertEqual(metrics["main"]["success_rate"], 0.0)
                self.assertEqual(metrics["backup"]["request_count"], 1)
                self.assertEqual(metrics["backup"]["fallback_count"], 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
