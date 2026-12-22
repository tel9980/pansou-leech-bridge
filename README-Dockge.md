# pansou-leech-bridge —— Dockge 小白使用教程（全程复制粘贴）

> 面向**只用 Dockge 图形界面部署、只会复制粘贴、不敲命令行**的用户。
> 目标：让 pansou 搜到的网盘链接，自动发到 Telegram 群里让 bot 搬运。
> 全部操作都在 Dockge 网页和 `.env` 文本里完成，不需要打开终端。

---

## 你要准备好的 5 样东西（先复制到一个记事本里）

| 序号 | 要准备什么 | 从哪拿 |
|---|---|---|
| 1 | **Telegram API_ID**（一串数字） | 打开 https://my.telegram.org/apps → 用手机号登录 → 创建应用 → 复制 App api_id |
| 2 | **Telegram API_HASH**（一串字母数字） | 同一个页面，复制 App api_hash |
| 3 | **你的手机号**（带国家码） | 例如 `+8613800138000` |
| 4 | **目标群/频道的 chat id** | 把 bot 和你的 Telegram 账号拉进一个群；在群里转发一条消息给 [@getidsbot](https://t.me/getidsbot)，它回复的 `-100...` 就是 chat id |
| 5 | **pansou 的地址** | 你部署好的 pansou，例如 `http://192.168.1.10:8888`（Docker 里不能写 `127.0.0.1`，见下方说明） |

> 还有一个可选：如果你 pansou 开了登录鉴权，需要它的 JWT token（叫 `PANSOU_TOKEN`）。没开就不管。

---

## 第一步：在 Dockge 里新建 stack

1. 打开 Dockge 网页 → 点 **「+ New Stack」**
2. Stack 名字填：`pansou-bridge`
3. 在编辑框里**全选删掉**，粘贴下面这段（然后点 Save）：

```yaml
services:
  bridge:
    image: ghcr.io/tel9980/pansou-leech-bridge:latest
    container_name: pansou-bridge
    restart: unless-stopped
    environment:
      # ===== 必填：把下面 = 右边替换成你自己的 =====
      PANSOU_URL: "http://192.168.1.10:8888"
      KEYWORDS: "速度与激情,凡人修仙传"
      TARGET_CHAT: "-1001234567890"
      API_ID: "1234567"
      API_HASH: "your_api_hash"
      PHONE: "+8613800138000"
      # ===== 代理（国内连 Telegram 一般要填）=====
      PROXY: "socks5://192.168.1.10:1080"
      # ===== 行为（不懂就保持默认）=====
      MAX_PER_RUN: "10"
      SEND_INTERVAL_SEC: "2"
      INTERVAL_SEC: "3600"
      DRY_RUN: "false"
      LOG_LEVEL: "INFO"
    volumes:
      - ./data:/app/data
    command: ["daemon"]
```

> **重要**：`PANSOU_URL` 和 `PROXY` 里的 `192.168.1.10` 要换成你**群晖/服务器/电脑在局域网里的真实 IP**（在 Dockge 所在机器上，浏览器分别打开 `http://那个IP:8888` 能打开 pansou、`http://那个IP:1080` 是代理就对了）。
> 如果 pansou 和这个容器在同一个 compose 网络里，`PANSOU_URL` 填 `http://pansou:8888`。

**先别点 Start！** 下一步还要拿登录验证码。

---

## 第二步：拿 Telegram 验证码（sendcode）

1. 找到刚建的 stack，点它进入详情页
2. 把最下面那行 `command:` 从 `["daemon"]` 改成 **`["sendcode"]`**
3. 点 **Save**，再点 **Start**（启动容器）
4. 点 **Logs**（日志），你会看到类似：

```
INFO bridge: Code sent to +8613800138000; fill LOGIN_CODE in .env, then run `login`
PHONE_HASH=AbCdEf123...  # fill into .env PHONE_HASH
```

> 同时你的 Telegram App 会收到一条**登录验证码**（类似 `12345`）。记下它。
> 如果没收到，检查手机号是否带了 `+86`、代理是否可用，然后重新 Start 一次。

---

## 第三步：完成登录，拿到 TELETHON_SESSION（login）

1. 回到 stack 编辑页，在 `environment:` 里**加两行**（注意缩进和引号）：

```yaml
      LOGIN_CODE: "12345"        # 换成你收到的验证码
      PHONE_HASH: "AbCdEf123..."  # 换成日志里 PHONE_HASH= 后面那串（有才填）
```

2. 把 `command:` 从 `["sendcode"]` 改成 **`["login"]`**
3. 点 **Save** → 点 **Restart**（重启容器）
4. 点 **Logs**，看到下面这样就成了：

```
=== LOGIN OK ===
User: 12345678 (your_name)
LOGIN_CODE=  # clear the one-time code in .env
TELETHON_SESSION (copy this whole line into .env):
TELETHON_SESSION=1AaBcDeFg...（很长一串）
=== END ===
```

5. **复制 `TELETHON_SESSION=` 后面那一整串**（很长，别漏字符）

> 如果日志提示 `2FA is enabled`，在 environment 里再加一行 `TWOFA_PASSWORD: "你的两步验证密码"`，Save → Restart 重跑一次 login。

---

## 第四步：把会话填回去，正式启动

1. 编辑 stack 的 `environment:`：
   - **删掉** `LOGIN_CODE`、`PHONE_HASH`、`TWOFA_PASSWORD` 这三行（验证码只用一次）
   - **加入**这一行（把刚才复制的那串粘进去）：

```yaml
      TELETHON_SESSION: "1AaBcDeFg...（你复制的那长串）"
```

2. 把 `command:` 从 `["login"]` 改回 **`["daemon"]`**
3. 点 **Save** → **Restart**
4. 点 **Logs**，看到下面这样就是正常在跑了：

```
INFO bridge: daemon started: interval=3600s keywords=['速度与激情', '凡人修仙传']
INFO bridge: searching keyword='速度与激情'
INFO bridge: got 12 unique links
INFO bridge: sent: https://pan.baidu.com/s/xxx
INFO bridge: round done: sent=10 skipped=2 failed=0
```

**恭喜，部署完成！** 它每小时自动搜一轮（每轮把你填的所有关键词都搜一遍），把新链接发到你的群里让 bot 搬运。同一条链接只会发一次（去重库在 `./data/bridge.db`，重启不丢）。

> 群晖、树莓派这类 ARM 设备也能用：镜像同时提供 amd64 和 arm64 版本，Dockge 会自动拉取对应架构。

---

## 第五步（强烈建议）：先干跑验证，别一上来就真发

如果不想第一次就真发一堆命令，可以先干跑：

1. 编辑 stack，在 environment 里加一行 `DRY_RUN: "true"`
2. Save → Restart → 看 Logs

日志里出现 `[DRY_RUN] would send: /mirror https://...` 就说明流程通了，`sent=N skipped=...` 但**实际没发**。
确认没问题后，把 `DRY_RUN` 改回 `"false"`，Save → Restart 即可正式发送。

> 干跑不会写去重库，所以干跑过的链接正式启动后会再发一轮——这是正常的。

---

## 看状态 / 查健康（可选）

- **容器状态**：Dockge 里容器名旁边会显示 `healthy` / `unhealthy`。镜像自带健康检查（每 60 秒查一次去重库能不能读），`unhealthy` 时看 Logs 是否有数据库路径相关报错。
- **去重库统计**：想看一共发了多少、有没有待重试的，在 stack 的终端里跑：

  ```
  docker compose exec bridge python3 bridge.py status
  ```

  会输出一段 JSON（总数、各状态数量、最近 10 条、数据库大小、待重试条数、pending/failed 列表、按关键词统计）。

- **手动补发一条**：在终端里跑 `docker compose exec bridge python3 bridge.py send "https://pan.baidu.com/s/xxxx"`，已发过的会提示 skipped。

---

## 自己检查对不对（对照日志关键词）

| 你看到的现象 | 说明 |
|---|---|
| `got N unique links` | pansou 搜到 N 条去重后的链接。N=0 说明关键词太窄或 pansou 没启用插件 |
| `sent: https://...` | 成功发了一条 `/mirror` 命令给 bot |
| `skip (done): https://...` | 这条以前发过了，跳过（正常） |
| `round done: sent=X skipped=Y failed=Z` | 一轮结束；Z 不为 0 看下面排错 |
| `Telegram not authorized, run login first` | 会话没配对，回第二步重新拿 TELETHON_SESSION |
| `pansou check FAILED` / 连接拒绝 | PANSOU_URL 填错，容器内 `127.0.0.1` 指自己，要用局域网 IP 或服务名 |
| `Missing required config: TARGET_CHAT` | chat id 没填或填错，回第一步拿 |
| 容器显示 `unhealthy` | 一般是有个名字带 `data` 的目录没挂对，检查 compose 里 `./data:/app/data` 这一行 |
| 某条链接隔几小时又发了一次 | 你开了 `PENDING_RETRY_HOURS`（默认是 0 不重发）；想关掉就删掉那行或改成 0 |
| `skip (pending (waiting))` | 在重试窗口内，等 `PENDING_RETRY_HOURS` 过了才会重发（正常） |
| `FloodWait Ns, sleeping then retrying once` | Telegram 限流，bridge 自己等了一下重试（正常；`N` 超过 `FLOOD_WAIT_MAX_SEC` 会放弃这条） |
| `another round is running (lock held), skip this round` | 上一轮还没跑完，本轮跳过，防止两条同时发（正常） |

---

## 常见问题（小白版）

**Q：Logs 里一堆英文看不懂怎么办？**
A：只需要找上面那张表里的关键词（`got`、`sent`、`round done`、报错那几行），其余不用管。

**Q：为什么我填了 IP 还是连不上 pansou？**
A：Docker 容器里的 `127.0.0.1` 指的是容器自己，不是你的电脑/NAS。必须填局域网 IP（浏览器能打开的那个地址）。

**Q：Telegram 验证码一直收不到？**
A：先看**你手机上已登录的 Telegram App**——如果你这个手机号本来就在用 Telegram，验证码默认会作为「Telegram」官方账号的一条消息发到 App 里，**不是短信**，去聊天列表找名叫「Telegram」的会话（有的客户端会显示「登录代码」）。日志里会写明验证码发到了哪里。
还是收不到：① 手机号要带国家码（如 `+86138...`）；② 代理 `PROXY` 要填对且是容器能访问的；③ 在 environment 里加 `SENDCODE_FORCE_SMS: "true"`，Save → 把命令改回 `sendcode` 再 Start 一次，强制走短信；④ 重跑 sendcode 前先把容器 Stop 再 Start。

**Q：bot 收到命令但不干活？**
A：去 bot 那个群手动发一条 `/mirror https://pan.baidu.com/s/xxx` 试试。如果手动都不行，是 bot 没配好（检查 bot 的 `OWNER_ID`、是否被封），跟本工具无关。

**Q：我想把文件搬到 Telegram 而不是网盘？**
A：在 bot 那边设 `DEFAULT_UPLOAD=tg`、`LEECH_DUMP_CHAT=<chat id>`；本 stack 的 environment 加一行 `BOT_COMMAND: "/leech"`。

**Q：想少发一点、慢一点？**
A：把 `MAX_PER_RUN` 改小（如 `3`），`SEND_INTERVAL_SEC` 改大（如 `5`）。

**Q：分享链接带提取码，bot 收不到提取码怎么办？**
A：默认只发 `/mirror 链接`。如果你的 bot 支持，加一行 `BOT_COMMAND_TEMPLATE: "/mirror {url} {password}"`，提取码就会一起发过去。

**Q：发送成功但 bot 没搬，能不能自动重发？**
A：默认不能判断 bot 是否搬成功，所以默认不重发。愿意接受重复风险的话，加 `PENDING_RETRY_HOURS: "6"`、`MAX_ATTEMPTS: "2"`。如果你的 bot 会回复「已完成/失败」，可以再加 `ACK_ENABLED: "true"`，bridge 会根据回复把链接标成成功或失败。

**Q：想让同一部片在百度、夸克都只发一次？**
A：加 `DEDUP_BY_TITLE: "true"`（按 pansou 给的标题归一化后去重，同一个 chat 内跨网盘只发一次）。

**Q：有两个群，想按网盘类型分开发？**
A：加 `TARGET_CHATS: "-100111,-100222"` 和 `ROUTE_BY_TYPE: "baidu:-100111,quark:-100222"`。

---

## 安全提醒（很重要）

- `TELETHON_SESSION`、`API_HASH`、`LOGIN_CODE` **等于你的 Telegram 账号钥匙**，别截图发群里、别贴到公开 issue。
- 第三步完成后一定要把 `LOGIN_CODE` 那行**删掉**，验证码是一次性的。
- 本项目用你**自己的 Telegram 账号**自动发消息，发太快可能被风控；保持默认的限量+限速就行。
- 只搬运你有权获取的内容，遵守版权和法律。

---

## 附：完整 environment 模板（可直接复制替换）

等你跑通后，最终稳定的 environment 大概长这样：

```yaml
    environment:
      PANSOU_URL: "http://192.168.1.10:8888"
      KEYWORDS: "速度与激情,凡人修仙传"
      TARGET_CHAT: "-1001234567890"
      API_ID: "1234567"
      API_HASH: "your_api_hash"
      PHONE: "+8613800138000"
      TELETHON_SESSION: "1AaBcDeFg...（login 拿到的长串）"
      PROXY: "socks5://192.168.1.10:1080"
      MAX_PER_RUN: "10"
      SEND_INTERVAL_SEC: "2"
      INTERVAL_SEC: "3600"
      DRY_RUN: "false"
      LOG_LEVEL: "INFO"
      # 以下都是可选，不填用默认值
      # BOT_COMMAND_TEMPLATE: "/mirror {url} {password}"
      # PENDING_RETRY_HOURS: "0"
      # MAX_ATTEMPTS: "3"
      # DEDUP_TTL_DAYS: "90"
      # ALERT_AFTER_FAILED_ROUNDS: "3"
      # PANSOU_RETRIES: "3"
      # TARGET_CHATS: "-1001111111111,-1002222222222"
      # ROUTE_BY_TYPE: "baidu:-1001111111111,quark:-1002222222222"
      # DEDUP_BY_TITLE: "false"
      # STALE_SENDING_MINUTES: "30"
      # FLOOD_WAIT_MAX_SEC: "300"
      # ACK_ENABLED: "false"
      # ACK_SUCCESS_WORDS: "任务已加入队列,开始下载,已完成,上传成功,queued,started,completed"
      # ACK_FAILURE_WORDS: "失败,错误,error,failed"
      # ACK_LOOKBACK: "100"
      # LOG_FORMAT: "text"
      # v0.7 新增（都可选，不填用默认值）
      # ALERT_ON_START: "false"
      # ALERT_WEBHOOK_URL: ""
      # ALERT_DB_SIZE_MB: "0"
      # ALERT_EMPTY_ROUNDS: "0"
      # ACK_TITLE_FALLBACK: "true"
      # ACK_TITLE_MIN_CHARS: "6"
      # SEND_JITTER_SEC: "0"
      # SEND_CONCURRENCY: "1"
      # SEARCH_CACHE_MINUTES: "0"
      # DB_VACUUM_ON_PURGE: "true"
      # METRICS_PORT: "0"
      # METRICS_TOKEN: ""
```
> 这个模板里不用填 `LOGIN_CODE` / `PHONE_HASH` / `TWOFA_PASSWORD`——登录那一步已经做完了。

---

## 更进一步

想看整套系统（pansou 搜索 + 本桥接 + bot 搬运 + Telegram-Drive 挂载 + telegram-search 找回）的完整部署顺序，见工作区文档 `Telegram资源方案/C方案_重度自动化部署教程.md`。
