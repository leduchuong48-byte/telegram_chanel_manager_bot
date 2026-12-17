"""Execute a confirmed media plan with durable caption preservation."""
from __future__ import annotations

from tg_media_dedupe_bot.media_filter_plan import (
    MediaFilterStore,
    caption_parts,
    capture,
    fingerprint,
    plan_groups,
)


async def execute_filter(*, db, chat, user, upper, state, matches, request,
                         authorize, notify, check_cancel, source_task=None):
    store = MediaFilterStore(db)
    # Preserve historical caption evidence until the merge migration completes.
    initial_dry = await authorize(force=True)

    async def identity(client, entity, runtime):
        return int((await client.get_me()).id)

    account = await request(identity)
    if source_task:
        original = store.c.execute('SELECT * FROM menu_filter_tasks WHERE task_id=?', (source_task,)).fetchone()
        if original is None or (original['account_id'], original['chat_id'], original['user_id'], original['upper_id']) != (account, chat, user, upper):
            raise ValueError('saved_task_scope_mismatch')
    store.task(state.task_id, account, chat, user, upper)
    if source_task:
        for group in store.groups(source_task):
            store.add_group(state.task_id, group)
            state.scanned += len(group['members'])
    cursor = 0
    pending = []
    pending_group = None

    def flush():
        if pending:
            for group in plan_groups(pending):
                store.add_group(state.task_id, group)
            pending.clear()

    try:
        while upper > 0 and not source_task:
            await authorize(force=True)

            async def page(client, entity, runtime, cursor=cursor):
                values = await client.get_messages(entity, limit=100, offset_id=min(cursor or upper + 1, upper + 1))
                return [capture(m, delete=matches(m)) for m in values if m and getattr(m, 'id', None)]

            values = await request(page)
            if not values:
                break
            next_cursor = min(m['id'] for m in values)
            if cursor and next_cursor >= cursor:
                raise ValueError('filter_cursor_stalled')
            cursor = next_cursor
            if state.scanned and state.scanned % 1000 == 0:
                await notify(f'媒体筛选扫描中，已扫描 {state.scanned} 条消息。')
            for value in values:
                check_cancel()
                if value['id'] > upper:
                    continue
                state.scanned += 1
                if store.protected(account, chat, value['id']):
                    value['delete'] = False
                key = value['grouped_id'] or f"single:{value['id']}"
                if pending and key != pending_group:
                    flush()
                pending_group = key
                pending.append(value)
                # Telegram albums have bounded membership. Refuse anomalous
                # groups instead of allowing unbounded memory or partial writes.
                if len(pending) > 10:
                    raise ValueError('filter_group_too_large')
        flush()
        deleted = captions = parts = 0
        for group in store.groups(state.task_id):
            deleted += len(group['delete_ids'])
            captions += len(group['captions'])
            parts += sum(len(caption_parts(m)) for m in group['captions'])
        state.matched = deleted
        if not deleted:
            store.state(state.task_id, 'completed')
            await notify('扫描完成，没有需要删除的消息。')
            return
        current_dry = await authorize(force=True)
        if initial_dry or current_dry:
            state.simulated = deleted
            store.state(state.task_id, 'simulated')
            await notify(f'模拟预览\n待删媒体/文字 {deleted} 条，需保存说明 {captions} 段，合并说明 {parts} 段。')
            return
        await notify(f'扫描完成，自动开始执行\n待删媒体/文字 {deleted} 条，需保存说明 {captions} 段，预计合并说明 {parts} 段。\n停止可用 /tag_stop。')
        if await authorize(force=True):
            raise PermissionError('已切换到模拟模式，停止后续写入')
        store.state(state.task_id, 'executing')
        for group in store.groups(state.task_id):
            check_cancel()

            async def read_group(client, entity, runtime, group=group):
                members = group['members']
                ids = [m['id'] for m in members]
                # Include nearby IDs to detect albums extending across the
                # snapshot boundary or changed membership. Unknown groups stop.
                if max(ids) - min(ids) > 10000:
                    raise ValueError('filter_group_span_too_large')
                wanted = list(range(max(1, min(ids) - 10), max(ids) + 11))
                fresh = await client.get_messages(entity, ids=wanted)
                group_id = members[0]['grouped_id']
                relevant = [m for m in fresh if m and getattr(m, 'id', None) and
                            (str(getattr(m, 'grouped_id', '') or '') == group_id if group_id else m.id in ids)]
                return [capture(m, delete=matches(m)) for m in sorted(relevant, key=lambda m: m.id)]

            fresh = await request(read_group)
            # Restore protection decisions made at scan time before comparing.
            for value in fresh:
                if store.protected(account, chat, value['id']):
                    value['delete'] = False
            if fingerprint(fresh) != fingerprint(group['members']):
                state.failed += 1
                db.record_deletion_event(chat_id=chat, message_id=group['members'][0]['id'],
                    event_type='menu_media', reason='媒体筛选', result='skipped',
                    detail=f'task={state.task_id} group_changed')
                continue
            from tg_media_dedupe_bot.media_caption_merge import merge_group
            targets = []
            replacements = []
            if group['captions']:
                merged = await merge_group(store=store, account=account, chat=chat,
                    group=group, request=request, authorize=authorize,
                    check_cancel=check_cancel, task=state.task_id)
                if merged is None:
                    state.failed += 1
                    await notify(f"跳过组 {group['key']}，无保留视频或完整说明超过支持上限。")
                    continue
                targets, replacements = merged

            async def verify_captions(client, entity, runtime, targets=targets):
                for target, resource, text, entities in targets:
                    saved = await client.get_messages(entity, ids=target)
                    if (saved is None or capture(saved)['resource'] != resource
                            or saved.message != text
                            or [bytes(e).hex() for e in (saved.entities or [])] != entities):
                        raise ValueError('merged_video_verification_failed')

            await request(verify_captions)
            state.saved += len(targets)
            for mid in [*group['delete_ids'], *replacements]:
                if await authorize(force=True):
                    raise PermissionError('已切换到模拟模式')
                state.phase = 'deleting'
                submitted = False
                try:
                    async def remove(client, entity, runtime, mid=mid, group=group, verify_captions=verify_captions, targets=targets):
                        nonlocal submitted
                        await verify_captions(client, entity, runtime)
                        original = await client.get_messages(entity, ids=mid)
                        expected = next(m for m in group['members'] if m['id'] == mid)
                        if original is None or fingerprint(capture(original, delete=expected['delete'])) != fingerprint(expected):
                            raise ValueError('source_changed_before_delete')
                        if group['reply_to'] and not targets:
                            retained = await client.get_messages(entity, ids=group['reply_to'])
                            if retained is None:
                                raise ValueError('retained_video_missing')
                        check_cancel()
                        if runtime:
                            runtime.check_menu_media(chat, state.task_id, writing=True)
                        submitted = True
                        from telethon.errors import RPCError
                        try:
                            await client.delete_messages(entity, [mid], revoke=True)
                        except RPCError as exc:
                            if exc.code < 500:
                                submitted = False
                            raise

                    async def verify_deleted(client, entity, runtime, mid=mid):
                        remaining = await client.get_messages(entity, ids=mid)
                        if remaining is not None and getattr(remaining, 'id', None):
                            raise ValueError('delete_not_verified')
                    db.record_deletion_event(chat_id=chat, message_id=mid, event_type='menu_media',
                        reason='媒体筛选', result='intent', detail=f'task={state.task_id}')
                    await request(remove)
                    await request(verify_deleted)
                except BaseException:
                    if submitted:
                        state.unknown += 1
                    db.record_deletion_event(chat_id=chat, message_id=mid, event_type='menu_media',
                        reason='媒体筛选', result='unknown' if submitted else 'failed', detail=f'task={state.task_id}')
                    raise
                state.deleted += 1
                db.record_deletion_event(chat_id=chat, message_id=mid, event_type='menu_media',
                    reason='媒体筛选', result='success', detail=f'task={state.task_id}')
        store.state(state.task_id, 'completed' if not state.failed else 'partial_failed')
    except BaseException:
        unresolved = store.c.execute("SELECT 1 FROM menu_filter_captions WHERE account_id=? AND chat_id=? AND state='sending' LIMIT 1", (account, chat)).fetchone()
        pending_merge = store.c.execute("SELECT 1 FROM menu_filter_merges WHERE state='writing' LIMIT 1").fetchone()
        if unresolved or pending_merge:
            state.unknown += 1
        store.state(state.task_id, 'needs_review')
        raise
