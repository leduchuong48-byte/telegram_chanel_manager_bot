"""Shared enrollment and caption decisions, without Telegram side effects."""
from __future__ import annotations

from typing import Any

from tg_media_dedupe_bot.tag_extraction import extract_telethon_hashtags


def enrollment(config: dict[str, Any], managed: list[dict[str, Any]]) -> dict[int, str]:
    settings = config.get('source_cleanup', {})
    explicit = {int(i) for i in settings.get('chat_ids', [])}
    excluded = {int(i) for i in settings.get('exclude_chat_ids', [])}
    result = {chat: 'pending_verification' for chat in explicit}
    for row in managed:
        chat = int(row['chat_id'])
        if row.get('chat_type') not in {'group', 'supergroup', 'channel'}:
            continue
        if settings.get('auto_enroll_managed') and row.get('is_active') and row.get('bot_can_manage'):
            result[chat] = 'pending_verification'
        elif chat not in result:
            result[chat] = 'pending_enrollment'
    for chat in excluded:
        result[chat] = 'excluded'
    return result


def tag_caption(text: str, entities: list[Any], *, aliases: dict[str, str], counts: list[tuple[str, int]], count: int) -> str | None:
    # Reuse the established text/alias rules; model and visual inference are not implied.
    from tg_media_dedupe_bot.telegram_bot import (
        _apply_tag_aliases,
        _build_tag_caption,
        _match_tags_excluding,
        _strip_hashtags,
    )
    if not text:
        return None
    original = extract_telethon_hashtags(text, entities)
    mapped = _apply_tag_aliases(original, aliases)
    base = _strip_hashtags(text)
    extra = _match_tags_excluding(base, counts, max_tags=max(0, count - len(mapped)), exclude=mapped)
    if mapped == original and not extra:
        return None
    return _build_tag_caption(base, [*mapped, *extra])
