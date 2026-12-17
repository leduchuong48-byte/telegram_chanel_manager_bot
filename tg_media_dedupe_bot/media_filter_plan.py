"""Durable media-filter plans. Telegram objects never cross owner loops."""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections import defaultdict

from telethon import utils
from telethon.extensions.binaryreader import BinaryReader

from tg_media_dedupe_bot.source_cleanup_store import encode, snapshot


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def capture(message, *, delete=False):
    value = snapshot(message)
    value['entity_bytes'] = [bytes(e).hex() for e in (getattr(message, 'entities', None) or [])]
    value['delete'] = bool(delete)
    return value


def caption_parts(value):
    entities = []
    for raw in value['entity_bytes']:
        with BinaryReader(bytes.fromhex(raw)) as reader:
            entities.append(reader.tgread_object())
    # Splitting on every character keeps whitespace exactly and respects UTF-16.
    # Use a conservative limit to leave room for future provenance headers.
    parts = list(utils.split_text(value['text'], entities, limit=3499, split_at=(r'[\ud800-\udbff][\udc00-\udfff]|[^\ud800-\udfff]',)))
    if ''.join(text for text, _ in parts) != value['text']:
        raise ValueError('caption_split_changed_text')
    return parts


def plan_groups(values):
    """Plan complete groups supplied by the scanner, retaining source order."""
    groups = defaultdict(list)
    for value in values:
        key = f"album:{value['grouped_id']}" if value['grouped_id'] else f"message:{value['id']}"
        groups[key].append(value)
    result = []
    for key, members in groups.items():
        members.sort(key=lambda item: item['id'])
        if any(m['protected'] or m['pinned'] for m in members):
            continue
        deleted = [m for m in members if m['delete']]
        if not deleted:
            continue
        retained = [m for m in members if not m['delete'] and m['kind'] == 'video']
        result.append({'key': key, 'members': members,
                       'delete_ids': [m['id'] for m in deleted],
                       'captions': [m for m in deleted if m['resource'] and m['text']],
                       'reply_to': retained[0]['id'] if retained else members[0]['topic'] or None})
    return sorted(result, key=lambda group: group['members'][0]['id'])


class MediaFilterStore:
    """Use on the Database owning loop, as with CleanupStore."""

    def __init__(self, db):
        self.c = db._conn
        self.c.executescript('''
        CREATE TABLE IF NOT EXISTS menu_filter_merges(
          operation_key TEXT PRIMARY KEY, payload TEXT NOT NULL,
          random_id INTEGER NOT NULL, state TEXT NOT NULL, target_id INTEGER);
        CREATE TABLE IF NOT EXISTS menu_filter_tasks(
          task_id TEXT PRIMARY KEY, account_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL, upper_id INTEGER NOT NULL, state TEXT NOT NULL,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS menu_filter_groups(
          task_id TEXT NOT NULL REFERENCES menu_filter_tasks(task_id),
          group_key TEXT NOT NULL, payload TEXT NOT NULL,
          PRIMARY KEY(task_id,group_key));
        CREATE TABLE IF NOT EXISTS menu_filter_captions(
          operation_key TEXT PRIMARY KEY, account_id INTEGER NOT NULL,
          chat_id INTEGER NOT NULL, source_id INTEGER NOT NULL, source_hash TEXT NOT NULL,
          part_index INTEGER NOT NULL, payload TEXT NOT NULL, random_id INTEGER NOT NULL,
          state TEXT NOT NULL, target_id INTEGER, updated_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS menu_filter_protected(
          account_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
          operation_key TEXT NOT NULL REFERENCES menu_filter_captions(operation_key),
          PRIMARY KEY(account_id,chat_id,message_id));
        ''')

    def task(self, task, account, chat, user, upper):
        now = int(time.time())
        with self.c:
            self.c.execute('INSERT INTO menu_filter_tasks VALUES(?,?,?,?,?,?,?,?)',
                           (task, account, chat, user, upper, 'scanning', now, now))

    def state(self, task, state):
        with self.c:
            self.c.execute('UPDATE menu_filter_tasks SET state=?,updated_at=? WHERE task_id=?',
                           (state, int(time.time()), task))

    def add_group(self, task, group):
        with self.c:
            self.c.execute('INSERT INTO menu_filter_groups VALUES(?,?,?)',
                           (task, group['key'], encode(group)))

    def groups(self, task):
        after = 0
        while True:
            cursor = self.c.execute('''SELECT rowid AS cursor_id,payload
                FROM menu_filter_groups WHERE task_id=? AND rowid>?
                ORDER BY rowid LIMIT 100''', (task, after))
            try:
                rows = cursor.fetchall()
            finally:
                cursor.close()
            if not rows:
                return
            # Never retain a SQLite read snapshot across a caller's await.
            # Another WAL writer may commit before the caller writes captions.
            after = rows[-1]['cursor_id']
            for row in rows:
                yield json.loads(row['payload'])

    def protected(self, account, chat, message):
        for row in self.c.execute("SELECT payload FROM menu_filter_merges WHERE target_id=?", (message,)):
            value = json.loads(row['payload'])
            if value['account'] == account and value['chat'] == chat:
                return True
        return self.c.execute('SELECT 1 FROM menu_filter_protected WHERE account_id=? AND chat_id=? AND message_id=?',
                              (account, chat, message)).fetchone() is not None

    def caption(self, account, chat, source, index, text, entities, reply_to):
        source_hash = fingerprint(source)
        key = fingerprint([account, chat, source['id'], source_hash, index, reply_to])
        payload = encode({'text': text, 'entities': [bytes(e).hex() for e in entities],
                          'reply_to': reply_to})
        with self.c:
            self.c.execute('INSERT OR IGNORE INTO menu_filter_captions VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (key, account, chat, source['id'], source_hash, index, payload,
                            secrets.randbits(63), 'planned', None, int(time.time())))
        return dict(self.c.execute('SELECT * FROM menu_filter_captions WHERE operation_key=?', (key,)).fetchone())

    def sending(self, key):
        with self.c:
            cursor = self.c.execute("UPDATE menu_filter_captions SET state='sending',updated_at=? WHERE operation_key=? AND state='planned'",
                                    (int(time.time()), key))
            if cursor.rowcount != 1:
                raise ValueError('caption_requires_reconciliation')

    def sent(self, key, target):
        with self.c:
            row = self.c.execute('SELECT * FROM menu_filter_captions WHERE operation_key=?', (key,)).fetchone()
            if row is None or row['state'] != 'sending':
                raise ValueError('caption_not_sending')
            if row['target_id'] is not None and row['target_id'] != target:
                raise ValueError('caption_target_conflict')
            self.c.execute('UPDATE menu_filter_captions SET target_id=?,updated_at=? WHERE operation_key=?',
                           (target, int(time.time()), key))
            self.c.execute('INSERT OR IGNORE INTO menu_filter_protected VALUES(?,?,?,?)',
                           (row['account_id'], row['chat_id'], target, key))

    def verified(self, key):
        with self.c:
            cursor = self.c.execute("UPDATE menu_filter_captions SET state='verified',updated_at=? WHERE operation_key=? AND target_id IS NOT NULL",
                                    (int(time.time()), key))
            if cursor.rowcount != 1:
                raise ValueError('caption_target_missing')

    def prune(self, now=None):
        cutoff = int(time.time() if now is None else now) - 30 * 86400
        with self.c:
            self.c.execute("UPDATE menu_filter_captions SET payload='{}' WHERE state='verified' AND updated_at<?", (cutoff,))
            self.c.execute('''DELETE FROM menu_filter_groups WHERE task_id IN (
                SELECT task_id FROM menu_filter_tasks WHERE state IN
                ('completed','partial_failed','simulated') AND updated_at<?)''', (cutoff,))
