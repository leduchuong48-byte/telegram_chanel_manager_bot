from __future__ import annotations

import unittest
from pathlib import Path


class TagRebuildDeleteEventTypeTest(unittest.TestCase):
    def test_all_tag_rebuild_delete_calls_pass_event_type(self) -> None:
        path = Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot' / 'telegram_bot.py'
        lines = path.read_text(encoding='utf-8').splitlines()

        start = next(i for i, l in enumerate(lines) if 'async def _start_tag_rebuild(' in l)
        end = next(i for i, l in enumerate(lines) if 'async def _cmd_tag_rebuild(' in l)
        block = lines[start:end]

        call_idxs = [i for i, l in enumerate(block) if 'await _telethon_delete_message_with_reason(' in l]
        self.assertGreater(len(call_idxs), 0, 'expected tag_rebuild delete calls')

        missing = []
        for idx in call_idxs:
            window = block[idx: idx + 16]
            if not any('event_type=' in w for w in window):
                missing.append(idx + 1)

        self.assertEqual([], missing, f'missing event_type in tag_rebuild delete calls at local lines: {missing}')


if __name__ == '__main__':
    unittest.main()
