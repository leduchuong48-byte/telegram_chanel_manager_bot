<div align="center">

# Telegram 频道与群组媒体管家（Channel Manager Bot）

**以 Telegram Bot `/menu` 交互式主控菜单为核心的频道/群组媒体去重、标签治理与来源清洗机器人（附 Web 辅助管控台）**

![Version](https://img.shields.io/badge/Version-4.2-0a78ea?style=flat-square)
![Telegram Bot](https://img.shields.io/badge/Telegram_Bot-%2Fmenu_Control-26a5e4?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11-3776ab?style=flat-square)
![Telethon](https://img.shields.io/badge/Telethon-MTProto-1c93e3?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-Auxiliary_WebUI-009688?style=flat-square)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ed?style=flat-square)

**简体中文** · [English](./README_en.md)

[Bot 菜单预览](#界面预览) · [解决什么问题](#解决什么问题) · [核心能力与边界](#核心能力与边界) · [部署方式](#部署方式) · [配置说明](#配置说明) · [安全说明](#安全说明)

</div>

---

## 项目介绍

Channel Manager Bot（`chanel_manager_bot`）是一套面向自托管 Telegram 频道与群组管理员的媒体治理机器人，当前统一发行版本为 **v4.2**。日常运维以 **Telegram 聊天内 `/menu` 交互式主控菜单** 为核心入口——在群组或管理员私聊中点按内联按钮即可完成补标签数量调整、媒体黑名单切换、自动隐藏来源、标签更新、置顶目录、批量清理与按大小/时长/类型做媒体筛选。

> [!NOTE]
> **Bot `/menu` 是主要日常操作入口**，手机端与桌面端 Telegram 均可直接点选；内置的 FastAPI Web 管控台（端口 `8000`，默认 Compose 映射 `1009:8000`）定位为**辅助管理面板**，用于初始配置维护、健康探针观测、大批量去重预演与审计排查。

## 界面预览

### Telegram Bot `/menu` 主控菜单示意图（主入口）

<p align="center">
  <img src="./docs/screenshots/bot-menu-main.png" width="260" alt="Telegram Bot /menu 主控菜单示意图" />
  <img src="./docs/screenshots/bot-menu-filter.png" width="260" alt="Bot /start v4.2 与媒体筛选子菜单示意图" />
  <img src="./docs/screenshots/bot-menu-dedupe.png" width="260" alt="媒体类型黑名单与 /media_dedupe 预演示意图" />
</p>

<p align="center">
  <sub>以上为交互<b>示意图</b>（依据代码真实菜单结构与脱敏占位数据渲染，非生产环境实拍）：左为 <code>/menu</code> 13 项内联主控菜单，中为 <code>/start</code>（v4.2）与「媒体筛选」子菜单，右为「媒体类型黑名单」与 <code>/media_dedupe preview</code> 预演回执。</sub>
</p>

<details>
<summary>展开查看 Web 辅助管控台截图（桌面端辅助功能）</summary>

<br />

Web 管控台作为辅助运行面，适合在初次部署、配置编辑或批量核验时使用：

- **控制台总览**：![控制台总览](./docs/screenshots/dashboard.png)
- **媒体文件去重流水线**：![媒体文件去重](./docs/screenshots/media-dedup.png)
- **来源清洗与准入控制**：![来源清洗与准入控制](./docs/screenshots/source-cleanup.png)

</details>

## 解决什么问题

- **手机端日常管群不想切后台**：管理员在 Telegram 频道/群组内发现重复媒体、垃圾纯文本或需要更新标签目录时，直接发送 `/menu` 点按按钮即可处理，无需打开浏览器。
- **跨渠道重复转发与冗余媒体堆积**：结合实时 `file_unique_id` 幂等去重与免下载近似属性去重，避免大频道全量下载算哈希的高昂流量和磁盘成本。
- **清理动作风险高、容易丢标签或误删说明**：支持先保存/合并说明与末尾标签、二次复扫验收，并对正文、回复或置顶保护冲突项默认保留。
- **多群来源清洗难控制边界**：内置来源自动隐藏开关与历史批量隐藏，默认只读观察，显式授权后才允许写入。

## 核心能力与边界

### `/menu` 主控菜单功能一览

| 菜单按钮 / 命令 | 核心能力 | 实现边界与保护机制 |
| :--- | :--- | :--- |
| **补标签数量 / 新建标签** | 一键调整单条媒体补齐标签上限，或快速向标签库新增标签 | 变更持久化写入配置/数据库，立即对后续任务生效 |
| **媒体类型黑名单** | 勾选需要自动拦截清理的媒体类型（音频、贴纸、动图、文档等） | 需授予 Bot 删除消息管理员权限；群组场景按需关闭 Privacy Mode |
| **自动隐藏来源 / 批量隐藏** | 实时自动隐藏转发来源，或对当前群组 / 全部管理群组（管理员私聊）批量隐藏历史来源 | 依赖 Telethon MTProto 会话与显式准入白名单，遵循频道与账号双层限速 |
| **标签更新 / 置顶目录** | 清理黑名单与文本并补齐标签后重建目录；或直接置顶已有标签目录而无需重写历史 | `/tag_rebuild all` 与 `/tag_update` 与媒体去重衔接，等待验收后更新目录 |
| **删除特定媒体 / 批量删除 / 清理纯文字** | 按说明文本精准删媒体（不误删纯文字）、从最新起删指定条数、或清理纯文字消息 | 危险动作均带二次「确认 / 取消」内联按钮保护 |
| **媒体筛选** | 按媒体大小（MB）、时长（分钟）、媒体类型与纯文字开关筛选并清理不符合项 | 附带说明先保存并验证，再删除旧媒体 |
| **`/media_dedupe` 去重指令** | 支持 `preview` / `run` / `status` 及 `execute\|pause\|resume\|cancel <任务ID>` | 近似属性匹配（大小+取整时长+分辨率）不等同于视觉画面相似度识别 |
| **Web 辅助管控台（可选）** | 提供 `config.json` 编辑器、健康探针 `/health`、任务日志、复核与死信队列 | 仅作辅助运维界面；核心日常操作全部可在 Bot `/menu` 完成 |

### 工作链路概览

```mermaid
flowchart LR
    A["管理员在 Telegram 发送 /menu"] --> B["Bot 内联菜单交互 (主入口)"]
    B --> C["标签维护 / 黑名单 / 媒体筛选 / 批量清理"]
    B --> D["/media_dedupe 近似属性去重与复扫验收"]
    B --> E["来源隐藏与 MTProto 历史扫描"]
    C & D & E --> F["SQLite 幂等存储 & config.json"]
    G["FastAPI Web 管控台 (辅助功能)"] -. 配置/健康观测/审计 .-> F
```

## 部署方式

### 1. 准备配置文件

```bash
cp config.json.example config.json
cp .env.example .env
mkdir -p data sessions backups
```

编辑 `config.json`，填入 Bot Token 与管理员配置，并务必替换默认的 `web_admin.secret_key` 与密码哈希。

### 2. Docker Compose 部署（推荐）

直接拉取 Docker Hub 预构建镜像（`linux/amd64`）并启动：

```bash
docker pull leduchuong/telegram_mediachanel_manager_bot:4.2
docker compose up -d
```

如需从源码自行构建：

```bash
docker build -t leduchuong/telegram_mediachanel_manager_bot:4.2 .
docker compose up -d
```

检查容器健康状态与离线自检：

```bash
docker ps --filter name=telegram_mediachanel_manager_bot --format "table {{.Names}}	{{.Image}}	{{.Status}}"
docker exec telegram_mediachanel_manager_bot /opt/venv/bin/python /usr/local/bin/selfcheck.py
```

### 3. 本地 Python 运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-scan.txt -c requirements.lock
python3 web_app.py
```

## 配置说明

业务配置的唯一权威源为 `config.json`；`.env` 仅保留容器级兼容项（如 `LOG_LEVEL`）。

| 配置路径 / 变量 | 来源 | 说明 | 示例占位值 |
| :--- | :--- | :--- | :--- |
| `bot.dry_run` | `config.json` | 是否仅记录待删队列而不实际删除 | `true` |
| `bot.delete_duplicates` | `config.json` | 是否允许自动删除重复媒体 | `false` |
| `bot.tag_count` | `config.json` | 默认补标签数量（也可在 `/menu` 调整） | `3` |
| `bot.target_chat_ids` | `config.json` | 受管目标群组/频道 ID 列表 | `[]` |
| `source_cleanup.observe_only` | `config.json` | 来源清洗只读观察开关 | `true` |
| `database.path` | `config.json` | SQLite 持久化数据库路径 | `./data/bot.db` |
| `web_admin.secret_key` | `config.json` | Web 辅助面板会话签名密钥 | `change-me` |
| `LOG_LEVEL` | `.env` | 容器日志级别 | `INFO` |

## 使用方式

1. 将 Bot 加入目标群组/频道并授予「删除消息」管理员权限（群组按需关闭 Privacy Mode）。
2. 在群内或管理员私聊中发送 `/start` 确认版本为 `4.2`，随后发送 `/menu` 打开主控菜单。
3. 直接通过 `/menu` 内联按钮调整「补标签数量」「媒体类型黑名单」「自动隐藏来源」或进入「媒体筛选」「标签更新」「置顶目录」。
4. 需要全量历史去重时，发送 `/media_dedupe preview` 生成预演计划，确认无误后执行 `/media_dedupe execute <任务ID>`。
5. 如需查看健康探针、任务日志或可视化编辑 `config.json`，可按需访问辅助 Web 管控台 `http://<your-host>:1009`。

## 安全说明

> [!IMPORTANT]
> 严禁将真实 `config.json`、`.env`、`data/`、`sessions/` 与 `backups/` 提交至 Git 仓库或打入 Docker 镜像。

> [!WARNING]
> 首次部署后请立即替换默认 `secret_key` 与管理员密码哈希；新接入频道建议先保持 `dry_run: true` 与 `observe_only: true`，预演核对后再放行删除操作。
