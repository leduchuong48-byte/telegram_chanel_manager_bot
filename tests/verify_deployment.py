#!/usr/bin/env python3
"""Deployment verification for staging pre-release acceptance."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

import requests


BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
USERNAME = os.getenv("ADMIN_USER", "admin")
PASSWORD = os.getenv("ADMIN_PASS", "password")


def _print_step(title: str) -> None:
    print(f"\n[CHECK] {title}")


def _fail(message: str) -> None:
    print(f"  FAIL: {message}")


def _ok(message: str) -> None:
    print(f"  OK: {message}")


def _get_backup_files(root: Path) -> list[Path]:
    backups = list(root.glob("config.json.bak.*"))
    backup_dir = root / "backups"
    if backup_dir.exists():
        backups.extend(backup_dir.glob("config.json.bak.*"))
    return backups


def _print_final_summary(*, total_failures: int, blocker_failures: int) -> int:
    print("\n=== Staging Acceptance Summary ===")
    print(f"Total failures: {total_failures}")
    print(f"Blocker failures (P0): {blocker_failures}")
    if blocker_failures > 0:
        print("Release recommendation: NO-GO")
        return 1
    if total_failures > 0:
        print("Release recommendation: GO with mitigation")
        return 1
    print("Release recommendation: GO")
    return 0


def main() -> int:
    failures = 0
    blocker_failures = 0

    _print_step("Auth Check (GET /api/config without token)")
    try:
        response = requests.get(f"{BASE_URL}/api/config", timeout=5)
    except Exception as exc:  # noqa: BLE001
        _fail(f"request failed: {exc}")
        return _print_final_summary(total_failures=1, blocker_failures=1)
    if response.status_code == 401:
        _ok("unauthorized access blocked (401)")
    else:
        _fail(f"expected 401, got {response.status_code}")
        failures += 1

    _print_step("Login Flow (POST /api/token)")
    try:
        response = requests.post(
            f"{BASE_URL}/api/token",
            data={"username": USERNAME, "password": PASSWORD},
            timeout=5,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(f"login request failed: {exc}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    if response.status_code != 200:
        _fail(f"login failed: {response.status_code} {response.text}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    token = response.json().get("access_token")
    if not token:
        _fail("access_token missing")
        return _print_final_summary(total_failures=1, blocker_failures=1)
    _ok("login succeeded and token obtained")

    headers = {"Authorization": f"Bearer {token}"}

    _print_step("Config Access (GET /api/config)")
    try:
        response = requests.get(f"{BASE_URL}/api/config", headers=headers, timeout=5)
    except Exception as exc:  # noqa: BLE001
        _fail(f"request failed: {exc}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    if response.status_code != 200:
        _fail(f"config access failed: {response.status_code} {response.text}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        _fail(f"config json parse failed: {exc}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    if not isinstance(payload, dict):
        _fail("config response is not JSON object")
        return _print_final_summary(total_failures=1, blocker_failures=1)
    _ok("config read succeeded")

    _print_step("Backup Logic (PUT /api/config)")
    config_data = payload.get("data", {})
    if not isinstance(config_data, dict):
        _fail("config data format invalid")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    config_data["test_timestamp"] = datetime.utcnow().isoformat() + "Z"
    try:
        response = requests.put(
            f"{BASE_URL}/api/config",
            json={"data": config_data},
            headers=headers,
            timeout=5,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(f"config save failed: {exc}")
        return _print_final_summary(total_failures=1, blocker_failures=1)

    if response.status_code != 200:
        _fail(f"config save failed: {response.status_code} {response.text}")
        return _print_final_summary(total_failures=1, blocker_failures=1)
    _ok("config write succeeded")

    root = Path.cwd()
    if (root / "config.json").exists():
        backups = _get_backup_files(root)
        if backups:
            latest = sorted(backups)[-1]
            _ok(f"backup file detected: {latest.name}")
        else:
            _fail("backup file missing")
            failures += 1
    else:
        _ok("no local config.json in cwd, skipped backup file check")

    _print_step("AI Metrics Summary (GET /api/ai/metrics-summary)")
    try:
        response = requests.get(f"{BASE_URL}/api/ai/metrics-summary", headers=headers, timeout=5)
    except Exception as exc:  # noqa: BLE001
        _fail(f"ai metrics request failed: {exc}")
        failures += 1
        blocker_failures += 1
        return _print_final_summary(total_failures=failures, blocker_failures=blocker_failures)

    if response.status_code != 200:
        _fail(f"ai metrics access failed: {response.status_code} {response.text}")
        failures += 1
        blocker_failures += 1
    else:
        try:
            metrics_payload = response.json()
        except json.JSONDecodeError as exc:
            _fail(f"ai metrics json parse failed: {exc}")
            failures += 1
            blocker_failures += 1
        else:
            required_keys = {"window", "providers", "models", "workflow"}
            if not isinstance(metrics_payload, dict) or not required_keys.issubset(metrics_payload.keys()):
                _fail("ai metrics response missing required fields")
                failures += 1
                blocker_failures += 1
            else:
                _ok("ai metrics summary accessible and schema valid")

    return _print_final_summary(total_failures=failures, blocker_failures=blocker_failures)


if __name__ == "__main__":
    sys.exit(main())
