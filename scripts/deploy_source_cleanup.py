#!/usr/bin/env python3
"""Guarded local-host deployment: backup, verify, switch, rollback on failure.

Run on n97 in the checkout. --dry-run performs no mutations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

SERVICE = "telegram_mediachanel_manager_bot"


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def output(args):
    return subprocess.check_output(args, text=True)


def inspect():
    return json.loads(output(["docker", "inspect", SERVICE]))[0]


def shape(info):
    return {
        "env": sorted(info["Config"]["Env"]),
        "mounts": sorted(
            (m["Source"], m["Destination"], m["RW"]) for m in info["Mounts"]
        ),
    }


def root_python(root, image, code):
    return run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            "0",
            "--network",
            "none",
            "--entrypoint",
            "python",
            "-v",
            f"{root}:/source",
            image,
            "-c",
            code,
        ]
    )


def health(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            info = inspect()
            with urllib.request.urlopen(
                "http://127.0.0.1:1009/health", timeout=5
            ) as response:
                data = json.load(response)
            if (
                info["State"].get("Health", {}).get("Status") == "healthy"
                and data["status"] == "ok"
            ):
                cleanup = data["components"].get("source_cleanup", {})
                if cleanup.get("status") in {
                    "running",
                    "canary_complete",
                } and cleanup.get("connected"):
                    return info, data
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(2)
    raise RuntimeError("container/user runtime readiness timed out")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--version", default="4.4.0")
    parser.add_argument("--baseline", default="HEAD")
    parser.add_argument(
        "--preserve-config",
        action="store_true",
        help="Keep existing cleanup settings and persisted pause state",
    )
    parser.add_argument(
        "--reuse-image",
        action="store_true",
        help="Verify and use an already tested local image",
    )
    args = parser.parse_args()
    target_image = f"telegram_mediachanel_manager_bot:{args.version}"
    root = Path.cwd()
    run(["docker", "compose", "config", "--quiet"])
    before = inspect()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    name = f"pre-upgrade-{args.version}-{stamp}"
    relative = f"backups/{name}"
    print(f"PRE-CHECK container={before['Id'][:12]} image={before['Config']['Image']}")
    print(
        f"Actions: SQLite online backup + session/config backup; use {target_image}; stop old writer;"
    )
    print(
        (
            "preserve configuration and cleanup ledger; "
            if args.preserve_config
            else "enable user runtime in observation mode; "
        )
        + "start new writer; verify mounts/env/HTTP/Healthy; rollback on failure."
    )
    if args.dry_run:
        return
    if args.preserve_config:
        paused = output([
            'docker', 'exec', SERVICE, 'python', '-c',
            "import sqlite3,time; c=sqlite3.connect('file:/app/data/bot.db?mode=ro',uri=True); "
            "r=c.execute(\"SELECT next_at FROM source_cleanup_schedule WHERE scope='pause:source_cleanup'\").fetchone(); "
            "print(int(bool(r and r[0]>time.time())))",
        ]).strip()
        if paused != '1':
            raise RuntimeError('Pause cleanup writes through the control plane before deployment')
    baseline = output(["git", "rev-parse", args.baseline]).strip()
    if not baseline:
        raise RuntimeError("Git baseline missing")
    config = json.loads((root / "config.json").read_text())
    chats = sorted({int(c) for c in config.get('source_cleanup', {}).get('chat_ids', [])})
    account = int(config.get("bot", {}).get("admin_id") or 0)
    if not account:
        raise RuntimeError("expected user account ID missing")
    # Use Docker root only for host-mounted backup ownership. SQLite backup reads
    # committed data with WAL correctly; copying a live .db file would not.
    backup_code = f"""
import json,os,shutil,sqlite3
from pathlib import Path
root=Path('/source');dest=root/{relative!r};dest.mkdir(mode=0o700,parents=True,exist_ok=False)
for name in ('config.json','.env','docker-compose.yml'):
 p=root/name
 if p.exists():shutil.copy2(p,dest/name)
for directory in ('data','sessions'):
 for p in (root/directory).rglob('*'):
  if not p.is_file() or p.name.endswith(('-wal','-shm')):continue
  target=dest/p.relative_to(root);target.parent.mkdir(parents=True,exist_ok=True)
  if p.suffix in ('.db','.session'):
   source=sqlite3.connect(f'file:{{p}}?mode=ro',uri=True);target_db=sqlite3.connect(target)
   source.backup(target_db);target_db.close();source.close()
  else:shutil.copy2(p,target)

for p in [dest,*dest.rglob('*')]:
 os.chown(p,{os.getuid()},{os.getgid()});os.chmod(p,0o700 if p.is_dir() else 0o600)
"""
    root_python(root, before["Image"], backup_code)
    (root / relative / "container.json").write_text(json.dumps(before, indent=2))
    (root / relative / "container.json").chmod(0o600)
    # Git checkout already contains the new compose image tag. The rollback
    # manifest must point at the image that was actually running before deploy.
    backup_compose = root / relative / "docker-compose.yml"
    backup_compose.write_text(
        backup_compose.read_text().replace(target_image, before["Image"], 1)
    )
    print(f"BACKUP {root / relative} baseline={baseline}")
    if args.reuse_image:
        files = sorted({
            str(p.relative_to(root)) for directory in ('app', 'tg_media_dedupe_bot', 'scripts')
            for p in (root / directory).rglob('*')
            if p.is_file() and '__pycache__' not in p.parts and p.suffix in {'.py', '.html', '.css', '.js'}
        } | {'web_app.py', 'requirements.txt', 'requirements-scan.txt', 'healthcheck.sh'})
        manifest = {
            name: hashlib.sha256((root / name).read_bytes()).hexdigest()
            for name in files
        }
        verify = """import json,hashlib,sys
from pathlib import Path
expected=json.load(sys.stdin)
def installed(p):
 return Path('/usr/local/bin/healthcheck.sh') if p=='healthcheck.sh' else Path('/app')/p
bad=[p for p,h in expected.items() if not installed(p).is_file() or hashlib.sha256(installed(p).read_bytes()).hexdigest()!=h]
if bad:raise SystemExit('Image source mismatch: '+','.join(bad))
print('IMAGE_RUNTIME_SOURCE_VERIFIED',len(expected))
"""
        run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "--entrypoint",
                "python",
                target_image,
                "-c",
                verify,
            ],
            input=json.dumps(manifest).encode(),
        )
    else:
        run(["docker", "compose", "build", SERVICE])
    switched = False
    try:
        run(["docker", "compose", "stop", "-t", "15", SERVICE])
        switched = True
        observation_config = {
            "enabled": True,
            "account_id": account,
            "chat_ids": chats,
            "observe_only": True,
            "auto_backfill": True,
            "write_chat_ids": [],
            "max_write_actions": 50,
            "scan_interval": 300,
            "chat_rate": 15,
            "account_rate": 30,
        }
        if not args.preserve_config:
            config["source_cleanup"] = observation_config
            (root / "config.json").write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n"
            )
        patch_code = f"""
import json,sqlite3,time
c=sqlite3.connect('/source/data/bot.db')
for chat in {chats!r}:
 for field,value in [('delete_duplicates','1'),('dry_run','0'),('hide_forward_source','1')]:
  c.execute('INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',(f'chat:{{chat}}:{{field}}',value,int(time.time())))
 c.execute("UPDATE jobs SET status='paused',last_error='pre-4.3 namespace quarantined' WHERE chat_id=? AND task_type<>'source_cleanup' AND status IN ('running','pending','retry_wait')",(chat,))
c.commit();c.close()
"""
        if not args.preserve_config:
            root_python(root, target_image, patch_code)
        run(["docker", "compose", "up", "-d", SERVICE])
        after, data = health()
        if shape(before) != shape(after):
            raise RuntimeError("environment variables or mounted volumes changed")
        print(
            f"POST-VALIDATION before={before['Id'][:12]} after={after['Id'][:12]} health={after['State']['Health']['Status']} HTTP=200 user={data['components']['source_cleanup']['account_id']}"
        )
        for entry in after['State'].get('Health', {}).get('Log', []):
            print(f"HEALTH-CHECK start={entry.get('Start')} end={entry.get('End')} exit={entry.get('ExitCode')}")
        print(
            "Deployment complete with configuration and pause state preserved."
            if args.preserve_config
            else "Observation deployment complete; writes remain paused until canary validation."
        )
        print(f"ROLLBACK_BACKUP {root / relative}")
    except BaseException:
        if switched:
            run(["docker", "compose", "stop", "-t", "15", SERVICE])
            rollback_code = f"""
import json,sqlite3,shutil,time
from pathlib import Path
root=Path('/source');backup=root/{relative!r}
cfg=json.loads((backup/'config.json').read_text());cfg.setdefault('bot',{{}})['dry_run']=True
(root/'config.json').write_text(json.dumps(cfg,ensure_ascii=False,indent=2)+'\\n')
compose=(backup/'docker-compose.yml').read_text()
(root/'docker-compose.yml').write_text(compose)
c=sqlite3.connect(root/'data/bot.db')
for chat in {chats!r}:
 for key,value in [('dry_run','1'),('hide_forward_source','0')]:
  c.execute('INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',(f'chat:{{chat}}:{{key}}',value,int(time.time())))
c.execute("UPDATE jobs SET status='paused' WHERE task_type='source_cleanup' AND status IN ('pending','running','retry_wait')")
c.execute("INSERT INTO source_cleanup_schedule(scope,next_at) VALUES('pause:source_cleanup',253402300799) ON CONFLICT(scope) DO UPDATE SET next_at=excluded.next_at")
c.commit();c.close()
"""
            root_python(root, before["Image"], rollback_code)
            run(["docker", "compose", "up", "-d", SERVICE])
            print(
                "ROLLED BACK: original image restored in observation mode; current DB/action ledger retained."
            )
        raise


if __name__ == "__main__":
    main()
