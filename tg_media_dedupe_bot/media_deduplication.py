"""Durable media identity, metadata consolidation, execution and acceptance.

Telegram I/O is injected. One owner advances runs with tick(); the public control
surface is observe/preview/execute/report. No caller supplies deletion decisions.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import sqlite3
import time
import uuid
from collections import defaultdict
from copy import deepcopy

from tg_media_dedupe_bot.source_cleanup_store import (
    CleanupStore,
    encode,
    snapshot,
    unit,
)

POLICY = "media-object-size-sha256-v2"
ACTIVE = (
    "running",
    "pending",
    "retry_wait",
    "preview_ready",
    "paused",
    "canary_paused",
)


def file_size(message):
    size = getattr(getattr(message, "file", None), "size", None)
    if size is None:
        size = getattr(getattr(message, "document", None), "size", None)
    if size is None:
        sizes = getattr(getattr(message, "photo", None), "sizes", [])
        size = max(
            (
                getattr(s, "size", 0) or max(getattr(s, "sizes", []) or [0])
                for s in sizes
            ),
            default=0,
        )
    return int(size or 0)


def media_value(messages):
    value = unit(messages)
    value["sizes"] = {str(m.id): file_size(m) for m in messages}
    value["features"] = {str(m.id): media_features(m) for m in messages}
    return value


def media_features(message):
    """Metadata similarity evidence; never claims byte or visual equality."""
    document = getattr(message, "document", None)
    mime = getattr(document, "mime_type", "")
    for a in getattr(document, "attributes", []):
        kind = type(a).__name__
        if kind in {"DocumentAttributeVideo", "DocumentAttributeAudio"}:
            duration = float(getattr(a, "duration", 0) or 0)
            if not math.isfinite(duration) or duration <= 0:
                continue
            dimensions = []
            if kind == "DocumentAttributeVideo":
                dimensions = [getattr(a, "w", 0), getattr(a, "h", 0)]
                if min(dimensions) <= 0:
                    continue
            return [kind, mime, int(duration + 0.5), *dimensions]
        if kind == "DocumentAttributeImageSize" and mime.startswith("image/"):
            if a.w > 0 and a.h > 0:
                return [kind, mime, a.w, a.h]
    photo = getattr(message, "photo", None)
    dimensions = [
        (getattr(s, "w", 0), getattr(s, "h", 0))
        for s in getattr(photo, "sizes", [])
        if getattr(s, "w", 0) > 0 and getattr(s, "h", 0) > 0
    ]
    if dimensions:
        return ["photo", *max(dimensions, key=lambda d: d[0] * d[1])]
    return []


def caption_metadata(s):
    """Only remove a trailing hashtag block; retain body entities and UTF-16 spans."""
    text = s["text"]
    cut = len(text)
    tags = []
    for match in reversed(list(re.finditer(r"(?<!\w)#(\w{1,64})\b", text))):
        if text[match.end() : cut].strip():
            break
        cut = match.start()
        tags.insert(0, match.group(1))
    body = text[:cut].rstrip() if cut < len(text) else text
    bound = len(body.encode("utf-16-le")) // 2
    total = len(text.encode("utf-16-le")) // 2
    entities = []
    for e in s["entities"]:
        offset, length = e.get("offset", -1), e.get("length", -1)
        if offset < 0 or length <= 0 or offset + length > total:
            raise ValueError("说明实体偏移不完整，保留原文")
        try:
            text.encode("utf-16-le")[offset * 2 : (offset + length) * 2].decode(
                "utf-16-le"
            )
        except UnicodeDecodeError as exc:
            raise ValueError("说明实体截断 UTF-16 字符，保留原文") from exc
        if e.get("_") == "MessageEntityHashtag" and offset >= bound:
            continue
        if offset + length > bound:
            raise ValueError("正文格式跨越标签块，保留原文")
        entities.append(e)
    return body, entities, list(dict.fromkeys(t.casefold() for t in tags))


def merged_snapshot(s, tags):
    body, entities, _ = caption_metadata(s)
    result = deepcopy(s)
    text = body + ("\n\n" if body and tags else "")
    entities = deepcopy(entities)
    for tag in tags:
        if text and not text.endswith("\n"):
            text += " "
        entities.append(
            {
                "_": "MessageEntityHashtag",
                "offset": len(text.encode("utf-16-le")) // 2,
                "length": len(("#" + tag).encode("utf-16-le")) // 2,
            }
        )
        text += "#" + tag
    result.update(text=text, entities=entities)
    if len(text.encode("utf-16-le")) // 2 > 1024:
        raise ValueError("合并说明超过 Telegram 长度上限，保留所有源消息")
    return result


class MediaDeduplication:
    def __init__(self, db, adapter):
        self.db, self.io = db, adapter
        self.legacy = CleanupStore(db)
        self.c = db._conn
        self._streams = {}
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS media_dedup_runs(
          run_id TEXT PRIMARY KEY,account INTEGER NOT NULL,chat_id INTEGER NOT NULL,
          status TEXT NOT NULL,phase TEXT NOT NULL,options TEXT NOT NULL,
          execution_stage TEXT NOT NULL DEFAULT 'object',
          upper_id INTEGER NOT NULL DEFAULT 0,cursor INTEGER NOT NULL DEFAULT 0,
          scanned INTEGER NOT NULL DEFAULT 0,rescan_scanned INTEGER NOT NULL DEFAULT 0,
          apply_requested INTEGER NOT NULL DEFAULT 0,next_at REAL NOT NULL DEFAULT 0,
          failures INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',
          acceptance TEXT NOT NULL DEFAULT '{}',created_at REAL NOT NULL,updated_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS media_dedup_run_due ON media_dedup_runs(status,next_at);
        CREATE UNIQUE INDEX IF NOT EXISTS media_dedup_one_active_chat
          ON media_dedup_runs(account,chat_id)
          WHERE status IN ('running','pending','retry_wait','preview_ready','paused','canary_paused');
        CREATE TABLE IF NOT EXISTS media_dedup_members(
          run_id TEXT NOT NULL,pass INTEGER NOT NULL,source_key TEXT NOT NULL,
          payload TEXT NOT NULL,protection TEXT NOT NULL DEFAULT '',
          PRIMARY KEY(run_id,pass,source_key));
        CREATE TABLE IF NOT EXISTS media_dedup_replies(
          run_id TEXT NOT NULL,pass INTEGER NOT NULL,target INTEGER NOT NULL,reply INTEGER NOT NULL,
          PRIMARY KEY(run_id,pass,target,reply));
        CREATE TABLE IF NOT EXISTS media_fingerprints(
          account INTEGER NOT NULL,resource TEXT NOT NULL,size INTEGER NOT NULL,algorithm TEXT NOT NULL,
          digest TEXT NOT NULL DEFAULT '',bytes INTEGER NOT NULL DEFAULT 0,state TEXT NOT NULL,
          updated_at REAL NOT NULL,PRIMARY KEY(account,resource,size,algorithm));
        CREATE TABLE IF NOT EXISTS media_dedup_actions(
          action_id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,source_key TEXT NOT NULL,
          operation TEXT NOT NULL,state TEXT NOT NULL,source TEXT NOT NULL,target TEXT NOT NULL,
          expected TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',verified INTEGER NOT NULL DEFAULT 0,
          updated_at REAL NOT NULL,UNIQUE(run_id,source_key));
        CREATE TABLE IF NOT EXISTS media_dedup_samples(account INTEGER,resource TEXT,size INTEGER,algorithm TEXT,digest TEXT,PRIMARY KEY(account,resource,size,algorithm));
        CREATE TABLE IF NOT EXISTS media_dedup_observed(
          account INTEGER NOT NULL,chat_id INTEGER NOT NULL,source_key TEXT NOT NULL,
          payload TEXT NOT NULL,dirty INTEGER NOT NULL DEFAULT 1,updated_at REAL NOT NULL,
          PRIMARY KEY(account,chat_id,source_key));
        """)

        with self.c:
            self.c.execute("BEGIN IMMEDIATE")
            if "execution_stage" not in {
                r[1] for r in self.c.execute("PRAGMA table_info(media_dedup_runs)")
            }:
                self.c.execute(
                    "ALTER TABLE media_dedup_runs ADD COLUMN execution_stage TEXT NOT NULL DEFAULT 'object'"
                )

    def observe(self, chat_id, observation):
        # Replies are relevant even when they contain no media. Record them
        # immediately for active plans; ordinary text must not retrigger watch.
        replies = [
            (s["reply_to"], s["id"]) for s in observation["snapshots"] if s["reply_to"]
        ]
        if replies:
            runs = self.c.execute(
                "SELECT run_id FROM media_dedup_runs WHERE account=? AND chat_id=? AND status IN ('running','pending','retry_wait','preview_ready','paused','canary_paused')",
                (self.io.account, chat_id),
            ).fetchall()
            with self.c:
                for run in runs:
                    for target, reply in replies:
                        for pass_id in (0, 1):
                            self.c.execute(
                                "INSERT OR IGNORE INTO media_dedup_replies VALUES(?,?,?,?)",
                                (run[0], pass_id, target, reply),
                            )
        if not any(s["resource"] for s in observation["snapshots"]):
            return
        old = self.c.execute(
            "SELECT payload FROM media_dedup_observed WHERE account=? AND chat_id=? AND source_key=?",
            (self.io.account, chat_id, observation["key"]),
        ).fetchone()
        # Ignore missing size metadata from the Bot/legacy observation adapter.
        payload = encode(observation["snapshots"])
        if old and old[0] == payload:
            return
        with self.c:
            self.c.execute(
                "INSERT OR REPLACE INTO media_dedup_observed VALUES(?,?,?,?,1,?)",
                (self.io.account, chat_id, observation["key"], payload, time.time()),
            )

    def preview(self, chat_id, policy=None):
        if not self.io.account or not self.io.enabled(chat_id):
            raise ValueError("群组尚未接入或用户账号不可访问")
        policy = {
            "rebuild_tags": False,
            "watch": False,
            "write_limit": 0,
            "match_mode": "exact",
            **(policy or {}),
        }
        if (
            set(policy) != {"rebuild_tags", "watch", "write_limit", "match_mode"}
            or policy["match_mode"] not in {"approximate", "exact"}
            or not isinstance(policy["write_limit"], int)
            or policy["write_limit"] < 0
        ):
            raise ValueError("不支持的去重策略")
        active = self.c.execute(
            "SELECT run_id,options FROM media_dedup_runs WHERE account=? AND chat_id=? AND status IN ('running','pending','retry_wait','preview_ready','paused','canary_paused')",
            (self.io.account, chat_id),
        ).fetchone()
        if active:
            if {"match_mode": "exact", **json.loads(active["options"])} != policy:
                raise ValueError("已有不同范围的媒体去重任务")
            return active["run_id"]
        legacy = self.c.execute(
            "SELECT 1 FROM jobs WHERE chat_id=? AND task_type='source_cleanup' AND status IN ('pending','running','retry_wait','paused')",
            (chat_id,),
        ).fetchone()
        if legacy:
            raise ValueError("该群仍有来源清洗/标签任务，请先完成或停止")
        rid = "media-" + uuid.uuid4().hex
        now = time.time()
        try:
            with self.c:
                self.c.execute(
                    "INSERT INTO media_dedup_runs(run_id,account,chat_id,status,phase,options,created_at,updated_at) VALUES(?,?,?,'running','inventory',?,?,?)",
                    (rid, self.io.account, chat_id, encode(policy), now, now),
                )
        except sqlite3.IntegrityError:
            # Concurrent Web/Bot/maintenance requests converge on the winner.
            active = self.c.execute(
                "SELECT run_id,options FROM media_dedup_runs WHERE account=? AND chat_id=? AND status IN ('running','pending','retry_wait','preview_ready','paused','canary_paused')",
                (self.io.account, chat_id),
            ).fetchone()
            if (
                not active
                or {"match_mode": "exact", **json.loads(active["options"])} != policy
            ):
                raise ValueError("已有不同范围的媒体去重任务") from None
            return active["run_id"]
        return rid

    def _run(self, rid):
        row = self.c.execute(
            "SELECT * FROM media_dedup_runs WHERE run_id=? AND account=?",
            (rid, self.io.account),
        ).fetchone()
        if not row:
            raise ValueError("媒体去重任务不存在或属于另一账号")
        return dict(row)

    def _update(self, rid, **values):
        allowed = {
            "status",
            "phase",
            "options",
            "upper_id",
            "cursor",
            "scanned",
            "rescan_scanned",
            "apply_requested",
            "next_at",
            "failures",
            "last_error",
            "acceptance",
            "execution_stage",
        }
        if not values or not set(values) <= allowed:
            raise ValueError("invalid run update")
        with self.c:
            self.c.execute(
                "UPDATE media_dedup_runs SET "
                + ",".join(k + "=?" for k in values)
                + ",updated_at=? WHERE run_id=?",
                (*values.values(), time.time(), rid),
            )

    def execute(self, plan_id, *, chat_id=None):
        row = self._run(plan_id)
        if chat_id is not None and row["chat_id"] != chat_id:
            raise ValueError("任务不属于当前群组")
        if row["status"] not in ACTIVE:
            raise ValueError("该任务不可执行；冲突需重新盘点")
        if not self.io.writable(row["chat_id"]):
            raise ValueError("群组处于观察模式、已关闭去重或缺少写入权限")
        values = {"apply_requested": 1}
        if row["status"] == "preview_ready":
            values.update(status="running", phase="executing")
        elif row["status"] == "canary_paused":
            options = json.loads(row["options"])
            options["write_limit"] = 0
            values.update(status="running", options=encode(options))
        self._update(plan_id, **values)
        return plan_id

    def recover(self, rid, *, chat_id):
        row = self._run(rid)
        if (
            row["chat_id"] != chat_id
            or row["status"] != "needs_review"
            or row["phase"] != "fingerprinting"
        ):
            raise ValueError("仅允许恢复本群指纹阶段阻塞任务")
        if self.c.execute(
            "SELECT 1 FROM media_dedup_actions WHERE run_id=?", (rid,)
        ).fetchone():
            raise ValueError("已有动作的任务需要单独核验，禁止重建")
        self.db.set_setting(
            "media_recovery:" + rid + ":" + str(time.time_ns()), encode(row)
        )
        with self.c:
            self.c.execute("DELETE FROM media_dedup_members WHERE run_id=?", (rid,))
            self.c.execute("DELETE FROM media_dedup_replies WHERE run_id=?", (rid,))
        self._update(
            rid,
            status="running",
            phase="inventory",
            execution_stage="object",
            cursor=0,
            scanned=0,
            rescan_scanned=0,
            failures=0,
            last_error="",
            next_at=0,
            acceptance="{}",
        )

    def control(self, rid, operation, *, chat_id=None):
        row = self._run(rid)
        if chat_id is not None and row["chat_id"] != chat_id:
            raise ValueError("任务不属于当前群组")
        if operation == "approximate":
            options = json.loads(row["options"])
            if row["status"] != "paused":
                raise ValueError("切换匹配方式前必须暂停原任务")
            if options.get("match_mode") == "approximate":
                return
            if row["phase"] != "fingerprinting" or row["execution_stage"] != "content":
                raise ValueError("只允许切换内容指纹阶段，保留已执行动作")
            if self.c.execute(
                "SELECT 1 FROM media_dedup_actions WHERE run_id=? AND state NOT IN ('done','review')",
                (rid,),
            ).fetchone():
                raise ValueError("存在未完成或待核验动作，禁止切换")
            if self.c.execute(
                "SELECT 1 FROM media_dedup_actions WHERE run_id=? AND operation='delete' AND state='done' AND verified<>1",
                (rid,),
            ).fetchone():
                raise ValueError("存在未核验删除，禁止切换")
            options["match_mode"] = "approximate"
            with self.c:
                self.c.execute(
                    "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                    (
                        "media_matching_change:" + rid + ":" + str(time.time_ns()),
                        encode(row),
                        int(time.time()),
                    ),
                )
                self.c.execute(
                    "UPDATE media_dedup_actions SET source_key=source_key||':object-pass' WHERE run_id=? AND source_key NOT LIKE '%:object-pass'",
                    (rid,),
                )
                self.c.execute("DELETE FROM media_dedup_members WHERE run_id=?", (rid,))
                self.c.execute("DELETE FROM media_dedup_replies WHERE run_id=?", (rid,))
                self.c.execute(
                    "UPDATE media_dedup_runs SET options=?,phase='inventory',cursor=0,scanned=0,rescan_scanned=0,next_at=0,last_error='',acceptance='{}',updated_at=? WHERE run_id=?",
                    (encode(options), time.time(), rid),
                )
            return
        if operation not in {"pause", "resume", "cancel"}:
            raise ValueError("未知操作")
        if row["status"] in {"accepted", "accepted_with_exceptions", "cancelled"}:
            raise ValueError("任务已结束")
        if operation == "resume" and row["status"] not in {"paused", "retry_wait"}:
            raise ValueError("只能继续暂停或等待重试的任务")
        self._update(
            rid,
            status={"pause": "paused", "resume": "running", "cancel": "cancelled"}[
                operation
            ],
            next_at=0,
        )

    def list_runs(self, chat_id=None):
        rows = self.c.execute(
            "SELECT run_id FROM media_dedup_runs WHERE account=? "
            + ("AND chat_id=? " if chat_id is not None else "")
            + "ORDER BY created_at DESC LIMIT 50",
            (self.io.account, chat_id) if chat_id is not None else (self.io.account,),
        )
        return [self.report(r[0]) for r in rows]

    def has_scope(self, chat, active_only=False):
        rows = self.c.execute(
            "SELECT status,options FROM media_dedup_runs WHERE account=? AND chat_id=? ORDER BY created_at DESC LIMIT 1",
            (self.io.account, chat),
        ).fetchone()
        return bool(
            rows
            and (
                rows["status"] in ACTIVE
                or (
                    not active_only
                    and rows["status"] != "cancelled"
                    and json.loads(rows["options"]).get("watch")
                )
            )
        )

    def report(self, run_id):
        row = self._run(run_id)
        states = [
            dict(r)
            for r in self.c.execute(
                "SELECT operation,state,count(*) n FROM media_dedup_actions WHERE run_id=? GROUP BY operation,state",
                (run_id,),
            )
        ]
        verified = self.c.execute(
            "SELECT count(*) FROM media_dedup_actions WHERE run_id=? AND operation='delete' AND state='done' AND verified=1",
            (run_id,),
        ).fetchone()[0]
        fps = self._fingerprints(row, 0)
        assets = self._members(run_id, 0)
        resources = {
            (s["resource"], p["sizes"].get(str(s["id"]), 0))
            for p, _ in assets
            for s in p["snapshots"]
            if s["resource"]
        }
        downloaded = sum(
            r["bytes"]
            for r in self.c.execute(
                "SELECT resource,size,bytes FROM media_fingerprints WHERE account=? AND algorithm=?",
                (row["account"], POLICY),
            )
            if (r["resource"], r["size"]) in resources
        )
        resolved = sum(r["n"] for r in states if r["state"] == "done")
        total = sum(r["n"] for r in states)
        counts = json.loads(row["acceptance"])
        return {
            "run_id": run_id,
            "chat_id": row["chat_id"],
            "status": row["status"],
            "phase": row["phase"],
            "policy": (
                "media-metadata-approximate-v1"
                if json.loads(row["options"]).get("match_mode") == "approximate"
                else POLICY
            ),
            "match_mode": json.loads(row["options"]).get("match_mode", "exact"),
            "requires_media_download": json.loads(row["options"]).get("match_mode")
            != "approximate",
            "approximate_resources": len(
                {
                    s["resource"]
                    for v, _ in self._members(run_id, 0)
                    for s in v["snapshots"]
                    if v.get("features", {}).get(str(s["id"]))
                }
            ),
            "identity_level": (
                "telegram_object_or_metadata_approximate"
                if json.loads(row["options"]).get("match_mode") == "approximate"
                else "telegram_object_or_full_sha256"
            ),
            "execution_stage": row["execution_stage"],
            "decoded_similarity_available": False,
            "scanned": row["scanned"],
            "rescan_scanned": row["rescan_scanned"],
            "upper_id": row["upper_id"],
            "resources": len(resources),
            "cross_id_candidates": len(self._required_resources(row, 0)),
            "fingerprinted": sum(k in fps for k in resources),
            "downloaded_bytes": downloaded,
            "actions": states,
            "verified_deletions": verified,
            "pending_actions": sum(
                r["n"] for r in states if r["state"] not in {"done", "review"}
            ),
            "review_actions": sum(r["n"] for r in states if r["state"] == "review"),
            "action_percent": round(100 * resolved / total, 1) if total else None,
            "fingerprint_percent": round(
                100 * sum(k in fps for k in resources) / len(resources), 1
            )
            if resources
            else None,
            "failed": row["failures"],
            "last_error": row["last_error"],
            "next_at": row["next_at"],
            "accepted": row["status"] == "accepted",
            "options": json.loads(row["options"]),
            **counts,
        }

    def details(self, rid, after=0, limit=100):
        self._run(rid)
        if not 1 <= limit <= 200 or after < 0:
            raise ValueError("无效分页")
        rows = []
        for row in self.c.execute(
            "SELECT * FROM media_dedup_actions WHERE run_id=? AND action_id>? ORDER BY action_id LIMIT ?",
            (rid, after, limit),
        ):
            rows.append(
                {
                    k: row[k]
                    for k in (
                        "action_id",
                        "source_key",
                        "operation",
                        "state",
                        "reason",
                        "verified",
                    )
                }
                | {
                    "source_ids": json.loads(row["source"])["ids"],
                    "target_ids": json.loads(row["target"])["ids"],
                }
            )
        return rows

    def _members(self, rid, pass_id):
        return [
            (json.loads(r["payload"]), r["protection"])
            for r in self.c.execute(
                "SELECT payload,protection FROM media_dedup_members WHERE run_id=? AND pass=? ORDER BY source_key",
                (rid, pass_id),
            )
        ]

    def _fingerprints(self, row, pass_id):
        return {
            (r["resource"], r["size"]): r["digest"]
            for r in self.c.execute(
                "SELECT resource,size,digest FROM media_fingerprints WHERE account=? AND algorithm=? AND state='complete' AND bytes=size",
                (row["account"], POLICY),
            )
        }

    async def close(self):
        for state in list(self._streams.values()):
            close = getattr(state["stream"], "aclose", None) or getattr(
                state["stream"], "close", None
            )
            if close:
                result = close()
                if inspect.isawaitable(result):
                    await result
        self._streams.clear()

    async def tick(self):
        r = self.c.execute(
            "SELECT * FROM media_dedup_runs WHERE account=? AND status IN ('running','pending','retry_wait') AND next_at<=? ORDER BY created_at LIMIT 1",
            (self.io.account, time.time()),
        ).fetchone()
        if not r:
            await self._watch()
            return False
        row = dict(r)
        rid = row["run_id"]
        if not self.io.enabled(row["chat_id"]):
            self._update(rid, status="paused", last_error="群组已关闭或暂不可访问")
            return False
        try:
            if row["phase"] in {"inventory", "rescanning"}:
                await self._inventory(row)
            elif row["phase"] == "fingerprinting":
                await self._hash(row)
            elif row["phase"] == "planning":
                self._plan(row)
            elif row["phase"] == "executing":
                await self._execute_one(row)
            elif row["phase"] == "acceptance":
                self._accept(row)
        except Exception as exc:  # noqa: BLE001 - persist external failures and stop writes at the durable worker seam
            seconds = getattr(exc, "seconds", None)
            transient = seconds is not None or isinstance(
                exc, (OSError, TimeoutError, ConnectionError)
            )
            if transient:
                await self.close()
                self._update(
                    rid,
                    status="retry_wait",
                    next_at=time.time() + max(2, float(seconds or 5)),
                    last_error=f"{type(exc).__name__}: 等待重试",
                )
            else:
                await self.close()
                self._update(
                    rid,
                    status="needs_review",
                    failures=row["failures"] + 1,
                    last_error=str(exc)[:300],
                )
        return True

    async def _inventory(self, row):
        chat, rid = row["chat_id"], row["run_id"]
        second = row["phase"] == "rescanning"
        pass_id = int(second)
        upper = row["upper_id"]
        if not upper and not second:
            upper = await self.io.latest(chat)
            self._update(rid, upper_id=upper)
        messages = await self.io.scan(chat, row["cursor"], upper) if upper else []
        groups = defaultdict(list)
        for m in messages:
            if getattr(m, "action", None):
                continue
            s = snapshot(m)
            if s["reply_to"]:
                with self.c:
                    self.c.execute(
                        "INSERT OR IGNORE INTO media_dedup_replies VALUES(?,?,?,?)",
                        (rid, pass_id, s["reply_to"], m.id),
                    )
            if not s["resource"]:
                continue
            groups[str(m.grouped_id) if m.grouped_id else "m:" + str(m.id)].append(m)
        for ms in groups.values():
            ms = await self.io.complete(chat, ms)
            if not ms:
                raise ValueError("相册读取不完整")
            value = media_value(ms)
            if max(value["ids"]) > upper:
                raise ValueError("相册跨越扫描上界，需重新盘点")
            protection = self.io.protection(ms)
            if any(getattr(getattr(m, "replies", None), "replies", 0) for m in ms):
                protection = protection or "protected:replied_to"
            with self.c:
                self.c.execute(
                    "INSERT OR REPLACE INTO media_dedup_members VALUES(?,?,?,?,?)",
                    (rid, pass_id, value["key"], encode(value), protection),
                )
            self.observe(chat, value)
            self.io.observe(chat, ms)
        count = row["rescan_scanned" if second else "scanned"] + len(messages)
        changes = {
            "rescan_scanned" if second else "scanned": count,
            "cursor": messages[-1].id if messages else row["cursor"],
            "status": "running",
            "last_error": "",
        }
        if len(messages) < 100:
            changes.update(phase="acceptance" if second else "fingerprinting", cursor=0)
        self._update(rid, **changes)

    def _size_buckets(self, row, pass_id):
        sizes = defaultdict(set)
        for value, _ in self._members(row["run_id"], pass_id):
            for snap in value["snapshots"]:
                sizes[value["sizes"].get(str(snap["id"]), 0)].add(snap["resource"])
        return sizes

    def _required_resources(self, row, pass_id):
        buckets = self._size_buckets(row, pass_id)
        samples = {
            (r[0], r[1]): r[2]
            for r in self.c.execute(
                "SELECT resource,size,digest FROM media_dedup_samples WHERE account=? AND algorithm=?",
                (row["account"], POLICY),
            )
        }
        required = set()
        for size, resources in buckets.items():
            if size <= 0 or len(resources) < 2:
                continue
            groups = defaultdict(set)
            for resource in resources:
                groups[samples.get((resource, size), "unknown")].add(resource)
            if "unknown" in groups:
                required.update(resources)
            else:
                for values in groups.values():
                    if len(values) > 1:
                        required.update(values)
        return required

    async def _hash(self, row):
        if (
            row["execution_stage"] == "object"
            or json.loads(row["options"]).get("match_mode") == "approximate"
        ):
            self._update(row["run_id"], phase="planning")
            return
        buckets = self._size_buckets(row, 0)
        if hasattr(self.io, "sample"):
            for value, _ in self._members(row["run_id"], 0):
                for snap in value["snapshots"]:
                    size = value["sizes"].get(str(snap["id"]), 0)
                    if size <= 0 or len(buckets[size]) < 2:
                        continue
                    exists = self.c.execute(
                        "SELECT 1 FROM media_dedup_samples WHERE account=? AND resource=? AND size=? AND algorithm=?",
                        (row["account"], snap["resource"], size, POLICY),
                    ).fetchone()
                    if exists:
                        continue
                    messages = await self.io.read(row["chat_id"], [snap["id"]])
                    if (
                        len(messages) != 1
                        or snapshot(messages[0]) != snap
                        or file_size(messages[0]) != size
                    ):
                        raise ValueError("采样前媒体变化，保留原文")
                    digest = await self.io.sample(messages[0])
                    with self.c:
                        self.c.execute(
                            "INSERT OR REPLACE INTO media_dedup_samples VALUES(?,?,?,?,?)",
                            (row["account"], snap["resource"], size, POLICY, digest),
                        )
                    return
        required = self._required_resources(row, 0)
        fps = self._fingerprints(row, 0)
        rid, chat = row["run_id"], row["chat_id"]
        for value, _ in self._members(rid, 0):
            for s in value["snapshots"]:
                size = value["sizes"].get(str(s["id"]), 0)
                key = (s["resource"], size)
                if size > 0 and s["resource"] not in required:
                    continue
                if key in fps:
                    continue
                if size <= 0:
                    raise ValueError("媒体大小未知，不能确认完整内容指纹")
                streamkey = (rid, *key)
                if streamkey not in self._streams:
                    ms = await self.io.read(chat, [s["id"]])
                    if len(ms) != 1 or snapshot(ms[0]) != s or file_size(ms[0]) != size:
                        raise ValueError("媒体在扫描后变化或消失，请重新盘点")
                    self._streams[streamkey] = {
                        "stream": self.io.stream(ms[0]).__aiter__(),
                        "hash": hashlib.sha256(),
                        "bytes": 0,
                    }
                state = self._streams[streamkey]
                try:
                    for _ in range(8):
                        chunk = await anext(state["stream"])
                        state["hash"].update(chunk)
                        state["bytes"] += len(chunk)
                        if state["bytes"] > size:
                            raise ValueError("下载长度超过预期，指纹失效")
                except StopAsyncIteration:
                    if state["bytes"] != size:
                        raise ValueError("下载被截断，完整指纹未生成")
                    with self.c:
                        self.c.execute(
                            "INSERT OR REPLACE INTO media_fingerprints VALUES(?,?,?,?,?,?,?,?)",
                            (
                                row["account"],
                                *key,
                                POLICY,
                                state["hash"].hexdigest(),
                                size,
                                "complete",
                                time.time(),
                            ),
                        )
                    self._streams.pop(streamkey)
                else:
                    with self.c:
                        self.c.execute(
                            "INSERT OR REPLACE INTO media_fingerprints VALUES(?,?,?,?,?,?,?,?)",
                            (
                                row["account"],
                                *key,
                                POLICY,
                                "",
                                state["bytes"],
                                "partial",
                                time.time(),
                            ),
                        )
                self._update(rid, status="running", last_error="")
                return
        self._update(rid, phase="planning", status="running")

    def _groups(self, row, pass_id):
        fps = self._fingerprints(row, pass_id)
        required = self._required_resources(row, pass_id)
        groups = defaultdict(list)
        asset_contexts = defaultdict(set)
        body_assets = defaultdict(set)
        unknown = 0
        protected = 0
        unparsed = 0
        refs = {
            r[0]
            for r in self.c.execute(
                "SELECT target FROM media_dedup_replies WHERE run_id=? AND pass=?",
                (row["run_id"], pass_id),
            )
        }
        for value, protection in self._members(row["run_id"], pass_id):
            if any(mid in refs for mid in value["ids"]):
                protection = protection or "protected:replied_to"
            identity = []
            metadata = []
            try:
                for s in value["snapshots"]:
                    digest = fps.get(
                        (s["resource"], value["sizes"].get(str(s["id"]), 0))
                    )
                    if row["execution_stage"] == "object" or (
                        not digest
                        and value["sizes"].get(str(s["id"]), 0) > 0
                        and s["resource"] not in required
                    ):
                        digest = "telegram-object:" + s["resource"]
                    if (
                        row["execution_stage"] == "content"
                        and json.loads(row["options"]).get("match_mode")
                        == "approximate"
                    ):
                        features = value.get("features", {}).get(str(s["id"]))
                        digest = (
                            "metadata-approximate:" + encode(features)
                            if features and value["sizes"].get(str(s["id"]), 0) > 0
                            else "telegram-object:" + s["resource"]
                        )
                    if not digest:
                        raise ValueError("unknown fingerprint")
                    identity.append([digest, value["sizes"][str(s["id"])]])
            except ValueError:
                unknown += 1
                continue
            try:
                for s in value["snapshots"]:
                    body, entities, _tags = caption_metadata(s)
                    metadata.append(
                        [
                            body,
                            entities,
                            s["kind"],
                            s["spoiler"],
                            s["topic"],
                            s["reply_to"],
                            s["reply_context"],
                        ]
                    )
            except ValueError:
                unparsed += 1
                protection = protection or "metadata:unparsed"
                metadata = [["unparsed", value["key"]]]
            asset = encode(["album" if len(identity) > 1 else "single", identity])
            context = encode(metadata)
            asset_contexts[asset].add(context)
            body_assets[context].add(asset)
            if protection:
                protected += 1
            groups[(asset, context)].append((value, protection))
        return groups, {
            "unknown_fingerprints_or_metadata": unknown + unparsed,
            "unhashed_resources": unknown,
            "protected_units": protected,
            "metadata_conflicts": sum(len(v) - 1 for v in asset_contexts.values()),
            "similar_candidates": sum(len(v) - 1 for v in body_assets.values()),
        }

    def _action(self, rid, value, operation, state, target, expected, reason):
        self.c.execute(
            "INSERT OR IGNORE INTO media_dedup_actions(run_id,source_key,operation,state,source,target,expected,reason,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                rid,
                value["key"],
                operation,
                state,
                encode(value),
                encode(target),
                encode(expected),
                reason,
                time.time(),
            ),
        )

    def _plan(self, row):
        rid = row["run_id"]
        groups, counts = self._groups(row, 0)
        options = json.loads(row["options"])
        if counts["unhashed_resources"]:
            raise ValueError("存在未知指纹或不可安全解析的说明格式，未执行任何删除")
        with self.c:
            for members in groups.values():
                safe = []
                for value, reason in members:
                    if reason:
                        self._action(rid, value, "keep", "done", value, value, reason)
                    else:
                        safe.append(value)
                if not safe:
                    continue
                safe.sort(key=lambda v: (v["date"], v["ids"][0]))
                merged = [[] for _ in safe[0]["snapshots"]]
                for value in safe:
                    desired = (
                        self.io.tags(row["chat_id"], value, None)
                        if options["rebuild_tags"]
                        else None
                    )
                    for i, s in enumerate(value["snapshots"]):
                        tags = (
                            desired[i]
                            if desired is not None
                            else caption_metadata(s)[2]
                        )
                        for tag in tags:
                            if tag not in merged[i]:
                                merged[i].append(tag)
                keeper = next(
                    (
                        v
                        for v in safe
                        if all(
                            set(caption_metadata(s)[2]) == set(merged[i])
                            for i, s in enumerate(v["snapshots"])
                        )
                    ),
                    safe[0],
                )
                expected = deepcopy(keeper)
                for i, s in enumerate(keeper["snapshots"]):
                    if set(caption_metadata(s)[2]) != set(merged[i]):
                        expected["snapshots"][i] = merged_snapshot(s, merged[i])
                edit = expected["snapshots"] != keeper["snapshots"]
                self._action(
                    rid,
                    keeper,
                    "edit" if edit else "keep",
                    "pending" if edit else "done",
                    keeper,
                    expected,
                    "合并末尾标签" if edit else "保留完整副本",
                )
                for value in safe:
                    if value["key"] != keeper["key"]:
                        self._action(
                            rid,
                            value,
                            "delete",
                            "pending",
                            keeper,
                            expected,
                            (
                                "同Telegram对象，正文/格式/回复上下文一致；保留合并标签"
                                if row["execution_stage"] == "object"
                                else (
                                    "元数据近似匹配（非内容指纹）：大小、时长/尺寸相同；正文/格式/回复上下文一致"
                                    if options.get("match_mode") == "approximate"
                                    else "完整SHA-256一致，正文/格式/回复上下文一致；保留合并标签"
                                )
                            ),
                        )
        self._update(
            rid,
            acceptance=encode(counts),
            phase="executing" if row["apply_requested"] else "preview",
            status="running" if row["apply_requested"] else "preview_ready",
        )

    async def _current(self, chat, value):
        ms = await self.io.read(chat, value["ids"])
        if len(ms) != len(value["ids"]):
            return ms, None
        complete = await self.io.complete(chat, ms)
        if [m.id for m in complete] != value["ids"]:
            raise ValueError("相册完整性发生变化")
        return ms, media_value(ms)

    def _matches(self, actual, expected):
        return bool(
            actual
            and actual["snapshots"] == expected["snapshots"]
            and actual["sizes"] == expected["sizes"]
            and (
                "features" not in expected
                or actual.get("features") == expected["features"]
            )
        )

    def _action_update(self, aid, state, verified=0, reason=None):
        with self.c:
            self.c.execute(
                "UPDATE media_dedup_actions SET state=?,verified=?,updated_at=?"
                + (",reason=?" if reason else "")
                + " WHERE action_id=?",
                (state, verified, time.time(), reason, aid)
                if reason
                else (state, verified, time.time(), aid),
            )

    def _write_guard(self, row):
        live = self._run(row["run_id"])
        if (
            live["status"] not in {"running", "pending", "retry_wait"}
            or not live["apply_requested"]
            or not self.io.writable(row["chat_id"])
        ):
            raise PermissionError("写入前群开关、观察模式或任务授权已变化")

    async def _execute_one(self, row):
        rid, chat = row["run_id"], row["chat_id"]
        a = self.c.execute(
            "SELECT * FROM media_dedup_actions WHERE run_id=? AND state NOT IN ('done','review') ORDER BY CASE WHEN state='verifying' THEN 0 WHEN operation='edit' THEN 1 ELSE 2 END,action_id LIMIT 1",
            (rid,),
        ).fetchone()
        if not a:
            self._update(rid, phase="rescanning", cursor=0, status="running")
            return
        action = dict(a)
        source = json.loads(action["source"])
        expected = json.loads(action["expected"])
        target = json.loads(action["target"])
        aid = action["action_id"]
        # Verification is always allowed even when the write switch changes.
        if action["state"] == "verifying":
            await self._verify(row, action, source, expected)
            return
        if not self.io.writable(chat):
            if action["state"] == "delete_intent":
                ms, _ = await self._current(chat, source)
                if not ms:
                    await self._verify(row, action, source, expected)
            return
        self._write_guard(row)
        ms, current = await self._current(chat, source)
        if not ms and action["operation"] == "delete":
            await self._verify(
                row, action, source, expected, external=action["state"] == "pending"
            )
            return
        if action["operation"] == "edit" and self._matches(current, expected):
            self._action_update(aid, "done", 1)
            return
        partial_edit = bool(
            action["operation"] == "edit"
            and current
            and current["sizes"] == source["sizes"]
            and len(current["snapshots"]) == len(source["snapshots"])
            and all(
                actual == before or actual == after
                for actual, before, after in zip(
                    current["snapshots"], source["snapshots"], expected["snapshots"]
                )
            )
        )
        if not self._matches(current, source) and not partial_edit:
            raise ValueError("源消息在预演后变化，停止旧计划")
        if self.io.protection(ms):
            raise ValueError("源消息已受保护，停止旧计划")
        if action["operation"] == "edit":
            for m, s in zip(ms, expected["snapshots"]):
                if snapshot(m) == s:
                    continue
                self._write_guard(row)
                await self.io.reserve(chat, 1)
                self._write_guard(row)
                self._action_update(aid, "editing")
                try:
                    await self.io.edit(chat, m.id, s["text"], s["entities"])
                except Exception as exc:
                    if not isinstance(exc, PermissionError) and type(
                        exc
                    ).__name__ not in {
                        "MessageAuthorRequiredError",
                        "ChatAdminRequiredError",
                        "MessageEditTimeExpiredError",
                    }:
                        raise
                    self._action_update(
                        aid, "review", reason="保留项无法编辑，保全该组所有来源"
                    )
                    with self.c:
                        self.c.execute(
                            "UPDATE media_dedup_actions SET state='review',reason='保留项无法编辑，保全来源' WHERE run_id=? AND target=? AND operation='delete' AND state='pending'",
                            (rid, action["target"]),
                        )
                    return
            kept, actual = await self._current(chat, expected)
            if not self._matches(actual, expected):
                raise ValueError("标签编辑后内容核验不通过")
            self.io.observe(chat, kept)
            self._action_update(aid, "done", 1)
            return
        kept, actual = await self._current(chat, target)
        if not self._matches(actual, expected):
            raise ValueError("保留副本与合并目标不一致，禁止删除")
        if any(getattr(getattr(m, "replies", None), "replies", 0) for m in ms):
            raise ValueError("源媒体新增回复，禁止删除")
        options = json.loads(row["options"])
        done = self.c.execute(
            "SELECT count(*) FROM media_dedup_actions WHERE run_id=? AND operation='delete' AND state='done'",
            (rid,),
        ).fetchone()[0]
        if options["write_limit"] and done >= options["write_limit"]:
            self._update(
                rid,
                status="canary_paused",
                last_error="小批核验完成；确认后继续剩余计划",
            )
            return
        await self.io.reserve(chat, len(source["ids"]))
        self._write_guard(row)
        if self.c.execute(
            "SELECT 1 FROM media_dedup_replies WHERE run_id=? AND target IN ("
            + ",".join("?" for _ in source["ids"])
            + ") LIMIT 1",
            (rid, *source["ids"]),
        ).fetchone():
            raise ValueError("源媒体出现入站回复，保留原消息并停止旧计划")
        # A durable intent precedes the irreversible call; response loss is safe.
        self._action_update(aid, "delete_intent")
        await self.io.delete(chat, source["ids"])
        self._action_update(aid, "verifying")
        await self._verify(row, action, source, expected)

    async def _verify(self, row, action, source, expected, external=False):
        ms, _ = await self._current(row["chat_id"], source)
        if ms:
            raise OSError("删除结果尚未确认，稍后重试")
        kept, value = await self._current(row["chat_id"], expected)
        if not self._matches(value, expected):
            raise ValueError("删除后保留副本缺失或内容变化；暂停后续删除")
        self.io.observe(row["chat_id"], kept)
        if external:
            with self.c:
                self.c.execute(
                    "UPDATE media_dedup_actions SET operation='external' WHERE action_id=?",
                    (action["action_id"],),
                )
        self._action_update(action["action_id"], "done", 1)
        # Retire the old index entry without replaying any legacy action.
        with self.c:
            self.c.execute(
                "UPDATE source_cleanup_items SET alive=0 WHERE account_id=? AND chat_id=? AND source_key=?",
                (row["account"], row["chat_id"], source["key"]),
            )
        for mid in source["ids"]:
            self.db.record_message_tags(
                account_id=row["account"],
                chat_id=row["chat_id"],
                message_id=mid,
                tags=[],
            )

    def _accept(self, row):
        groups, counts = self._groups(row, 1)
        remaining = sum(
            max(0, sum(not protected for _, protected in members) - 1)
            for members in groups.values()
        )
        pending = self.c.execute(
            "SELECT count(*) FROM media_dedup_actions WHERE run_id=? AND (state<>'done' OR (operation='delete' AND verified<>1))",
            (row["run_id"],),
        ).fetchone()[0]
        counts.update(
            remaining_duplicates=remaining,
            unresolved_actions=pending,
            coverage_upper=row["upper_id"],
        )
        survivor_changed = False
        live = {v["key"]: v for v, _ in self._members(row["run_id"], 1)}
        for action in self.c.execute(
            "SELECT expected FROM media_dedup_actions WHERE run_id=? AND source_key NOT LIKE '%:object-pass' AND state='done'",
            (row["run_id"],),
        ):
            expected = json.loads(action[0])
            if not self._matches(live.get(expected["key"]), expected):
                counts["unknown_fingerprints_or_metadata"] += 1
                survivor_changed = True
                break
        if (
            row["execution_stage"] == "object"
            and pending
            == self.c.execute(
                "SELECT count(*) FROM media_dedup_actions WHERE run_id=? AND state='review'",
                (row["run_id"],),
            ).fetchone()[0]
            and not survivor_changed
        ):
            with self.c:
                self.c.execute(
                    "UPDATE media_dedup_actions SET source_key=source_key||':object-pass' WHERE run_id=?",
                    (row["run_id"],),
                )
                self.c.execute(
                    "DELETE FROM media_dedup_members WHERE run_id=? AND pass=0",
                    (row["run_id"],),
                )
                self.c.execute(
                    "UPDATE media_dedup_members SET pass=0 WHERE run_id=? AND pass=1",
                    (row["run_id"],),
                )
                self.c.execute(
                    "DELETE FROM media_dedup_replies WHERE run_id=? AND pass=0",
                    (row["run_id"],),
                )
                self.c.execute(
                    "UPDATE media_dedup_replies SET pass=0 WHERE run_id=? AND pass=1",
                    (row["run_id"],),
                )
            self._update(
                row["run_id"],
                execution_stage="content",
                phase="fingerprinting",
                status="running",
                cursor=0,
                acceptance=encode(counts),
            )
            return
        status = "accepted"
        if (
            pending
            or remaining
            or counts["unknown_fingerprints_or_metadata"]
            or counts["similar_candidates"]
        ):
            status = "needs_review"
        elif counts["protected_units"] or counts["metadata_conflicts"]:
            status = "accepted_with_exceptions"
        self._update(
            row["run_id"], phase=status, status=status, acceptance=encode(counts)
        )
        if status in {"accepted", "accepted_with_exceptions"}:
            with self.c:
                for value, _ in self._members(row["run_id"], 1):
                    self.c.execute(
                        "UPDATE media_dedup_observed SET dirty=0 WHERE account=? AND chat_id=? AND source_key=? AND payload=?",
                        (
                            row["account"],
                            row["chat_id"],
                            value["key"],
                            encode(value["snapshots"]),
                        ),
                    )
                # Removed sources must not trigger a perpetual incremental loop.
                for r in self.c.execute(
                    "SELECT source_key FROM media_dedup_actions WHERE run_id=? AND operation IN ('delete','external') AND state='done'",
                    (row["run_id"],),
                ).fetchall():
                    self.c.execute(
                        "DELETE FROM media_dedup_observed WHERE account=? AND chat_id=? AND source_key=?",
                        (row["account"], row["chat_id"], r[0]),
                    )

    async def _watch(self):
        for r in self.c.execute(
            "SELECT * FROM media_dedup_runs WHERE account=? AND status IN ('accepted','accepted_with_exceptions') ORDER BY created_at DESC",
            (self.io.account,),
        ).fetchall():
            row = dict(r)
            options = json.loads(row["options"])
            chat = row["chat_id"]
            if not options["watch"] or not self.io.writable(chat):
                continue
            newer = self.c.execute(
                "SELECT 1 FROM media_dedup_runs WHERE account=? AND chat_id=? AND created_at>? LIMIT 1",
                (self.io.account, chat, row["created_at"]),
            ).fetchone()
            dirty = self.c.execute(
                "SELECT 1 FROM media_dedup_observed WHERE account=? AND chat_id=? AND dirty=1 AND updated_at<? LIMIT 1",
                (self.io.account, chat, time.time() - 120),
            ).fetchone()
            if dirty and not newer:
                try:
                    rid = self.preview(chat, options)
                    self.execute(rid)
                except ValueError:
                    continue
                return
