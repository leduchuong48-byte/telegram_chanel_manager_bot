"""Merge album captions using existing Telegram document references."""
from __future__ import annotations

import copy
import json
import secrets

from telethon import errors, functions, types
from telethon.extensions.binaryreader import BinaryReader

from .media_filter_plan import capture, fingerprint


def combined_caption(video, sources):
    text = ''
    entities = []
    for source in [video, *sources]:
        if not source['text']:
            continue
        if text:
            text += '\n\n'
        offset = len(text.encode('utf-16-le')) // 2
        for raw in source['entity_bytes']:
            with BinaryReader(bytes.fromhex(raw)) as reader:
                entity = copy.deepcopy(reader.tgread_object())
            entity.offset += offset
            entities.append(entity)
        text += source['text']
    return text, entities


async def merge_group(*, store, account, chat, group, request, authorize, check_cancel, task):
    """Return verified targets and replacement source IDs; refuse uncertain writes."""
    c = store.c
    pending_rows = c.execute("SELECT * FROM menu_filter_merges WHERE state='writing'").fetchall()
    for pending in pending_rows:
        scope = json.loads(pending['payload'])
        if scope['account'] != account or scope['chat'] != chat:
            continue
        async def reconcile(client, entity, runtime, scope=scope, pending=pending):
            mid = pending['target_id'] or scope['source']['id']
            message = await client.get_messages(entity, ids=mid)
            if (message and capture(message)['resource'] == scope['source']['resource']
                    and message.message == scope['text']
                    and [bytes(e).hex() for e in (message.entities or [])] == scope['entities']):
                return mid
            return None
        recovered = await request(reconcile)
        if recovered is None:
            raise ValueError('merge_requires_reconciliation')
        with c:
            c.execute("UPDATE menu_filter_merges SET state='verified',target_id=? WHERE operation_key=?",
                      (recovered, pending['operation_key']))
    videos = [m for m in group['members'] if not m['delete'] and m['kind'] == 'video']
    if not videos:
        return None
    plans = [(v, *combined_caption(v, group['captions'])) for v in videos]
    # A conservative supported floor. Longer captions require an account-specific
    # capability check before this implementation can process them.
    if any(len(text.encode('utf-16-le')) // 2 > 1024 for _, text, _ in plans):
        return None
    targets = []
    replacements = []
    for video, text, entities in plans:
        payload = {'account': account, 'chat': chat, 'source': video,
                   'text': text, 'entities': [bytes(e).hex() for e in entities]}
        key = fingerprint([account, chat, video['id'], group['captions']])
        with c:
            c.execute('INSERT OR IGNORE INTO menu_filter_merges VALUES(?,?,?,?,NULL)',
                      (key, json.dumps(payload), secrets.randbits(63), 'planned'))
        row = c.execute('SELECT * FROM menu_filter_merges WHERE operation_key=?', (key,)).fetchone()
        target = row['target_id']
        if target is not None:
            payload = json.loads(row['payload'])
            text = payload['text']
            entities = []
            for raw in payload['entities']:
                with BinaryReader(bytes.fromhex(raw)) as reader:
                    entities.append(reader.tgread_object())

        async def verify(client, entity, runtime, target=target, video=video, text=text, payload=payload):
            message = await client.get_messages(entity, ids=target)
            return bool(message and capture(message)['resource'] == video['resource']
                        and message.message == text
                        and [bytes(e).hex() for e in (message.entities or [])] == payload['entities'])

        if row['state'] == 'writing':
            raise ValueError('merge_requires_reconciliation')
        if target is None:
            check_cancel()
            if await authorize(force=True):
                raise PermissionError('已切换到模拟模式')
            with c:
                c.execute("UPDATE menu_filter_merges SET state='writing' WHERE operation_key=?", (key,))

            attempted = False

            async def write(client, entity, runtime, video=video, text=text, entities=entities, row=row):
                nonlocal attempted
                if attempted:
                    raise ValueError("merge_requires_reconciliation")
                check_cancel()
                if runtime:
                    runtime.check_menu_media(chat, task, writing=True)
                source = await client.get_messages(entity, ids=video['id'])
                if source is None or fingerprint(capture(source, delete=False)) != fingerprint(video):
                    raise ValueError('merge_source_changed')
                attempted = True
                try:
                    await client(functions.messages.EditMessageRequest(
                        peer=entity, id=video['id'], message=text, entities=entities))
                    return video['id']
                except errors.MessageNotModifiedError:
                    return video['id']
                except (errors.MessageAuthorRequiredError, errors.MessageEditTimeExpiredError,
                        errors.ChatAdminRequiredError):
                    result = await client(functions.messages.SendMediaRequest(
                        peer=entity, media=types.InputMediaDocument(types.InputDocument(source.document.id, source.document.access_hash, source.document.file_reference),
                            spoiler=video['spoiler']), message=text, entities=entities,
                        random_id=row['random_id'],
                        reply_to=types.InputReplyToMessage(video['topic']) if video['topic'] else None))
                    if isinstance(result, types.UpdateShortSentMessage):
                        return result.id
                    for update in getattr(result, 'updates', []):
                        if isinstance(update, types.UpdateMessageID) and update.random_id == row['random_id']:
                            return update.id
                    raise ValueError('merge_send_result_unknown')
            target = await request(write)
            with c:
                c.execute('UPDATE menu_filter_merges SET target_id=? WHERE operation_key=?', (target, key))
        if not await request(lambda client, entity, runtime, verify=verify, target=target: verify(client, entity, runtime, target)):
            raise ValueError('merge_verification_failed')
        with c:
            c.execute("UPDATE menu_filter_merges SET state='verified' WHERE operation_key=?", (key,))
        targets.append((target, video['resource'], text, payload['entities']))
        if target != video['id']:
            replacements.append(video['id'])
    return targets, replacements
