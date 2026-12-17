"""Durable access-loss notices and explicit administrator decisions."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import secrets
import sqlite3
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from tg_media_dedupe_bot.controller_auth import resolve_controller_policy

log = logging.getLogger(__name__)


def initialize(db):
    db._conn.executescript('''
    CREATE TABLE IF NOT EXISTS chat_access_reviews(
      token TEXT PRIMARY KEY,account_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
      state TEXT NOT NULL,reason TEXT NOT NULL,created_at REAL NOT NULL,
      updated_at REAL NOT NULL,rules_hash TEXT NOT NULL DEFAULT '',
      after_hash TEXT NOT NULL DEFAULT '',confirmed_by INTEGER NOT NULL DEFAULT 0,
      detail TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS idx_access_review_chat ON chat_access_reviews(account_id,chat_id,created_at);
    CREATE TABLE IF NOT EXISTS chat_access_deliveries(
      token TEXT NOT NULL,user_id INTEGER NOT NULL,message_id INTEGER NOT NULL DEFAULT 0,
      retry_at REAL NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(token,user_id));
    ''')


def record_access(db, account: int, chat: int, *, inaccessible: bool, reason: str = ''):
    previous = db._conn.execute('SELECT * FROM chat_access_reviews WHERE account_id=? AND chat_id=? ORDER BY created_at DESC LIMIT 1', (account, chat)).fetchone()
    if inaccessible:
        if previous and previous['state'] not in {'resolved', 'stale'}:
            return  # One notice per access-loss episode, including a keep decision.
        now = time.time()
        with db._conn:
            db._conn.execute('INSERT INTO chat_access_reviews(token,account_id,chat_id,state,reason,created_at,updated_at) VALUES(?,?,?,\'pending\',?,?,?)',
                             (secrets.token_hex(12), account, chat, reason, now, now))
    elif previous and previous['state'] not in {'deleted', 'resolved', 'applying', 'reload_pending'}:
        update(db, previous['token'], state='resolved', detail='群组访问已恢复')


def update(db, token, **values):
    allowed = {'state', 'rules_hash', 'after_hash', 'confirmed_by', 'detail'}
    if not values.keys() <= allowed:
        raise ValueError('Unknown access review field')
    values['updated_at'] = time.time()
    with db._conn:
        db._conn.execute('UPDATE chat_access_reviews SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE token=?', (*values.values(), token))


def administrators(db, config):
    rows = db.list_telegram_controllers(enabled_only=False)
    if rows:
        return {int(row['user_id']) for row in rows if row['enabled'] and row['role'] in {'owner', 'admin'}}
    # Never let a callback sender bind themselves as the first controller.
    legacy = db.get_setting('controller_user_id') or config.get('bot', {}).get('admin_id')
    if not str(legacy or '').isdigit() or int(legacy) <= 0:
        return set()
    policy = resolve_controller_policy(controller_rows=[], legacy_controller_id=legacy, current_user_id=0)
    return policy.allowed_ids


def related_rules(config, chat):
    settings = config.get('source_cleanup', {})
    def includes(value):
        try:
            return int(value) == chat
        except (ValueError, TypeError):
            return False
    return {'governance': {key: any(includes(i) for i in settings.get(key, []))
                           for key in ('chat_ids', 'write_chat_ids', 'exclude_chat_ids')},
            'forwarding_rules': [rule for rule in config.get('forwarding_rules', [])
                                 if any(includes(rule.get(k)) for k in ('source_id', 'target_id'))]}


def fingerprint(config, chat):
    return hashlib.sha256(json.dumps(related_rules(config, chat), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def remove_rules(config, chat):
    result = copy.deepcopy(config)
    settings = result.setdefault('source_cleanup', {})
    for key in ('chat_ids', 'write_chat_ids', 'batch_write_chat_ids'):
        if key in settings:
            settings[key] = [i for i in settings[key] if int(i) != chat]
    settings['exclude_chat_ids'] = sorted({int(i) for i in settings.get('exclude_chat_ids', [])} | {chat})
    matches = related_rules(config, chat)['forwarding_rules']
    result['forwarding_rules'] = [rule for rule in result.get('forwarding_rules', []) if rule not in matches]
    return result


def effective_config(config, directory):
    """Apply confirmed removals from the existing persistent ledger.

    Production mounts config.json read-only. A durable deletion record filters
    effective rules for every config consumer, including after restart.
    """
    path = Path(config.get('database', {}).get('path') or './data/bot.db').expanduser()
    if not path.is_absolute():
        path = Path(directory) / path
    if not path.exists():
        return config
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='chat_access_reviews'").fetchone():
            return config
        rows = connection.execute("SELECT DISTINCT chat_id FROM chat_access_reviews WHERE state IN ('reload_pending','deleted') AND confirmed_by>0").fetchall()
    for row in rows:
        config = remove_rules(config, row[0])
    return config


async def notify_once(db, bot, config):
    admins = administrators(db, config)
    for row in db._conn.execute("SELECT * FROM chat_access_reviews WHERE state='pending' ORDER BY created_at").fetchall():
        token, chat = row['token'], row['chat_id']
        current_hash = fingerprint(config, chat)
        if row['rules_hash'] and row['rules_hash'] != current_hash:
            update(db, token, state='stale', detail='待确认的规则已经变化')
            record_access(db, row['account_id'], chat, inaccessible=True, reason=row['reason'])
            continue
        update(db, token, rules_hash=current_hash)
        count = len(related_rules(config, chat)['forwarding_rules'])
        text = (f'⚠️ 群组访问异常\n群 ID：{chat}\n原因：{row["reason"]}\n'
                f'是否删除该群的自动治理配置及涉及该群的 {count} 条转发规则？\n'
                '确认后会移出治理名单、停止该群任务并阻止自动重新接入；历史记录与群消息保留。\n'
                '只有点击“确认删除该群规则”才会执行；选择保留或不回复均保留规则。')
        markup = InlineKeyboardMarkup([[InlineKeyboardButton('确认删除该群规则', callback_data=f'cm:access:delete:{token}')],
                                       [InlineKeyboardButton('保留规则', callback_data=f'cm:access:keep:{token}')]])
        for user in sorted(admins):
            with db._conn:
                db._conn.execute('INSERT OR IGNORE INTO chat_access_deliveries(token,user_id) VALUES(?,?)', (token, user))
            delivery = db._conn.execute('SELECT * FROM chat_access_deliveries WHERE token=? AND user_id=?', (token, user)).fetchone()
            if delivery['message_id'] or delivery['retry_at'] > time.time():
                continue
            with db._conn:
                db._conn.execute('UPDATE chat_access_deliveries SET retry_at=?,attempts=attempts+1 WHERE token=? AND user_id=?', (time.time() + 3600, token, user))
            try:
                message = await bot.send_message(chat_id=user, text=text, reply_markup=markup)
            except Exception as exc:  # noqa: BLE001 - one failed private delivery must not suppress other administrators
                log.warning('access_notice_delivery_failed category=%s', type(exc).__name__)
            else:
                with db._conn:
                    db._conn.execute('UPDATE chat_access_deliveries SET message_id=? WHERE token=? AND user_id=?', (message.message_id, token, user))


async def handle_callback(db, query, config, decide):
    parts = str(query.data or '').split(':')
    if len(parts) != 4 or parts[:2] != ['cm', 'access'] or parts[2] not in {'keep', 'delete'}:
        await query.answer('参数无效', show_alert=True)
        return
    user = int(query.from_user.id)
    message = query.message
    if message is None or str(message.chat.type) != 'private' or int(message.chat.id) != user or user not in administrators(db, config):
        await query.answer('仅限已登记的主管理员或管理员在私聊中确认', show_alert=True)
        return
    token = parts[3]
    row = db._conn.execute('SELECT * FROM chat_access_reviews WHERE token=?', (token,)).fetchone()
    delivery = db._conn.execute('SELECT message_id FROM chat_access_deliveries WHERE token=? AND user_id=?', (token, user)).fetchone()
    if row is None or not delivery or delivery['message_id'] != message.message_id or row['state'] != 'pending':
        await query.answer('该请求已处理或已失效', show_alert=True)
        return
    with db._conn:
        claimed = db._conn.execute("UPDATE chat_access_reviews SET state=?,confirmed_by=?,updated_at=? WHERE token=? AND state='pending'",
                                  ('kept' if parts[2] == 'keep' else 'deleting', user, time.time(), token)).rowcount
    if not claimed:
        await query.answer('其他管理员已处理该请求', show_alert=True)
        return
    await query.answer('正在处理确认')
    if parts[2] == 'keep':
        update(db, token, state='kept', confirmed_by=user, detail='管理员选择保留规则')
        text = f'已保留群 {row["chat_id"]} 的规则。访问恢复后可继续处理。'
    else:
        # The durable intent is saved before dispatch, so a restart can finish it.
        try:
            text = await decide(token, user)
        except Exception as exc:  # noqa: BLE001 - retain confirmation for recovery, never silently discard it
            log.warning('access_rule_removal_deferred category=%s', type(exc).__name__)
            text = '已记录删除确认，正在等待运行时完成检查。结果会通过 Bot 通知。'
    await query.edit_message_text(text=text)


async def apply_confirmed(runtime, token, user):
    db, manager = runtime.db, runtime.manager
    row = db._conn.execute('SELECT * FROM chat_access_reviews WHERE token=?', (token,)).fetchone()
    if row is None or row['state'] not in {'deleting', 'applying', 'reload_pending'} or row['confirmed_by'] != user:
        return '请求已处理或已失效。'
    chat = row['chat_id']
    if row['state'] != 'reload_pending':
        if row['account_id'] != runtime.account:
            raise RuntimeError('用户会话身份已变化，保留规则')
        config = manager.get_config()
        if user not in administrators(db, config):
            update(db, token, state='kept', detail='确认人的管理员权限已撤销')
            return '管理员权限已变化，已保留规则。'
        await runtime.check_capabilities()
        fresh = db._conn.execute('SELECT state FROM chat_access_reviews WHERE token=?', (token,)).fetchone()
        if fresh['state'] != row['state']:
            return '群组访问已恢复，已保留规则。'
        access = runtime.store.chat(runtime.account, chat)
        if access['capability'] != 'blocked':
            update(db, token, state='resolved', detail='群组已可读取')
            return '群组访问已恢复，已保留规则。'
        if access['detail'] != '用户账号未入群或无权访问' and not access['detail'].startswith(('ChannelPrivateError:', 'UserBannedInChannelError:', 'ChatForbiddenError:')):
            raise RuntimeError('当前无法可靠确认群访问状态，保留规则等待重试')
        config = manager.get_config()
        if fingerprint(config, chat) != row['rules_hash']:
            update(db, token, state='stale', detail='规则已改变，需重新确认')
            record_access(db, runtime.account, chat, inaccessible=True, reason=row['reason'])
            return '规则已变化，已保留现有规则；请确认新通知。'
        # Commit the rule removal and legacy write guards together. The config
        # adapter reads this ledger; no writable config mount is required.
        with db._conn:
            db._conn.execute("UPDATE jobs SET status='paused',last_error='管理员确认移除群规则' WHERE chat_id=? AND status IN ('pending','running','retry_wait')", (chat,))
            for name, value in (('dry_run', '1'), ('delete_duplicates', '0'), ('hide_forward_source', '0')):
                db._conn.execute('INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at', (f'chat:{chat}:{name}', value, int(time.time())))
            db._conn.execute("UPDATE chat_access_reviews SET state='reload_pending',detail='规则移除已提交，等待重载',updated_at=? WHERE token=?", (time.time(), token))
    success, _ = await manager.reload_config()
    if not success:
        raise RuntimeError('规则已移除，运行时重载待重试')
    update(db, token, state='deleted', detail='管理员确认后已移除规则')
    return f'已按管理员确认删除群 {chat} 的自动治理及关联转发规则，并停止该群任务。'


async def dispatch_decision(token, user):
    import asyncio

    from app.services.source_cleanup import current_runtime
    runtime = current_runtime()
    if runtime is None or runtime.loop is None or not runtime.client or not runtime.client.is_connected():
        raise RuntimeError('用户运行时未就绪')
    async def call():
        async with runtime._rpc_lock:
            if runtime.store.next_at(f'account:{runtime.account}') > time.time():
                raise RuntimeError('正在等待 Telegram 冷却后重新核验权限')
            return await apply_confirmed(runtime, token, user)
    if asyncio.get_running_loop() is runtime.loop:
        return await call()
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call(), runtime.loop))


async def recover_decisions(db, bot):
    for row in db._conn.execute("SELECT token,confirmed_by FROM chat_access_reviews WHERE state IN ('deleting','applying','reload_pending') AND updated_at<?", (time.time() - 60,)).fetchall():
        update(db, row['token'], detail='正在恢复已确认的规则移除')
        try:
            text = await dispatch_decision(row['token'], row['confirmed_by'])
        except Exception as exc:  # noqa: BLE001 - preserve durable confirmation while the owner reconnects
            log.warning('access_decision_retry category=%s', type(exc).__name__)
            continue
        await bot.send_message(chat_id=row['confirmed_by'], text=text)
