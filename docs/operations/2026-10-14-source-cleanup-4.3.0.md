# 来源清洗 4.3.0

## 根因及升级选择

旧容器使用 Bot API 的“复制后立即删除”，失败没有持久化阶段和稳定的重试身份。
48 小时日志中男男收藏清洗失败 2,087 次：1,927 次复制时原文不存在、159 次限流、1 次超时。
去重处理器先执行，可能已经删除重复原文；外部删除也会产生同类错误，现有日志不足以把全部原文消失归因于某一个处理器。
此外，gv 关闭 `delete_duplicates` 会连带跳过来源清洗，这是两个独立功能被错误耦合。
历史任务没有自动启动；采用用户会话读取、再把消息 ID 交给 Bot API 复制和删除，普通群跨账号 ID 不相同。
Bot API 还限制删除早于 48 小时的消息，不能承担完整历史清洗。

因此保留机器人管理命令，把内容处理统一到一个 MTProto 用户会话；实时和历史复用同一持久化账本。
仅增加 Bot API 重试或升级限流中间件无法修复普通群 ID、旧消息删除和超时后的重复复制问题。

## 修改前版本保存

源码基线已提交到 NAS `<git-remote>/chanel_manager_bot.git`。
`main` 初始提交为 `d73891582ddb80f038545fd6532bc01f847f528d`，标签 `pre-upgrade-4.3.0`。
`.env`、配置、会话、数据和备份不进入 Git。部署脚本另外对 SQLite 执行在线备份，并保存配置、环境、会话和容器信息。

## 工作方式

用户账号统一接收实时消息、盘点历史、精确去重与来源隐藏。机器人继续接受管理命令。
同群重复单条媒体保留已有无来源副本，否则保留最早资源；相册只整体去重，部分重复保留完整组合并记录说明。普通文字不去重。
复制使用 `ForwardMessagesRequest(drop_author=True, random_id=...)`，不会下载媒体。
复制前保存身份，服务端响应丢失后重用原 `random_id`；只有副本完整、内容与来源核验通过，才删除原文。
删除失败只补删；成员变化、置顶、内容保护、特殊媒体、权限不足或无法确认结果时保留原文并进入核对状态。
扫描、账号冷却、动作阶段与新旧消息映射均落库。普通群数据按账号隔离，禁止把用户消息 ID 交给 Bot API。
普通群相册按本群历史的前后消息补全，不能依赖跨会话共享消息 ID 的数字邻近；已加入 ID 大幅跳跃的回归测试。
历史重发会改变时间和链接，原来的反应、原链接以及别人已存在的回复关系不能迁移。论坛主题单独保留。

## 配置与操作

配置位于 `source_cleanup`：`enabled`、`account_id`、`chat_ids`、`observe_only`、`write_chat_ids`、`max_write_actions`、`auto_backfill`、`scan_interval`、`chat_rate`、`account_rate`。
首次部署观察模式开启；灰度写入上限为 50 个动作，范围为男男收藏。每群发送按成员计算，初值 15/分钟，账号总发送初值 30/分钟；这些是保守工程参数，以 Telegram 的 FloodWait 为最终依据。
管理入口 `/source_cleanup`，API `/api/source-cleanup`。页面显示权限、来源积压、重复组、扫描进度及待核对原因。
`/source_hide`、`/source_hide_all` 转为持久化任务；旧 Bot API 删除队列隔离，不直接迁移到用户账号。
全局暂停跨重启保留。单任务暂停阻止关联历史动作；取消只停止未开始的动作，已复制动作继续安全收尾。
修改账号会阻止旧任务恢复。登录、注销前必须停用用户运行时，避免两个客户端写同一 session。
电影群在最初诊断时用户账号不可访问。2026-10-14 新版运行时实时检查显示六个群组均可访问且具有删除管理权限；权限可能变化，以运行时周期检查为准。不可访问或权限不足会停止写入，恢复权限后周期检查恢复。

## 发布与回退

在 n97 执行 `python3 scripts/deploy_source_cleanup.py --dry-run` 查看操作，随后执行同一脚本去掉 `--dry-run`。
脚本先备份，再构建，停止旧写工作器并启动新镜像，验证环境/挂载、Healthy、HTTP 和用户运行时。失败恢复原镜像及配置并设置观察模式，保留新动作账本，不回退数据库快照。
单容器切换有短暂停机；不会同时启动两个使用同一会话的写工作器。
灰度观察后将 `observe_only` 改为 false；确认 50 个写动作及新旧映射后，设置 `write_chat_ids=chat_ids` 和 `max_write_actions=0`，通过已有配置重载 API 生效。
在任务中心持续观察积压。历史清洗低速完成，不以 HTTP 200 当作全部历史已经清洗完成。

## 官方依据

- Telegram 普通群消息 ID 不同账号不相同：<https://core.telegram.org/api/updates#message-id-sequences>
- 固定 random_id 服务端去重及 updateMessageID 恢复：<https://core.telegram.org/api/updates#updatemessageid-updates>
- drop_author 与原生复制：<https://core.telegram.org/method/messages.forwardMessages>
- Bot API 48 小时删除限制：<https://core.telegram.org/bots/api#deletemessage>
- MTProto 超级群删除权限与错误：<https://core.telegram.org/method/channels.deleteMessages>
- Bot API 批量复制会跳过部分消息：<https://core.telegram.org/bots/api#copymessages>
- Telethon 重试和 FloodWait：<https://docs.telethon.dev/en/stable/modules/client.html>

## 测试环境

`requirements-dev.txt` 提供测试依赖。原有页面测试使用 n97 的绝对目录，应在隔离 Linux 容器中把待测源码挂载到该路径再运行；不能让测试读生产中的旧源码。

隔离执行时使用 `env -u APP_ROOT`，避免镜像中的 `/app` 覆盖旧配置测试的临时目录。标签冲突测试原本依赖生产规则文件，已补入明确规则夹具；业务规则未改。

若已在隔离环境构建并测试镜像，可使用 `--reuse-image`；脚本先逐项核验运行源码与镜像哈希，再切换，避免重复构建受仓库登录状态影响。

## 已完成部署核验

- n97 新容器 `ddf7b336029a`，镜像 `telegram_mediachanel_manager_bot:4.3.0`。
- 容器 Healthy，健康接口 HTTP 200，用户运行时账号 `8443414122` 已连接；部署脚本确认环境变量和挂载与旧容器一致。
- 原 4.2.0 生产数据备份：`backups/pre-upgrade-4.3.0-20261014-112237`；最终修正版部署前账本备份：`backups/pre-upgrade-4.3.0-20261014-115609`。
- 最终候选版隔离 Linux 全套测试 308 项通过；3 条警告来自现有依赖弃用、Pydantic 字段命名和旧测试转义。
- 历史扫描断点已在重建容器后恢复。清洗前必须完整盘点本群，避免按不完整索引选取保留副本。
- 清洁且唯一的存量资源保留在索引中，不再进入无意义的 Telegram 回查队列。
- `/api/source-cleanup/verify?limit=50` 使用当前会话所有者只读核验已完成动作，检查原文消失、副本资源及复制内容/来源/相册完整性；核验被限流时保留结果并等待重新核验。

## 真实群组验收和正式启用

男男收藏完整盘点 59,559 条消息。50 个灰度动作全部完成：20 个来源隐藏、30 个重复删除，其中包含多成员相册的重复删除。
通过当前会话所有者回查 Telegram，50/50 原文已消失、保留副本仍存在且资源签名一致，20 个清洗副本的文字、实体、来源、主题、剧透和分组核验通过。
全部 50 个原文都早于 48 小时，确认实际历史删除链路不受旧 Bot API 删除窗口限制。
核验记录位于 n97 `data/source-cleanup-canary-verification-20261014.json`，权限 `600`，不进入 Git。

灰度发现的单成员残余相册会被 Telegram 复制为单条消息。已统一资源签名并只对多成员副本要求分组，保留已有 random_id、原 ID、目标 ID，不重新发送；14 个已有副本通过复验后正常补删原文。
账号冷却门槛前移到每个动作开始之前，读取重试不占用发送灰度额度。原文、权限或特殊消息核验失败时仍保留原文，不能为了进度绕过核验。

正式配置为六群 `write_chat_ids=chat_ids`、`max_write_actions=0`、`observe_only=false`；五个暂缓任务已恢复。
各群必须先完成首次盘点再执行写动作，实时消息期间会入持久化队列。历史积压继续限速处理；这次验收确认升级链路可用，不代表全部历史已经处理完毕。
