from __future__ import annotations

import unittest
from pathlib import Path


class TagRebuildMtprotoHistoryOpsTest(unittest.TestCase):
    def test_tag_rebuild_uses_mtproto_history_helpers(self) -> None:
        path = Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot' / 'telegram_bot.py'
        src = path.read_text(encoding='utf-8')

        start = src.find('async def _start_tag_rebuild(')
        end = src.find('async def _cmd_tag_rebuild(')
        self.assertGreater(start, -1)
        self.assertGreater(end, start)
        block = src[start:end]

        self.assertIn('_telethon_delete_message_with_reason(', block)
        self.assertIn('_telethon_copy_and_replace_messages(', block)
        self.assertNotIn('await _delete_message_with_reason(', block)
        self.assertNotIn('await _copy_and_replace_messages(', block)

    def test_tag_build_uses_mtproto_history_helpers(self) -> None:
        path = Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot' / 'telegram_bot.py'
        src = path.read_text(encoding='utf-8')

        start = src.find('async def _start_tag_build(')
        end = src.find('async def _cmd_tag_build(')
        self.assertGreater(start, -1)
        self.assertGreater(end, start)
        block = src[start:end]

        self.assertIn('_telethon_delete_message_with_reason(', block)
        self.assertIn('_telethon_copy_and_replace_messages(', block)
        self.assertNotIn('await _delete_message_with_reason(', block)
        self.assertNotIn('await _copy_and_replace_messages(', block)


    def test_mtproto_delete_calls_do_not_pass_context_keyword(self) -> None:
        path = Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot' / 'telegram_bot.py'
        src = path.read_text(encoding='utf-8')

        for start_name, end_name in [
            ('async def _start_tag_rebuild(', 'async def _cmd_tag_rebuild('),
            ('async def _start_tag_build(', 'async def _cmd_tag_build('),
        ]:
            start = src.find(start_name)
            end = src.find(end_name)
            self.assertGreater(start, -1)
            self.assertGreater(end, start)
            block = src[start:end]

            lines = block.splitlines()
            call_idxs = [i for i, l in enumerate(lines) if 'await _telethon_delete_message_with_reason(' in l]
            self.assertGreater(len(call_idxs), 0, f'expected telethon delete calls in {start_name}')
            for idx in call_idxs:
                window = lines[idx: idx + 16]
                self.assertFalse(any('context=' in w for w in window), f'context keyword found near local line {idx + 1}')


if __name__ == '__main__':
    unittest.main()
