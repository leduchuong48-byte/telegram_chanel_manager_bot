"""Telegram adapter owned by SourceCleanupRuntime; never opens another session."""

from __future__ import annotations

import hashlib
import time

from telethon import errors, types

from app.core.telethon_runtime import get_bot_config
from tg_media_dedupe_bot.media_deduplication import caption_metadata, file_size
from tg_media_dedupe_bot.source_cleanup_store import snapshot


def telegram_entities(values):
    result = []
    for value in values:
        name = value.get("_", "")
        if not name.startswith("MessageEntity") or not hasattr(types, name):
            raise ValueError("不支持的说明实体")
        result.append(
            getattr(types, name)(**{k: v for k, v in value.items() if k != "_"})
        )
    return result


class RuntimeMediaAdapter:
    def __init__(self, runtime):
        self.r = runtime

    @property
    def account(self):
        return self.r.account

    def enabled(self, chat):
        r = self.r
        return bool(
            r.settings.get("enabled")
            and chat in r.chat_ids
            and chat in r.entities
            and chat not in r.settings.get("exclude_chat_ids", [])
        )

    def writable(self, chat):
        r = self.r
        config = get_bot_config(r.manager.get_config())
        dry = r.db.get_setting(f"chat:{chat}:dry_run")
        duplicate = r.db.get_setting(f"chat:{chat}:delete_duplicates")
        observe = (
            bool(config.get("dry_run", True))
            if dry is None
            else dry.lower() in {"1", "true", "yes", "on"}
        )
        dedupe = (
            bool(config.get("delete_duplicates", False))
            if duplicate is None
            else duplicate.lower() in {"1", "true", "yes", "on"}
        )
        return bool(
            self.enabled(chat)
            and chat not in getattr(r, "_menu_media", {})
            and not r.settings.get("observe_only", False)
            and chat in r._write_chats()
            and not observe
            and dedupe
            and not r._paused
            and r.store.next_at("pause:source_cleanup") <= time.time()
            and r.store.chat(self.account, chat)["capability"] == "ready"
        )

    def protection(self, messages):
        if any(
            getattr(m, "pinned", False)
            or getattr(m, "noforwards", False)
            or getattr(m, "reply_markup", None)
            or getattr(m, "action", None)
            for m in messages
        ):
            return "protected:pin_or_context"
        return self.r._protection(messages, defer_own_media=True)

    def tags(self, chat, value, messages):
        from app.services.media_governance import tag_caption
        from tg_media_dedupe_bot.telegram_bot import (
            _parse_tag_alias_file,
            _tag_aliases_global_path,
            _tag_aliases_path,
        )

        r = self.r
        aliases = _parse_tag_alias_file(_tag_aliases_global_path())
        aliases.update(dict(r.db.list_tag_aliases(chat_id=chat)))
        aliases.update(_parse_tag_alias_file(_tag_aliases_path(chat)))
        config = get_bot_config(r.manager.get_config())
        count = int(
            r.db.get_setting(f"chat:{chat}:tag_count") or config.get("tag_count", 3)
        )
        result = []
        for s in value["snapshots"]:
            text = tag_caption(
                s["text"],
                telegram_entities(s["entities"]),
                aliases=aliases,
                counts=r.db.list_tag_counts(chat_id=chat),
                count=count,
            )
            result.append(
                caption_metadata({**s, "text": text, "entities": []})[2]
                if text is not None
                else caption_metadata(s)[2]
            )
        return result

    def observe(self, chat, messages):
        self.r.observe_messages(chat, messages)

    async def latest(self, chat):
        values = await self.r.client.get_messages(self.r.entities[chat], limit=1)
        return values[0].id if values else 0

    async def scan(self, chat, cursor, upper):
        values = await self.r.client.get_messages(
            self.r.entities[chat],
            min_id=cursor,
            max_id=upper + 1,
            reverse=True,
            limit=100,
        )
        # Preserve page length and the final raw ID: filtering service messages
        # here would turn a full page into a false end-of-history signal.
        return list(values)

    async def complete(self, chat, messages):
        return await self.r.complete_album(chat, messages)

    async def read(self, chat, ids):
        return await self.r.read(chat, ids)

    async def stream(self, message):
        original = snapshot(message)
        size = file_size(message)
        offset = 0
        for attempt in range(4):
            try:
                async with self.r.client.iter_download(
                    message, offset=offset, request_size=524288
                ) as stream:
                    async for chunk in stream:
                        offset += len(chunk)
                        yield bytes(chunk)
                return
            except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                if attempt == 3:
                    raise OSError("文件引用连续过期，等待重新读取") from None
                peer = getattr(message, "peer_id", None)
                fresh = await self.r.client.get_messages(peer, ids=message.id)
                if (
                    fresh is None
                    or snapshot(fresh) != original
                    or file_size(fresh) != size
                ):
                    raise ValueError("刷新引用时源媒体身份或内容变化，停止旧计划")
                message = fresh

    async def sample(self, message):
        size = file_size(message)
        digest = hashlib.sha256()
        original = snapshot(message)
        for start in sorted({0, max(0, size - 524288)}):
            for attempt in range(4):
                try:
                    total = 0
                    async with self.r.client.iter_download(
                        message, offset=start, limit=1, request_size=524288
                    ) as parts:
                        async for part in parts:
                            total += len(part)
                            digest.update(part)
                    if total != min(524288, size - start):
                        raise OSError("首尾读取不完整")
                    break
                except (
                    errors.FileReferenceExpiredError,
                    errors.FilerefUpgradeNeededError,
                ):
                    if attempt == 3:
                        raise OSError("采样引用连续失效") from None
                    fresh = await self.r.client.get_messages(
                        message.peer_id, ids=message.id
                    )
                    if (
                        fresh is None
                        or snapshot(fresh) != original
                        or file_size(fresh) != size
                    ):
                        raise ValueError("采样刷新时源媒体变化")
                    message = fresh
        return digest.hexdigest()

    async def edit(self, chat, mid, text, entities):
        if len(text.encode("utf-16-le")) // 2 > 1024:
            raise ValueError("合并说明超过 Telegram 长度上限")
        await self.r.client.edit_message(
            self.r.entities[chat],
            mid,
            text,
            formatting_entities=telegram_entities(entities),
            parse_mode=None,
        )

    async def reserve(self, chat, count):
        await self.r._reserve_rate(chat, count, 0)

    async def delete(self, chat, ids):
        if not self.writable(chat):
            raise PermissionError("群组写入开关已变化")
        await self.r.client.delete_messages(self.r.entities[chat], ids, revoke=True)


async def media_command(chat, action="preview", run_id=None, **options):
    """Schedule on the owning loop; shared by Bot and maintenance callers."""
    from app.services.source_cleanup import dispatch_owned_session

    async def command(client, entity, runtime):
        module = runtime.media
        if action in {"preview", "run", "rebuild"}:
            rid = module.preview(
                chat,
                {
                    "rebuild_tags": action == "rebuild",
                    "match_mode": "approximate",
                    **options,
                },
            )
            if action != "preview":
                module.execute(rid, chat_id=chat)
            return module.report(rid)
        if action == "status":
            rows = module.list_runs(chat)
            if run_id and module._run(run_id)["chat_id"] != chat:
                raise ValueError("任务不属于当前群组")
            return (
                module.report(run_id)
                if run_id
                else (rows[0] if rows else {"chat_id": chat, "status": "none"})
            )
        if not run_id:
            raise ValueError("需要任务 ID")
        if action == "execute":
            module.execute(run_id, chat_id=chat)
        else:
            module.control(run_id, action, chat_id=chat)
        return module.report(run_id)

    return await dispatch_owned_session(chat, command)
