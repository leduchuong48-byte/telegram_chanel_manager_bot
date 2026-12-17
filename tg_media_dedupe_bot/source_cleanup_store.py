"""Durable, account-scoped cleanup ledger. All calls stay on its owning loop."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any

from tg_media_dedupe_bot.db import Database

TERMINAL = {"done", "source_gone", "blocked", "review", "cancelled"}


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def snapshot(message: Any) -> dict[str, Any]:
    photo = getattr(message, "photo", None)
    document = getattr(message, "document", None)
    resource = (
        f"photo:{photo.id}" if photo else f"document:{document.id}" if document else ""
    )
    mime = getattr(document, "mime_type", "") or ""
    kind = (
        "photo"
        if photo
        else "video"
        if mime.startswith("video/")
        else "audio"
        if mime.startswith("audio/")
        else "document"
        if document
        else "text"
    )
    date = getattr(message, "date", None)
    reply = getattr(message, "reply_to", None)
    topic = getattr(reply, "reply_to_top_id", None) or (
        getattr(reply, "reply_to_msg_id", 0)
        if getattr(reply, "forum_topic", False)
        else 0
    )
    return {
        "id": int(message.id),
        "resource": resource,
        "kind": kind,
        "text": getattr(message, "message", "") or "",
        "date": int(date.timestamp()) if date else 0,
        "forwarded": bool(getattr(message, "fwd_from", None)),
        "protected": bool(getattr(message, "noforwards", False)),
        "pinned": bool(getattr(message, "pinned", False)),
        "grouped_id": str(getattr(message, "grouped_id", "") or ""),
        "topic": int(topic or 0),
        "entities": [e.to_dict() for e in (getattr(message, "entities", None) or [])],
        "spoiler": bool(getattr(getattr(message, "media", None), "spoiler", False)),
        "reply_to": int(getattr(reply, "reply_to_msg_id", 0) or 0),
        "reply_context": reply.to_dict() if reply else None,
    }


def unit(messages: list[Any]) -> dict[str, Any]:
    values = [snapshot(m) for m in sorted(messages, key=lambda m: int(m.id))]
    group = values[0]["grouped_id"]
    key = f"album:{group}" if group else f"message:{values[0]['id']}"
    resources = [v["resource"] for v in values]
    signature = (
        hashlib.sha256(
            encode(
                ["album" if group and len(values) > 1 else "single", resources]
            ).encode()
        ).hexdigest()
        if all(resources)
        else ""
    )
    return {
        "key": key,
        "ids": [v["id"] for v in values],
        "snapshots": values,
        "signature": signature,
        "forwarded": any(v["forwarded"] for v in values),
        "date": min(v["date"] for v in values),
        "album": bool(group),
    }


def same_content(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """A media match alone cannot justify discarding a caption or its context."""
    fields = ("resource", "text", "entities", "spoiler", "topic", "reply_to", "reply_context")
    if any(field not in s for value in (left, right) for s in value['snapshots'] for field in fields):
        return False  # Unknown legacy context is never equivalent to an empty value.
    return left["signature"] == right["signature"] and [
        [s[field] for field in fields] for s in left["snapshots"]
    ] == [[s[field] for field in fields] for s in right["snapshots"]]


class CleanupStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.c = db._conn
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS source_cleanup_items(
          account_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, source_key TEXT NOT NULL,
          signature TEXT NOT NULL, forwarded INTEGER NOT NULL, message_date INTEGER NOT NULL,
          payload TEXT NOT NULL, alive INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(account_id,chat_id,source_key));
        CREATE INDEX IF NOT EXISTS idx_source_cleanup_signature
          ON source_cleanup_items(account_id,chat_id,signature,alive,forwarded,message_date);
        CREATE TABLE IF NOT EXISTS source_cleanup_actions(
          action_id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
          chat_id INTEGER NOT NULL, source_key TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '',
          payload TEXT NOT NULL, random_ids TEXT NOT NULL, target_ids TEXT NOT NULL DEFAULT '[]',
          state TEXT NOT NULL DEFAULT 'pending', resume_state TEXT NOT NULL DEFAULT 'pending',
          operation TEXT NOT NULL DEFAULT 'copy', canonical_key TEXT NOT NULL DEFAULT '',
          priority INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
          next_run_at REAL NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
          created_at REAL NOT NULL, updated_at REAL NOT NULL,
          UNIQUE(account_id,chat_id,source_key));
        CREATE INDEX IF NOT EXISTS idx_source_cleanup_due
          ON source_cleanup_actions(state,next_run_at,priority,action_id);
        CREATE TABLE IF NOT EXISTS source_cleanup_mappings(
          account_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, source_id INTEGER NOT NULL,
          target_id INTEGER NOT NULL, random_id INTEGER NOT NULL, action_id INTEGER NOT NULL,
          PRIMARY KEY(account_id,chat_id,source_id), UNIQUE(account_id,random_id));
        CREATE TABLE IF NOT EXISTS source_cleanup_chats(
          account_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, capability TEXT NOT NULL DEFAULT 'unknown',
          detail TEXT NOT NULL DEFAULT '', scanned_to INTEGER NOT NULL DEFAULT 0,
          inventory_complete INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
          PRIMARY KEY(account_id,chat_id));
        CREATE TABLE IF NOT EXISTS source_cleanup_schedule(
          scope TEXT PRIMARY KEY, next_at REAL NOT NULL);
        """)
        if "note" not in {
            r[1] for r in self.c.execute("PRAGMA table_info(source_cleanup_actions)")
        }:
            self.c.execute(
                "ALTER TABLE source_cleanup_actions ADD COLUMN note TEXT NOT NULL DEFAULT ''"
            )
        if 'expected_payload' not in {r[1] for r in self.c.execute('PRAGMA table_info(source_cleanup_actions)')}:
            self.c.execute("ALTER TABLE source_cleanup_actions ADD COLUMN expected_payload TEXT NOT NULL DEFAULT ''")
        self.c.commit()
        self.c.executescript('''
        CREATE TABLE IF NOT EXISTS source_cleanup_previews(
          job_id TEXT NOT NULL,source_key TEXT NOT NULL,chat_id INTEGER NOT NULL,
          result TEXT NOT NULL,payload TEXT NOT NULL,created_at REAL NOT NULL,
          PRIMARY KEY(job_id,source_key));
        CREATE TABLE IF NOT EXISTS source_cleanup_verifications(
          action_id INTEGER PRIMARY KEY,ok INTEGER NOT NULL,payload TEXT NOT NULL,verified_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS source_cleanup_observations(
          account_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,source_key TEXT NOT NULL,
          outcome TEXT NOT NULL,rule_version TEXT NOT NULL,updated_at REAL NOT NULL,
          PRIMARY KEY(account_id,chat_id,source_key));
        CREATE TABLE IF NOT EXISTS source_cleanup_inventory_seen(
          job_id TEXT NOT NULL,source_key TEXT NOT NULL,PRIMARY KEY(job_id,source_key));
        ''')
        marker = "migration:source_cleanup_singleton_v1"
        if not self.next_at(marker):
            # A surviving one-member album is sent by Telegram as a single
            # message. Normalize signatures without changing send identities,
            # snapshots, source IDs or already recovered target IDs.
            with self.c:
                for table in ("source_cleanup_items", "source_cleanup_actions"):
                    rows = self.c.execute(
                        f"SELECT rowid AS rid,payload FROM {table} WHERE "
                        "json_array_length(payload,'$.ids')=1 AND json_extract(payload,'$.album')=1"
                    ).fetchall()
                    for row in rows:
                        value = json.loads(row["payload"])
                        resources = [s["resource"] for s in value["snapshots"]]
                        value["signature"] = (
                            hashlib.sha256(
                                encode(["single", resources]).encode()
                            ).hexdigest()
                            if all(resources)
                            else ""
                        )
                        if table == "source_cleanup_items":
                            self.c.execute(
                                f"UPDATE {table} SET payload=?,signature=? WHERE rowid=?",
                                (encode(value), value["signature"], row["rid"]),
                            )
                        else:
                            self.c.execute(
                                f"UPDATE {table} SET payload=? WHERE rowid=?",
                                (encode(value), row["rid"]),
                            )
                self.c.execute(
                    "INSERT INTO source_cleanup_schedule VALUES(?,1)", (marker,)
                )

    def chat(self, account: int, chat: int, **fields: Any) -> dict[str, Any]:
        with self.c:
            self.c.execute(
                "INSERT OR IGNORE INTO source_cleanup_chats(account_id,chat_id,updated_at) VALUES(?,?,?)",
                (account, chat, time.time()),
            )
            if fields:
                allowed = {"capability", "detail", "scanned_to", "inventory_complete"}
                if not set(fields) <= allowed:
                    raise ValueError("unknown chat field")
                self.c.execute(
                    "UPDATE source_cleanup_chats SET "
                    + ",".join(f"{k}=?" for k in fields)
                    + ",updated_at=? WHERE account_id=? AND chat_id=?",
                    (*fields.values(), time.time(), account, chat),
                )
        return dict(
            self.c.execute(
                "SELECT * FROM source_cleanup_chats WHERE account_id=? AND chat_id=?",
                (account, chat),
            ).fetchone()
        )

    def observe(self, account: int, chat: int, value: dict[str, Any]) -> None:
        with self.c:
            self.c.execute(
                """INSERT INTO source_cleanup_items VALUES(?,?,?,?,?,?,?,1)
              ON CONFLICT(account_id,chat_id,source_key) DO UPDATE SET
              signature=excluded.signature,forwarded=excluded.forwarded,message_date=excluded.message_date,payload=excluded.payload,alive=1""",
                (
                    account,
                    chat,
                    value["key"],
                    value["signature"],
                    int(value["forwarded"]),
                    value["date"],
                    encode(value),
                ),
            )

    def enqueue(
        self,
        account: int,
        chat: int,
        value: dict[str, Any],
        *,
        priority: int = 10,
        job_id: str = "",
        replan_keep: bool = False,
    ) -> int:
        self.observe(account, chat, value)
        now = time.time()
        with self.c:
            self.c.execute(
                """INSERT OR IGNORE INTO source_cleanup_actions
              (account_id,chat_id,source_key,job_id,payload,random_ids,priority,created_at,updated_at)
              VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    account,
                    chat,
                    value["key"],
                    job_id,
                    encode(value),
                    encode([secrets.randbits(63) or 1 for _ in value["ids"]]),
                    priority,
                    now,
                    now,
                ),
            )
        existing = self.c.execute(
            "SELECT * FROM source_cleanup_actions WHERE account_id=? AND chat_id=? AND source_key=?",
            (account, chat, value["key"]),
        ).fetchone()
        previous = json.loads(existing['payload'])
        if existing['state'] in TERMINAL and existing['operation'] == 'keep' and (
            replan_keep or previous['snapshots'] != value['snapshots']
        ):
            with self.c:
                self.c.execute("UPDATE source_cleanup_actions SET state='pending',resume_state='pending',payload=?,job_id=?,next_run_at=0,attempts=0,last_error='',expected_payload='',updated_at=? WHERE action_id=?",
                               (encode(value), job_id, now, existing['action_id']))
            existing = self.c.execute('SELECT * FROM source_cleanup_actions WHERE action_id=?', (existing['action_id'],)).fetchone()
        elif replan_keep and existing['state'] in {'review', 'cancelled', 'blocked'} and existing['resume_state'] == 'pending' and not any(self.recovered_targets(existing['action_id'])):
            # No Telegram copy was sent or deleted at this stage. Re-observation may
            # safely replan; stable random IDs are retained rather than regenerated.
            with self.c:
                self.c.execute("UPDATE source_cleanup_actions SET state='pending',resume_state='pending',operation='copy',payload=?,job_id=?,next_run_at=0,attempts=0,last_error='',expected_payload='',updated_at=? WHERE action_id=?",
                               (encode(value), job_id, now, existing['action_id']))
            existing = self.c.execute('SELECT * FROM source_cleanup_actions WHERE action_id=?', (existing['action_id'],)).fetchone()
        if existing["state"] == "pending":
            old = json.loads(existing["payload"])
            if set(old["ids"]) <= set(value["ids"]):
                identity = dict(zip(old["ids"], json.loads(existing["random_ids"])))
                randoms = [
                    identity.get(mid) or secrets.randbits(63) or 1
                    for mid in value["ids"]
                ]
                with self.c:
                    self.c.execute(
                        "UPDATE source_cleanup_actions SET payload=?,random_ids=? WHERE action_id=?",
                        (encode(value), encode(randoms), existing["action_id"]),
                    )
                    if job_id:
                        self.c.execute('UPDATE source_cleanup_actions SET job_id=? WHERE action_id=?', (job_id, existing['action_id']))
        return int(
            self.c.execute(
                "SELECT action_id FROM source_cleanup_actions WHERE account_id=? AND chat_id=? AND source_key=?",
                (account, chat, value["key"]),
            ).fetchone()[0]
        )

    def get(self, action: int) -> dict[str, Any]:
        return dict(
            self.c.execute(
                "SELECT * FROM source_cleanup_actions WHERE action_id=?", (action,)
            ).fetchone()
        )

    def preview(self, job: str, chat: int, value: dict[str, Any], result: str, **details: Any) -> None:
        with self.c:
            self.c.execute('INSERT OR REPLACE INTO source_cleanup_previews VALUES(?,?,?,?,?,?)',
                           (job, value['key'], chat, result, encode({'source_ids': value['ids'], **details}), time.time()))

    def observation(self, account: int, chat: int, value: dict[str, Any], outcome: str, rule_version: str = '') -> None:
        self.observe(account, chat, value)
        with self.c:
            self.c.execute('INSERT OR REPLACE INTO source_cleanup_observations VALUES(?,?,?,?,?,?)',
                           (account, chat, value['key'], outcome, rule_version, time.time()))

    def update(self, action: int, **fields: Any) -> None:
        allowed = {
            "state",
            "resume_state",
            "operation",
            "canonical_key",
            "target_ids",
            "next_run_at",
            "attempts",
            "last_error",
            "note",
            "expected_payload",
        }
        if not fields or not set(fields) <= allowed:
            raise ValueError("invalid action update")
        with self.c:
            self.c.execute(
                "UPDATE source_cleanup_actions SET "
                + ",".join(f"{k}=?" for k in fields)
                + ",updated_at=? WHERE action_id=?",
                (*fields.values(), time.time(), action),
            )

    def due(self, account: int, *, job_ids: list[str] | None = None) -> dict[str, Any] | None:
        if job_ids is not None and not job_ids:
            return None
        batch_filter = "" if job_ids is None else " AND a.job_id IN (" + ",".join("?" for _ in job_ids) + ")"
        row = self.c.execute(
            """SELECT a.* FROM source_cleanup_actions a
          JOIN source_cleanup_chats c ON c.account_id=a.account_id AND c.chat_id=a.chat_id
          WHERE a.account_id=? AND c.capability='ready'
          AND a.state IN ('pending','copying','copied','delete_pending','retry_wait') AND a.next_run_at<=?
          """ + batch_filter + " ORDER BY a.priority DESC,a.action_id LIMIT 1",
            (account, time.time(), *(job_ids or [])),
        ).fetchone()
        return dict(row) if row else None

    def canonical(
        self,
        account: int,
        chat: int,
        signature: str,
        *,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not signature:
            return None
        rows = self.c.execute(
            """SELECT payload FROM source_cleanup_items WHERE account_id=? AND chat_id=?
          AND signature=? AND alive=1 ORDER BY forwarded ASC,message_date ASC,CAST(json_extract(payload,'$.ids[0]') AS INTEGER) ASC""",
            (account, chat, signature),
        )
        for row in rows:
            candidate = json.loads(row[0])
            if content is None or same_content(content, candidate):
                return candidate
        return None

    def retire(self, account: int, chat: int, key: str) -> None:
        with self.c:
            self.c.execute(
                "UPDATE source_cleanup_items SET alive=0 WHERE account_id=? AND chat_id=? AND source_key=?",
                (account, chat, key),
            )

    def copied(self, action: int, targets: list[int]) -> None:
        row = self.get(action)
        value = json.loads(row["payload"])
        randoms = json.loads(row["random_ids"])
        if len(targets) != len(value["ids"]) or any(i <= 0 for i in targets):
            raise ValueError("incomplete copy mapping")
        with self.c:
            for source, target, random in zip(value["ids"], targets, randoms):
                self.c.execute(
                    "INSERT OR REPLACE INTO source_cleanup_mappings VALUES(?,?,?,?,?,?)",
                    (row["account_id"], row["chat_id"], source, target, random, action),
                )
            self.c.execute(
                "UPDATE source_cleanup_actions SET target_ids=?,state='copied',updated_at=? WHERE action_id=?",
                (encode(targets), time.time(), action),
            )

    def is_output(self, account: int, chat: int, ids: list[int]) -> bool:
        if not ids:
            return False
        n = self.c.execute(
            "SELECT count(*) FROM source_cleanup_mappings WHERE account_id=? AND chat_id=? AND target_id IN ("
            + ",".join("?" for _ in ids)
            + ")",
            (account, chat, *ids),
        ).fetchone()[0]
        return n == len(ids)

    def record_random_mapping(self, account: int, random: int, target: int) -> None:
        rows = self.c.execute(
            "SELECT * FROM source_cleanup_actions WHERE account_id=? AND state IN ('copying','retry_wait')",
            (account,),
        ).fetchall()
        for r in rows:
            randoms = json.loads(r["random_ids"])
            if random not in randoms:
                continue
            source = json.loads(r["payload"])["ids"][randoms.index(random)]
            with self.c:
                self.c.execute(
                    "INSERT OR IGNORE INTO source_cleanup_mappings VALUES(?,?,?,?,?,?)",
                    (account, r["chat_id"], source, target, random, r["action_id"]),
                )
            return

    def recovered_targets(self, action: int) -> list[int]:
        row = self.get(action)
        randoms = json.loads(row["random_ids"])
        ids = {
            int(r["random_id"]): int(r["target_id"])
            for r in self.c.execute(
                "SELECT * FROM source_cleanup_mappings WHERE action_id=?", (action,)
            )
        }
        return [ids.get(r, 0) for r in randoms]

    def next_at(self, scope: str) -> float:
        row = self.c.execute(
            "SELECT next_at FROM source_cleanup_schedule WHERE scope=?", (scope,)
        ).fetchone()
        return float(row[0]) if row else 0.0

    def defer_scope(self, scope: str, until: float) -> None:
        with self.c:
            self.c.execute(
                "INSERT INTO source_cleanup_schedule VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET next_at=max(next_at,excluded.next_at)",
                (scope, until),
            )

    def report(self, account: int) -> dict[str, Any]:
        counts = {
            r[0]: r[1]
            for r in self.c.execute(
                "SELECT state,count(*) FROM source_cleanup_actions WHERE account_id=? GROUP BY state",
                (account,),
            )
        }
        chats = [
            dict(r)
            for r in self.c.execute(
                "SELECT * FROM source_cleanup_chats WHERE account_id=?", (account,)
            )
        ]
        for chat in chats:
            stats = self.c.execute(
                "SELECT count(*),COALESCE(sum(forwarded),0) FROM source_cleanup_items WHERE account_id=? AND chat_id=? AND alive=1",
                (account, chat["chat_id"]),
            ).fetchone()
            chat["total_units"], chat["forwarded_units"] = stats
            chat["duplicate_units"] = self.c.execute(
                "SELECT COALESCE(sum(n-1),0) FROM (SELECT count(*) n FROM source_cleanup_items WHERE account_id=? AND chat_id=? AND alive=1 AND signature<>'' GROUP BY signature HAVING count(*)>1)",
                (account, chat["chat_id"]),
            ).fetchone()[0]
        actions = [
            dict(r)
            for r in self.c.execute(
                "SELECT action_id,chat_id,source_key,job_id,state,operation,attempts,next_run_at,last_error,note,updated_at FROM source_cleanup_actions WHERE account_id=? ORDER BY updated_at DESC LIMIT 100",
                (account,),
            )
        ]
        jobs = [
            dict(r) for r in self.db.list_jobs(limit=100, task_type="source_cleanup")
        ]
        for job in jobs:
            job['preview_counts'] = {r[0]: r[1] for r in self.c.execute(
                'SELECT result,count(*) FROM source_cleanup_previews WHERE job_id=? GROUP BY result', (job['job_id'],))}
            checkpoint = self.db.get_job_checkpoint(job['job_id'], 'source_inventory')
            job['inventory'] = json.loads(checkpoint['cursor_json']) if checkpoint else None
            job['verification'] = dict(self.c.execute(
                'SELECT count(*) AS checked,COALESCE(sum(v.ok),0) AS passed FROM source_cleanup_verifications v JOIN source_cleanup_actions a ON a.action_id=v.action_id WHERE a.job_id=?',
                (job['job_id'],)).fetchone())
        return {
            "account_id": account,
            "counts": counts,
            "chats": chats,
            "actions": actions,
            "jobs": jobs,
        }
