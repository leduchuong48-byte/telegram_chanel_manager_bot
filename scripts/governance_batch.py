"""One approved frozen dedupe run on the Docker host; no Web credentials.

Promotes completed previews, waits for persisted post-delete verification and
submits a second inventory at the original upper bound. Never resumes a paused
runtime, expands the manifest, cancels old jobs or starts a Telegram session.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

SERVICE = 'telegram_mediachanel_manager_bot'
ACTIVE = {'pending', 'running', 'retry_wait'}


def query(db, sql, params=()):
    return [dict(row) for row in db.execute(sql, params)]


def job_id(phase, chat):
    return f'source-{phase}-20261022-{abs(chat)}'


def command(*args):
    return subprocess.check_output(args, text=True, timeout=120)


def health():
    with urllib.request.urlopen('http://127.0.0.1:1009/health', timeout=10) as response:
        report = json.load(response)
    runtime = report['components']['source_cleanup']
    if report['status'] != 'ok' or not runtime['connected']:
        raise RuntimeError('Runtime health unavailable')
    return runtime


def configure(root, execution_ids, chats):
    path = root / 'config.json'
    config = json.loads(path.read_text())
    previous = path.read_text()
    settings = config['source_cleanup']
    desired = sorted(execution_ids)
    if sorted(settings.get('batch_job_ids', [])) == desired and sorted(settings.get('batch_write_chat_ids', [])) == sorted(chats):
        return
    settings.update(batch_job_ids=desired, batch_write_chat_ids=sorted(chats))
    # The existing bind-mounted config inode must be retained until restart.
    with path.open('w') as stream:
        json.dump(config, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    try:
        command('docker', 'restart', '-t', '15', SERVICE)
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                runtime = health()
                if command('docker', 'inspect', '--format', '{{.State.Health.Status}}', SERVICE).strip() == 'healthy':
                    if runtime['paused']:
                        raise RuntimeError('Runtime is paused; manual investigation required')
                    return
            except (OSError, KeyError, ValueError):
                pass
            time.sleep(2)
        raise RuntimeError('Health check timed out after scope configuration')
    except Exception:
        restored = json.loads(previous)
        restored['source_cleanup']['observe_only'] = True
        with path.open('w') as stream:
            json.dump(restored, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        command('docker', 'restart', '-t', '15', SERVICE)
        raise


def snapshot(db, chats):
    rows = query(db, "SELECT j.job_id,j.chat_id,j.status,j.scanned,j.matched,j.acted,j.failed,j.last_error,c.cursor_json "
                 "FROM jobs j LEFT JOIN job_checkpoints c ON c.job_id=j.job_id AND c.stage='source_inventory' "
                 "WHERE j.job_id LIKE 'source-preview-20261022-%' OR j.job_id LIKE 'source-execute-20261022-%' "
                 "OR j.job_id LIKE 'source-recheck-20261022-%'")
    for row in rows:
        row['checkpoint'] = json.loads(row.pop('cursor_json') or '{}')
    writes = query(db, "SELECT a.chat_id,a.state,a.operation,count(*) n,sum(v.ok=1) verified "
                   "FROM source_cleanup_actions a LEFT JOIN source_cleanup_verifications v ON v.action_id=a.action_id "
                   "WHERE a.job_id LIKE 'source-execute-20261022-%' GROUP BY a.chat_id,a.state,a.operation")
    previews = query(db, "SELECT job_id,chat_id,result,count(*) n FROM source_cleanup_previews "
                     "WHERE job_id LIKE 'source-preview-20261022-%' OR job_id LIKE 'source-recheck-20261022-%' "
                     "GROUP BY job_id,chat_id,result")
    return {'at': int(time.time()), 'chat_ids': chats, 'jobs': rows, 'actions': writes, 'previews': previews}


def prepare_job(root, chat, phase):
    # Send the versioned maintenance source directly to the existing container;
    # no ephemeral container file or additional Telegram connection is needed.
    source = (root / 'scripts/governance_prepare.py').read_text()
    command('docker', 'exec', '-e', 'PYTHONPATH=/app:/app/scripts', SERVICE,
            'python', '-c', source, '--chat', str(chat), '--phase', phase)


def excluded_chats(root, db):
    path = root / 'config.json'
    excluded = set(json.loads(path.read_text()).get('source_cleanup', {}).get('exclude_chat_ids', [])) if path.exists() else set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='chat_access_reviews'").fetchone():
        excluded.update(row[0] for row in db.execute("SELECT chat_id FROM chat_access_reviews WHERE state IN ('reload_pending','deleted') AND confirmed_by>0"))
    return excluded


def reconcile_scope(root, db, ids):
    excluded = excluded_chats(root, db)
    executions = query(db, "SELECT job_id,chat_id FROM jobs WHERE job_id LIKE 'source-execute-20261022-%'")
    approved = {}
    for execution in executions:
        chat = execution['chat_id']
        if chat not in ids or execution['job_id'] != job_id('execute', chat):
            raise ValueError('Execution outside frozen manifest')
        preview = db.execute('SELECT status FROM jobs WHERE job_id=? AND chat_id=?', (job_id('preview', chat), chat)).fetchone()
        if not preview or preview['status'] != 'completed':
            raise ValueError('Execution lacks a completed approved preview')
        if chat not in excluded:
            approved[execution['job_id']] = chat
    if executions:
        configure(root, approved, approved.values())


def acceptance_summary(db, chat, execution, recheck):
    states = {r['state']: r['n'] for r in query(db, 'SELECT state,count(*) n FROM source_cleanup_actions WHERE job_id=? GROUP BY state', (execution['job_id'],))}
    kept = db.execute("SELECT count(*) FROM source_cleanup_actions WHERE job_id=? AND state='done' AND operation='keep'", (execution['job_id'],)).fetchone()[0]
    counts = {r['result']: r['n'] for r in query(db, 'SELECT result,count(*) n FROM source_cleanup_previews WHERE job_id=? GROUP BY result', (recheck['job_id'],))} if recheck else {}
    unresolved = sum(states.get(state, 0) for state in ('review', 'blocked', 'cancelled', 'source_gone'))
    recheck_counts = sum(counts.values())
    coverage_unknown = bool(recheck and recheck['scanned'] and not recheck_counts)
    return {'chat_id': chat, 'execution_failed': execution['failed'], 'action_states': states,
            'kept_actions': kept, 'review_actions': states.get('review', 0),
            'blocked_actions': states.get('blocked', 0), 'unresolved_actions': unresolved,
            'recheck_counts': counts, 'retained_protected': counts.get('protected', 0),
            'retained_different_content': counts.get('different_content', 0),
            'remaining_equivalent_candidates': counts.get('duplicate', 0),
            'coverage_unknown': coverage_unknown,
            'accepted': not (execution['failed'] or unresolved or counts.get('duplicate', 0) or coverage_unknown)}


def tick(root, manifest):
    ids = manifest['chat_ids']
    assert len(ids) == len(set(ids)), 'Duplicate frozen chat ID'
    with sqlite3.connect(f'file:{root / "data/bot.db"}?mode=ro', uri=True, timeout=15) as db:
        db.row_factory = sqlite3.Row
        report = snapshot(db, ids)
        rows = {row['job_id']: row for row in report['jobs']}
        runtime = health()
        if runtime['paused']:
            report['phase'] = 'paused_requires_review'
            return report, True
        # Reconcile even when preparation succeeded before an earlier process
        # exited. Creating a job and enabling its batch scope are separate steps.
        reconcile_scope(root, db, ids)
        promote = []
        completed = []
        outcomes = {}
        excluded = excluded_chats(root, db)
        for chat in ids:
            if chat in excluded:
                completed.append((chat, 'rules_removed_or_excluded'))
                continue
            preview = rows.get(job_id('preview', chat))
            execution = rows.get(job_id('execute', chat))
            if not preview:
                completed.append((chat, 'inventory_missing'))
                continue
            if preview['status'] in ACTIVE:
                continue
            if preview['status'] != 'completed':
                completed.append((chat, 'inventory_blocked'))
                continue
            if execution is None:
                promote.append(chat)
                continue
            if execution['status'] in ACTIVE:
                continue
            if execution['status'] != 'completed':
                completed.append((chat, 'execution_blocked'))
                continue
            invalid = db.execute("SELECT count(*) FROM source_cleanup_actions a LEFT JOIN source_cleanup_verifications v ON v.action_id=a.action_id "
                                 "WHERE a.job_id=? AND a.state='done' AND a.operation='delete_duplicate' AND COALESCE(v.ok,0)<>1", (execution['job_id'],)).fetchone()[0]
            if invalid:
                report['phase'] = 'verification_blocked'
                return report, True
            recheck = rows.get(job_id('recheck', chat))
            if recheck is None:
                if not preview['checkpoint'].get('upper'):
                    outcomes[chat] = acceptance_summary(db, chat, execution, None)
                    completed.append((chat, 'rechecked_empty'))
                    continue
                prepare_job(root, chat, 'recheck')
            elif recheck['status'] not in ACTIVE:
                outcomes[chat] = acceptance_summary(db, chat, execution, recheck)
                completed.append((chat, 'rechecked' if recheck['status'] == 'completed' else 'recheck_blocked'))
        if promote:
            for chat in promote:
                prepare_job(root, chat, 'execute')
            reconcile_scope(root, db, ids)
        report['terminal_chats'] = dict(completed)
        report['chat_outcomes'] = outcomes
        report['phase'] = 'running'
        if len(completed) == len(ids):
            accepted = all(state in {'rechecked', 'rechecked_empty'} for _, state in completed) and all(value['accepted'] for value in outcomes.values())
            report['phase'] = 'completed_with_inventory_report' if accepted else 'partial_with_blocked_chats'
            # A completed second scan can retain protected/changed candidates;
            # never call that zero-duplicates without examining its preview.
            report['acceptance_pending'] = not accepted
            report['accepted'] = accepted
            return report, True
        return report, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    root = args.root.resolve()
    folder = root / 'backups/full-dedupe-20261022'
    manifest = json.loads((folder / 'manifest.json').read_text())
    manifest.setdefault('account_id', 8443414122)
    lock = (folder / 'coordinator.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    failures = 0
    while True:
        try:
            report, stop = tick(root, manifest)
            failures = 0
        except Exception as exc:  # noqa: BLE001 - stop on a failed maintenance action, never blind resume
            failures += 1
            retryable = isinstance(exc, (OSError, TimeoutError)) or str(exc) == 'Runtime health unavailable'
            stop = not retryable or failures >= 3
            report = {'at': int(time.time()), 'phase': 'coordinator_blocked' if stop else 'waiting_for_health',
                      'error': type(exc).__name__ + ': ' + str(exc), 'consecutive_failures': failures}
        target = folder / 'progress.json'
        temporary = folder / 'progress.tmp'
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        temporary.replace(target)
        print(json.dumps({'at': report['at'], 'phase': report['phase']}, ensure_ascii=False), flush=True)
        if stop or args.once:
            return
        time.sleep(30)


if __name__ == '__main__':
    main()
