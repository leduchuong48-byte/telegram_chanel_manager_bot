"""Single-owner MTProto cleanup runtime with durable copy/delete stages."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from telethon import TelegramClient, events, functions, types

from app.core.telethon_runtime import (
    get_api_credentials,
    get_bot_config,
    resolve_web_session_path,
)
from app.services.media_governance import enrollment, tag_caption
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.message_policy import (
    bot_id_from_token,
    contains_ad_keyword,
    migrate_text_blacklist,
    protection_reason,
)
from tg_media_dedupe_bot.source_cleanup_store import (
    TERMINAL,
    CleanupStore,
    encode,
    same_content,
    snapshot,
    unit,
)

log = logging.getLogger(__name__)
_CURRENT: SourceCleanupRuntime | None = None


def owns_chat(config: dict[str, Any], chat_id: int) -> bool:
    settings = config.get("source_cleanup", {})
    if not settings.get('enabled') or int(chat_id) in {int(i) for i in settings.get('exclude_chat_ids', [])}:
        return False
    return int(chat_id) in {int(i) for i in settings.get('chat_ids', [])} or bool(
        _CURRENT and int(chat_id) in _CURRENT.chat_ids and settings.get('auto_enroll_managed')
    )


async def dispatch_owned_session(chat_id: int, callback):
    r = _CURRENT
    if r is None or r.loop is None or chat_id not in r.entities:
        raise RuntimeError('群组用户会话尚未通过核验')
    async def call():
        async with r._rpc_lock:
            return await callback(r.client, r.entities[chat_id], r)
    if asyncio.get_running_loop() is r.loop:
        return await call()
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call(), r.loop))


def current_runtime() -> SourceCleanupRuntime | None:
    return _CURRENT


async def submit_from_bot(chat_id: int, all_chats: bool = False) -> list[str]:
    runtime = _CURRENT
    if runtime is None or runtime.loop is None:
        raise RuntimeError("用户清洗运行时尚未就绪")

    async def submit():
        return [
            runtime.submit(chat)
            for chat in (runtime.chat_ids if all_chats else [chat_id])
        ]

    if asyncio.get_running_loop() is runtime.loop:
        return await submit()
    return await asyncio.wrap_future(
        asyncio.run_coroutine_threadsafe(submit(), runtime.loop)
    )


class Defer(Exception):
    def __init__(self, seconds: float):
        self.seconds = max(1, seconds)


class Review(Exception):
    pass


class SourceCleanupRuntime:
    def __init__(
        self, db: Database, config_manager: Any, *, client_factory=TelegramClient
    ) -> None:
        self.db = db
        from tg_media_dedupe_bot.access_review import initialize
        initialize(db)
        self.store = CleanupStore(db)
        self.manager = config_manager
        self.factory = client_factory
        self.client = None
        self.loop = None
        self.account = 0
        self.entities = {}
        self.chat_ids = []
        self._task = None
        self._status = "disabled"
        self._error = ""
        self._paused = False
        self._albums = {}
        self._event_tasks = set()
        self._last_scan = 0.0
        self._worker = f"cleanup-{uuid.uuid4().hex[:8]}"
        self._rpc_lock = asyncio.Lock()
        self._menu_media: dict[int, tuple[str, int]] = {}
        self.bot_username = ''
        self.enrollment = {}
        from app.services.media_dedup_adapter import RuntimeMediaAdapter
        from tg_media_dedupe_bot.media_deduplication import MediaDeduplication
        self.media = MediaDeduplication(db, RuntimeMediaAdapter(self))

    def acquire_menu_media(self, chat: int, token: str) -> None:
        """Called under _rpc_lock on the owner loop; exclude other writers."""
        from tg_media_dedupe_bot.menu_media import MenuMediaError
        if chat in self._menu_media:
            raise MenuMediaError('该群已有菜单媒体任务')
        active = self.db._conn.execute(
            "SELECT 1 FROM jobs WHERE chat_id=? AND task_type='source_cleanup' "
            "AND status IN ('pending','running','retry_wait','paused') LIMIT 1", (chat,)
        ).fetchone()
        if active or self.media.has_scope(chat, active_only=True):
            raise MenuMediaError('该群已有清理或媒体任务，请先完成或取消')
        self._menu_media[chat] = (token, id(self.client))

    def release_menu_media(self, chat: int, token: str) -> None:
        if self._menu_media.get(chat, (None,))[0] == token:
            self._menu_media.pop(chat, None)

    def check_menu_media(self, chat: int, token: str, *, writing: bool = False) -> None:
        from tg_media_dedupe_bot.menu_media import MenuMediaError
        if self._menu_media.get(chat) != (token, id(self.client)):
            raise MenuMediaError('用户会话或执行许可已变化，请重新提交')
        if not self.settings.get('enabled') or chat not in self.chat_ids or chat in self.settings.get('exclude_chat_ids', []):
            raise MenuMediaError('群组已不在托管范围内')
        if self._paused or self.store.next_at('pause:source_cleanup') > time.time() or self._unresolved_post_delete_verifications():
            raise MenuMediaError('当前已暂停写入或存在待核验删除')
        if not writing:
            return
        cfg = get_bot_config(self.manager.get_config())
        raw = self.db.get_setting(f'chat:{chat}:dry_run')
        dry = bool(cfg.get('dry_run', True)) if raw is None else raw.lower() in {'1','true','yes','on'}
        # Historical batch IDs scope automatic jobs. Manual leases already
        # enforce administrator consent, chat scope and writer exclusion.
        if (dry or self.settings.get('observe_only', False) or chat not in self._write_chats()
                or self.store.chat(self.account, chat)['capability'] != 'ready'):
            raise MenuMediaError('当前为模拟模式或群组写入未授权')

    def refresh_enrollment(self) -> bool:
        decisions = enrollment(self.manager.get_config(), self.db.list_managed_chats(active_only=False, limit=5000))
        ids = sorted(chat for chat, decision in decisions.items() if decision == 'pending_verification')
        changed = ids != sorted(self.chat_ids)
        self.enrollment = decisions
        self.chat_ids = ids
        self.db.set_setting('source_cleanup:enrollment', encode(decisions))
        return changed

    def observe_messages(self, chat: int, messages: list[Any], *, outcome: str = 'observed', rule_version: str = 'media-v1') -> dict[str, Any]:
        from tg_media_dedupe_bot.tag_extraction import extract_telethon_hashtags
        value = unit(messages)
        self.store.observation(self.account, chat, value, outcome, rule_version)
        self.media.observe(chat, value)
        for message in messages:
            self.db.record_message_tags(account_id=self.account, chat_id=chat, message_id=int(message.id),
                                        tags=extract_telethon_hashtags(message.message or '', message.entities or []))
        return value

    def record_tag_replacement(self, chat: int, originals: list[Any], copies: list[Any]) -> None:
        self.store.retire(self.account, chat, unit(originals)['key'])
        self.observe_messages(chat, copies, outcome='tagged', rule_version='tags-v1')

    @property
    def settings(self) -> dict[str, Any]:
        return self.manager.get_config().get("source_cleanup", {})

    def status(self) -> dict[str, Any]:
        return {
            "status": self._status,
            "detail": self._error or "user content runtime",
            "paused": self._paused,
            "account_id": self.account,
            "chat_ids": self.chat_ids,
            "connected": bool(self.client and self.client.is_connected()),
            "enrollment": self.enrollment,
            "menu_media_tasks": {str(chat): lease[0] for chat, lease in self._menu_media.items()},
            "verification_pause": json.loads(self.db.get_setting(f'source_cleanup:verification_pause:{self.account}') or '{}'),
        }

    def report(self) -> dict[str, Any]:
        return {"runtime": self.status(), **self.store.report(self.account)}

    async def inspect_message(self, chat: int, message_id: int) -> dict[str, Any]:
        if chat not in self.entities:
            raise ValueError('目标群尚未通过用户账号访问核验')
        async with self._rpc_lock:
            messages = await self.read(chat, [message_id])
            if not messages:
                mappings = [dict(row) for row in self.db._conn.execute(
                    'SELECT source_id,target_id,action_id FROM source_cleanup_mappings WHERE account_id=? AND chat_id=? AND (source_id=? OR target_id=?)',
                    (self.account, chat, message_id, message_id))]
                result = {'chat_id': chat, 'message_id': message_id, 'exists': False, 'mappings': mappings}
                self.db.set_setting(f'source_cleanup:inspection:{self.account}:{chat}:{message_id}', encode(result))
                return result
            messages = await self.complete_album(chat, messages)
            value = self.observe_messages(chat, messages)
            matches = []
            for row in self.db._conn.execute('SELECT payload FROM source_cleanup_items WHERE account_id=? AND chat_id=? AND signature=? AND alive=1',
                                            (self.account, chat, value['signature'])):
                other = json.loads(row['payload'])
                matches.append({'ids': other['ids'], 'equivalent': same_content(value, other),
                                'forwarded': other['forwarded'], 'source_key': other['key']})
            result = {'chat_id': chat, 'message_id': message_id, 'exists': True, 'ids': value['ids'],
                      'resources': [s['resource'] for s in value['snapshots']], 'signature': value['signature'], 'matches': matches}
            self.db.set_setting(f'source_cleanup:inspection:{self.account}:{chat}:{message_id}', encode(result))
            return result

    @staticmethod
    def _verify_copy(value: dict[str, Any], copies: list[Any]) -> None:
        if len(copies) != len(value["ids"]):
            raise Review("清洗副本不存在或相册不完整，禁止删除原文")
        for old, new in zip(value["snapshots"], copies):
            s = snapshot(new)
            if 'reply_to' not in old or 'reply_context' not in old:
                raise Review('旧副本记录缺少回复上下文，保留原文待核对')
            if (
                any(
                    s[k] != old[k]
                    for k in ("resource", "text", "entities", "spoiler", "topic", "reply_to", "reply_context")
                )
                or s["forwarded"]
            ):
                raise Review("副本内容或来源核验失败")
        if (
            value["album"]
            and len(value["ids"]) > 1
            and (not copies[0].grouped_id or len({m.grouped_id for m in copies}) != 1)
        ):
            raise Review("副本相册分组不完整")

    async def verify_completed(
        self, limit: int = 50, completed_after: float = 0, after_action_id: int = 0, job_id: str | None = None
    ) -> dict[str, Any]:
        """Read Telegram through the session owner and audit completed writes."""
        rows = self.db._conn.execute(
            "SELECT * FROM source_cleanup_actions WHERE account_id=? AND state='done' "
            "AND operation IN ('copy','tag','delete_duplicate','delete_policy') AND updated_at>? AND action_id>? "
            "AND (? IS NULL OR job_id=?) ORDER BY action_id LIMIT ?",
            (self.account, completed_after, after_action_id, job_id, job_id, limit),
        ).fetchall()
        results = []
        async with self._rpc_lock:
            for row in rows:
                value = json.loads(row["payload"])
                targets = json.loads(row["target_ids"])
                originals = None
                try:
                    originals = await self.read(row["chat_id"], value["ids"])
                    kept = await self.read(row["chat_id"], targets) if targets else []
                    complete = kept
                    errors = []
                    if originals:
                        errors.append("原文仍存在")
                    if row["operation"] != "delete_policy":
                        if len(kept) != len(value["ids"]):
                            errors.append("保留副本不完整")
                        elif unit(kept)["signature"] != value["signature"]:
                            errors.append("资源签名不一致")
                        elif row["operation"] in {'copy', 'tag'}:
                            self._verify_copy(self._expected_value(dict(row), value), kept)
                        else:
                            complete = await self.complete_album(row['chat_id'], kept)
                            if [m.id for m in complete] != targets:
                                errors.append('保留相册成员不完整或分组变化')
                            elif not same_content(value, unit(kept)):
                                errors.append("保留副本说明文字、格式或上下文不同")
                    results.append(
                        {
                            "action_id": row["action_id"],
                            "chat_id": row["chat_id"],
                            "operation": row["operation"],
                            "source_ids": value["ids"],
                            "target_ids": targets,
                            "ok": not errors,
                            "errors": errors,
                            "kept_ids": [m.id for m in kept],
                            "complete_ids": [m.id for m in complete],
                            "kept_signature": unit(kept)['signature'] if kept else '',
                            "equivalent": bool(kept and same_content(self._expected_value(dict(row), value), unit(kept))),
                        }
                    )
                except Exception as exc:
                    results.append(
                        {
                            "action_id": row["action_id"],
                            "ok": False,
                            "errors": [f"{type(exc).__name__}: {exc}"],
                        }
                    )
                    if getattr(exc, "seconds", None) is not None:
                        self.store.defer_scope(
                            f"account:{self.account}", time.time() + exc.seconds + 1
                        )
                        # A FloodWait did not verify this row; retry the same cursor later.
                        results.pop()
                        break
                with self.db._conn:
                    old = self.db._conn.execute('SELECT payload FROM source_cleanup_verifications WHERE action_id=?', (row['action_id'],)).fetchone()
                    if old and json.loads(old[0]).get('stage') == 'duplicate_post_delete':
                        prior = json.loads(old[0])
                        results[-1] = {**prior, **results[-1], 'recovery': True,
                                       'source_absent': not originals if originals is not None else prior.get('source_absent'),
                                       'status': 'verified' if results[-1]['ok'] else 'review'}
                    self.db._conn.execute('INSERT OR REPLACE INTO source_cleanup_verifications VALUES(?,?,?,?)',
                                          (row['action_id'], int(results[-1]['ok']), encode(results[-1]), time.time()))
                self._refresh_verification_pause()
                await asyncio.sleep(1)
        return {
            "checked": len(results),
            "passed": sum(r["ok"] for r in results),
            "results": results,
            "next_action_id": results[-1]['action_id'] if results else after_action_id,
            "has_more": len(rows) == limit or len(results) < len(rows),
        }

    def _unresolved_post_delete_verifications(self) -> list[int]:
        return [int(row[0]) for row in self.db._conn.execute(
            "SELECT v.action_id FROM source_cleanup_verifications v JOIN source_cleanup_actions a ON a.action_id=v.action_id "
            "WHERE a.account_id=? AND a.state='done' AND a.operation='delete_duplicate' AND v.ok=0 "
            "AND json_extract(v.payload,'$.stage')='duplicate_post_delete' ORDER BY v.action_id", (self.account,))]

    def _refresh_verification_pause(self) -> None:
        unresolved = self._unresolved_post_delete_verifications()
        key = f'source_cleanup:verification_pause:{self.account}'
        if unresolved:
            self._paused = True
            self.store.defer_scope('pause:source_cleanup', 253402300799)
            self.db.set_setting(key, encode({'state': 'blocked', 'action_ids': unresolved, 'resume_required': True}))
        elif self.db.get_setting(key):
            self.db.set_setting(key, encode({'state': 'resolved', 'action_ids': [], 'resume_required': True}))

    async def _verify_duplicate_after_delete(self, row: dict[str, Any], value: dict[str, Any]) -> None:
        result = {'action_id': row['action_id'], 'chat_id': row['chat_id'], 'operation': 'delete_duplicate',
                  'source_ids': value['ids'], 'target_ids': json.loads(row['target_ids']),
                  'stage': 'duplicate_post_delete', 'source_absent': True, 'ok': False, 'errors': []}
        result['expected_signature'] = value['signature']
        try:
            kept = await self.read(row['chat_id'], result['target_ids'])
            complete = await self.complete_album(row['chat_id'], kept) if kept else []
            result['kept_ids'] = [m.id for m in kept]
            result['complete_ids'] = [m.id for m in complete]
            result['kept_signature'] = unit(kept)['signature'] if kept else ''
            result['equivalent'] = bool(kept and same_content(value, unit(kept)))
            if result['kept_ids'] != result['target_ids'] or result['complete_ids'] != result['target_ids']:
                result['errors'].append('删除后保留单元缺失或相册不完整')
            elif not same_content(value, unit(kept)):
                result['errors'].append('删除后保留单元内容或上下文不一致')
            result['ok'] = not result['errors']
            result['status'] = 'verified' if result['ok'] else 'review'
        except Exception as exc:  # noqa: BLE001 - Telegram read failures must not undo the already confirmed deletion
            result['errors'] = [f'{type(exc).__name__}: {exc}']
            result['status'] = 'retry_wait'
            if getattr(exc, 'seconds', None) is not None:
                result['retry_after'] = time.time() + exc.seconds + 1
                self.store.defer_scope(f'account:{self.account}', result['retry_after'])
        with self.db._conn:
            self.db._conn.execute('INSERT OR REPLACE INTO source_cleanup_verifications VALUES(?,?,?,?)',
                                  (row['action_id'], int(result['ok']), encode(result), time.time()))
        self._refresh_verification_pause()

    async def reload(self, config: dict[str, Any]) -> None:
        global _CURRENT
        self.loop = asyncio.get_running_loop()
        _CURRENT = self
        enabled = bool(config.get("source_cleanup", {}).get("enabled"))
        decisions = enrollment(config, self.db.list_managed_chats(active_only=False, limit=5000))
        ids = sorted(chat for chat, decision in decisions.items() if decision == 'pending_verification')
        for chat in ids if enabled else []:
            migrate_text_blacklist(self.db, chat)
        if self._task and enabled and ids == self.chat_ids:
            return
        await self.shutdown(close_db=False)
        self.chat_ids = ids
        self.enrollment = decisions
        if enabled:
            self._status = "starting"
            self._task = asyncio.create_task(self._supervise(), name="source-cleanup")
        else:
            self._status = "disabled"

    async def shutdown(self, *, close_db: bool = False) -> None:
        task = self._task
        self._task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for task in list(self._event_tasks):
            task.cancel()
        if self._event_tasks:
            await asyncio.gather(*self._event_tasks, return_exceptions=True)
        self._event_tasks.clear()
        self._albums.clear()
        if self.client:
            await self.client.disconnect()
            self.client = None
        if close_db:
            self.db.close()

    async def _supervise(self) -> None:
        delay = 2
        while True:
            try:
                cfg = get_bot_config(self.manager.get_config())
                api_id, api_hash = get_api_credentials(cfg)
                self.client = self.factory(
                    str(resolve_web_session_path(cfg)),
                    api_id,
                    api_hash,
                    flood_sleep_threshold=0,
                    request_retries=0,
                    auto_reconnect=True,
                    connection_retries=5,
                )
                await self.client.connect()
                if not await self.client.is_user_authorized():
                    raise PermissionError("用户会话未授权")
                me = await self.client.get_me()
                if me.bot:
                    raise PermissionError("清洗必须使用用户账号会话")
                self.account = int(me.id)
                bot_id = bot_id_from_token(cfg.get('bot_token'))
                if bot_id:
                    try:
                        bot = await self.client.get_entity(bot_id)
                        self.bot_username = getattr(bot, 'username', '') or ''
                    except (ValueError, TypeError):
                        log.warning('source_cleanup_bot_username_unavailable')
                expected = int(self.settings.get("account_id", self.account))
                if self.account != expected:
                    raise PermissionError("用户会话身份变化，禁止复用原清洗索引")
                self._paused = self.store.next_at("pause:source_cleanup") > time.time()
                self._refresh_verification_pause()
                self.client.add_event_handler(self._on_message, events.NewMessage())
                self.client.add_event_handler(self._on_message, events.MessageEdited())
                self.client.add_event_handler(self._on_raw, events.Raw())
                await self.check_capabilities()
                self._status = "running"
                self._error = ""
                delay = 2
                for chat in self.chat_ids:
                    state = self.store.chat(self.account, chat)
                    if (
                        state["capability"] in {'ready', 'read_only'}
                        and not state["inventory_complete"]
                        and self.settings.get("auto_backfill", True)
                    ):
                        self.submit(chat, dry_run=state['capability'] != 'ready')
                while self.client.is_connected():
                    try:
                        if not self._paused:
                            async with self._rpc_lock:
                                await self.scan_once()
                            await self.work_once()
                            if time.time() - self._last_scan >= int(
                                self.settings.get("scan_interval", 300)
                            ):
                                async with self._rpc_lock:
                                    await self.check_capabilities()
                                if self.settings.get('auto_schedule', True):
                                    for chat in self.chat_ids:
                                        state = self.store.chat(self.account, chat)
                                        if state['capability'] in {'ready', 'read_only'}:
                                            self.submit(chat, incremental=bool(state['inventory_complete']), dry_run=state['capability'] != 'ready')
                                self._last_scan = time.time()
                        async with self._rpc_lock:
                            await self.media.tick()
                        await asyncio.sleep(0.5)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception("source_cleanup_tick_failed")
                        await asyncio.sleep(2)
                raise ConnectionError("用户会话连接中断")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._status = "degraded"
                self._error = f"{type(exc).__name__}: {exc}"
                log.warning("source_cleanup_connect_failed %s", self._error)
            finally:
                await self.media.close()
                if self.client:
                    await self.client.disconnect()
                    self.client = None
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def check_capabilities(self) -> None:
        from tg_media_dedupe_bot.access_review import record_access
        self.refresh_enrollment()
        dialogs = {d.id: d.entity for d in await self.client.get_dialogs(limit=None)}
        for chat in list(self.entities):
            if chat not in self.chat_ids:
                self.entities.pop(chat, None)
        for chat in self.chat_ids:
            entity = dialogs.get(chat)
            if entity is None:
                record_access(self.db, self.account, chat, inaccessible=True, reason='用户账号未入群或已无权访问')
                self.store.chat(
                    self.account,
                    chat,
                    capability="blocked",
                    detail="用户账号未入群或无权访问",
                )
                self.entities.pop(chat, None)
                continue
            try:
                p = await self.client.get_permissions(entity, self.account)
                if not (
                    p.is_creator
                    or (
                        p.is_admin
                        and (
                            isinstance(entity, types.Chat)
                            or getattr(p, "delete_messages", False)
                        )
                    )
                ):
                    record_access(self.db, self.account, chat, inaccessible=False)
                    self.entities[chat] = entity
                    self.store.chat(self.account, chat, capability='read_only', detail='用户账号可盘点但缺少删除权限')
                    self.enrollment[chat] = 'read_only'
                    continue
                if getattr(entity, "noforwards", False):
                    raise PermissionError("群组已启用内容保护")
                self.entities[chat] = entity
                record_access(self.db, self.account, chat, inaccessible=False)
                self.store.chat(
                    self.account,
                    chat,
                    capability="ready",
                    detail="用户账号可读取、复制和删除",
                )
                self.enrollment[chat] = 'write_allowed'
            except Exception as exc:
                if type(exc).__name__ in {'ChannelPrivateError', 'UserBannedInChannelError', 'ChatForbiddenError'}:
                    record_access(self.db, self.account, chat, inaccessible=True, reason='Telegram 已拒绝该群访问')
                self.entities.pop(chat, None)
                self.store.chat(
                    self.account,
                    chat,
                    capability="blocked",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                self.enrollment[chat] = 'blocked'

    def submit(
        self, chat: int, incremental: bool = False, dry_run: bool = False,
        operation_scope: str | None = None, limit: int = 0
    ) -> str:
        if chat not in self.chat_ids:
            raise ValueError("不属于清洗管理群组")
        if chat in self._menu_media:
            raise ValueError('该群有菜单媒体任务，避免并发改写')
        if self.media.has_scope(chat, active_only=True):
            raise ValueError('该群有媒体文件去重任务，避免并发改写')
        scope = operation_scope or self.settings.get('operation_scope', 'cleanup')
        if scope not in {'cleanup', 'dedupe', 'tags'}:
            raise ValueError('不支持的操作范围')
        if limit < 0:
            raise ValueError('扫描数量不能为负数')
        active = self.db._conn.execute(
            "SELECT job_id FROM jobs WHERE task_type='source_cleanup' AND chat_id=? AND status IN ('pending','running','retry_wait','paused')",
            (chat,),
        ).fetchone()
        if active:
            current = self.db.get_job(str(active[0]))
            old = json.loads(current['payload_json'])
            if old.get('operation_scope', 'cleanup') != scope or bool(old.get('dry_run')) != dry_run:
                raise ValueError('已有不同范围或模式的清洗任务，请先完成或取消')
            return str(active[0])
        job = f"source-{uuid.uuid4().hex}"
        payload = {
            "account_id": self.account,
            "incremental": incremental,
            "dry_run": dry_run,
            "operation_scope": scope,
            "limit": limit,
            "lower": self.store.chat(self.account, chat)['scanned_to'],
        }
        self.db.create_job(
            job_id=job,
            chat_id=chat,
            task_type="source_cleanup",
            payload_json=encode(payload),
            priority=5,
        )
        self.db.append_job_event(
            job_id=job, event_type="created", payload_json=encode(payload)
        )
        return job

    def control(self, job: str, operation: str) -> None:
        row = self.db.get_job(job)
        if not row or row["task_type"] != "source_cleanup":
            raise ValueError("清洗任务不存在")
        if operation not in {"pause", "resume", "cancel"}:
            raise ValueError("unknown operation")
        self.db.update_job_status(
            job,
            {"pause": "paused", "resume": "pending", "cancel": "cancelled"}[operation],
        )
        if operation == "cancel":
            with self.db._conn:
                self.db._conn.execute(
                    "UPDATE source_cleanup_actions SET state='cancelled' WHERE job_id=? AND state='pending'",
                    (job,),
                )
        self.db.append_job_event(job_id=job, event_type=operation)

    async def scan_once(self) -> None:
        now = time.time()
        if self.store.next_at(f"account:{self.account}") > now:
            return
        row = self.db._conn.execute(
            "SELECT * FROM jobs WHERE task_type='source_cleanup' AND status IN ('pending','running','retry_wait') AND next_run_at<=? ORDER BY priority DESC,created_at LIMIT 1",
            (int(now),),
        ).fetchone()
        if row is None:
            return
        job = dict(row)
        chat = job["chat_id"]
        spec = json.loads(job["payload_json"])
        if spec["account_id"] != self.account:
            self.db.update_job_status(
                job["job_id"], "failed", "会话账号已变化，禁止复用另一账号的消息 ID"
            )
            return
        if chat not in self.entities:
            self.db.update_job_status(
                job["job_id"], "failed", self.store.chat(self.account, chat)["detail"]
            )
            return
        checkpoint = self.db.get_job_checkpoint(job["job_id"], "source_inventory")
        cursor = (
            json.loads(checkpoint["cursor_json"])
            if checkpoint
            else {
                "phase": "inventory",
                "cursor": 0,
                "upper": 0,
                "enqueue_cursor": "",
                "scanned": 0,
            }
        )
        self.db.update_job_status(job["job_id"], "running")
        entity = self.entities[chat]
        try:
            if not cursor["upper"]:
                latest = await self.client.get_messages(entity, limit=1)
                cursor["upper"] = int(latest[0].id) if latest else 0
                if spec["incremental"]:
                    cursor["cursor"] = max(
                        0, self.store.chat(self.account, chat)["scanned_to"] - 100
                    )
                elif spec.get('limit'):
                    recent = await self.client.get_messages(entity, limit=int(spec['limit']))
                    cursor['cursor'] = max(0, min((m.id for m in recent if isinstance(m, types.Message)), default=1) - 1)
                cursor['lower'] = cursor['cursor']
            if cursor["phase"] == "inventory":
                messages = (
                    await self.client.get_messages(
                        entity,
                        min_id=cursor["cursor"],
                        max_id=cursor["upper"] + 1,
                        reverse=True,
                        limit=100,
                    )
                    if cursor["upper"]
                    else []
                )
                groups = {}
                for m in messages:
                    if not isinstance(m, types.Message):
                        continue
                    k = f"album:{m.grouped_id}" if m.grouped_id else f"message:{m.id}"
                    groups.setdefault(k, []).append(m)
                boundaries = {next(iter(groups), ""), next(reversed(groups), "")}
                for group_key, ms in groups.items():
                    if ms[0].grouped_id and group_key in boundaries:
                        ms = await self.complete_album(chat, ms)
                    if not ms:
                        continue
                    value = unit(ms)
                    with self.db._conn:
                        self.db._conn.execute('INSERT OR IGNORE INTO source_cleanup_inventory_seen VALUES(?,?)', (job['job_id'], value['key']))
                    self.observe_messages(chat, ms)
                cursor["scanned"] += len(messages)
                if messages:
                    cursor["cursor"] = int(messages[-1].id)
                if len(messages) < 100:
                    cursor["phase"] = "enqueue"
                    if not spec.get('incremental') and not spec.get('limit'):
                        with self.db._conn:
                            self.db._conn.execute("UPDATE source_cleanup_items SET alive=0 WHERE account_id=? AND chat_id=? AND CAST(json_extract(payload,'$.ids[0]') AS INTEGER)<=? AND source_key NOT IN (SELECT source_key FROM source_cleanup_inventory_seen WHERE job_id=?)",
                                                  (self.account, chat, cursor['upper'], job['job_id']))
                    if not spec["dry_run"] and not spec.get('limit'):
                        self.store.chat(self.account, chat, inventory_complete=1)
                self.db.update_job_progress(
                    job["job_id"],
                    scanned=cursor["scanned"],
                    matched=0,
                    acted=0,
                    failed=0,
                )
            elif cursor["phase"] == "enqueue":
                items = self.db._conn.execute(
                    "SELECT source_key,payload FROM source_cleanup_items WHERE account_id=? AND chat_id=? AND alive=1 AND source_key>? ORDER BY source_key LIMIT 100",
                    (self.account, chat, cursor["enqueue_cursor"]),
                ).fetchall()
                for item in items:
                    value = json.loads(item["payload"])
                    if max(value["ids"]) > cursor["upper"]:
                        continue
                    if spec.get('limit') and max(value['ids']) <= cursor.get('lower', 0):
                        continue
                    if spec["incremental"] and max(value["ids"]) < max(0, int(spec.get('lower', self.store.chat(self.account, chat)['scanned_to'])) - 100):
                        continue
                    canonical = self.store.canonical(self.account, chat, value['signature'], content=value)
                    result = 'duplicate' if spec.get('operation_scope') != 'tags' and canonical and canonical['key'] != value['key'] else 'unchanged'
                    if any(s.get('pinned') or s.get('protected') for s in value['snapshots']):
                        result = 'protected'
                    variants = self.store.canonical(self.account, chat, value['signature'])
                    if result == 'unchanged' and variants and not same_content(value, variants):
                        result = 'different_content'
                    self.store.preview(job['job_id'], chat, value, result,
                                       canonical_ids=canonical['ids'] if canonical else [],
                                       basis='media+caption+entities+spoiler+topic+reply_context',
                                       operation_scope=spec.get('operation_scope', 'cleanup'))
                    if not spec["dry_run"] and self.store.chat(self.account, chat)['capability'] == 'ready':
                        # Inventory already contains the complete history. Clean
                        # unique messages need no extra Telegram round trip.
                        if not (
                            (spec.get('operation_scope', 'cleanup') == 'cleanup' and (value["forwarded"] or self._policy(chat, value)))
                            or (spec.get('operation_scope') == 'tags' and value['signature'])
                            or (spec.get('operation_scope') != 'tags' and canonical and canonical["key"] != value["key"])
                        ):
                            continue
                        self.store.enqueue(
                            self.account,
                            chat,
                            value,
                            priority=2 if value["forwarded"] else 1,
                            job_id=job["job_id"],
                            replan_keep=True,
                        )
                if items:
                    cursor["enqueue_cursor"] = items[-1]["source_key"]
                if len(items) < 100:
                    cursor["phase"] = "draining"
                    if not spec["dry_run"] and not spec.get('limit'):
                        self.store.chat(
                            self.account,
                            chat,
                            inventory_complete=1,
                            scanned_to=cursor["upper"],
                        )
            else:
                states = {
                    r[0]: r[1]
                    for r in self.db._conn.execute(
                        "SELECT state,count(*) FROM source_cleanup_actions WHERE job_id=? GROUP BY state",
                        (job["job_id"],),
                    )
                }
                pending = sum(n for state, n in states.items() if state not in TERMINAL)
                self.db.update_job_progress(
                    job["job_id"],
                    scanned=cursor["scanned"],
                    matched=sum(states.values()),
                    acted=self.db._conn.execute(
                        "SELECT count(*) FROM source_cleanup_actions WHERE job_id=? AND state='done' AND operation<>'keep'",
                        (job["job_id"],),
                    ).fetchone()[0],
                    failed=states.get("blocked", 0) + states.get("review", 0),
                )
                if not pending:
                    self.db.update_job_status(job["job_id"], "completed")
                    self.db.append_job_event(
                        job_id=job["job_id"],
                        event_type="completed",
                        payload_json=encode(states),
                    )
                    return
                # Give other chats time to scan while this job waits for writes.
                with self.db._conn:
                    self.db._conn.execute(
                        "UPDATE jobs SET next_run_at=? WHERE job_id=?",
                        (int(now) + 10, job["job_id"]),
                    )
            self.db.upsert_job_checkpoint(
                job_id=job["job_id"],
                stage="source_inventory",
                cursor_json=encode(cursor),
            )
        except Exception as exc:
            seconds = getattr(exc, "seconds", None)
            if seconds is not None:
                self.store.defer_scope(f"account:{self.account}", now + seconds + 1)
                with self.db._conn:
                    self.db._conn.execute(
                        "UPDATE jobs SET status='retry_wait',next_run_at=?,last_error=? WHERE job_id=?",
                        (int(now + seconds + 1), str(exc), job["job_id"]),
                    )
            elif isinstance(exc, (OSError, TimeoutError, ConnectionError)):
                with self.db._conn:
                    self.db._conn.execute(
                        "UPDATE jobs SET status='retry_wait',next_run_at=?,last_error=? WHERE job_id=?",
                        (int(now) + 5, str(exc), job["job_id"]),
                    )
            else:
                self.db.update_job_status(
                    job["job_id"], "failed", f"{type(exc).__name__}: {exc}"
                )

    async def complete_album(self, chat: int, messages: list[Any]) -> list[Any]:
        if not messages or not getattr(messages[0], "grouped_id", None):
            return messages
        group = messages[0].grouped_id
        low = min(m.id for m in messages)
        high = max(m.id for m in messages)
        entity = self.entities[chat]
        if isinstance(entity, types.Chat):
            # Basic-group IDs span all ordinary dialogs of this account.
            # Fetch neighboring messages in this chat, not neighboring numbers.
            before = await self.client.get_messages(entity, max_id=low, limit=10)
            after = await self.client.get_messages(
                entity, min_id=high, reverse=True, limit=10
            )
            nearby = list({m.id: m for m in [*before, *messages, *after]}.values())
        else:
            # Supergroup IDs have a per-channel sequence.
            nearby = await self.client.get_messages(
                entity, ids=list(range(max(1, low - 20), high + 21))
            )
        return sorted(
            [
                m
                for m in nearby
                if isinstance(m, types.Message) and m.grouped_id == group
            ],
            key=lambda m: m.id,
        )

    async def _on_message(self, event: Any) -> None:
        if event.chat_id is None:
            return
        chat = int(event.chat_id)
        if chat not in self.entities:
            return
        message = event.message
        if not isinstance(message, types.Message):
            return
        # Capture reply protection before the deferred album/read lock. A new
        # reply must be visible to a plan already waiting for its write budget.
        self.media.observe(chat, unit([message]))
        if message.grouped_id:
            key = (chat, message.grouped_id)
            if key in self._albums:
                return
            self._albums[key] = True
        else:
            key = None

        async def later():
            try:
                await asyncio.sleep(1.5 if key else 0.5)
                async with self._rpc_lock:
                    messages = await self.complete_album(chat, [message])
                if not messages:
                    return
                value = self.observe_messages(chat, messages)
                if self.media.has_scope(chat):
                    return
                if self.store.is_output(self.account, chat, value["ids"]):
                    return
                if self.store.chat(self.account, chat)['capability'] == 'ready':
                    self.store.enqueue(self.account, chat, value, priority=10)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("source_cleanup_ingest_failed chat=%s", chat)
            finally:
                if key:
                    self._albums.pop(key, None)

        task = asyncio.create_task(later())
        self._event_tasks.add(task)
        task.add_done_callback(self._event_tasks.discard)

    async def _on_raw(self, update: Any) -> None:
        if isinstance(update, types.UpdateMessageID):
            self.store.record_random_mapping(
                self.account, int(update.random_id), int(update.id)
            )

    async def read(self, chat: int, ids: list[int]) -> list[Any]:
        messages = await self.client.get_messages(self.entities[chat], ids=ids)
        return [
            m
            for m in messages
            if isinstance(m, types.Message) and not getattr(m, "action", None)
        ]

    async def _reserve_rate(self, chat: int, count: int, action: int) -> None:
        now = time.time()
        a = f"account:{self.account}"
        c = f"send:{self.account}:{chat}"
        until = max(self.store.next_at(a), self.store.next_at(c))
        if until > now:
            raise Defer(until - now)
        self.store.defer_scope(
            a, now + count * 60 / max(1, int(self.settings.get("account_rate", 30)))
        )
        self.store.defer_scope(
            c, now + count * 60 / max(1, int(self.settings.get("chat_rate", 15)))
        )

    async def work_once(self) -> bool:
        if self._unresolved_post_delete_verifications():
            self._refresh_verification_pause()
            return False
        if self._paused:
            return False
        if self.store.next_at(f"account:{self.account}") > time.time():
            return False
        row = self.store.due(self.account, job_ids=self.settings.get('batch_job_ids'))
        if not row:
            return False
        action = row["action_id"]
        chat = row["chat_id"]
        if chat in self._menu_media:
            return False
        if chat not in self.chat_ids or chat in self.settings.get('exclude_chat_ids', []):
            self.store.update(action, state='review', last_error='群组已从授权范围移除')
            return False
        parent = self.db.get_job(row['job_id']) if row['job_id'] else None
        checkpoint = self.db.get_job_checkpoint(row['job_id'], 'source_inventory') if parent else None
        tags_inventory_ready = bool(parent and json.loads(parent['payload_json']).get('operation_scope') == 'tags'
                                    and checkpoint and json.loads(checkpoint['cursor_json']).get('phase') in {'enqueue', 'draining'})
        if (
            row["state"] == "pending"
            and not self.store.chat(self.account, chat)["inventory_complete"]
            and not tags_inventory_ready
        ):
            self.store.update(action, next_run_at=time.time() + 2)
            return False
        if parent and parent["status"] == "paused":
            self.store.update(action, next_run_at=time.time() + 5)
            return False
        if parent and parent["status"] == "cancelled" and row["state"] == "pending":
            self.store.update(action, state="cancelled")
            return False
        if self.settings.get("observe_only", False):
            return False
        allowed = self._write_chats()
        if chat not in allowed:
            self.store.update(action, next_run_at=time.time() + 60)
            return False
        limit = int(self.settings.get("max_write_actions", 0))
        if limit and (
            row["state"] == "pending"
            or (row["state"] == "retry_wait" and row["resume_state"] == "pending")
        ):
            batch_jobs = self.settings.get('batch_job_ids')
            if batch_jobs is None:
                budget_filter = ' AND action_id>?'
                budget_params = [int(self.settings.get('max_write_after_action_id', 0))]
            else:
                budget_filter = ' AND job_id IN (' + ','.join('?' for _ in batch_jobs) + ')'
                budget_params = list(batch_jobs)
            reserved = self.db._conn.execute(
                "SELECT count(*) FROM source_cleanup_actions WHERE account_id=?" + budget_filter +
                " AND operation IN ('copy','tag','delete_duplicate','delete_policy') "
                "AND (state IN ('copying','copied','delete_pending','done') OR "
                "(state IN ('retry_wait','review','blocked') AND resume_state<>'pending'))",
                (self.account, *budget_params),
            ).fetchone()[0]
            if reserved >= limit:
                self._status = "canary_complete"
                return False
        key = f"chat:{chat}"
        job = f"cleanup-action:{action}"
        if not self.db.acquire_target_lock(
            lock_key=key, job_id=job, worker_id=self._worker, lease_seconds=120
        ):
            self.store.update(action, next_run_at=time.time() + 2)
            return False

        async def renew():
            while True:
                await asyncio.sleep(20)
                self.db.acquire_target_lock(
                    lock_key=key, job_id=job, worker_id=self._worker, lease_seconds=120
                )

        renew_task = asyncio.create_task(renew())
        try:
            async with self._rpc_lock:
                await self.process(row)
        except Defer as exc:
            self.store.update(action, next_run_at=time.time() + exc.seconds)
        except Review as exc:
            current = self.store.get(action)
            stage = (
                current["resume_state"]
                if current["state"] == "retry_wait"
                else current["state"]
            )
            self.store.update(
                action, state="review", resume_state=stage, last_error=str(exc)
            )
        except Exception as exc:
            current = self.store.get(action)
            stage = current["state"]
            seconds = getattr(exc, "seconds", None)
            name = type(exc).__name__
            transient = (
                seconds is not None
                or isinstance(exc, (OSError, TimeoutError, ConnectionError))
                or name in {"ServerError", "RpcCallFailError", "RandomIdDuplicateError"}
            )
            if transient:
                attempts = current["attempts"] + 1
                delay = (
                    float(seconds) + 1
                    if seconds is not None
                    else min(300, 2 ** min(attempts, 8))
                )
                if seconds is not None:
                    self.store.defer_scope(
                        f"account:{self.account}", time.time() + delay
                    )
                self.store.update(
                    action,
                    state="retry_wait"
                    if attempts < 20 or seconds is not None
                    else "review",
                    resume_state=stage
                    if stage != "retry_wait"
                    else current["resume_state"],
                    attempts=attempts,
                    next_run_at=time.time() + delay,
                    last_error=f"{name}: {exc}",
                )
            else:
                self.store.update(
                    action,
                    state="blocked",
                    resume_state=stage
                    if stage != "retry_wait"
                    else current["resume_state"],
                    last_error=f"{name}: {exc}",
                )
                if name in {
                    "ChatAdminRequiredError",
                    "ChannelPrivateError",
                    "ChatWriteForbiddenError",
                }:
                    self.store.chat(
                        self.account,
                        chat,
                        capability="blocked",
                        detail=f"{name}: {exc}",
                    )
            log.warning(
                "source_cleanup_action_failed action=%s stage=%s category=%s",
                action,
                stage,
                name,
            )
        finally:
            renew_task.cancel()
            try:
                await renew_task
            except asyncio.CancelledError:
                pass
            self.db.release_target_lock(
                lock_key=key, job_id=job, worker_id=self._worker
            )
        return True

    def _policy_reason(self, chat: int, value: dict[str, Any]) -> str:
        blacklist = migrate_text_blacklist(self.db, chat)
        from tg_media_dedupe_bot.telegram_bot import _collect_text_block_keywords

        keywords = _collect_text_block_keywords(
            chat_id=chat, db_keywords=self.db.list_text_block_keywords()
        )
        for s in value['snapshots']:
            if s['kind'] in blacklist:
                return f"media_blacklist:{s['kind']}"
            if s['forwarded'] and contains_ad_keyword(s['text'], keywords):
                return 'ad_keyword'
        return ''

    def _policy(self, chat: int, value: dict[str, Any]) -> bool:
        return bool(self._policy_reason(chat, value))

    def _protection(self, messages: list[Any], *, defer_own_media: bool = False) -> str:
        cfg = get_bot_config(self.manager.get_config())
        for message in messages:
            reason = protection_reason(
                message, bot_id=bot_id_from_token(cfg.get('bot_token')),
                bot_username=self.bot_username,
            )
            if reason == 'protected:own_bot' and defer_own_media:
                # This only defers identity protection. The caller still must
                # prove a complete equivalent survivor before any deletion.
                if (
                    (getattr(message, 'photo', None) or getattr(message, 'document', None))
                    and not getattr(message, 'reply_markup', None)
                    and not getattr(message, 'pinned', False)
                    and not getattr(message, 'noforwards', False)
                    and not getattr(message, 'action', None)
                    and not any(type(e).__name__ == 'MessageEntityBotCommand' or getattr(e, 'type', None) == 'bot_command'
                                for e in getattr(message, 'entities', None) or [])
                ):
                    continue
            if reason:
                return reason
        return ''

    def _write_allowed(self, row: dict[str, Any]) -> bool:
        cfg = get_bot_config(self.manager.get_config())
        raw = self.db.get_setting(f"chat:{row['chat_id']}:dry_run")
        observe = bool(cfg.get('dry_run', True)) if raw is None else raw.lower() in {'1', 'true', 'yes', 'on'}
        parent = self.db.get_job(row['job_id']) if row['job_id'] else None
        return not (
            row["chat_id"] in self._menu_media or self._paused or self.store.next_at('pause:source_cleanup') > time.time()
            or bool(self._unresolved_post_delete_verifications())
            or not self.settings.get('enabled')
            or row['chat_id'] in self.settings.get('exclude_chat_ids', [])
            or observe or self.settings.get('observe_only', False)
            or ('batch_job_ids' in self.settings and row['job_id'] not in self.settings['batch_job_ids'])
            or row['chat_id'] not in self._write_chats()
            or row['chat_id'] not in self.chat_ids
            or self.store.chat(self.account, row['chat_id'])['capability'] != 'ready'
            or (parent and (parent['status'] in {'paused', 'cancelled'} or json.loads(parent['payload_json']).get('dry_run')))
        )

    def _write_chats(self) -> list[int]:
        if 'batch_write_chat_ids' in self.settings:
            return [int(chat) for chat in self.settings['batch_write_chat_ids'] if int(chat) in self.chat_ids]
        if self.settings.get('auto_enroll_managed'):
            return self.chat_ids
        return self.settings.get('write_chat_ids', self.chat_ids)

    @staticmethod
    def _expected_value(row: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
        return json.loads(row['expected_payload']) if row.get('expected_payload') else value

    def _tag_expected(self, chat: int, value: dict[str, Any], messages: list[Any]) -> dict[str, Any] | None:
        from copy import deepcopy

        from tg_media_dedupe_bot.telegram_bot import (
            _parse_tag_alias_file,
            _tag_aliases_global_path,
            _tag_aliases_path,
        )
        config = get_bot_config(self.manager.get_config())
        raw = self.db.get_setting(f'chat:{chat}:tag_count')
        count = int(raw or config.get('tag_count', 3))
        aliases = _parse_tag_alias_file(_tag_aliases_global_path())
        aliases.update(dict(self.db.list_tag_aliases(chat_id=chat)))
        aliases.update(_parse_tag_alias_file(_tag_aliases_path(chat)))
        expected = deepcopy(value)
        changed = False
        for s, message in zip(expected['snapshots'], messages):
            caption = tag_caption(s['text'], message.entities or [], aliases=aliases,
                                  counts=self.db.list_tag_counts(chat_id=chat), count=count)
            if caption is None:
                continue
            if len(caption.encode('utf-16-le')) // 2 > 1024:
                raise Review('新标签说明超出 Telegram 上限，保留原文')
            if any(type(e).__name__ != 'MessageEntityHashtag' for e in message.entities or []):
                raise Review('标签改写涉及富文本格式，保留原文待核对')
            s['text'] = caption
            s['entities'] = [entity.to_dict() for entity in self._caption_entities(caption)]
            changed = True
        return expected if changed else None

    @staticmethod
    def _caption_entities(caption: str) -> list[Any]:
        from tg_media_dedupe_bot.tag_extraction import HASHTAG_RE
        return [types.MessageEntityHashtag(offset=len(caption[:match.start()].encode('utf-16-le')) // 2,
                                           length=len(match.group().encode('utf-16-le')) // 2)
                for match in HASHTAG_RE.finditer(caption)]

    async def process(self, row: dict[str, Any]) -> None:
        action = row["action_id"]
        chat = row["chat_id"]
        value = json.loads(row["payload"])
        state = row["resume_state"] if row["state"] == "retry_wait" else row["state"]
        parent = self.db.get_job(row['job_id']) if row['job_id'] else None
        spec = json.loads(parent['payload_json']) if parent else {}
        scope = spec.get('operation_scope', self.settings.get('operation_scope', 'cleanup'))
        if state == "pending":
            messages = await self.read(chat, value["ids"])
            if not messages:
                self.store.retire(self.account, chat, value["key"])
                self.store.update(action, state="source_gone")
                return
            if len(messages) != len(value["ids"]):
                raise Review("原相册成员不完整，保留现存消息")
            protection = self._protection(messages, defer_own_media=scope == 'dedupe')
            if protection:
                self.store.update(action, state='done', operation='keep', note=protection)
                return
            if any(
                getattr(m, "noforwards", False) or getattr(m, "pinned", False)
                for m in messages
            ):
                raise Review("受保护或置顶消息需人工核对")
            if any(
                m.media is not None
                and not (
                    m.photo
                    or m.document
                    or isinstance(m.media, types.MessageMediaWebPage)
                )
                for m in messages
            ):
                raise Review("不支持的媒体类型，保留原文")
            if value["album"]:
                complete = await self.complete_album(chat, messages)
                if [m.id for m in complete] != value["ids"]:
                    raise Review("相册成员在排队后变化，禁止拆分清洗")
            fresh = unit(messages)
            if fresh["snapshots"] != value["snapshots"]:
                raise Review("消息在排队期间已编辑，需重新核对")
            parent = self.db.get_job(row['job_id']) if row['job_id'] else None
            spec = json.loads(parent['payload_json']) if parent else {}
            scope = spec.get('operation_scope', self.settings.get('operation_scope', 'cleanup'))
            # An explicitly requested tags run may rewrite; historical dedupe never does.
            tags_enabled = scope == 'tags' or (not parent and scope != 'dedupe' and self.settings.get('auto_tag', False))
            hide = self.db.get_setting(f"chat:{chat}:hide_forward_source") not in {
                "0",
                "false",
            }
            config = get_bot_config(self.manager.get_config())
            dry_raw = self.db.get_setting(f"chat:{chat}:dry_run")
            duplicate_raw = self.db.get_setting(f"chat:{chat}:delete_duplicates")
            observe = (
                bool(config.get("dry_run", True))
                if dry_raw is None
                else dry_raw.lower() in {"1", "true", "yes", "on"}
            )
            duplicate_enabled = (
                bool(config.get("delete_duplicates", False))
                if duplicate_raw is None
                else duplicate_raw.lower() in {"1", "true", "yes", "on"}
            )
            if observe:
                raise Review("群组处于观察模式")
            if value["album"] and value["signature"]:
                resources = [s["resource"] for s in value["snapshots"]]
                overlap = self.db._conn.execute(
                    "SELECT 1 FROM source_cleanup_items i,json_each(i.payload,'$.snapshots') s "
                    "WHERE i.account_id=? AND i.chat_id=? AND i.alive=1 AND i.signature<>? "
                    "AND json_extract(s.value,'$.resource') IN ("
                    + ",".join("?" for _ in resources)
                    + ") LIMIT 1",
                    (self.account, chat, value["signature"], *resources),
                ).fetchone()
                if overlap:
                    self.store.update(action, note="相册局部重复，按完整性策略保留")
            canonical = (
                self.store.canonical(
                    self.account, chat, value["signature"], content=value
                )
                if duplicate_enabled and scope != 'tags'
                else None
            )
            policy = self._policy_reason(chat, value) if scope == 'cleanup' else ''
            if policy == 'ad_keyword':
                raise Review('命中明确广告关键词，保留原文待核对')
            if policy:
                self.store.update(
                    action, state="delete_pending", operation="delete_policy",
                    note=policy,
                )
            elif canonical and canonical["key"] != value["key"]:
                kept = await self.read(chat, canonical["ids"])
                if len(kept) != len(canonical["ids"]):
                    self.store.retire(self.account, chat, canonical["key"])
                    raise Defer(1)
                if not same_content(value, unit(kept)):
                    self.store.retire(self.account, chat, canonical["key"])
                    self.store.observe(self.account, chat, unit(kept))
                    raise Defer(1)
                if [m.id for m in await self.complete_album(chat, kept)] != canonical['ids']:
                    raise Review('保留媒体相册不完整，禁止去重')
                protection = self._protection(messages, defer_own_media=scope == 'dedupe' and bool(value['signature']))
                if protection:
                    self.store.update(action, state='done', operation='keep', note=protection)
                    return
                self.store.update(
                    action,
                    state="delete_pending",
                    operation="delete_duplicate",
                    canonical_key=canonical["key"],
                    target_ids=encode(canonical["ids"]),
                    note='媒体、说明、格式和回复上下文完全一致',
                )
            elif tags_enabled and value['signature']:
                expected = self._tag_expected(chat, value, messages)
                if expected is None:
                    self.store.observation(self.account, chat, value, 'unchanged', 'tags-v1')
                    self.store.update(action, state='done', operation='keep', note='标签无变化，媒体已登记')
                    return
                if any(s.get('reply_to') and not s['topic'] for s in value['snapshots']):
                    raise Review('标签改写不能丢失回复关系，保留原文')
                self.store.update(action, state='copying', operation='tag', expected_payload=encode(expected), note='标签改写：核验副本后删除原文')
            elif scope == 'cleanup' and value["forwarded"] and hide:
                if all(s['kind'] == 'text' for s in value['snapshots']) or any(s.get('reply_to') and not s['topic'] for s in value['snapshots']):
                    self.store.update(action, state='done', operation='keep', note='保留文字说明及回复关系')
                    return
                self.store.update(action, state="copying", operation="copy", note='来源替换：核验副本后删除原文')
            else:
                self.store.update(action, state="done", operation="keep", note=self.store.get(action)['note'] or '保留文字或不同说明的媒体')
                return
            row = self.store.get(action)
            state = row["state"]
        parent = self.db.get_job(row['job_id']) if row['job_id'] else None
        scope = json.loads(parent['payload_json']).get('operation_scope', 'cleanup') if parent else self.settings.get('operation_scope', 'cleanup')
        if scope == 'dedupe' and row['operation'] in {'copy', 'tag', 'delete_policy'}:
            raise Review('当前操作范围仅允许去重，停止旧复制或策略删除')
        if state == "copying":
            parent = self.db.get_job(row['job_id']) if row['job_id'] else None
            scope = json.loads(parent['payload_json']).get('operation_scope', 'cleanup') if parent else self.settings.get('operation_scope', 'cleanup')
            if scope == 'dedupe' and row['operation'] != 'delete_duplicate':
                raise Review('当前任务仅允许去重，旧复制动作保留待核对')
            if not self._write_allowed(row):
                raise Defer(2)
            originals = await self.read(chat, value['ids'])
            protection = self._protection(originals)
            if protection:
                self.store.update(action, state='cancelled', note=protection)
                return
            targets = self.store.recovered_targets(action)
            if not all(targets):
                if not await self.read(chat, value["ids"]):
                    raise Review("发送结果未确认且原文已消失，保留待核对记录")
                await self._reserve_rate(chat, len(value["ids"]), action)
                if not self._write_allowed(row):
                    raise Defer(2)
                result = await self.client(
                    functions.messages.ForwardMessagesRequest(
                        from_peer=self.entities[chat],
                        to_peer=self.entities[chat],
                        id=value["ids"],
                        random_id=json.loads(row["random_ids"]),
                        drop_author=True,
                        drop_media_captions=False,
                        silent=True,
                        top_msg_id=value["snapshots"][0]["topic"] or None,
                    )
                )
                for u in getattr(result, "updates", []):
                    if isinstance(u, types.UpdateMessageID):
                        self.store.record_random_mapping(
                            self.account, int(u.random_id), int(u.id)
                        )
                targets = self.store.recovered_targets(action)
            if not all(targets):
                raise Review("未取得完整 random_id 到消息 ID 映射，禁止删除原文")
            self.store.copied(action, targets)
            state = "copied"
            row = self.store.get(action)
        if state in {"copied", "delete_pending"}:
            if row["operation"] in {'copy', 'tag'}:
                targets = json.loads(row["target_ids"])
                copies = await self.read(chat, targets)
                expected = self._expected_value(row, value)
                if row['operation'] == 'tag':
                    if len(copies) != len(expected['snapshots']):
                        raise Review('标签副本不完整，禁止删除原文')
                    for m, old, desired in zip(copies, value['snapshots'], expected['snapshots']):
                        current = snapshot(m)
                        if current['text'] != desired['text'] or current['entities'] != desired['entities']:
                            if current['text'] != old['text'] or current['entities'] != old['entities']:
                                raise Review('标签副本在核验前已编辑，保留原文')
                            if not self._write_allowed(row):
                                raise Defer(2)
                            await self.client.edit_message(self.entities[chat], m.id, desired['text'], formatting_entities=self._caption_entities(desired['text']), parse_mode=None)
                    copies = await self.read(chat, targets)
                self._verify_copy(expected, copies)
                copied_value = unit(copies)
                copied_value["date"] = value["date"]
                self.observe_messages(chat, copies, outcome='tagged' if row['operation'] == 'tag' else 'observed', rule_version='tags-v1' if row['operation'] == 'tag' else 'media-v1')
                self.store.observe(self.account, chat, copied_value)
            elif row["operation"] == "delete_duplicate":
                kept_row = self.db._conn.execute(
                    "SELECT payload FROM source_cleanup_items WHERE account_id=? AND chat_id=? AND source_key=? AND alive=1",
                    (self.account, chat, row["canonical_key"]),
                ).fetchone()
                if not kept_row:
                    raise Review("保留副本记录已失效")
                canonical = json.loads(kept_row[0])
                kept = await self.read(chat, canonical["ids"])
                if len(kept) != len(canonical["ids"]) or not same_content(
                    value, unit(kept)
                ):
                    # Re-plan legacy deletion reservations using the new rule.
                    # Keep random IDs unchanged; no duplicate copy has been sent.
                    self.store.update(
                        action,
                        state="pending",
                        resume_state="pending",
                        operation="copy",
                        target_ids="[]",
                        canonical_key="",
                        note="保留副本内容不同或已变化，重新规划并保留原说明",
                    )
                    return
                if [m.id for m in await self.complete_album(chat, kept)] != canonical['ids']:
                    raise Review('删除前保留媒体相册不完整')
            sources = await self.read(chat, value["ids"])
            if sources:
                protection = self._protection(sources, defer_own_media=scope == 'dedupe' and row['operation'] == 'delete_duplicate' and bool(value['signature']))
                if protection or (row['operation'] == 'delete_policy' and not self._policy(chat, unit(sources))):
                    self.store.update(action, state='cancelled', note=protection or '文字保留或策略已变更，取消旧删除')
                    return
                if row['operation'] == 'delete_duplicate' and [m.id for m in await self.complete_album(chat, sources)] != value['ids']:
                    raise Review('删除前原媒体相册成员变化，禁止去重')
                if row['operation'] == 'delete_policy' and self._policy_reason(chat, unit(sources)) == 'ad_keyword':
                    raise Review('明确广告关键词需核对，停止旧删除动作')
                expected = {s["id"]: s for s in value["snapshots"]}
                if any(snapshot(m) != expected.get(m.id) for m in sources):
                    raise Review("原文在复制后已编辑，保留原文")
                until = self.store.next_at(f"account:{self.account}")
                if until > time.time():
                    raise Defer(until - time.time())
                if not self._write_allowed(row):
                    raise Defer(2)
                if row['operation'] == 'delete_duplicate':
                    cfg = get_bot_config(self.manager.get_config())
                    raw = self.db.get_setting(f'chat:{chat}:delete_duplicates')
                    enabled = bool(cfg.get('delete_duplicates', False)) if raw is None else raw.lower() in {'1', 'true', 'yes', 'on'}
                    if not enabled:
                        self.store.update(action, state='cancelled', note='去重已关闭，取消旧删除')
                        return
                if row['operation'] == 'copy' and self.db.get_setting(f'chat:{chat}:hide_forward_source') in {'0', 'false'}:
                    self.store.update(action, state='review', note='来源隐藏已关闭，保留原文及已确认副本')
                    return
                self.store.update(action, state="delete_pending")
                await self.client.delete_messages(
                    self.entities[chat], [m.id for m in sources], revoke=True
                )
                self.store.defer_scope(f"account:{self.account}", time.time() + 1)
                if await self.read(chat, value["ids"]):
                    raise Defer(2)
            # Keep the old Bot API ledger separate in basic groups. A target ID
            # from this account must never overwrite a bot-account deletion row.
            with self.db._conn:
                self.db._conn.execute(
                    "UPDATE source_cleanup_items SET alive=0 WHERE account_id=? AND chat_id=? AND source_key=?",
                    (self.account, chat, value["key"]),
                )
                if row["operation"] in {"copy", "tag", "delete_duplicate"} and isinstance(
                    self.entities[chat], types.Channel
                ):
                    for old, new in zip(value["ids"], json.loads(row["target_ids"])):
                        self.db._conn.execute(
                            "INSERT OR IGNORE INTO media_messages SELECT chat_id,?,media_key,media_type,file_unique_id,file_id,message_date,created_at FROM media_messages WHERE chat_id=? AND message_id=?",
                            (new, chat, old),
                        )
                        self.db._conn.execute(
                            "UPDATE media_canonical SET canonical_message_id=? WHERE chat_id=? AND canonical_message_id=?",
                            (new, chat, old),
                        )
                        self.db._conn.execute(
                            "DELETE FROM media_messages WHERE chat_id=? AND message_id=?",
                            (chat, old),
                        )
                        self.db._conn.execute(
                            "DELETE FROM pending_deletions WHERE chat_id=? AND message_id=?",
                            (chat, old),
                        )
                self.db._conn.execute(
                    "UPDATE source_cleanup_actions SET state='done',last_error='',updated_at=? WHERE action_id=?",
                    (time.time(), action),
                )
                if row['operation'] == 'delete_duplicate':
                    self.db._conn.execute('INSERT OR REPLACE INTO source_cleanup_verifications VALUES(?,?,?,?)',
                                          (action, 0, encode({'action_id': action, 'chat_id': chat,
                                                             'operation': 'delete_duplicate', 'stage': 'duplicate_post_delete',
                                                             'source_ids': value['ids'], 'target_ids': json.loads(row['target_ids']),
                                                             'source_absent': True, 'status': 'pending', 'ok': False,
                                                             'errors': ['等待删除后保留单元核验']}), time.time()))

            if row['operation'] == 'delete_duplicate':
                await self._verify_duplicate_after_delete(row, value)

            log.info(
                "source_cleanup_done action=%s chat=%s operation=%s",
                action,
                chat,
                row["operation"],
            )
