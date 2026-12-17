"""Inspect caption intents or reconcile an explicitly selected saved message.

Reconcile requires the service stopped and exclusive access to its user session.
It verifies the account, chat, outgoing text, entities and reply target before
recording a mapping. Restart and submit a fresh filter preview afterwards.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from scripts.governance_control import runtime
from tg_media_dedupe_bot.media_filter_plan import MediaFilterStore


async def reconcile(value, store, key, target):
    from telethon import TelegramClient

    from app.core.telethon_runtime import (
        get_api_credentials,
        get_bot_config,
        resolve_web_session_path,
    )

    row = store.c.execute('SELECT * FROM menu_filter_captions WHERE operation_key=?', (key,)).fetchone()
    if row is None or row['state'] != 'sending':
        raise ValueError('Expected an unresolved sending intent')
    if row['target_id'] is not None and row['target_id'] != target:
        raise ValueError('An existing target must be verified using its recorded ID')
    payload = json.loads(row['payload'])
    cfg = get_bot_config(value.manager.get_config())
    api_id, api_hash = get_api_credentials(cfg)
    client = TelegramClient(str(resolve_web_session_path(cfg)), api_id, api_hash,
                            flood_sleep_threshold=0, request_retries=0)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ValueError('User session is not authorized')
        me = await client.get_me()
        if me.bot or int(me.id) != row['account_id']:
            raise ValueError('Unexpected session identity')
        entity = await client.get_entity(row['chat_id'])
        message = await client.get_messages(entity, ids=target)
        if message is None or getattr(message, 'sender_id', None) != row['account_id']:
            raise ValueError('Expected a message sent by the execution account')
        reply = getattr(getattr(message, 'reply_to', None), 'reply_to_msg_id', None)
        if (message.message != payload['text'] or
                [bytes(e).hex() for e in (message.entities or [])] != payload['entities'] or
                reply != payload['reply_to']):
            raise ValueError('Saved text, entities or reply target do not match')
        # The operator supplies the exact target ID. Text equality alone never
        # selects a candidate from chat history.
        store.sent(key, target)
        store.verified(key)
        return {'operation': key, 'target': target, 'state': 'verified'}
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'reconcile'])
    parser.add_argument('--config', default='/app/config.json')
    parser.add_argument('--operation')
    parser.add_argument('--target', type=int)
    parser.add_argument('--exclusive-session', action='store_true')
    args = parser.parse_args()
    if args.action == 'reconcile' and not (args.exclusive_session and args.operation and args.target):
        parser.error('reconcile requires --exclusive-session, --operation and --target')
    value = runtime(args.config)
    try:
        store = MediaFilterStore(value.db)
        if args.action == 'status':
            result = [dict(row) for row in store.c.execute('''SELECT operation_key,account_id,
                chat_id,source_id,part_index,state,target_id,updated_at FROM menu_filter_captions
                WHERE state='sending' ORDER BY updated_at LIMIT 100''')]
        else:
            result = asyncio.run(reconcile(value, store, args.operation, args.target))
        print(json.dumps(result, ensure_ascii=False))
    finally:
        value.db.close()


if __name__ == '__main__':
    main()
