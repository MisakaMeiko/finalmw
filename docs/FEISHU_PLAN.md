# 飞书 Bot 推送 Mercari 上新 · 可行方案

> 结论：**可行，而且现有代码几乎不用改架构。**
> 抓取内核（DPoP 签名、限流、去重、档案）原样保留，只是把「推送」这一层从「Windows 托盘气泡」扩成「托盘 + 飞书」。
> 本文档配套已经写好的代码与两个离线测试，跑通后再填 App 凭证即可上线。

---

## 1. 先看结论

| 你的场景 | 用哪种飞书接入 | 能做到什么 | 工作量 |
|---|---|---|---|
| 你自己 / 几个人收推送（单机版 `py/`） | **企业自建应用机器人**（`mode=app`） | 给指定 open_id 单聊发卡片，按钮直接跳商品页 | 建应用 10 分钟 + 填配置 2 分钟 |
| 只想丢进一个群，大家自己看 | **群自定义机器人**（`mode=webhook`） | 群里发卡片，可 `<at>` 指定人 | 5 分钟 |
| 多用户订阅（`hub/` 那套 SaaS） | 自建应用 + **长连接** + 已有签名网关 | 每个用户绑自己的飞书身份，各收各的 tag | 适配器已写好，装 `lark-oapi` 即可 |
| 客户在别的公司（跨租户） | 只能拉群 + 自定义机器人 | 单聊做不到（见 §5 限制） | — |

一句话选型：**要「推给特定某个人」就必须用自建应用机器人；自定义机器人只能发到它所在的那个群。**

---

## 2. 现有代码盘点（先确认接入点在哪）

`mercari_watch/` 里其实是两套东西：

```
py/            单机版：自己抓、自己弹气泡
├─ mw_watch.py      主循环：最小堆调度 + 线程池 + 全局令牌桶（max_rps）
├─ mw_api.py        抓 mercari 搜索接口（sort=created，只要新上架）
├─ mw_auth.py       DPoP / 设备身份，401/429 退避
├─ mw_store.py      档案 TSV + journal，差集就是「上新」
├─ mw_notify.py     推送：PowerShell 托盘气泡 → msg.exe → 控制台
└─ config.ini       [general] 频率；[tags] 关键词|周期

hub/           多用户版：一台机器抓，多个用户分别订阅
├─ hub_server.py        调度抓取 → enqueue 每个用户的队列 → /api/pull
├─ reliable_store.py    SQL 后端：scraped_items 去重 + outbox(lease/ack) 可靠投递
├─ bot_gateway.py       ★ 签名网关：/bot/inbound、/bot/pending、/bot/ack（HMAC + 租约）
├─ bridge.py            协议层：channel + uid + msg_id，渠道白名单
└─ bot_commands.py      /bind /add /del /list /status
```

关键事实：

1. **「上新」的判定不在推送层**，`mw_watch.do_fetch()` 里 `hist.observe()` 返回的 `new` 就是新增列表。
2. 推送只有两个调用点（已改成门面函数）：
   - `py/mw_watch.py:428` 基线补推（停跑期间上架）
   - `py/mw_watch.py:438` 常规新增
3. 现有 `hub/bot_gateway.py` 已经是一个**平台无关**的 Bot 外壳协议：任何能发带签名 JSON 的客户端都能当用户端。飞书只是再写一个适配器，**不用动 hub 的业务逻辑**。
4. 现有推送没有任何去重/退避之外的可靠性设计（气泡丢了就丢了）；`hub` 的 outbox 有 lease + ack + 指数退避，值得复用。

---

## 3. 飞书侧三条接入路线（含官方限制）

### 3.1 群自定义机器人（webhook）
- 入口：群设置 → 群机器人 → 添加自定义机器人 → 拿 `https://open.feishu.cn/open-apis/bot/v2/hook/xxxx`
- 能力：只能往**这个群**发消息，不能单聊；能发 text / 卡片 / 图片
- 频控：**单租户单机器人 100 次/分钟、5 次/秒**，超了报 `11232`
- 适合：只要一个群通知，或者用户都在同一个群里
- 参考：[自定义机器人使用指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)

### 3.2 企业自建应用机器人（推荐）
1. [开发者后台](https://open.feishu.cn/app) 创建「企业自建应用」
2. 添加应用能力 → **机器人**
3. 权限管理加：`im:message:send_as_bot`（以应用身份发消息）；要读用户发来的消息再加 `im:message.p2p_msg:readonly`
4. 版本管理与发布 → 申请发布（企业管理员审批）
5. 可用范围：把要收推送的人加进去
- 发消息：`POST /open-apis/im/v1/messages?receive_id_type=open_id`，`receive_id` 填 `ou_xxx`
- token：`POST /open-apis/auth/v3/tenant_access_token/internal`，有效期 7200s，**必须缓存**
- 频控：接口 1000 次/分钟、50 次/秒；**同一用户 5 QPS**
- 参考：[发送消息](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[频控策略](https://open.feishu.cn/document/server-docs/api-call-guide/frequency-control)

### 3.3 长连接收事件（多用户版必需）
- `pip install lark-oapi`，用 `lark.ws.Client` 建 WebSocket 全双工通道
- **不需要公网 IP / 域名 / 内网穿透**，只要机器能出网 —— 正好匹配「家里/公司一台常开机器跑抓取」
- 事件：`im.message.receive_v1`（用户发给机器人的消息），事件体里有 `sender.sender_id.open_id`
- 参考：[使用长连接接收事件](https://open.feishu.cn/document/server-docs/event-subscription-guide/event-subscription-configure-/request-url-configuration-case)

### 3.4 open_id 从哪来（这是唯一「必须提前准备」的东西）
| 方法 | 需要什么 | 适用 |
|---|---|---|
| 让用户给机器人发一句话，从长连接日志拿 `open_id` | 长连接 + `im.message.p2p_msg:readonly` | 最稳，多用户版就用这个（等价于现有 `/bind`） |
| `POST /open-apis/contact/v3/users/batch_get_id`（手机号/邮箱 → open_id） | 通讯录权限 `contact:user.id:readonly`，且用户在同一企业 | 内部员工批量导入 |
| 群事件 / 群成员列表 | 群相关权限 | 群内推送 |

参考：[通过手机号或邮箱获取用户 ID](https://open.feishu.cn/document/server-docs/contact-v3/user/batch_get_id)

---

## 4. 已实现的方案（代码都写好了，测试已过）

### 4.1 单机版：`py/`

新增 `py/mw_feishu.py`（零第三方依赖，纯标准库）：

| 组件 | 作用 | 关键点 |
|---|---|---|
| `Feishu` | 应用模式客户端 | `tenant_access_token` 缓存 + 提前 300s 续期；token 失效自动重取一次；按接收人 250ms 间隔限速（≤4 QPS，飞书限 5） |
| `Webhook` | 群机器人 | 支持「签名校验」：`base64(hmac_sha256(key=f"{ts}\n{secret}", msg=""))` |
| `build_card()` | 一条卡片 = 一个 tag 的一批上新（**已改为回退形态**，默认不再用） | 价格 + 标题 + 「查看商品」按钮；>10 件表头变红；`…另有 N 件` |
| `build_item_card()` | **一条卡片 = 一个商品**（2026-12-07 起的默认形态） | 商品图 + 价格 + 标题 + 上新时间 + 商品号 + 「一键打开商品页」按钮 + 明文商品网址 |
| `Pusher` | 按配置选模式，统一 `push_new()` | 同一批商品算一个 `uuid`（飞书幂等键），多收件人复用同一卡片 |
| `ERR_HINT` | 错误码翻译 | `99991672`→没权限、`230013`→不在可用范围、`230020`→频控 … 直接告诉你该去后台点哪里 |

新增 `py/mw_push.py`（推送门面）：`push_new()` = 托盘气泡 + 飞书卡片，**互不影响**；`push_alert()` 给限流告警用（同类 2 分钟去重）。

改动 `py/mw_watch.py`（3 处，都是小改）：
- `load_config()` 把 `[feishu]` 整段拍平进 cfg（`feishu_*`），**热重载自动生效**
- 两个推送点改调 `mw_push.push_new(cfg, ...)`
- 新增 `--no-feishu`；`feishu_alerts=1` 时限流也推一条飞书文本

改动 `py/config.ini`：新增 `[feishu]` 段，默认 `mode=off`（默认行为与以前完全一致）。

卡片长这样（`python mw_feishu.py --dry-run` 可直接打印）：

```json
{
  "config": {"wide_screen_mode": true},
  "header": {"template": "blue",
             "title": {"tag": "plain_text", "content": "園田智代子 · Mercari 上新 2 件"}},
  "elements": [
    {"tag": "div", "text": {"tag": "lark_md", "content": "**¥3,200**　【新品】園田智代子 アクスタ 未開封"}},
    {"tag": "action", "actions": [{"tag": "button", "type": "default", "size": "small",
                                   "text": {"tag": "plain_text", "content": "查看商品"},
                                   "url": "https://jp.mercari.com/item/m12345678901"}]},
    {"tag": "hr"},
    {"tag": "note", "elements": [{"tag": "plain_text", "content": "2026-12-05 23:16 · 档案在售 104 件"}]}
  ]
}
```

### 4.2 官方 SDK 后端（lark-oapi，2026-12-06 加）

飞书官方 Python SDK 装了就多一个后端，配置里 `backend` 切换，**接口完全一样**（`send_text` / `send_card` / `upload_image`）：

```ini
[feishu]
backend=auto      ; auto（默认，装了 SDK 就用）= sdk / http
```

| backend | 依赖 | 谁干活 | 什么时候用 |
|---|---|---|---|
| `sdk` | `pip install lark-oapi`（本机已装 **1.9.0**） | 官方 `lark.Client` | 想用官方实现、要长连接收消息、以后加审批/多维表格等接口 |
| `http` | 无 | 本项目 `Feishu`（`urllib`） | 目标机器不能装包 / 只想单文件跑 |
| `auto` | — | 探测 `import lark_oapi` | 默认值 |

SDK 后端的实现要点（`py/mw_feishu.py` 的 `FeishuSDK` + `make_client()`）：

```python
import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

client = (lark.Client.builder()
          .app_id(APP_ID).app_secret(APP_SECRET)
          .domain(base)          # 只给自测用；不传就是 https://open.feishu.cn
          .timeout(12)
          .log_level(lark.LogLevel.WARNING)
          .build())

body = (CreateMessageRequestBody.builder()
        .receive_id("ou_xxx").msg_type("interactive")
        .content(json.dumps(card, ensure_ascii=False))   # 仍是 JSON 字符串
        .uuid("mw42").build())
resp = client.im.v1.message.create(
    CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build())
if not resp.success():
    raise FeishuError(resp.code, resp.msg)
mid = resp.data.message_id
```

- **token 不用管**：SDK 自己取 `tenant_access_token` 并在模块级缓存/续期（实测两个 client 实例只请求一次 token）；
- 图片：`CreateImageRequestBody.image(io.BytesIO(data))` + `image_type("message")`；
- 长连接：`lark.ws.Client(app_id, app_secret, event_handler=...)` —— `hub/feishu_adapter.py --inbound` 用的就是它，**不需要公网 IP**；
- 我这层只补 SDK 不管的三件事：**错误码翻译**（`ERR_HINT`）、**按接收人 250ms 限速**、**卡片/图片请求装配** + 30KB/150KB 体积预检；
- 自测可用 `.domain("http://127.0.0.1:PORT")` 指向假服务器，所以 SDK 路径也能离线验证（见 §4.4）。

### 4.3 多用户版：`hub/feishu_adapter.py`

```
outbox(pending) ──lease──▶ bot_gateway ──▶ feishu_adapter ──▶ 飞书 im/v1/messages
                                ▲                 │
                                └──── /bot/ack ◀──┘   （成功 sent，失败退避重试，最多 8 次）
用户消息 ──长连接(lark-oapi)──▶ feishu_adapter ──POST /bot/inbound(HMAC)──▶ bot_commands
```

- 出站：`FEISHU_BACKEND=http|sdk|auto` 选后端，`--uids` 传这批 open_id（或从 `identities` 表导出）
- 入站：`--inbound` 开长连接，用户 `/bind`、`/add` 走原有命令路由，回复自动回飞书
- `hub/bridge.py` 的 `CHANNELS` 里加了 `"feishu"`（网关只认真实存在的渠道）

### 4.4 测试（都不联网、不碰真飞书）

| 测试 | 覆盖 |
|---|---|
| `py/test_feishu_mock.py` | **http 后端**：本地假 `open.feishu.cn`：token 只取一次、content 必须是 JSON 字符串、`receive_id_type` 正确、uuid 传递、多收件人、>10 件红色表头、错误码翻译 |
| `py/test_feishu_sdk_mock.py` | **sdk 后端**：`.domain()` 指向假服务器、SDK 自己缓存 token（不重复取）、卡片 uuid 透传、multipart 图片上传、`99991672` 翻译、`auto` 选中 sdk、Pusher 多收件人同 uuid |
| `hub/test_feishu_e2e.py` | 真网关 + 真适配器 + 假飞书，**http 与 sdk 各跑一遍**：签名租约 → 卡片投递 → ack → `outbox=sent` → 无新消息时两种后端都不重发 |

实跑结果：

```
OK  token=2  messages=5                                       # py/test_feishu_mock.py（http）
OK  sdk 后端：token=1  messages=5  images=1                   # py/test_feishu_sdk_mock.py
[e2e] OK：http/sdk 两个后端各投递成功，共 2 条，outbox=sent    # hub/test_feishu_e2e.py
```

---

## 5. 必须知道的限制（决定方案能不能用）

1. **「特定用户」= 同一个飞书企业里的人。** 自建应用只能发给自己租户内、且在「应用可用范围」里的用户；跨公司的人只能拉进群 + 自定义机器人。
2. **自定义机器人不能单聊**，也没有 `open_id`，想 @ 某个人还得另外知道他的 open_id。
3. **单聊有自己的频控**：同一用户 5 QPS；接口层面 1000 次/分钟。抓 8 个 tag × 每 30 秒一次，远低于上限 —— 但**不要对同一用户并发猛推**，代码里已按接收人串行 + 250ms 间隔。
4. **卡片里的图片必须是飞书图床**：mercari 的外链缩略图不能直接塞进卡片，得先 `POST /open-apis/im/v1/images` 换 `image_key`。所以 `with_image=1` 是可选开关（每条多一次 API，慢一点）。
5. **`content` 必须是 JSON 字符串**，传对象会 99991400；单条上限：卡片/富文本 30KB、纯文本 150KB（超了 `230025`，代码已拦）。
6. **应用要发版才生效**：权限勾了不发布 = 调用照样 `99991672`/`230027`。企业若要求管理员审批，这一步会有等待。
7. **`uuid` 幂等窗口是 1 小时**（同 uuid 1 小时内只成功一次），不解决并发；真正的「不重复推送」仍然靠 `mw_store` 的差集 / hub 的 `scraped_items`。
8. **国际版**域名是 `open.larksuite.com`（接口一致），别把 `FEISHU_BASE` 指向错的区域。
9. **密钥别进仓库**：`app_secret` 建议走环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`，`config.ini` 里留空即可（代码优先读配置，空了读环境变量）。

---

## 6. 上线步骤

### A. 单机版（约 30 分钟）

1. 建应用 → 加「机器人」能力 → 权限 `im:message:send_as_bot` → 发布版本 → 加可用范围
2. 拿两个值：`app_id`、`app_secret`
3. 拿 open_id（三选一，见 §3.4）
4. 填 `py/config.ini`：

```ini
[feishu]
mode=app
backend=auto        ; 装了 lark-oapi 就用官方 SDK，没装自动退回标准库
app_id=cli_xxxxxxxx
app_secret=xxxxxxxx
to_opens=ou_aaa,ou_bbb
max_items=4
with_image=0
alerts=1
```

5. 先干跑，再真发：

```bat
cd mercari_watch\py
python mw_feishu.py --dry-run              :: 看卡片 JSON，不发请求
python mw_feishu.py --backend sdk --to ou_xxx   :: 用官方 SDK 发一条样例
python mw_push.py --test                   :: 按 config.ini 真发一条样例卡片
python mw_watch.py --once --no-notify      :: 抓一轮，只推飞书，不弹托盘
```

6. 正常常驻：`python mw_watch.py`（或沿用 `run.bat`）。改 `[feishu]` 不用重启，主循环 2 秒内热重载。

### B. 多用户版（hub）

1. 同上建应用，**额外**开 `im:message.p2p_msg:readonly`（要收用户消息）
2. `python -m pip install -r requirements-feishu.txt`（= `lark-oapi>=1.9`）
3. 起网关：`set BRIDGE_CHANNEL=feishu` + `set BRIDGE_SECRET=<32+字符>` → `python hub\bot_gateway.py`
4. 导出 open_id 列表：

```bat
python -c "import sqlite3;print([r[0] for r in sqlite3.connect(r'hub\hub_data\perms.db').execute(\"select uid from identities where channel='feishu'\")])"
```

5. 起适配器：`set FEISHU_BACKEND=sdk`（或 auto）→ `python hub\feishu_adapter.py --inbound --uids ou_a,ou_b`
6. 用户私聊机器人发 `/bind XXXX-XXXX-XXXX-XXXX`（绑定码用 `hub_admin.py` 签发）→ 再 `/add 園田智代子`

---

## 7. 参数建议（按抓取频率算过的）

| 参数 | 建议 | 理由 |
|---|---|---|
| `max_items` | 4 | 卡片一屏能看完；再长手机端要折叠 |
| `min_interval_ms` | 250 | 飞书同用户 5 QPS，留一半余量 |
| `with_image` | 0（先关） | 每条多一次上传 API + 下载 mercari 图；限流期会拖慢主循环 |
| `alerts` | 1 | 429 / 软限流在飞书里能立刻看到，比翻日志快 |
| `feishu` 与 `notify_toast` | 两个都开 | 本机在电脑前看气泡，手机上收卡片 |
| 抓取频率 | 保持 `interval_ms=30000`、`max_rps=4` | 6 req/s 起 mercari 会「200 但空结果」软限流，跟飞书无关 |

---

## 8. 还能往上做的（没实现，留了接口）

- **交互卡片按钮**：`card.action.trigger` 事件 + 卡片里加「订阅这个词 / 取消订阅」，用户在飞书里点按钮就能改 tag（现有 `bot_commands.dispatch` 直接复用）
- **按 tag 分群**：`to_chats` 支持多个 `oc_`，一个 tag 一个群，团队分工用
- **静默时段**：`mw_push` 里加 23:00–08:00 缓冲到早上合并发一条
- **卡片 2.0**：现在用的是稳定的 1.0 结构；要 `schema: "2.0"` 的多列布局可以换 `build_card()`
- **回执埋点**：`message_id` 存进日志，出问题时能直接查飞书消息是否送达

---

## 9. 文件清单

| 文件 | 说明 |
|---|---|
| [py/mw_feishu.py](py/mw_feishu.py) | 飞书客户端：`Feishu`（标准库）/ `FeishuSDK`（lark-oapi）/ `make_client()` 选后端；限速、卡片、webhook、错误码；CLI `--dry-run` `--backend` |
| [py/mw_push.py](py/mw_push.py) | 推送门面：托盘 + 飞书，`--test` 自测 |
| [py/mw_watch.py](py/mw_watch.py) | 已接入：配置热重载、两处推送点、`--no-feishu`、限流告警 |
| [py/config.ini](py/config.ini) | 新增 `[feishu]` 段（默认 `mode=off`、`backend=auto`） |
| [py/test_feishu_mock.py](py/test_feishu_mock.py) | http 后端离线单测（假飞书服务器） |
| [py/test_feishu_sdk_mock.py](py/test_feishu_sdk_mock.py) | sdk 后端离线单测（`.domain()` 指向假服务器） |
| [requirements-feishu.txt](requirements-feishu.txt) | 可选依赖：`lark-oapi>=1.9` |
| [hub/feishu_adapter.py](hub/feishu_adapter.py) | 多用户版适配器：租约投递（http/sdk 可选）+ 长连接入站 |
| [hub/webapp.py](hub/webapp.py) | 飞书网页应用：订阅页 + JSSDK 免登（code→open_id）+ tag 增删 |
| [hub/test_webapp_mock.py](hub/test_webapp_mock.py) | 网页应用离线自测（假飞书免登 + 临时权限库） |
| [FEISHU_DISTRIBUTE.md](FEISHU_DISTRIBUTE.md) | **接入飞书客户端 / 分发用户**：机器人、网页应用、卡片交互、自建 vs 商店应用 |
| [hub/test_feishu_e2e.py](hub/test_feishu_e2e.py) | 全链路 e2e（网关 + 适配器 + 假飞书，两个后端各跑一遍） |
| [hub/bridge.py](hub/bridge.py) | `CHANNELS` 增加 `feishu` |
