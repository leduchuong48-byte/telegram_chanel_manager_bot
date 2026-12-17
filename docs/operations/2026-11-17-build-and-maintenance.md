# 构建与清理说明（n97，2026-11-17）

项目：`<project-root>`。

## 目录职责

- `app/`：Web 路由、服务、模板；`tg_media_dedupe_bot/`：机器人和业务逻辑。
- `scripts/`：部署、治理、诊断维护命令；`utils/`：密码生成等辅助工具。
- `tests/`、根目录 `test_web_admin.py`：正式测试及手工 HTTP 验证入口，保留。
- `docs/`：设计、运维、发布和验收记录，保留可追溯资料。
- `data/`、`sessions/`、`backups/`、`config.json`、`.env`：运行状态及私密配置，不入 Git 或 Docker 构建上下文。

## 完整构建

`docker build --builder default -t telegram_mediachanel_manager_bot:<新版本> .`

Dockerfile 使用同一摘要固定的 Python 3.11 基础镜像分离依赖构建和运行阶段；运行阶段没有 gcc/libc6-dev。运行时依赖由 `requirements.txt`、`requirements-scan.txt` 声明，完整已解析版本记录在 `requirements.lock`，构建时作为约束使用。开发依赖仍只在 `requirements-dev.txt`。

更新直接依赖时，先独立解析并更新生产约束文件，执行 pip check、构建和测试。基础镜像摘要更新也需独立验证。本次实际只验证 n97 amd64，未宣称 arm64 已通过。PyPI 安装仍依赖网络，未制作离线 wheel 仓库。

## 源码增量构建

`docker build --builder default -f Dockerfile.release -t telegram_mediachanel_manager_bot:<新版本> .`

该入口默认使用本机正式版 4.9.0 作为运行时基础，`BASE_IMAGE` 可覆盖为已验证版本。它只更新源码，不能用于依赖变更；基础版本须保留。使用前核对基础镜像身份，4.9.0 的本次 ID 是 `sha256:e359c911dc980d1136a378e58da6d5697c9f6ab097ffaeaab9c61e2c6b90bc32`。

## 当前部署与回滚

正式 Compose 服务仍使用 4.9.0，端口 1009，所有环境变量、挂载保持原样。本次不停止、不重建、不切换正式服务。保留 4.8.4 回滚镜像；它通过依赖检查、关键导入和无网络无数据挂载的 HTTP 路由检查，未进行带生产会话的实切回滚。生产数据库结构回退兼容性尚未实际验证。

`run.sh` 是本地机器人 CLI 入口，默认 `.venv/bin/python`，可用 `PYTHON` 指定解释器；Web 服务仍由 Compose 启动 `web_app.py`。

## 恢复依据及清理边界

本次恢复文件在 n97 的 `<private-backup-dir>/20261117/`（私有目录）：Git bundle、原始工作区和暂存区补丁、源码/配置快照、文件摘要、镜像与容器初始清单、逐项删除记录、构建和测试日志。该目录包含私密配置，不能提交、上传或加入构建上下文。源码快照不包含数据库、会话和 49 GB 业务备份，不是业务数据全量备份。

Git 流程遵循 nas-git；未创建提交、未推送、未重写历史、未改分支。恢复时先审阅具体文件与补丁，避免覆盖原有未提交工作；本次禁止无差别 reset/clean。

所有数据卷和持久化挂载均保留。共享构建缓存、归属不明的镜像、其他项目和未知历史备份均保留。清理仅处理已确认的本项目旧镜像、已归档且无源码引用的四份旧配置副本、忽略的字节码/测试缓存和 AppleDouble 元数据。
