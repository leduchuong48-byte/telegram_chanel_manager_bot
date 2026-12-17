"""Prepare one frozen batch job and checkpoint in a single ledger transaction.

Runs inside the approved Docker maintenance mechanism, without a Telegram session.
"""
from __future__ import annotations

import argparse
import json
import time


def prepare(db, *, chat: int, account: int, phase: str) -> str:
    if phase not in {'execute', 'recheck'}:
        raise ValueError('Unsupported batch phase')
    preview_id = f'source-preview-20261022-{abs(chat)}'
    job = f'source-{phase}-20261022-{abs(chat)}'
    with db:
        # Serialize preparation against the running scanner. Both the initial
        # job and its frozen cursor become visible at the same commit.
        db.execute('BEGIN IMMEDIATE')
        preview = db.execute('SELECT status,payload_json FROM jobs WHERE job_id=? AND chat_id=?', (preview_id, chat)).fetchone()
        if not preview or preview['status'] != 'completed':
            raise ValueError('Completed preview required')
        if json.loads(preview['payload_json'])['account_id'] != account:
            raise ValueError('Preview account differs')
        checkpoint = db.execute("SELECT cursor_json FROM job_checkpoints WHERE job_id=? AND stage='source_inventory'", (preview_id,)).fetchone()
        cursor = json.loads(checkpoint['cursor_json']) if checkpoint else {}
        if cursor.get('phase') != 'draining' or 'upper' not in cursor:
            raise ValueError('Complete frozen preview checkpoint required')
        existing = db.execute('SELECT job_id FROM jobs WHERE job_id=?', (job,)).fetchone()
        if existing:
            current = db.execute("SELECT cursor_json FROM job_checkpoints WHERE job_id=? AND stage='source_inventory'", (job,)).fetchone()
            if not current or json.loads(current['cursor_json']).get('upper') != cursor['upper']:
                raise ValueError('Existing batch job has inconsistent upper bound')
            return job
        if phase == 'recheck':
            execution = db.execute('SELECT status FROM jobs WHERE job_id=? AND chat_id=?', (f'source-execute-20261022-{abs(chat)}', chat)).fetchone()
            if not execution or execution['status'] != 'completed':
                raise ValueError('Completed execution required before recheck')
            cursor = {'phase': 'inventory', 'cursor': 0, 'upper': cursor['upper'], 'enqueue_cursor': '', 'scanned': 0, 'lower': 0}
        else:
            permission = db.execute('SELECT capability FROM source_cleanup_chats WHERE account_id=? AND chat_id=?', (account, chat)).fetchone()
            if not permission or permission['capability'] != 'ready':
                raise ValueError('Write permission not ready')
            cursor.update(phase='enqueue', enqueue_cursor='')
        spec = {'account_id': account, 'incremental': False, 'dry_run': phase == 'recheck',
                'operation_scope': 'dedupe', 'limit': 0, 'lower': 0, 'preview_job': preview_id}
        now = int(time.time())
        db.execute("INSERT INTO jobs(job_id,chat_id,task_type,payload_json,status,priority,created_at,next_run_at) VALUES(?,?,'source_cleanup',?,'pending',?,?,?)",
                   (job, chat, json.dumps(spec), 30 if phase == 'execute' else 5, now, now))
        db.execute("INSERT INTO job_checkpoints VALUES(?,'source_inventory',?,?)", (job, json.dumps(cursor), now))
        if phase == 'execute':
            db.execute('UPDATE source_cleanup_chats SET inventory_complete=1,scanned_to=? WHERE account_id=? AND chat_id=?', (cursor['upper'], account, chat))
        db.execute('INSERT INTO job_events(job_id,event_type,event_payload_json,created_at) VALUES(?,?,?,?)',
                   (job, 'approved_preview_execution' if phase == 'execute' else 'bounded_recheck_submitted',
                    json.dumps({'preview_job': preview_id, 'upper': cursor['upper'], 'run_id': 'full-dedupe-20261022'}), now))
    return job


def main():
    from governance_control import runtime
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chat', type=int, required=True)
    parser.add_argument('--phase', choices=['execute', 'recheck'], default='execute')
    args = parser.parse_args()
    runtime_value = runtime('/app/config.json')
    try:
        if args.chat not in runtime_value.chat_ids:
            raise ValueError('Chat outside configured enrollment')
        job = prepare(runtime_value.db._conn, chat=args.chat, account=runtime_value.account, phase=args.phase)
        print(json.dumps({'job_id': job}))
    finally:
        runtime_value.db.close()


if __name__ == '__main__':
    main()
