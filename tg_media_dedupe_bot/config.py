from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
import json
import sqlite3

from app.core.runtime_settings import load_runtime_settings
from tg_media_dedupe_bot.paths import app_root, resolve_app_path, telethon_session_db_path


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
logger = logging.getLogger(__name__)
_SENSITIVE_ENV_TOKENS = ("TOKEN", "SECRET", "PASSWORD", "HASH")


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _load_dotenv_from_file(path: Path) -> None:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not _ENV_KEY_RE.fullmatch(key):
            continue

        if not value:
            os.environ.setdefault(key, "")
            continue

        os.environ.setdefault(key, _strip_quotes(value))


def _load_dotenv() -> None:
    if os.getenv("APP_ROOT", "").strip():
        search_roots = [app_root()]
    else:
        search_roots = [Path.cwd(), *Path.cwd().parents]
    seen: set[Path] = set()
    for directory in search_roots:
        try:
            directory = directory.resolve()
        except OSError:
            continue
        if directory in seen:
            continue
        seen.add(directory)
        candidate = directory / ".env"
        if candidate.is_file():
            _load_dotenv_from_file(candidate)
            return


def _parse_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    return normalized in {"1", "true", "yes", "y", "on"}


def _parse_chat_ids(value: str | None) -> frozenset[int] | None:
    if value is None:
        return None
    raw = [part.strip() for part in value.split(",")]
    raw = [part for part in raw if part]
    if not raw:
        return None
    return frozenset(int(part) for part in raw)


def _format_conflict_value(env_name: str, value: object) -> object:
    if value is None:
        return None
    if any(token in env_name for token in _SENSITIVE_ENV_TOKENS):
        return "[redacted]"
    return value


@dataclass
class Config:
    bot_token: str | None
    db_path: Path
    allow_chat_ids: frozenset[int] | None
    delete_duplicates: bool
    dry_run: bool
    keep_policy: str
    retry_failed_deletes: bool
    log_level: str
    tag_build_limit: int
    tag_count: int

    # Telethon（可选）
    tg_api_id: int | None
    tg_api_hash: str | None
    tg_session: str


def _bot_session_path(web_session: str) -> Path:
    """Keep short-lived Bot maintenance clients off the Web session database."""
    web_db = telethon_session_db_path(web_session)
    def overlaps(candidate: Path) -> bool:
        candidate_db = telethon_session_db_path(candidate)
        if candidate_db.resolve() == web_db.resolve():
            return True
        return candidate_db.exists() and web_db.exists() and os.path.samefile(candidate_db, web_db)

    requested = resolve_app_path(os.getenv("TG_SESSION", "").strip() or "./sessions/user")
    if not overlaps(requested):
        return requested
    for name in ("./sessions/user", "./sessions/bot_maintenance"):
        dedicated = resolve_app_path(name)
        if not overlaps(dedicated):
            logger.warning("tg_session_overlaps_web_session using_dedicated_bot_session=%s", dedicated)
            return dedicated
    raise RuntimeError("No separate Telethon Bot session path is available")


def bootstrap_bot_session(bot_session: str, web_session: str) -> bool:
    """Migrate an existing Web login once with SQLite's consistent online backup."""
    destination = telethon_session_db_path(bot_session)
    source = telethon_session_db_path(web_session)
    if destination == source or destination.exists() or not source.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        destination_conn = sqlite3.connect(destination, timeout=30)
        try:
            source_conn.backup(destination_conn)
        except BaseException:
            destination_conn.close()
            destination.unlink(missing_ok=True)
            raise
        else:
            destination_conn.close()
    finally:
        source_conn.close()
    destination.chmod(0o600)
    logger.info("bot_session_bootstrapped destination=%s", destination)
    return True


def load_config() -> Config:
    _load_dotenv()

    config_json_path = resolve_app_path("config.json")
    raw_config: dict[str, object] = {}
    if config_json_path.exists():
        try:
            raw_config = json.loads(config_json_path.read_text(encoding='utf-8'))
        except Exception:
            raw_config = {}
    settings = load_runtime_settings(raw_config if isinstance(raw_config, dict) else {})

    if isinstance(raw_config, dict):
        bot_section = raw_config.get('bot', {})
        if isinstance(bot_section, dict):
            conflicts: list[tuple[str, object, object]] = []
            env_checks = [
                ('DRY_RUN', os.getenv('DRY_RUN'), bot_section.get('dry_run')),
                ('DELETE_DUPLICATES', os.getenv('DELETE_DUPLICATES'), bot_section.get('delete_duplicates')),
                ('TG_API_ID', os.getenv('TG_API_ID'), bot_section.get('api_id')),
                ('TG_API_HASH', os.getenv('TG_API_HASH'), bot_section.get('api_hash')),
                ('TG_BOT_TOKEN', os.getenv('TG_BOT_TOKEN'), bot_section.get('bot_token')),
            ]
            for env_name, env_value, config_value in env_checks:
                if env_value is None:
                    continue
                if config_value is None:
                    continue
                if str(env_value).strip() != str(config_value).strip():
                    conflicts.append((env_name, env_value, config_value))
            for env_name, env_value, config_value in conflicts:
                logger.warning(
                    'deprecated_env_override_ignored env=%s env_value=%s config_value=%s',
                    env_name,
                    _format_conflict_value(env_name, env_value),
                    _format_conflict_value(env_name, config_value),
                )

    db_path = resolve_app_path(os.getenv("DB_PATH", "./data/bot.db"))
    if isinstance(raw_config, dict):
        database = raw_config.get('database', {})
        if isinstance(database, dict) and str(database.get('path') or '').strip():
            db_path = resolve_app_path(str(database.get('path')).strip())
    db_path.parent.mkdir(parents=True, exist_ok=True)

    keep_policy = os.getenv("KEEP_POLICY", "oldest").strip().lower()
    if keep_policy not in {"oldest"}:
        raise RuntimeError(f"不支持的 KEEP_POLICY: {keep_policy}")

    tg_session_path = _bot_session_path(settings.web_tg_session)
    tg_session = str(tg_session_path)
    try:
        session_path = tg_session_path
        session_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    tag_build_limit_raw = os.getenv("TAG_BUILD_LIMIT", "").strip()
    if tag_build_limit_raw:
        try:
            tag_build_limit = int(tag_build_limit_raw)
        except ValueError as exc:
            raise RuntimeError("TAG_BUILD_LIMIT 必须是整数") from exc
        if tag_build_limit < 0:
            tag_build_limit = 0
    else:
        tag_build_limit = 0

    tag_count_raw = os.getenv("TAG_COUNT", "").strip()
    if not tag_count_raw:
        tag_count_raw = os.getenv("TAG_BUILD_TAG_LIMIT", "").strip()
    if tag_count_raw:
        try:
            tag_count = int(tag_count_raw)
        except ValueError as exc:
            raise RuntimeError("TAG_COUNT 必须是整数") from exc
    else:
        tag_count = 3
    if tag_count < 1:
        tag_count = 1
    if tag_count > 10:
        tag_count = 10

    return Config(
        bot_token=settings.bot_token or None,
        db_path=db_path,
        allow_chat_ids=_parse_chat_ids(os.getenv("ALLOW_CHAT_IDS")),
        delete_duplicates=settings.delete_duplicates,
        dry_run=settings.dry_run,
        keep_policy=keep_policy,
        retry_failed_deletes=_parse_bool(os.getenv("RETRY_FAILED_DELETES"), default=False),
        log_level=str(raw_config.get('bot', {}).get('log_level', os.getenv('LOG_LEVEL', 'INFO'))).strip().upper() if isinstance(raw_config, dict) else os.getenv('LOG_LEVEL', 'INFO').strip().upper(),
        tag_build_limit=tag_build_limit,
        tag_count=tag_count,
        tg_api_id=settings.api_id or None,
        tg_api_hash=settings.api_hash or None,
        tg_session=tg_session,
    )
