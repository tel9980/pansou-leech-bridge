# Changelog

## v0.7.1 — 2026-12-22

- `sendcode` 会说明验证码发到了哪里（Telegram App / 短信 / 语音），不再只说「已发送」；
  新增 `SENDCODE_FORCE_SMS=true` 强制走短信。


## v0.7.0 — 2026-12-22

### 可靠性
- 回执标题兜底加长标题门槛（`ACK_TITLE_MIN_CHARS`，默认 6 字）并可关闭
  （`ACK_TITLE_FALLBACK=false`），避免短标题误伤；待核对窗口按 `ACK_MAX_AGE_MINUTES`
  在 SQL 层过滤，不再被 500 条上限截断。
- FloodWait 超限不再直接放弃：记录 `next_attempt_at`，到期后自动重试。
- Telegram 会话失效（未授权/已吊销）立刻告警并退出，不再每轮空跑。
- 单个关键词搜索失败不影响其它关键词；pansou 不可达时告警。
- 告警增加 webhook（`ALERT_WEBHOOK_URL`）与本地文件（`ALERT_FILE`）兜底；
  新增启动告警、关键词连续空结果告警、去重库体积告警。

### 性能
- 搜索结果短期缓存（`SEARCH_CACHE_MINUTES`）。
- 发送间隔随机抖动（`SEND_JITTER_SEC`），多 chat 并发发送（`SEND_CONCURRENCY`）。
- 清理后自动 VACUUM（`DB_VACUUM_ON_PURGE`）；新增 `vacuum`、`backup <path>` 命令。

### 可观测性
- `/metrics` 增加轮次耗时、搜索耗时、发送失败原因、最近成功时间；
  `METRICS_TOKEN` 可选鉴权；`/healthz` 始终可用。
- `status` 默认对 URL 脱敏，`--show-url` 才输出原链接。

### 工程
- 拆分为 `pansou_bridge` 包（config/store/pansou/metrics/telegram/deliver/
  rounds/alerts/daemon/cli），`bridge.py` 保留为兼容入口。
- `pyproject.toml` 增加依赖声明与 `pansou-bridge` 控制台脚本。
- 测试 121 条，覆盖 92%。


## v0.6.0 — 2026-12-22

### 性能与正确性
- pansou 搜索改在后台线程执行（`asyncio.to_thread`），不再阻塞 daemon 事件循环。
- 关键词搜索节流/退避：`KEYWORD_SEARCH_INTERVAL_MIN`，同一关键词未到间隔就跳过，
  没搜到新链接的关键词自动延长下次搜索时间。
- bot 回报失败的链接可重试：`ACK_FAILED_RETRY_HOURS`，到期后 `failed` 重新进入发送流程。
- daemon 复用同一个 Telegram 客户端（不再每轮新建连接），告警也走同一连接。
- 标题去重忽略画质/字幕等质量词（4K、1080P、中字、国语…），避免同片不同版本漏判。
- 回执匹配增加兜底：bot 没按「回复」方式回消息时，按消息正文里的链接或标题匹配；
  回执只认 `ACK_MAX_AGE_MINUTES` 内的消息。
- 去重库增加 `(status, last_attempt_at)`、`(chat_id, status)` 复合索引。

### 功能
- 可选 `config.toml` 配置文件（键名=环境变量名，环境变量优先）。
- 可选 Prometheus 指标服务：`METRICS_PORT` / `METRICS_HOST`，提供 `/metrics` 与 `/healthz`。
- 连续失败告警带冷却（`ALERT_COOLDOWN_MINUTES`），恢复后发恢复通知。
- 日志链接脱敏（`LOG_REDACT_URLS`，默认开）。
- 依赖锁定：`requirements.lock.txt`（带哈希），Dockerfile 使用 `--require-hashes`。
- 镜像构建附带 SBOM 与 provenance（buildx `sbom`/`provenance`），CI 增加镜像 Trivy 扫描。
- mypy 覆盖测试代码；测试覆盖 92%。


## v0.5.0 — 2026-12-22

### 正确性（P0）
- 发送改为「先抢占再发送」：SQLite 事务（`BEGIN IMMEDIATE`）写入 `sending` 占位，
  成功后改 `done`/`pending`，失败回滚；进程崩溃后残留的 `sending` 超过
  `STALE_SENDING_MINUTES` 自动回收。
- 同一时刻只允许一个轮次运行（`<db_path>.lock` + `fcntl.flock`），并发的 `once`
  或 cron 重叠不会再重复发送。
- SQLite 开启 WAL、`busy_timeout=30s`、`synchronous=NORMAL`。
- 真正的重试队列：库里保存 `url/password/type/note`，每轮开头先处理到期的
  `pending` 记录，链接即使从搜索结果里消失也能重试（最多 `MAX_ATTEMPTS` 次）。
- 关键词公平：每轮轮转起点（`meta.keyword_rotation`），每个关键词有基础配额
  `max(1, MAX_PER_RUN // 关键词数)`，剩余预算再补发，避免第一个关键词吃满预算。

### 功能（P1）
- 优雅退出：daemon 捕获 SIGTERM/SIGINT，等当前轮结束再退出；compose 增加
  `stop_grace_period: 60s`。
- 配置校验（`Config.validate()`）：数值范围、日志级别/格式、模板占位符等错误
  启动即报，退出码 2。
- bot 回执闭环（可选，`ACK_ENABLED=true`）：记录发送的 `message_id`，每轮读取
  目标 chat 最近消息，按回复关系把链接标为 `acked`/`failed`。
- 多目标 chat（`TARGET_CHATS`）与按网盘类型路由（`ROUTE_BY_TYPE`）；去重表主键
  改为 `(url, chat_id)`。
- 跨网盘同片去重（`DEDUP_BY_TITLE=true`，同一 chat 内按归一化标题去重）。
- URL 归一化：去掉 `utm_*`、`from`、`spm` 等跟踪参数与末尾斜杠。
- pansou 请求失败重试 + 指数退避（`PANSOU_RETRIES`）；Telegram `FloodWait`
  在 `FLOOD_WAIT_MAX_SEC` 内自动等待重试一次，超过则放弃该链接。
- 手动补发命令 `send <url> [password]`；`status` 输出增加 pending/failed 列表、
  待重试数、按关键词统计。
- 自动清理过期记录（`DEDUP_TTL_DAYS`）；连续失败告警（`ALERT_AFTER_FAILED_ROUNDS`）。

### 工程（P2）
- 支持 `<NAME>_FILE` 形式注入敏感配置（Docker secrets）。
- `LOG_FORMAT=json` 输出 JSON 行日志。
- 测试扩展到 54 个，覆盖率约 71%（CI 门槛 65%）；新增 ruff、mypy 检查与配置
  （`pyproject.toml`）。
- Dependabot（pip / github-actions / docker）；CI 增加 Trivy 文件系统扫描。
- 镜像基础镜像升级到 `python:3.12-slim`；CI 使用 Python 3.12。
- 推送 `v*` tag 时自动创建 GitHub Release（`softprops/action-gh-release`）。
- 旧版去重库自动迁移（补列、重建复合主键，老记录保持 `done`）。

## v0.4.0
- 去重库增加 `status/attempts/last_attempt_at`；`pending` 重试窗口、`MAX_ATTEMPTS`。
- 新增 `status`、`ping` 命令；Docker `HEALTHCHECK`。
- 测试套件（pytest）、Dockerfile/compose 加固（read_only、cap_drop 等）。
- GitHub Actions 多架构镜像构建（amd64 + arm64）。

## v0.3.0 及更早
- 基础功能：pansou 搜索 → Telegram 发 `/mirror`，SQLite 去重，`sendcode`/`login`/`check`/`search`/`once`/`daemon`。
