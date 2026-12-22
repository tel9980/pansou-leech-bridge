# pansou-leech-bridge

把 [pansou](https://github.com/fish2018/pansou) 搜到的网盘分享链接，自动发给 [mirror-leech-telegram-bot](https://github.com/anasty17/mirror-leech-telegram-bot)，让 bot 开始搬运。是 C 方案（搜 → 搬 → 存管 → 找回）里缺的那块胶水。

```
pansou /api/search ──> bridge ──"/mirror <url>"──> Telegram chat ──> mirror-leech-bot
```

## 特性

- 环境变量配置，支持 `.env`，容器内开箱即用
- 从 `merged_by_type` 和 `results[].links` 两处提取链接，自动去重
- SQLite 本地去重库，同一链接不会重复发送
- 四个命令：`login` / `check` / `search` / `once` / `daemon`
- `DRY_RUN` 干跑、`MAX_PER_RUN` 限量、`SEND_INTERVAL_SEC` 限速，防止刷屏和风控
- 支持 pansou JWT、SOCKS5/HTTP 代理、关键词轮转、结果过滤
- GitHub Actions 自动构建镜像推送到 GHCR

## 镜像

```bash
docker pull ghcr.io/tel9980/pansou-leech-bridge:latest
```

## 快速开始（Docker）

### 1. 准备配置

```bash
cp config.example.env .env
# 编辑 .env：填 PANSOU_URL、KEYWORDS、TARGET_CHAT、API_ID、API_HASH
```

### 2. 登录一次，拿到 TELETHON_SESSION

bridge 需要一个 Telegram **用户账号**才能给 bot 发命令（bot 之间不能互相发命令）。

```bash
# 本地先装依赖
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 交互式登录（首次需手机号 + 验证码，可能需 2FA）
python3 bridge.py login
```

把输出的 `TELETHON_SESSION=...` 那串填进 `.env`。这样容器不需要挂载 session 文件，直接用字符串会话。

> 如果不想用字符串会话，可以留空 `TELETHON_SESSION`，然后把 `python3 bridge.py login` 生成的 `data/bridge.session` 文件挂载进容器（docker-compose 已挂载 `./data`）。

### 3. 自检

```bash
python3 bridge.py check
```

会验证 pansou 连通性、Telegram 授权状态、目标 chat 是否可访问。

### 4. 启动

```bash
docker compose up -d
docker compose logs -f
```

先干跑确认无误：

```bash
DRY_RUN=true docker compose run --rm bridge once
```

## 配置说明

| 变量 | 默认 | 说明 |
|---|---|---|
| `PANSOU_URL` | `http://127.0.0.1:8888` | pansou 地址（容器间用服务名/宿主机 IP） |
| `PANSOU_TOKEN` | 空 | pansou JWT（开启 `AUTH_ENABLED` 时必填） |
| `KEYWORDS` | 空 | 搜索关键词，逗号分隔；必填 |
| `CLOUD_TYPES` | 全部 | `baidu,quark,aliyun,115,...` |
| `CHANNELS` / `PLUGINS` | pansou 默认 | 指定频道/插件 |
| `FILTER_INCLUDE` / `FILTER_EXCLUDE` | 空 | 结果过滤（包含/排除，OR 关系） |
| `TARGET_CHAT` | 空 | 发送命令的 chat id（`-100` 开头），@getidsbot 查 |
| `BOT_COMMAND` | `/mirror` | `/mirror`=到云盘，`/leech`=到 TG |
| `API_ID` / `API_HASH` | 空 | my.telegram.org 申请 |
| `TELETHON_SESSION` | 空 | 字符串会话，容器推荐 |
| `PROXY` | 空 | `socks5://host:port` 或 `http://host:port` |
| `MAX_PER_RUN` | 10 | 每轮最多发送条数 |
| `SEND_INTERVAL_SEC` | 2 | 发送间隔（秒） |
| `INTERVAL_SEC` | 3600 | daemon 轮次间隔（秒） |
| `DRY_RUN` | false | 只打印不发送 |
| `DB_PATH` | `./data/bridge.db` | 去重库路径 |

## 命令

```bash
python3 bridge.py login    # 交互式登录，打印 TELETHON_SESSION
python3 bridge.py check    # 连通性自检
python3 bridge.py search   # 只搜索并打印结果（不需要 Telegram）
python3 bridge.py once     # 跑一轮：搜索 → 去重 → 发送
python3 bridge.py daemon   # 循环运行（Docker 默认）
```

## 本地直跑（不用 Docker）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.env .env
set -a && source .env && set +a
python3 bridge.py once
```

## 常见问题

- **pansou 搜不到**：确认 `ENABLED_PLUGINS` 在 pansou 端已显式启用；看 `/api/health`。
- **容器里连不上 pansou**：Docker 内 `127.0.0.1` 指容器自身，填宿主机 IP 或容器服务名。
- **Telegram not authorized**：先跑 `login`，确认 `TELETHON_SESSION` 或 session 文件正确。
- **发消息失败**：`TARGET_CHAT` 用 chat id 而非名称；确认你的用户账号和 bot 都在该 chat 里。
- **代理无效**：`PROXY` 填容器可访问的地址；`socks5h` 会自动按 `socks5` 处理。

## 安全与合规

- 凭据（`TELETHON_SESSION`、`API_HASH`、`PANSOU_TOKEN`）不要提交 Git、不要贴公开 issue/日志。
- 本项目仅为自动化胶水，请确保搬运的内容有版权授权，仅作个人备份用途。
- 控制 `MAX_PER_RUN` 与 `SEND_INTERVAL_SEC`，避免触发 Telegram 风控和 pansou 限流。

## License

MIT
