# 交接：我是怎么把 mw 接进飞书的，以及为什么这么做

> 给要把它搬上服务器的人看。上半部分是**思路**（为什么这么拆），下半部分是**做法**（改了哪些文件、怎么验证、怎么迁移）。
> 配套文档：[FEISHU_PLAN.md](FEISHU_PLAN.md)（接口与频控事实）、[FEISHU_DISTRIBUTE.md](FEISHU_DISTRIBUTE.md)（客户端形态与分发）、[FEISHU_HOST_SETUP.md](FEISHU_HOST_SETUP.md)（后台点击步骤）。

---

## 一、起点：先想清楚"谁是客户端"

你原来的程序是**单机桌面工具**：自己抓 mercari，弹 Windows 托盘气泡。要"让用户通过飞书收到消息并和服务器交互"，本质是把一个桌面工具的**输出层和输入层**搬到飞书，抓取内核不动。

所以第一步是划边界，而不是写代码：

| 层 | 原来 | 现在 |
|---|---|---|
| 采集 | `mw_watch.py` 自己的调度/限速/去重 | **不变**（`hub_server.py` 复用同一套 `mw_api`/`mw_auth`） |
| 判定「上新」 | `mw_store` 差集 | **不变**（SQL 版用 `scraped_items` 差集） |
| 投递 | `mw_notify.py` 托盘气泡 | **换掉**：飞书单聊卡片（`hub/feishu_adapter.py`） |
| 用户输入 | GUI 填 tag | **新增**：飞书消息 `/bind /add`（`bot_commands.py`）+ 网页应用（`webapp.py`） |
| 身份/权限 | license.json 本地文件 | **新增**：`identities` / `subscriptions` 表，权威在服务器 |

一句话：**飞书只当传输层和 UI，绝不当身份或权限的来源**。这条原则决定了后面所有设计。

---

## 二、四个关键设计决定（以及为什么）

### 1) 身份只认 `open_id`，且由飞书产生
- 用户不可能记得住 `ou_xxx`，但也**不该由他自己填**。所以：
  - 机器人路径：用户 `/bind 一次性码` → 兑换时把 `(channel='feishu', uid=open_id)` 写进 `identities`；
  - 网页路径：JSAPI `tt.requestAccess` 拿 `code` → 后端换 `open_id`（`authen/v1/access_token`）。
- **前端传来的 open_id 一律不信**，只信飞书接口返回的。绑定码只存 `sha256` 摘要，一次性、72 小时、可撤销。
- 为什么不用"用户名+密码"：飞书里没有登录态的容身处，而且密码一旦泄露就是全量泄露；open_id 由平台签发，天然不可伪造。

### 2) 推送必须"可重试但不重复"
飞书发送是网络调用，会超时、会 5xx。裸 `send()` 会丢消息或刷屏。所以引入 outbox：

```
抓取 → 判定上新 → INSERT outbox(pending)
                      ↓ lease（租约 60s，带 receipt）
              适配器取走 → 发飞书 → ack(success)
                      ↓ 失败
                attempts+1，指数退避（2^n，封顶 300s），8 次后 failed
```

- 为什么是 `lease` 而不是"取走即删"：进程崩溃时租约过期能自动被下一轮捡回，不会丢。
- 为什么还要 `uuid`：飞书侧 1 小时内同 `uuid` 只成功一次 —— 这是**双保险**，防"发送成功但 ack 丢了"导致重复。
- 去重有两层：`scraped_items`（同一商品不重复入库）+ `outbox UNIQUE(identity_id, tag, item_id)`。

### 3) 适配器和主程序之间用签名网关，而不是直连数据库
`bot_gateway.py` 是一个只监听 `127.0.0.1` 的 HMAC 网关：
- 好处一：**飞书适配器不需要数据库权限**，它只会"投递这条消息给这个 open_id"，越权不了（网关还会拒绝带 `user_id`/`sql` 字段的请求）。
- 好处二：换平台（Telegram/企微/网页应用）只写一个新适配器，`CHANNELS` 加个名字，业务代码零改动。
- 好处三：所有入站请求有时间窗（±300s）+ 方法/路径/body 全绑定的签名，重放拿不到东西。

### 4) 长连接而不是 webhook
- 你的机器大概率没有公网 IP/域名/证书。飞书长连接是**你的进程出网连 `msg-frontier.feishu.cn`**，5 分钟能通，不用内网穿透。
- 代价：① 必须用官方 SDK（`lark-oapi` 的 ws client）；② 集群模式——同一应用部署多个客户端时，消息只随机给其中一个。**所以只跑一个适配器实例**，这点上服务器部署时尤其要注意（别开多副本）。
- 网页应用那条路才需要公网 HTTPS（Nginx + 证书），因为它要被飞书客户端直接打开。

---

## 三、具体做了什么（按时间顺序）

### 阶段 1：把飞书 API 摸清并封装成两层
1. 读官方文档确认四件事：`tenant_access_token` 有效期 7200s、发消息 `content` 必须是 JSON 字符串、单用户 5 QPS / 接口 1000 次每分钟、卡片 30KB 上限。
2. 先写**纯标准库**版本 `py/mw_feishu.py`：token 缓存（提前 300s 续期、失效重取一次）、按接收人 250ms 串行限速、`uuid` 幂等、卡片构造、群 webhook 签名、错误码翻译表。
   - 为什么先写标准库版：目标机器可能装不了包；而且我能完全看清每个请求长什么样，排障不靠猜。
3. 再把官方 SDK 包成**同接口**的 `FeishuSDK`，用 `make_client(backend=sdk|http|auto)` 选路。
   - 实测坑：`import lark_oapi` 会拉 1.1 万个模块、冷启动约 **30 秒**。所以 `auto` 默认走标准库（0.1s），要用 SDK 显式 `backend=sdk`，**收消息（长连接）必须用 SDK**。

### 阶段 2：把"推送"从托盘换成飞书，但不动主循环
- 新增 `py/mw_push.py` 门面：`push_new()` = 托盘 + 飞书，两边 try/except 隔离，谁挂都不影响抓取。
- `mw_watch.py` 只改三个点：`[feishu]` 段读进 cfg（热重载）、两个推送点改调门面、加 `--no-feishu`。
- 这样单机版和服务器版共用一套推送代码，且默认 `mode=off` 不改变老行为。

### 阶段 3：多用户版接进已有的 hub
- `hub/bridge.py` 的 `CHANNELS` 加 `feishu`；
- 新写 `hub/feishu_adapter.py`：
  - 出站：`/bot/pending` 租约 → 发卡片 → `/bot/ack`；uid 列表**每轮从 `identities` 表读**，所以新用户 `/bind` 后自动纳入，不用重启；
  - 入站：`lark.ws.Client` 收 `im.message.receive_v1` → 组 `{channel,uid,msg_id,text}` → 签名 POST `/bot/inbound` → 回包自动发回飞书。
- 网关侧原本就做了 msg_id 幂等（`inbound_results`），所以飞书重推不会重复执行命令。

### 阶段 4：让用户"零安装"——网页应用
- `hub/webapp.py`：一个 stdlib HTTP 服务，`/` 返回内嵌 JSSDK 的订阅页，`/api/login` 用 code 换 open_id，`/api/tags` 增删关键词（复用 `mutate_tags`，和机器人命令同一套配额与禁用词）。
- 会话是后端自签的随机 token（30 分钟），不把 `user_access_token` 交给前端。
- 卡片里跳转用 AppLink：`https://applink.feishu.cn/client/web_app/open?appId=cli_xxx&path=/&mode=sidebar`。

### 阶段 5：把"能不能跑"变成一条命令
- `hub/setup_feishu.py`：校验凭证 → 生成 `feishu.env`（含随机 `BRIDGE_SECRET`）→ 建用户/订阅 → 发绑定码。
- `hub/run_host.py`：一条命令拉起 `bot_gateway + feishu_adapter + hub_server (+webapp)`，带健康检查、日志落盘、退出兜底。
- `py/mw_feishu.py --check`：六步体检（网络 → 凭证 → 机器人状态 → 发消息权限 → 图片上传权限 → 收件人），每步给出"去哪个页面点哪个开关"。
- `hub/online_test.py`：真发图片 + 卡片 + 一条 outbox 真实链路测试。

### 阶段 6：真机联调（这次做的）
真实凭证下遇到的、以及在代码里修掉的：

| 现象 | 根因 | 修法 |
|---|---|---|
| `99991672` 发消息被拒 | 没勾 `im:message:send_as_bot` / 勾了没发版 | `--check` 第 4 步直接报出来 |
| `99991672` 传图被拒 | 缺 `im:resource:upload` | `--check` 第 5 步 + 脚本降级为只发文字 |
| 子进程日志空白 | `sys.stdout.reconfigure()` 丢了写透，重定向到文件时块缓冲 | 全部改成 `line_buffering=True, write_through=True` |
| 适配器"启动要 30 秒" | `import lark_oapi` 贵 | `auto` 默认标准库；SDK 仅显式启用；启动先打印提示 |
| 长连接"保存订阅方式失败" | 飞书**要求客户端在线**才能保存该订阅方式 | 先起适配器，再去后台点保存 |
| `bind` 码"已被使用" | 我自测时兑换过又删了身份，`used_at` 留着 | 用 `issue_bind_code.py` 重签（旧码自动作废） |

---

## 四、代码地图（搬服务器时对着看）

```
mercari_watch/
├─ py/
│  ├─ mw_api.py mw_auth.py mw_store.py   抓取内核（不动）
│  ├─ mw_watch.py                        单机主循环（推送改调 mw_push）
│  ├─ mw_feishu.py                       ★飞书客户端：Feishu(http) / FeishuSDK / make_client / check()
│  ├─ mw_push.py                         推送门面（托盘+飞书）
│  └─ config.ini                         [feishu] 段（单机版用）
├─ hub/
│  ├─ hub_server.py                      多用户抓取 + HTTP API + 记账
│  ├─ reliable_store.py                  SQL：users/subscriptions/identities/tags/outbox/...
│  ├─ bot_gateway.py                     ★本地签名网关（127.0.0.1:8089）
│  ├─ bot_commands.py                    /bind /add /del /list /status
│  ├─ bridge.py                          Bot 协议（channel/uid/msg_id + HMAC）
│  ├─ feishu_adapter.py                  ★出站租约推送 + 长连接入站
│  ├─ webapp.py                          ★网页应用（订阅页 + 免登）
│  ├─ setup_feishu.py                    ★初始化（写 feishu.env + 建号 + 发码）
│  ├─ issue_bind_code.py                 重签绑定码
│  ├─ run_host.py                        ★一键启动 + --check 预检
│  ├─ online_test.py                     真发图片/卡片 + 真实链路自测
│  └─ feishu.env                         ★密钥（不进仓库）
└─ deploy/                               systemd / nginx / 部署说明
```

入口与端口：

| 进程 | 监听 | 出网 | 必需 |
|---|---|---|---|
| `hub_server.py` | `127.0.0.1:8787` | mercari | ✅ |
| `bot_gateway.py` | `127.0.0.1:8089` | 无 | ✅ |
| `feishu_adapter.py` | 无 | `open.feishu.cn` + `msg-frontier.feishu.cn`(wss) | ✅ |
| `webapp.py` | `127.0.0.1:8790`（经 Nginx 443） | 无 | 可选（要网页应用才开） |

---

## 五、迁移到服务器要改的东西

### 5.1 必须改
1. `hub/feishu.env` 里的 `PERM_DB`、`HUB_CONFIG` 改成服务器路径（`setup_feishu.py` 会按当前目录生成）。
2. `webapp` 如果要开：Nginx 反代 + 证书，并把开发者后台的「桌面端/移动端主页」改成新域名。
3. `config.hub.sql.ini`：`host=127.0.0.1` 保持（**不要**把 8089/8787 暴露到公网）；`admin_key` 填一个随机值（`hub_admin.py` 用）。
4. 时钟：`systemd-timesyncd`/chrony 必须开。HMAC 有时间窗（±300s），漂移大了会全拒。

### 5.2 不用改
- 抓取内核、`bot_commands`、`reliable_store`、卡片构造、错误码表。
- 单机版 `py/` 那套（可以留着做本机备份/调试）。

### 5.3 服务器上的启动方式
仓库里给了现成的 unit（见 [deploy/README.md](deploy/README.md)）：

```bash
# 1) 放代码 + 装依赖（只有长连接需要第三方包）
cd /opt/mercari_watch && python3 -m pip install -r requirements-feishu.txt

# 2) 初始化（凭证、密钥、第一个用户、绑定码）
cd hub && python3 setup_feishu.py --app-id cli_xxx --app-secret xxx --user alice --days 30

# 3) 预检（不启动进程，逐项报告）
python3 run_host.py --check

# 4) 起服务
sudo systemctl enable --now mercari-gateway mercari-adapter mercari-hub
# 需要网页应用再加 mercari-webapp + nginx
```

三个进程要么用 `run_host.py` 前台跑（`tmux`），要么拆成三个 systemd unit（推荐，崩了能单独重启）。**不要**同时跑 `run_host.py` 和 systemd，会端口冲突 + 长连接重复（集群模式会抢消息）。

---

## 六、上线前我建议你验收的 12 项

1. `python3 run_host.py --check` 全绿
2. `python3 py/mw_feishu.py --check` 六步全绿
3. 用户私聊机器人 `/status` → 秒回
4. `/bind` → 回"绑定成功"
5. `/add 詞` → 回"已添加 n/名额"
6. 抓取一轮有日志：`[抓取] 詞: N 条 新增 M`
7. 真上新时收到卡片，按钮能打开 mercari
8. 断网重启后 outbox 里 pending 的还能补发（看 `attempts`）
9. 同一商品不会重复推（`scraped_items` 去重）
10. 用户 `/del` 之后不再收到该词（`outbox` 里该 tag 被 cancel）
11. 订阅到期后命令被拦（`guard()` 返回到期提示）
12. 服务重启后长连接自动重连（看 `connected to wss://`）

---

## 七、还没做、但你应该知道的

| 项 | 说明 | 建议 |
|---|---|---|
| 监控/告警 | 现在只有日志文件 | 加一个"5 分钟无 `[抓取]` 日志就告警"的看门狗（飞书自己发告警即可） |
| SQLite 并发 | 单机 WAL 够用，写并发高会 `busy` | 用户量上去了换 Postgres（`reliable_store` 的 SQL 很薄，改起来不难） |
| 长连接单点 | 集群模式只给一个客户端 | 不要多副本；要 HA 得改成"事件转发"架构 |
| 跨企业分发 | 自建应用只能服务自己租户 | 走商店应用（ISV），要审核，代码要带 `tenant_key` |
| 密钥管理 | `feishu.env` 明文 | 服务器上用 systemd `EnvironmentFile` + 600 权限；或接 Vault |
| 抓取合规 | mercari 是第三方站点 | 保持 `max_rps=4`，别商业化转售数据 |

---

## 八、如果重来一次，我会怎么排

1. 先跑通 `--check`（凭证 + 权限），再写任何业务代码 —— 权限是最容易卡住的一步，先把它变成可观测的。
2. 先做机器人（推送 + 命令），再做网页应用 —— 机器人 5 分钟能验证，网页应用还要域名和证书。
3. 先把本地假服务器测试写出来（`test_feishu_mock.py` / `test_feishu_e2e.py`），再写真机联调 —— 真机每次试错都要等审批和发版。
4. 推送一律走 outbox + 幂等，别图省事直接 `send()`。
