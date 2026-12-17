"""Docker-host maintenance client; uses the durable ledger, never Web credentials.

Non-session commands may run via docker exec. inspect/verify require the service
container to be stopped and this client to be the only owner of the user session.
Configuration changes require a service restart to take effect.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace


def runtime(config_path: str):
    from app.services.source_cleanup import SourceCleanupRuntime
    from tg_media_dedupe_bot.db import Database
    from tg_media_dedupe_bot.paths import resolve_app_path
    config = json.loads(Path(config_path).read_text())
    db = Database(resolve_app_path(config.get('database', {}).get('path') or './data/bot.db'))
    value = SourceCleanupRuntime(db, SimpleNamespace(get_config=lambda: config))
    value.account = int(config['source_cleanup']['account_id'])
    value.refresh_enrollment()
    return value


async def session_action(value, args):
    from telethon import TelegramClient

    from app.core.telethon_runtime import (
        get_api_credentials,
        get_bot_config,
        resolve_web_session_path,
    )
    cfg = get_bot_config(value.manager.get_config())
    api_id, api_hash = get_api_credentials(cfg)
    client = TelegramClient(str(resolve_web_session_path(cfg)), api_id, api_hash,
                            flood_sleep_threshold=0, request_retries=0)
    value.client = client
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError('Existing Telegram user session is not authorized')
        me = await client.get_me()
        if me.bot or int(me.id) != value.account:
            raise RuntimeError('Unexpected user session identity')
        await value.check_capabilities()
        if args.action == 'inspect':
            return await value.inspect_message(args.chat[0], args.message)
        return await value.verify_completed(limit=50, after_action_id=args.after, job_id=args.job)
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'pause', 'resume', 'submit', 'verify', 'inspect', 'control'])
    parser.add_argument('--config', default='/app/config.json')
    parser.add_argument('--chat', type=int, action='append')
    parser.add_argument('--message', type=int)
    parser.add_argument('--job')
    parser.add_argument('--operation', choices=['pause', 'resume', 'cancel'])
    parser.add_argument('--scope', choices=['dedupe', 'tags'], default='dedupe')
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--after', type=int, default=0)
    parser.add_argument('--exclusive-session', action='store_true', help='Assert the application is stopped')
    args = parser.parse_args()
    value = runtime(args.config)
    try:
        if args.action == 'status':
            result = {'paused': value.store.next_at('pause:source_cleanup') > 0,
                      'enrollment': value.enrollment,
                      'jobs': [dict(r) for r in value.db._conn.execute(
                          "SELECT job_id,chat_id,status,scanned,matched,acted,failed,last_error FROM jobs WHERE task_type='source_cleanup' ORDER BY created_at DESC LIMIT 20")]}
        elif args.action == 'pause':
            value.store.defer_scope('pause:source_cleanup', 253402300799)
            result = {'paused': True, 'restart_required': True}
        elif args.action == 'resume':
            with value.db._conn:
                value.db._conn.execute("DELETE FROM source_cleanup_schedule WHERE scope='pause:source_cleanup'")
            result = {'paused': False, 'restart_required': True}
        elif args.action == 'submit':
            result = {'job_ids': [value.submit(chat, dry_run=args.preview, operation_scope=args.scope)
                                  for chat in args.chat or value.chat_ids]}
        elif args.action == 'control':
            if not args.job or not args.operation:
                parser.error('--job and --operation required')
            value.control(args.job, args.operation)
            result = {'job_id': args.job, 'operation': args.operation}
        else:
            if not args.exclusive_session:
                parser.error('Stop the application before using --exclusive-session')
            if args.action == 'inspect' and (not args.chat or not args.message):
                parser.error('--chat and --message required')
            result = asyncio.run(session_action(value, args))
        print(json.dumps(result, ensure_ascii=False))
    finally:
        value.db.close()


if __name__ == '__main__':
    main()
