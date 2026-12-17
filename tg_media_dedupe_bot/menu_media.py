"""Bounded, cancellable execution for the two destructive Bot menu actions.

The Bot loop owns tasks, notifications and its Database. Owner callbacks only
use the owner's client/runtime and exchange plain message descriptions.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from tg_media_dedupe_bot.reliability import classify_delete_error

log = logging.getLogger(__name__)


class MenuMediaError(RuntimeError):
    """Safe local operator-facing error; never wrap raw upstream text."""


@dataclass
class MenuMediaState:
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    cutoff_at: int = field(default_factory=lambda: int(time.time()))
    phase: str = 'queued'
    scanned: int = 0
    matched: int = 0
    deleted: int = 0
    failed: int = 0
    unknown: int = 0
    simulated: int = 0
    saved: int = 0
    last_error: str = ''
    stopped: threading.Event = field(default_factory=threading.Event)


_PHASE_LABELS = {
    'queued': '排队', 'preflight': '预检', 'scanning': '扫描', 'deleting': '删除',
    'saving_caption': '保存说明',
    'rate_wait': '等待限流恢复', 'completed': '已完成', 'partial_failed': '部分失败',
    'failed': '失败', 'cancelled': '已取消',
}


def _timeout(name, default):
    try:
        value = float(os.getenv(name, str(default)))
        if 0 < value <= 300:
            return value
    except ValueError:
        pass
    log.warning('menu_media_invalid_timeout setting=%s using_default=%s', name, default)
    return default


class MenuMediaJobs:
    def __init__(self, *, config, db, lock, owned, resolve, effective_mode,
                 wait_timeout=None, rpc_timeout=None):
        self.config, self.db, self.lock = config, db, lock
        self.owned, self.resolve, self.effective_mode = owned, resolve, effective_mode
        self.wait_timeout = wait_timeout if wait_timeout is not None else _timeout("MENU_MEDIA_WAIT_TIMEOUT", 60)
        self.rpc_timeout = rpc_timeout if rpc_timeout is not None else _timeout("MENU_MEDIA_RPC_TIMEOUT", 30)
        self.tasks = {}
        self.states = {}

    def start(self, *, chat_id, chat_username, upper_id, label, matches, context, user_id, preserve_captions=False, source_task=None):
        if chat_id in self.tasks and not self.tasks[chat_id].done():
            return False
        state = MenuMediaState()
        self.states[chat_id] = state
        # Register before the coroutine's first await, including Bot sends.
        runner = self._run(chat_id, chat_username, upper_id, label, matches, context, user_id, state, preserve_captions, source_task)
        try:
            task = asyncio.create_task(runner, name=f'menu-media-{state.task_id}')
        except BaseException:
            runner.close()
            state.phase = 'failed'
            raise
        self.tasks[chat_id] = task
        task.add_done_callback(lambda done: self._finished(chat_id, done))
        return True

    def _finished(self, chat, task):
        if self.tasks.get(chat) is task:
            if task.cancelled():
                self.states[chat].phase = 'cancelled'
                self.states[chat].stopped.set()
            self.tasks.pop(chat, None)

    def cancel(self, chat):
        task = self.tasks.get(chat)
        if task is None or task.done():
            return False
        if self.states[chat].stopped.is_set():
            return True
        self.states[chat].stopped.set()
        task.cancel()
        return True

    async def close(self):
        pending = list(self.tasks.values())
        for chat in list(self.tasks):
            self.cancel(chat)
        await asyncio.gather(*pending, return_exceptions=True)

    async def _run(self, chat, username, upper, label, matches, context, user, state, preserve_captions, source_task):
        client = None
        locked = False
        owner_client = None
        leased = False
        is_owned = False
        progress_id = None
        last_progress = 0.0
        last_admin_check = float("-inf")

        async def notify(text):
            await asyncio.wait_for(context.bot.send_message(chat_id=chat, text=text), self.rpc_timeout)

        def audit(mid, result, detail=''):
            self.db.record_deletion_event(chat_id=chat, message_id=mid,
                event_type='menu_media', reason=label, result=result,
                detail=f'task={state.task_id} {detail}')

        def check_cancel():
            if state.stopped.is_set():
                raise asyncio.CancelledError

        async def authorize(*, force=False):
            nonlocal last_admin_check
            check_cancel()
            if force or time.monotonic() - last_admin_check >= 5:
                member = await asyncio.wait_for(context.bot.get_chat_member(chat, user), self.rpc_timeout)
                if str(member.status) not in {'administrator', 'creator'}:
                    raise PermissionError('管理员权限已失效')
                last_admin_check = time.monotonic()
            if self.owned(chat) != is_owned:
                raise MenuMediaError('群组会话归属已变化，请重新提交')
            return (await self.effective_mode(chat))[0]

        async def rpc(fn):
            check_cancel()
            if is_owned:
                from app.services.source_cleanup import dispatch_owned_session
                async def call(c, entity, runtime):
                    check_cancel()
                    if id(c) != owner_client or not c.is_connected():
                        raise MenuMediaError('用户会话已重连，请重新提交任务')
                    runtime.check_menu_media(chat, state.task_id)
                    return await fn(c, entity, runtime)
                # wait_for cancels the owner dispatch too. The thread-safe stop
                # flag prevents a queued callback from issuing any later RPC.
                return await asyncio.wait_for(dispatch_owned_session(chat, call), self.wait_timeout + self.rpc_timeout)
            return await asyncio.wait_for(fn(client, entity, None), self.rpc_timeout)

        async def request(fn):
            # Only explicit Telegram rate-limit rejections are retried. Lost
            # transport responses may have committed a deletion and are not replayed.
            for attempt in range(3):
                try:
                    return await rpc(fn)
                except Exception as exc:
                    failure = classify_delete_error(exc)
                    if failure.category != 'rate_limited' or attempt == 2:
                        raise
                    seconds = failure.retry_after
                    if seconds is None or seconds > self.wait_timeout:
                        raise MenuMediaError('限流等待超过上限，请稍后重试') from exc
                    state.phase = 'rate_wait'
                    await notify(f'{label}：限流等待 {seconds}s，可用 /tag_stop 停止。')
                    await asyncio.sleep(max(0, seconds))
            raise AssertionError('unreachable')

        async def progress(force=False):
            nonlocal last_progress
            if not force and time.monotonic() - last_progress < 3:
                return
            last_progress = time.monotonic()
            text = (f'{label} task={state.task_id} 阶段={_PHASE_LABELS[state.phase]}\n'
                    f'scanned={state.scanned} matched={state.matched} deleted={state.deleted} '
                    f'simulated={state.simulated} failed={state.failed} unknown={state.unknown}\n'
                    '停止：/tag_stop')
            if progress_id is not None:
                try:
                    await asyncio.wait_for(context.bot.edit_message_text(
                        chat_id=chat, message_id=progress_id, text=text), self.rpc_timeout)
                except Exception:  # noqa: BLE001 - progress is best effort; task results remain audited
                    log.warning('menu_media_progress_failed task=%s', state.task_id)

        try:
            is_owned = self.owned(chat)
            dry = await authorize()
            msg = await asyncio.wait_for(context.bot.send_message(chat_id=chat,
                text=f'{label}：排队等待会话（上限 {self.wait_timeout}s），停止：/tag_stop\n'
                     f'task={state.task_id} 模式={"仅模拟，不删除" if dry else "执行删除"}'), self.rpc_timeout)
            progress_id = msg.message_id
            state.phase = 'preflight'
            if is_owned:
                from app.services.source_cleanup import dispatch_owned_session
                async def acquire(c, e, runtime):
                    check_cancel()
                    # No await between taking the lease and returning its identity.
                    runtime.acquire_menu_media(chat, state.task_id)
                    return id(c)
                leased = True
                owner_client = await asyncio.wait_for(dispatch_owned_session(chat, acquire), self.wait_timeout)
            else:
                await asyncio.wait_for(self.lock.acquire(), self.wait_timeout)
                locked = True
                from telethon import TelegramClient
                if not self.config.tg_api_id or not self.config.tg_api_hash:
                    raise MenuMediaError('缺少 TG_API_ID/TG_API_HASH')
                client = TelegramClient(self.config.tg_session, self.config.tg_api_id,
                    self.config.tg_api_hash, flood_sleep_threshold=0, request_retries=0)
                await asyncio.wait_for(client.connect(), self.rpc_timeout)
                if not await asyncio.wait_for(client.is_user_authorized(), self.rpc_timeout):
                    raise PermissionError('用户会话未登录，请先 /session_login')
                me = await asyncio.wait_for(client.get_me(), self.rpc_timeout)
                if getattr(me, 'bot', False):
                    raise PermissionError('当前会话为 Bot 账号，需要用户账号')
                entity = await asyncio.wait_for(self.resolve(client, chat=None, bot_chat_id=chat,
                    bot_chat_username=username, allow_dialog_lookup=True), self.rpc_timeout)

            async def preflight(c, e, runtime):
                me = await c.get_me()
                if getattr(me, 'bot', False):
                    raise PermissionError('当前会话为 Bot 账号，需要用户账号')
                permissions = await c.get_permissions(e, me)
                if not (getattr(permissions, 'is_creator', False) or getattr(permissions, 'delete_messages', False)):
                    raise PermissionError('用户账号没有删除消息权限')
            await request(preflight)
            if upper is None:
                # Bot API IDs are not interchangeable with a user's MTProto
                # IDs in basic groups. Resolve the upper bound on this account.
                async def boundary(c, e, runtime):
                    values = await c.get_messages(e, limit=1,
                        offset_date=datetime.fromtimestamp(state.cutoff_at, UTC))
                    return int(values[0].id) if values else 0
                upper = await request(boundary)
            if preserve_captions:
                from tg_media_dedupe_bot.media_filter_execution import execute_filter

                await execute_filter(db=self.db, chat=chat, user=user, upper=upper, state=state,
                    matches=matches, request=request, authorize=authorize,
                    notify=notify, check_cancel=check_cancel, source_task=source_task)
                state.phase = 'partial_failed' if state.failed else 'completed'
                return
            cursor = 0
            while upper > 0:
                dry = await authorize(force=True)
                state.phase = 'scanning'
                async def page(c, e, runtime, cursor=cursor):
                    values = await c.get_messages(e, limit=100, offset_id=min(cursor or upper + 1, upper + 1))
                    return [(int(m.id), bool(matches(m))) for m in values if m is not None and getattr(m, 'id', None)]
                values = await request(page)
                if not values:
                    break
                next_cursor = min(mid for mid, _ in values)
                if cursor and next_cursor >= cursor:
                    raise MenuMediaError('历史分页游标未推进，任务已停止')
                cursor = next_cursor
                for mid, match in values:
                    check_cancel()
                    state.scanned += 1
                    if not match or mid > upper:
                        continue
                    state.matched += 1
                    if dry:
                        state.simulated += 1
                        audit(mid, 'simulated')
                        continue
                    # Recheck switches and message content immediately before
                    # each request, on the correct owning loop.
                    if await authorize():
                        raise PermissionError('已切换到模拟模式，停止后续删除')
                    state.phase = 'deleting'
                    audit(mid, 'intent')
                    attempt_state = {'submitted': False, 'verified': False}
                    async def delete(c, e, runtime, mid=mid, attempt_state=attempt_state):
                        fresh = await c.get_messages(e, ids=mid)
                        check_cancel()
                        if runtime is not None:
                            runtime.check_menu_media(chat, state.task_id, writing=True)
                        if fresh is None or not matches(fresh):
                            return False
                        attempt_state['submitted'] = True
                        try:
                            await c.delete_messages(e, [mid], revoke=True)
                        except Exception as exc:
                            # Explicit FloodWait means this request was rejected,
                            # unlike a lost response after a network timeout.
                            from telethon.errors import RPCError
                            failure = classify_delete_error(exc)
                            if ((isinstance(exc, RPCError) and exc.code < 500)
                                    or failure.category in {'rate_limited', 'message_not_found', 'message_not_deletable', 'permission_denied'}):
                                attempt_state['submitted'] = False
                            raise
                        # A completed request alone does not prove the message
                        # was removed (Telegram can return pts_count=0).
                        remaining = await c.get_messages(e, ids=mid)
                        if remaining is not None and getattr(remaining, 'id', None):
                            raise MenuMediaError('删除后消息仍存在')
                        attempt_state['verified'] = True
                        return True
                    try:
                        async def safe_delete(delete=delete, attempt_state=attempt_state):
                            for attempt in range(3):
                                try:
                                    return await rpc(delete)
                                except Exception as exc:
                                    failure = classify_delete_error(exc)
                                    if attempt_state['submitted'] or failure.category != 'rate_limited' or attempt == 2:
                                        raise
                                    seconds = failure.retry_after
                                    if seconds is None or seconds > self.wait_timeout:
                                        raise MenuMediaError('限流等待超过上限，请稍后重试') from exc
                                    state.phase = 'rate_wait'
                                    await notify(f'{label}：限流等待 {seconds}s，可用 /tag_stop 停止。')
                                    await asyncio.sleep(max(0, seconds))
                                    if await authorize():
                                        raise PermissionError('已切换到模拟模式，停止后续删除')
                            return False
                        if await safe_delete():
                            state.deleted += 1
                            audit(mid, 'success')
                        else:
                            audit(mid, 'skipped', 'message_changed_or_missing')
                    except asyncio.CancelledError:
                        if attempt_state['submitted'] and not attempt_state['verified']:
                            state.unknown += 1
                            audit(mid, 'unknown', 'cancelled_after_submission')
                        raise
                    except Exception as exc:
                        category = type(exc).__name__
                        if attempt_state['submitted'] and not attempt_state['verified']:
                            state.unknown += 1
                            audit(mid, 'unknown', category)
                            raise MenuMediaError('删除结果待核验，停止后续写入') from exc
                        state.failed += 1
                        state.last_error = category
                        audit(mid, 'failed', category)
                        # Permission/session/network failures should stop, not
                        # repeat once per historical message.
                        if classify_delete_error(exc).category not in {'message_not_found', 'message_not_deletable'}:
                            raise
                await progress()
            state.phase = 'partial_failed' if state.failed else 'completed'
        except asyncio.CancelledError:
            state.stopped.set()
            state.phase = 'cancelled'
        except Exception as exc:  # noqa: BLE001 - task boundary reports all upstream failures without raw secrets
            state.stopped.set()
            state.phase = 'failed'
            # Known local messages contain no upstream request/session details.
            state.last_error = str(exc) if isinstance(exc, (PermissionError, MenuMediaError)) else {
                'ChatAdminRequiredError': '用户账号缺少删除权限',
                'ChannelPrivateError': '用户账号无权访问此群',
                'AuthKeyUnregisteredError': '用户会话授权已失效，请重新登录',
                'SessionRevokedError': '用户会话已被撤销，请重新登录',
                'TimeoutError': '等待会话或请求超时，请稍后重试',
            }.get(type(exc).__name__, type(exc).__name__)
            if isinstance(exc, ValueError):
                state.last_error = {
                    'filter_cursor_stalled': '历史分页未推进，已停止，请联系维护人员',
                    'filter_group_too_large': '媒体组成员超过安全上限，已停止',
                    'caption_requires_reconciliation': '说明发送结果待核验，原媒体已保留',
                    'caption_verification_failed': '说明保存后校验失败，原媒体已保留',
                    'caption_entities_changed': '说明格式校验失败，原媒体已保留',
                    'source_changed_before_delete': '原消息已变化，请重新预览',
                    'retained_video_missing': '关联的保留消息已消失，原媒体已保留',
                }.get(str(exc), '媒体处理校验失败，已停止，请联系维护人员')
            if isinstance(exc, sqlite3.OperationalError):
                name = getattr(exc, 'sqlite_errorname', '')
                if name.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')):
                    state.last_error = '数据库写入冲突，任务已停止，请重新开始筛选'
                elif name == 'SQLITE_FULL':
                    state.last_error = '数据库存储空间不足，任务已停止'
                else:
                    state.last_error = '数据库操作失败，任务已停止，请联系维护人员'
            log.warning('menu_media_failed task=%s category=%s sqlite_code=%s sqlite_name=%s detail=%s',
                state.task_id, type(exc).__name__, getattr(exc, 'sqlite_errorcode', ''),
                getattr(exc, 'sqlite_errorname', ''), state.last_error)
        finally:
            state.stopped.set()
            if leased:
                from app.services.source_cleanup import dispatch_owned_session
                async def release(c, e, runtime):
                    runtime.release_menu_media(chat, state.task_id)
                try:
                    await asyncio.wait_for(dispatch_owned_session(chat, release), self.wait_timeout)
                except Exception:  # noqa: BLE001 - retain owner lease on failure, preventing unsafe concurrent writes
                    log.error('menu_media_release_failed task=%s', state.task_id)
            if client is not None:
                try:
                    await asyncio.wait_for(client.disconnect(), self.rpc_timeout)
                except Exception:  # noqa: BLE001 - cleanup must not hide the original task result
                    log.warning('menu_media_disconnect_failed task=%s', state.task_id)
            if locked:
                self.lock.release()
            await progress(force=True)
            try:
                await notify(f'{label}：{_PHASE_LABELS[state.phase]} task={state.task_id}\n'
                    f'scanned={state.scanned} matched={state.matched} deleted={state.deleted} '
                    f'simulated={state.simulated} saved={state.saved} failed={state.failed} unknown={state.unknown}'
                    + (f'\n原因：{state.last_error}' if state.last_error else ''))
            except Exception:  # noqa: BLE001 - durable audit survives Bot delivery failure
                log.warning('menu_media_summary_failed task=%s', state.task_id)
