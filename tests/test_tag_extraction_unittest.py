from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from tg_media_dedupe_bot.tag_extraction import (
    extract_bot_hashtags,
    extract_telethon_hashtags,
)


class TagExtractionTest(unittest.TestCase):
    def test_merges_entity_and_regex_tags_for_bot_entities(self) -> None:
        text = "#A intro #B #C"
        entities = [SimpleNamespace(type="hashtag", offset=0, length=2)]
        self.assertEqual(extract_bot_hashtags(text, entities), ["a", "b", "c"])

    def test_merges_entity_and_regex_tags_for_telethon_entities(self) -> None:
        class MessageEntityHashtag:
            offset = 0
            length = 2

        text = "#A intro #B #C"
        entities = [MessageEntityHashtag()]
        self.assertEqual(extract_telethon_hashtags(text, entities), ["a", "b", "c"])

    def test_accepts_mixed_alphanumeric_tags(self) -> None:
        text = "#4k #ipx123 #abc2024 #fc2ppv123456"
        self.assertEqual(
            extract_bot_hashtags(text, []),
            ["4k", "ipx123", "abc2024", "fc2ppv123456"],
        )

    def test_filters_pure_numeric_tags(self) -> None:
        text = "#2024 #123456 #4k"
        self.assertEqual(extract_bot_hashtags(text, []), ["4k"])

    def test_extracts_chinese_tags(self) -> None:
        text = "#国产 #剧情 #4k"
        self.assertEqual(extract_bot_hashtags(text, []), ["国产", "剧情", "4k"])

    def test_runtime_preserves_text_and_links_while_matching_explicit_ads(self) -> None:
        from tg_media_dedupe_bot.telegram_bot import _contains_ad_text, _parse_media_blacklist
        self.assertEqual(_parse_media_blacklist('text,photo'), {'photo'})
        self.assertFalse(_contains_ad_text('https://example.org/reference', ['广告']))
        self.assertTrue(_contains_ad_text('明确广告', ['广告']))


class TagExtractionWrapperParityTest(unittest.TestCase):
    def test_bot_wrapper_delegates_to_shared_extractor(self) -> None:
        src = (Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot/telegram_bot.py').read_text(encoding='utf-8')
        self.assertIn('def _extract_hashtags_bot(text: str, entities: list[Any] | None) -> list[str]:', src)
        self.assertIn('return extract_bot_hashtags(text, entities)', src)

    def test_telethon_wrapper_delegates_to_shared_extractor(self) -> None:
        src = (Path(__file__).resolve().parents[1] / 'tg_media_dedupe_bot/telethon_tags.py').read_text(encoding='utf-8')
        self.assertIn('def _extract_hashtags(text: str, entities: list[Any] | None) -> list[str]:', src)
        self.assertIn('return extract_telethon_hashtags(text, entities)', src)



if __name__ == "__main__":
    unittest.main()
