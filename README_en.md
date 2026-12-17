<div align="center">

# Telegram Channel & Group Media Manager Bot

**Telegram Bot `/menu`-first media deduplication, tag governance, and source cleanup bot (with an auxiliary Web Admin panel)**

![Version](https://img.shields.io/badge/Version-4.2-0a78ea?style=flat-square)
![Telegram Bot](https://img.shields.io/badge/Telegram_Bot-%2Fmenu_Control-26a5e4?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11-3776ab?style=flat-square)
![Telethon](https://img.shields.io/badge/Telethon-MTProto-1c93e3?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-Auxiliary_WebUI-009688?style=flat-square)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ed?style=flat-square)

[简体中文](./README.md) · **English**

[Screenshots](#screenshots) · [Features and Boundaries](#features-and-boundaries) · [Deployment](#deployment) · [Configuration](#configuration) · [Usage](#usage) · [Security](#security)

</div>

---

## Introduction

Channel Manager Bot (`chanel_manager_bot`) **v4.2** is a self-hosted Telegram channel and group management bot designed around its interactive **`/menu` inline control menu**. Administrators can adjust tag counts, toggle media type blacklists, hide forwarded sources, rebuild/pin tag directories, run media filters, and preview deduplication directly inside Telegram chats.

> [!NOTE]
> **Telegram Bot `/menu` is the primary daily interface.** The built-in FastAPI Web Admin panel (container port `8000`, default Compose mapping `1009:8000`) serves as an **auxiliary console** for initial configuration, `/health` inspection, and audit review.

## Screenshots

### Telegram Bot `/menu` Control Menu — Illustrative Mockups (Primary Interface)

<p align="center">
  <img src="./docs/screenshots/bot-menu-main.png" width="260" alt="Telegram Bot /menu Main Menu Mockup" />
  <img src="./docs/screenshots/bot-menu-filter.png" width="260" alt="Bot /start v4.2 and Media Filter Submenu Mockup" />
  <img src="./docs/screenshots/bot-menu-dedupe.png" width="260" alt="Media Blacklist and /media_dedupe Preview Mockup" />
</p>

<p align="center">
  <sub>Illustrative mockups rendered from the real Bot menu layout with sanitized placeholder data (not live production captures).</sub>
</p>

<details>
<summary>Expand Auxiliary Web Admin Screenshots (Desktop)</summary>

<br />

![Dashboard Overview](./docs/screenshots/dashboard.png)

![Media Deduplication Pipeline](./docs/screenshots/media-dedup.png)

![Source Cleanup Governance](./docs/screenshots/source-cleanup.png)

</details>

## Features and Boundaries

- **Interactive `/menu` Control Plane**: 13 inline actions covering tag count, media type blacklist, auto source hiding, batch history hiding, tag update, pinned directory, add tag, delete media by text, batch delete, text purge, and media filtering.
- **Idempotent Real-Time & Approximate History Deduplication**: Uses `file_unique_id` for real-time updates and attribute-based approximate matching (size + rounded duration + resolution, without downloading payloads) for `/media_dedupe preview|run|execute|pause|resume|cancel`.
- **Safety Boundaries**: Requires admin delete permissions in target chats; destructive actions require inline confirmation; approximate matching is not visual similarity; source cleanup defaults to `observe_only: true`.
- **Auxiliary Web Admin**: Optional FastAPI console for editing `config.json`, checking `/health`, and inspecting task/review/dead-letter queues.

## Deployment

```bash
cp config.json.example config.json
cp .env.example .env
mkdir -p data sessions backups

docker pull leduchuong/telegram_mediachanel_manager_bot:4.2
docker compose up -d
```

## Configuration

`config.json` is the single authoritative source for business settings; `.env` is reserved for container-level options (`LOG_LEVEL=INFO`).

| Setting | File | Purpose | Placeholder |
| :--- | :--- | :--- | :--- |
| `bot.dry_run` | `config.json` | Record delete candidates without deleting | `true` |
| `bot.delete_duplicates` | `config.json` | Enable automatic duplicate deletion | `false` |
| `bot.tag_count` | `config.json` | Default tag count (also tunable in `/menu`) | `3` |
| `source_cleanup.observe_only` | `config.json` | Keep source cleanup read-only | `true` |
| `web_admin.secret_key` | `config.json` | Auxiliary Web UI session secret | `change-me` |

## Usage

1. Add the Bot as an admin with delete-message permission in your target chat.
2. Send `/start` to verify version `4.2`, then send `/menu` to open the inline control menu.
3. Use `/media_dedupe preview` and `/media_dedupe execute <task_id>` for controlled historical deduplication.
4. Optionally open `http://<your-host>:1009` when you need the auxiliary Web Admin console.

## Security

> [!IMPORTANT]
> Never commit `config.json`, `.env`, `data/`, `sessions/`, or `backups/`. Replace default `secret_key` and password hashes immediately after first deployment.
