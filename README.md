# pansou-leech-bridge —— 使用教程

把 [pansou](https://github.com/fish2018/pansou) 搜到的网盘分享链接，自动发送给 [mirror-leech-telegram-bot](https://github.com/anasty17/mirror-leech-telegram-bot)，让 bot 开始搬运。它是「搜 → 搬 → 存管 → 找回」全链路里缺的那块胶水。

```
pansou /api/search ──> bridge ──"/mirror <url>"──> Telegram chat ──> mirror-leech-bot ──> 网盘 / Telegram
```

- **仓库**：https://github.com/tel9980/pansou-leech-bridge
- **镜像**：`ghcr.io/tel9980/pansou-leech-bridge:latest`（另有 `:main` / `:sha-xxx` 固定版本标签）；同时提供 `linux/amd64` 与 `linux/arm64`（群晖、树莓派等 ARM 设备可直接拉取）
- **协议**：MIT

> **只用 Dockge / 不会敲命令行？** 直接看 [README-Dockge.md](README-Dockge.md)，全程图形界面复制粘贴，无需终端。

---

## 目录

1. [它能做什么 / 不能做什么](#1-它能做什么--不能做什么)
2. [工作原理](#2-工作原理)
3. [前置条件](#3-前置条件)
4. [快速开始（Docker，推荐）](#4-快速开始docker推荐)
5. [命令参考](#5-命令参考)
6. [配置参数全表](#6-配置参数全表)
7. [常见场景配方](#7-常见场景配方)
8. [运维：去重库、日志、升级](#8-运维去重库日志升级)
9. [本地直跑（不用 Docker）](#9-本地直跑不用-docker)
10. [常见问题排查](#10-常见问题排查)
11. [安全与合规](#11-安全与合规)
12. [完整方案上下文](#12-完整方案上下文)

---

## 1. 它能做什么 / 不能做什么

**能做**
- 定时或手动按关键词调用 pansou 搜索，把结果里的网盘链接去重后发到指定 Telegram 群/频道。
- 一条链接只发一次（SQLite 去重库持久化，容器重启不重复）。
- 支持 pansou 的 JWT 鉴权、频道/插件/网盘类型/关键词过滤、代理、限量与限速。

**不能做**
- 不下载、不上传、不破解网盘——搬运由 `mirror-leech-bot` 完成，本脚本只负责「发命令」。
- 不自己启动 pansou 或 bot——两者需先部署好。
- **必须用 Telegram 用户账号发消息**：Telegram 的 bot 之间不能互相发命令，所以 bridge 借用的是「你自己的账号」会话，不是另一个 bot。

> 一句话定位：你本来要在 pansou 网页看到链接后，手动复制到 Telegram 群发 `/mirror <url>`；bridge 把这一步自动化了。

---

## 2. 工作原理

每一轮（命令 `once`，或 `daemon` 的一次循环）：

1. `POST {PANSOU_URL}/api/search`，body 含 `kw`、`res`、`src`、`refresh` 及可选的 `channels`/`plugins`/`cloud_types`/`filter`。
2. 从返回的两处结构提取链接：`merged_by_type[类型][].url` 与 `results[].links[].url`，合并后按 URL 去重。
3. 逐条查 SQLite 去重库 `sent` 表，跳过已发链接（状态 `done`，或 `pending` 且还在重试窗口内）。
4. 通过 Telethon 用户会话，向 `TARGET_CHAT` 发送 `{BOT_COMMAND} <url>`（默认 `/mirror <url>`；可用 `BOT_COMMAND_TEMPLATE` 自定义，见下），每条之间间隔 `SEND_INTERVAL_SEC` 秒，达到 `MAX_PER_RUN` 条即停。
5. 发送成功后把 URL 记入去重库；失败则计数并继续下一条，不中断整轮，失败的链接不记录、下一轮会再试。

`daemon` 模式下按 `INTERVAL_SEC` 秒循环，每轮遍历 `KEYWORDS` 里的全部关键词，`MAX_PER_RUN` 是整轮共享的发送预算。

---

## 3. 前置条件

| 前置项 | 怎么拿 / 怎么配 | 必需？ |
|---|---|---|
| pansou 服务 | 已部署且 `/api/health` 可访问；`ENABLED_PLUGINS` 在 pansou 端已显式启用，否则搜不到任何结果 | ✅ |
| mirror-leech-bot | 已部署并加入目标群/频道；能响应 `/mirror` 命令 | ✅ |
| 目标 chat id | 把 bot 和你的用户账号都拉进一个群/频道，向 [@getidsbot](https://t.me/getidsbot) 转发消息查 id（群/频道以 `-100` 开头） | ✅ |
| Telegram API 凭据 | 到 [my.telegram.org](https://my.telegram.org/apps) 创建应用，拿 `api_id`、`api_hash` | ✅（登录阶段） |
| Telegram 用户账号 | 用于 `login` 生成会话；需能访问目标 chat | ✅ |
| 代理 | 国内直连 Telegram 通常不通，需 SOCKS5/HTTP 代理 | 视网络环境 |
| pansou JWT | pansou 开启 `AUTH_ENABLED` 时才需要 `PANSOU_TOKEN` | 视 pansou 配置 |
| Docker / Python 3.10+ | 二选一；Docker 最省事 | ✅ |

> 如果你的目标是「搬运到 Telegram 而不是网盘」，在 mirror-leech-bot 里设 `DEFAULT_UPLOAD="tg"` 和 `LEECH_DUMP_CHAT=<目标 chat id>`，并把本项目的 `BOT_COMMAND` 改为 `/leech`。具体见文末 C 方案教程。

---

## 4. 快速开始（Docker，推荐）

### Step 1：准备目录与配置文件

```bash
mkdir pansou-leech-bridge && cd pansou-leech-bridge
curl -fsSL https://raw.githubusercontent.com/tel9980/pansou-leech-bridge/main/config.example.env -o .env
curl -fsSL https://raw.githubusercontent.com/tel9980/pansou-leech-bridge/main/docker-compose.yml -o docker-compose.yml
```

编辑 `.env`，至少填这四项：

```ini
PANSOU_URL=http://127.0.0.1:8888   # Docker 里 127.0.0.1 指容器自身，见下方说明
KEYWORDS=速度与激情,凡人修仙传
TARGET_CHAT=-1001234567890
API_ID=1234567
API_HASH=your_api_hash
PROXY=socks5://127.0.0.1:1080      # 国内访问 Telegram 一般需要
```

> **容器网络提示**：`PANSOU_URL` 不能填容器视角的 `127.0.0.1`。
> - pansou 跑在宿主机：填宿主机局域网 IP，如 `http://192.168.1.10:8888`；或用 `network_mode: host` 时 `127.0.0.1` 才有效。
> - pansou 在同一个 `docker compose` 网络里：填服务名，如 `http://pansou:8888`。
> - 同理，`PROXY` 的代理地址也必须是容器能访问到的地址。

### Step 2：登录一次，拿到 `TELETHON_SESSION`

bridge 需要一个 Telegram **用户会话**来发命令。现在登录也可以**全程不改代码、只靠两行配置**完成，不一定要在终端交互输入。

**非交互登录（Docker / Dockge 推荐）**：

```bash
# 先在 .env 填好 PHONE=+8613800138000，然后：
docker compose run --rm bridge sendcode     # ① 请求验证码
# Telegram App 收到验证码后，在 .env 填 LOGIN_CODE=12345（及日志里的 PHONE_HASH），然后：
docker compose run --rm bridge login       # ② 完成登录
```

`login` 成功后打印：

```
=== LOGIN OK ===
User: 12345678 (your_name)
TELETHON_SESSION (copy this whole line into .env):
TELETHON_SESSION=1AaBcDeFg...（一长串）
=== END ===
```

把 `TELETHON_SESSION=` 那整行复制到 `.env`，并把 `LOGIN_CODE` 清空。这样容器无需挂载 session 文件，直接读字符串会话。开了 2FA 的账号若提示，再填 `TWOFA_PASSWORD` 重跑一次 `login`。

**交互式登录（本机终端兜底）**：填好 `API_ID`/`API_HASH` 后运行 `python3 bridge.py login`，按提示输入手机号、验证码（开了 2FA 再输密码）。

> **备选**：留空 `TELETHON_SESSION`，`login` 会在 `./data/bridge.session` 生成文件会话；`docker-compose.yml` 已挂载 `./data`，也能直接用。
> **只用 Dockge 图形界面？** 看 [README-Dockge.md](README-Dockge.md)，全套连 `sendcode`/`login` 都只需改 yaml、点 Save/Start，不碰终端。

### Step 3：按顺序验证三步（强烈建议别跳过）

```bash
# ① 只搜 pansou，不需要 Telegram —— 确认关键词有结果
docker compose run --rm bridge search

# ② 自检：pansou 健康 + Telegram 授权 + 目标 chat 可访问
docker compose run --rm bridge check

# ③ 干跑：完整走搜索→去重→发送逻辑，但只打印不真发
DRY_RUN=true docker compose run --rm bridge once
```

三步都符合预期，再启动常驻服务。

### Step 4：正式启动

```bash
docker compose up -d
docker compose logs -f bridge
```

或者直接用 `docker run`：

```bash
docker run -d --name bridge \
  --env-file .env \
  -v "$(pwd)/data:/app/data" \
  ghcr.io/tel9980/pansou-leech-bridge:latest daemon
```

看到类似日志即正常工作：

```
INFO bridge: daemon started: interval=3600s keywords=['速度与激情', '凡人修仙传']
INFO bridge: searching keyword='速度与激情'
INFO bridge: got 12 unique links
INFO bridge: sent: https://pan.baidu.com/s/xxxx
INFO bridge: round done: sent=10 skipped=2 failed=0
```

> 干跑（`DRY_RUN=true`）**不会**写入去重库，正式启动后这些链接会被重新发送一轮。

---

## 5. 命令参考

| 命令 | 作用 | 需要 Telegram 会话？ |
|---|---|---|
| `sendcode` | 非交互登录第 1 步：请求 Telegram 验证码（填 `PHONE` 后运行） | 它会创建会话 |
| `login` | 非交互登录第 2 步：用 `.env` 的 `LOGIN_CODE` 完成登录并打印 `TELETHON_SESSION`；不填 `LOGIN_CODE` 时退化为交互式登录 | 它会创建会话 |
| `check` | 检查 pansou `/api/health`、Telegram 授权、目标 chat 可访问；不发送任何消息 | ✅（`DRY_RUN=true` 时跳过 Telegram 检查） |
| `search` | 逐个关键词调用 pansou，把结果以 JSON 打印到 stdout | ❌ |
| `once` | 跑一轮：搜索 → 去重 → 发送，然后退出（适合 cron / GitHub Actions 定时任务） | ✅ |
| `daemon` | 每 `INTERVAL_SEC` 秒跑一轮，每轮遍历全部关键词，常驻（Docker 默认命令） | ✅ |
| `status` | 打印去重库统计（总数、各状态数量、最近记录、DB 大小、待重试条数）的 JSON | ❌ |
| `ping` | 只读探测去重库是否可访问，成功打印 `PONG`；Docker `HEALTHCHECK` 用它 | ❌ |

```bash
docker compose run --rm bridge <命令>        # compose 方式
docker run --rm --env-file .env ghcr.io/tel9980/pansou-leech-bridge:latest <命令>
```

退出码：`0` 成功，`2` 配置缺失或运行错误，`130` 用户中断（Ctrl+C）。

> `daemon` 中某一轮搜索或发送失败不会让进程退出，会记录错误日志并在 `INTERVAL_SEC` 后继续下一轮。

---

## 6. 配置参数全表

所有配置通过环境变量传入；`ENV_FILE` 可指定 `.env` 路径（默认当前目录 `.env`）。**真实环境变量优先级高于 `.env`**，所以 `DRY_RUN=true docker compose run --rm bridge once` 这类临时覆盖始终生效。

### pansou 与搜索

| 变量 | 默认 | 说明 |
|---|---|---|
| `PANSOU_URL` | `http://127.0.0.1:8888` | pansou 服务地址（末尾斜杠自动去掉） |
| `PANSOU_TOKEN` | 空 | pansou JWT；开启 `AUTH_ENABLED` 时必填，以 `Bearer <token>` 发送 |
| `KEYWORDS` | 空 | 搜索关键词，英文逗号分隔；`once`/`daemon` 必填，每轮全部遍历 |
| `CLOUD_TYPES` | 全部 | 限定网盘类型，如 `baidu,quark,aliyun,115` |
| `CHANNELS` | pansou 默认 | 限定 telegram 频道，如 `tgsearchers7,tgsearchers3` |
| `PLUGINS` | pansou 默认 | 限定 pansou 插件，如 `labi,zhizhen,shandian,duoduo,muou` |
| `FILTER_INCLUDE` | 空 | 标题/备注须包含这些词之一（OR 关系） |
| `FILTER_EXCLUDE` | 空 | 标题/备注排除含这些词的条目（OR 关系） |
| `SRC` | `all` | pansou 搜索来源参数 |
| `RES` | `merge` | pansou 结果模式，默认合并 |
| `REFRESH` | `false` | 是否让 pansou 刷新搜索结果 |
| `REQUEST_TIMEOUT` | `60` | pansou HTTP 请求超时（秒） |

### Telegram 发送

| 变量 | 默认 | 说明 |
|---|---|---|
| `TARGET_CHAT` | 空 | 发命令的目标 chat id（`-100` 开头），发送类命令必填 |
| `BOT_COMMAND` | `/mirror` | `/mirror` = 搬运到网盘；`/leech` = 下载并上传到 Telegram |
| `BOT_COMMAND_TEMPLATE` | 空 | 自定义发送内容模板，如 `/mirror {url} {password}`；可用占位符 `{command}` `{url}` `{password}` `{type}` `{note}`。留空则发送 `{BOT_COMMAND} <url>` |
| `API_ID` / `API_HASH` | 空 | my.telegram.org 应用凭据；`sendcode`/`login` 与文件会话必需 |
| `PHONE` | 空 | 登录手机号，如 `+8613800138000`；不填则交互式询问 |
| `LOGIN_CODE` | 空 | Telegram 发到 App 的验证码，`login` 非交互登录时必填（用完请清空） |
| `PHONE_HASH` | 空 | `sendcode` 输出的哈希，`login` 时按需填入 |
| `TWOFA_PASSWORD` | 空 | 账号开启两步验证时的密码，登录提示 2FA 才填 |
| `TELETHON_SESSION` | 空 | 字符串会话，容器推荐；设了就不需要 `API_ID`/`API_HASH`/session 文件 |
| `SESSION_PATH` | `./data/bridge` | 文件会话路径前缀（实际生成 `<PATH>.session`） |

### 运行行为

| 变量 | 默认 | 说明 |
|---|---|---|
| `MAX_PER_RUN` | `10` | 每轮最多发送条数，防止刷屏与风控 |
| `SEND_INTERVAL_SEC` | `2` | 相邻两条发送间隔（秒） |
| `INTERVAL_SEC` | `3600` | `daemon` 两轮之间的间隔（秒） |
| `DRY_RUN` | `false` | `true` 时只打印要发的命令，不真发、不写去重库 |
| `PENDING_RETRY_HOURS` | `0` | `>0` 时，发送成功的记录先标为 `pending`，超过这么多小时后自动重发；`0` = 不重发（默认） |
| `MAX_ATTEMPTS` | `3` | 配合 `PENDING_RETRY_HOURS`：单条链接最多发送几次，达到后标为 `done` |
| `DEDUP_TTL_DAYS` | `0` | 去重库自动清理超过这么多天的记录；`0` = 不清理 |
| `ALERT_AFTER_FAILED_ROUNDS` | `3` | `daemon` 连续失败这么多轮后向 `TARGET_CHAT` 发一条告警；`0` = 关闭 |
| `DB_PATH` | `./data/bridge.db` | SQLite 去重库路径 |
| `PROXY` | 空 | `socks5://host:port`、`socks5h://...` 或 `http://host:port`；`socks5h` 自动按 `socks5` 处理 |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `ENV_FILE` | `.env` | 自定义 `.env` 文件路径 |

> **关于提取码**：默认只发 `{BOT_COMMAND} <url>`，pansou 结果里的 `password` 不会自动拼进去。需要把提取码一起发给 bot 时，用 `BOT_COMMAND_TEMPLATE` 自定义，例如 `BOT_COMMAND_TEMPLATE=/mirror {url} {password}`（你的 bot 需支持该格式）。
>
> **关于重试**：Telegram 发送成功只代表「命令已发出」，不代表 bot 真的搬运成功（bot 不会回执）。默认 `PENDING_RETRY_HOURS=0` 不重发，避免同一条链接被重复下载；如果你接受重复风险、更怕漏搬，可设 `PENDING_RETRY_HOURS=6`、`MAX_ATTEMPTS=2`。

---

## 7. 常见场景配方

### 7.1 只搬运到 Telegram（而非网盘）

在 mirror-leech-bot 侧设 `DEFAULT_UPLOAD="tg"` 且 `LEECH_DUMP_CHAT=<chat id>`；bridge 侧：

```ini
BOT_COMMAND=/leech
TARGET_CHAT=-1001234567890
```

### 7.2 定时跑一次（cron / GitHub Actions，不常驻容器）

宿主机 crontab 每小时第 5 分钟跑一轮：

```cron
5 * * * * cd /opt/pansou-leech-bridge && /usr/bin/docker compose run --rm bridge once >> /var/log/bridge.log 2>&1
```

### 7.3 只搜网盘链接、不发命令（配合人工筛选）

```bash
docker compose run --rm bridge search > result.json
# 或
DRY_RUN=true docker compose run --rm bridge once
```

`search` 输出形如：

```json
{
  "keyword": "速度与激情",
  "count": 3,
  "links": [
    {"url": "https://pan.baidu.com/s/xxx", "password": "", "type": "baidu", "note": "..."}
  ]
}
```

### 7.4 严格过滤，避免搬运无关内容

```ini
FILTER_INCLUDE=合集,全集,4K
FILTER_EXCLUDE=预告,花絮,样片
CLOUD_TYPES=quark,baidu
MAX_PER_RUN=3
SEND_INTERVAL_SEC=5
```

### 7.5 国内服务器走代理

```ini
PROXY=socks5://user:pass@127.0.0.1:1080
```

代理同时作用于 pansou 请求和 Telegram 会话；地址要写容器可访问的 IP（别写 `127.0.0.1` 除非使用 host 网络）。

---

## 8. 运维：去重库、日志、升级

### 去重库

SQLite 文件默认在 `./data/bridge.db`，表结构：

```sql
CREATE TABLE sent (
    url TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending / done / failed
    attempts INTEGER NOT NULL DEFAULT 1,
    sent_at TEXT NOT NULL,     -- 首次发送时间（UTC ISO）
    last_attempt_at TEXT,      -- 最近一次发送时间
    keyword TEXT,
    chat_id TEXT
);
```

状态含义：

- `pending`：已发送，但还没到重试窗口或还没用完 `MAX_ATTEMPTS`；仅当 `PENDING_RETRY_HOURS > 0` 时出现。
- `done`：不再发送（已成功且不重试，或重试次数用完）。
- `failed`：预留状态，当前版本不会写入。

旧版本升级上来的数据库会自动迁移：老记录一律标为 `done`，不会被重复发送。

查看已发送数量与最近记录（`status` 命令直接输出 JSON）：

```bash
docker compose run --rm bridge status
sqlite3 data/bridge.db "SELECT COUNT(*) FROM sent;"
sqlite3 data/bridge.db "SELECT sent_at, keyword, url FROM sent ORDER BY sent_at DESC LIMIT 10;"
```

想让某批链接重发：删除对应行（或 `DELETE FROM sent;` 清空全部）。**清空前先停容器**，避免并发写锁。

### 日志

```bash
docker compose logs -f bridge
docker compose logs --tail=200 bridge
```

把 `LOG_LEVEL=DEBUG` 加进 `.env` 可看到每条候选链接与跳过原因：

```
DEBUG bridge: skip (done): https://pan.baidu.com/s/xxx
DEBUG bridge:   [quark] https://pan.quark.cn/s/yyy ...
```

### 更新镜像

```bash
docker compose pull
docker compose up -d
```

需要固定版本时，把 `docker-compose.yml` 里的 `image` 从 `:latest` 改为 `:sha-<commit>` 或 `:main`。

### 健康检查与资源限制

- `Dockerfile` 内置 `HEALTHCHECK`：每 60 秒执行一次 `python3 bridge.py ping`（只读探测去重库，不连 Telegram、不访问 pansou），容器状态可在 `docker ps` 里看到。
- 仓库自带的 `docker-compose.yml` 已开启日志轮转（单文件 10 MB、保留 3 个）、`read_only` 根文件系统、`tmpfs /tmp`、`cap_drop: ALL`、`no-new-privileges`，防止日志撑爆磁盘与提权。

---

## 9. 本地直跑（不用 Docker）

```bash
git clone https://github.com/tel9980/pansou-leech-bridge.git
cd pansou-leech-bridge
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.env .env        # 编辑 .env
python3 bridge.py login           # 首次登录
python3 bridge.py search
python3 bridge.py check
DRY_RUN=true python3 bridge.py once
python3 bridge.py daemon          # 或 once
```

脚本启动时会读取 `.env`，无需手动 `source`。Linux 上若系统 Python 启用了 PEP 668，请使用 venv。

### 跑测试

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

CI（GitHub Actions）每次推送与 PR 都会先跑测试，通过后才构建镜像。

---

## 10. 常见问题排查

| 现象 / 报错 | 原因与处理 |
|---|---|
| `search` 返回 0 条 | pansou 端 `ENABLED_PLUGINS` 未显式启用；或 `CHANNELS`/`PLUGINS`/`CLOUD_TYPES`/`FILTER_*` 过滤过严。先访问 pansou `/api/health` 看 `channels_count`、`plugin_count`，再加 `LOG_LEVEL=DEBUG` |
| `pansou check FAILED` / 连接拒绝 | `PANSOU_URL` 填成了容器视角的 `127.0.0.1`；改宿主机 IP、服务名，或使用 host 网络 |
| `401 Unauthorized` | pansou 开了 `AUTH_ENABLED`，需填 `PANSOU_TOKEN`（JWT） |
| `Telegram not authorized, run login first` | `TELETHON_SESSION` 未填或失效；重新 `python3 bridge.py login` 生成新会话；若用文件会话，确认 `SESSION_PATH` 与挂载目录一致 |
| `login` 要 2FA / `SessionPasswordNeededError` | 输账号密码（不是 Telegram 登录密码）；报错抛出时按提示重新登录并输入 2FA 密码 |
| `Missing required config: TARGET_CHAT` | `once`/`daemon`/`check` 需要目标 chat id；`@getidsbot` 查群/频道的 `-100...` id |
| `send FAILED ...` | 你的用户账号没在 `TARGET_CHAT` 里、没有发消息权限，或触发 Telegram 限流；调大 `SEND_INTERVAL_SEC`、调小 `MAX_PER_RUN` |
| bot 不执行 `/mirror` | 确认 bot 在该 chat 中、命令格式与 bot 配置一致（有些 bot 需设 `OWNER_ID` 或命令前缀）；先手动发一条 `/mirror https://...` 验证 |
| 代理无效 / 登录超时 | `PROXY` 写容器可访问地址；`socks5h` 会自动归一为 `socks5`；确认代理支持 Telegram |
| 容器不断重启 | 看 `docker compose logs bridge`；最常见是 `KEYWORDS` 或 `TARGET_CHAT` 为空 |
| 容器显示 `unhealthy` | 看 `docker compose logs bridge`；`ping` 失败通常是 `DB_PATH` 所在目录不可写或卷没挂对（`./data:/app/data`） |
| `Invalid BOT_COMMAND_TEMPLATE` | 模板里有不认识的占位符；只能用 `{command}` `{url}` `{password}` `{type}` `{note}`，花括号要写成 `{{` `}}` |
| 某条链接反复出现 | 它是 `pending` 且超过 `PENDING_RETRY_HOURS` 被重试；确认 bot 已处理后，可用 `status` 查看，或删掉该行 |

---

## 11. 安全与合规

- `TELETHON_SESSION`、`API_HASH`、`PANSOU_TOKEN` 等同账号凭据：**不要**提交 Git、不要贴公开 issue 或日志。`.gitignore` 已排除 `.env`、`*.session`、`data/`，仍请留意复制粘贴时的泄露。
- `TELETHON_SESSION` 泄露等于别人拿到你的 Telegram 用户会话；怀疑泄露时在 Telegram「设置 → 设备/会话」里终止该会话，然后重新 `login`。
- 项目用你的**个人用户账号**自动发命令，请控制 `MAX_PER_RUN` 和 `SEND_INTERVAL_SEC`，避免触发 Telegram 风控（严重时被限制账号）。
- 请仅搬运你有权获取的内容，遵守版权与当地法律；本项目只是自动化胶水，不承担内容版权责任。

---

## 12. 完整方案上下文

本项目是 C 方案（重度自动化）中「搜」与「搬」之间的桥接层：

```
pansou ──> [pansou-leech-bridge] ──> mirror-leech-bot ──> Telegram / 网盘
                                                              │
                                     Telegram-Drive ◀─────────┘（挂载/管理 TG 里的文件）
                                              ▲
                                     telegram-search（全文找回）
```

完整的部署顺序、各组件配置与端到端验证，参阅工作区文档 `Telegram资源方案/C方案_重度自动化部署教程.md`；各方案的选型对比见 `Telegram资源方案/Telegram资源全流程方案.md`。

---

## License

MIT
