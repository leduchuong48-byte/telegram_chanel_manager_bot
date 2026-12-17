"""Conservative automatic-cleanup rules shared by Bot API and MTProto."""

from __future__ import annotations

import json
from typing import Any


def bot_id_from_token(token: str | None) -> int | None:
    prefix = str(token or '').partition(':')[0]
    return int(prefix) if prefix.isdigit() else None


def protection_reason(message: Any, *, bot_id: int | None, bot_username: str = '') -> str:
    sender = getattr(message, 'from_user', None)
    sender_id = getattr(sender, 'id', None) or getattr(message, 'sender_id', None)
    if sender_id is None:
        sender_id = getattr(getattr(message, 'from_id', None), 'user_id', None)
    if bot_id and sender_id == bot_id:
        return 'protected:own_bot'
    text = getattr(message, 'text', None) or getattr(message, 'message', '') or ''
    for entity in getattr(message, 'entities', None) or []:
        kind = getattr(entity, 'type', None)
        if kind != 'bot_command' and type(entity).__name__ != 'MessageEntityBotCommand':
            continue
        if entity.offset != 0:
            continue
        # Telegram entity offsets and lengths count UTF-16 code units.
        command = text.encode('utf-16-le')[:entity.length * 2].decode('utf-16-le')
        _, separator, target = command.partition('@')
        if not separator or (bot_username and target.casefold() == bot_username.casefold()):
            return 'protected:bot_command'
    return ''


def contains_ad_keyword(text: str, keywords: list[str]) -> bool:
    folded = text.casefold()
    return any(keyword and keyword.casefold() in folded for keyword in keywords)


def migrate_text_blacklist(db: Any, chat_id: int) -> set[str]:
    """Retire text-only auto deletion, preserving the original setting once."""
    key = f'chat:{chat_id}:media_blacklist'
    raw = db.get_setting(key)
    try:
        decoded = json.loads(raw or '[]')
    except (ValueError, TypeError):
        decoded = (raw or '').split(',')
    values = decoded if isinstance(decoded, list) else str(decoded).split(',')
    blacklist = {str(value).strip().lower() for value in values if str(value).strip()}
    if 'text' in blacklist:
        backup = f'migration:preserve_text_v1:{chat_id}:media_blacklist'
        if db.get_setting(backup) is None:
            db.set_setting(backup, raw)
        blacklist.discard('text')
        db.set_setting(key, ','.join(sorted(blacklist)))
        db.record_deletion_event(
            chat_id=chat_id, message_id=0, event_type='policy_migrated',
            reason='preserve_human_text', result='updated',
            detail='text blacklist retired; original saved in settings',
        )
    return blacklist


def review_legacy_deletion(db: Any, chat_id: int, message_id: int, reason: str) -> None:
    """Bot API cannot fetch arbitrary messages to verify a stale reservation."""
    db.remove_pending_deletion(chat_id=chat_id, message_id=message_id)
    db.record_deletion_event(
        chat_id=chat_id, message_id=message_id, event_type='review_required',
        reason=reason, result='review',
        detail='live content verification required; use user-account cleanup',
    )
