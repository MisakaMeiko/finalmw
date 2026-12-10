# 把 mw 接进飞书客户端、分发给用户

> 目标：用户**不装 exe、不配代理、不管 DPoP**，打开飞书就能收上新、点开就能改关键词。
> mw 的抓取内核（`mw_watch.py` / `hub_server.py`）留在你的服务器上跑，飞书只当客户端。

---

## 1. 先定形态：三种「客户端」入口，可以叠着用

| 形态 | 用户看到什么 | 要做什么 | 现状 |
|---|---|---|---|
| **A. 机器人单聊** | 飞书会话列表里有个机器人，主动推上新卡片，能 `/bind /add /del` | 自建应用 + 机器人能力 + 长连接 | ✅ 已实现（`hub/feishu_adapter.py`） |
| **B. 网页应用（工作台/侧边栏）** | 工作台里点开「Mercari 上新订阅」，看到自己的关键词、增删、看记录页 | 自建应用 + 网页应用能力 + 一个 HTTPS 域名 | ✅ 已实现（`hub/webapp.py`） |
| **C. 卡片交互** | 消息卡片上直接有「订阅这个词 / 退订」按钮 | 卡片 `card.action.trigger` 回调（长连接也能收） | 设计好了，见 §6 |

配套关系：**A 是推送管道，B 是设置界面，C 是把 B 的操作搬到消息里**。三者共用一张 `identities(channel='feishu', uid=open_id)` 表，用户在 B 里加的词，A 立刻按新词推。

---

## 2. 形态 A：机器人（零安装，先上这个）

用户侧零安装，因为客户端就是飞书自己：

```
你的服务器                                    用户
┌──────────────────────────┐
│ mw_watch / hub_server    │  抓 mercari，判定「上新」
│   └─ outbox              │
│ bot_gateway (HMAC)       │
│ feishu_adapter ──────────┼──▶ 飞书开放平台 ──▶ 用户手机/PC 的机器人会话
│   └─ 长连接收 /bind 等 ◀─┼─── 用户消息
└──────────────────────────┘
```

上线四步（详细命令见 [FEISHU_PLAN.md](FEISHU_PLAN.md) §6）：

1. 建自建应用 → 加「机器人」→ 权限 `im:message:send_as_bot`（收消息再加 `im:message.p2p_msg:readonly`）→ **发布版本**
2. 可用范围加人（这是「分发给谁」的开关）
3. 服务器上 `python bot_gateway.py` + `python feishu_adapter.py --inbound --uids ...`
4. 用户私聊机器人发 `/bind XXXX-XXXX-XXXX-XXXX`（`hub_admin.py` 签发绑定码）

「分发」这个动作在飞书里就是三件事：**发布版本 → 设可用范围 → 让用户在工作台/搜索里找到应用**。想更省事就把应用二维码或 `applink` 发给用户。

---

## 3. 形态 B：网页应用（把 mw 变成工作台里的一个 App）

已实现：[hub/webapp.py](hub/webapp.py)。它做三件事：

1. 吐一个订阅页（内嵌飞书 JSSDK）；
2. 用 **JSAPI 免登**把「当前飞书用户」换成 `open_id`（不用登录框、不用输账号）；
3. 用 `open_id` 查 `identities` 表 → 读写这个人的 tag。

### 3.1 免登链路（这是关键，别自己发明身份）

```javascript
// 页面里（必须在飞书客户端内打开，浏览器里没有 tt 对象）
tt.requestAccess({
  appID: "cli_xxxxxxxx",          // 网页应用 AppID
  scopeList: [],                  // 只要身份，不申请额外权限
  success: (res) => fetch("/api/login", {method: "POST",
        body: JSON.stringify({code: res.code})}),   // code 一次性、几分钟有效
  fail: (e) => console.error(e),
});
```

```python
# 后端（hub/webapp.py 已实现）
req = CreateAccessTokenRequest.builder().request_body(
    CreateAccessTokenRequestBody.builder()
        .grant_type("authorization_code").code(code).build()).build()
resp = client.authen.v1.access_token.create(req)   # → open_id / name / access_token
```

要点：

- **只信飞书返回的 `open_id`**，前端传来的 `open_id` 一律不信（`webapp.py` 就是这么做的）；
- `code` 一次性、短时效，换完即弃；
- 会话用后端自己签的随机 token（默认 30 分钟），别把 `user_access_token` 塞给前端；
- 参考：[网页应用概述 / H5 JSAPI](https://open.larkoffice.com/document/client-docs/h5/introduction)、[免登 requestAccess](https://open.feishu.cn/document/develop-web-apps/develop-a-login-free-web-app)。

### 3.2 开发者后台怎么配

| 配置项 | 填什么 |
|---|---|
| 应用能力 → 网页应用 | 开启；**桌面端主页** = `https://你的域名/app/`，**移动端主页** = 同一个地址 |
| 安全设置 → H5 可信域名 | 你的域名（`https://你的域名`） |
| 权限 | `contact:user.base:readonly`（拿名字，可选）+ `im:message:send_as_bot` |
| 版本发布 | 和机器人一起发同一个版本 |

> 只有用「浏览器 OAuth 授权码」流程（`/open-apis/authen/v1/authorize`）才需要配「重定向 URL」；JSAPI `requestAccess` 不需要。

### 3.3 从消息卡片跳到网页应用（AppLink）

卡片按钮别填裸网页地址，用 AppLink，飞书会用**内置浏览器/侧边栏**打开，免登才生效：

```
https://applink.feishu.cn/client/web_app/open?appId=cli_xxxxxxxx&path=/&mode=sidebar
```

- `path` 只能是路径，**不能带 `?` 和 `#`**（会拼坏 URL），要传参就放 hash 之后或用后端会话；
- `mode=sidebar` → 侧边栏，去掉就是全屏页；
- 参考：[打开网页应用](https://open.feishu.cn/document/common-capabilities/applink-protocol/supported-protocol/open-an-h5-app)。

### 3.4 启动与自测

```bat
cd mercari_watch\hub
set FEISHU_APP_ID=cli_xxxxxxxx
set FEISHU_APP_SECRET=xxxxxxxx
set PERM_DB=hub_data\perms.db
python webapp.py                 :: 默认 127.0.0.1:8790
```

- 飞书客户端内打开：工作台点应用 → 自动免登 → 看到自己的词；
- 浏览器自测（不在飞书里，`tt` 不存在）：`http://127.0.0.1:8790/?code=调试码`，走同一条 `/api/login`；
- 离线单测：`python test_webapp_mock.py`（假飞书 + 临时库，验免登/tag 增删/名额/伪造会话）。

---

## 4. 「分发给用户」的两条路，差别很大

### 4.1 企业内（自建应用）—— 大多数情况走这条

| 步骤 | 在哪做 | 说明 |
|---|---|---|
| 1. 发布版本 | 开发者后台 → 版本管理与发布 | 权限/主页/机器人改动都要重新发版，**不发布等于没改** |
| 2. 管理员审核 | 飞书管理后台 | 企业若开了「应用需管理员审核」，这一步要等人点同意 |
| 3. 设可用范围 | 开发者后台 → 可用范围，或管理后台 | 支持全员/部门/用户组/指定人；**不在范围内 = 收不到消息（230013）** |
| 4. 用户入口 | 用户侧 | 工作台「全部应用」、搜索应用名、应用二维码、管理员推荐 |
| 5. 机器人拉群 | 群里 → 设置 → 群机器人 → 添加 | 群通知场景；群内机器人共享 5 QPS |

一句话：**自建应用只能服务「你自己这个飞书企业」的人**。给客户公司的人用，走 4.2。

### 4.2 跨企业（商店应用 / ISV）—— 要审核、要改代码

官方文档明确：商店应用（ISV）开发完要上架到应用中心，**经过飞书审核**才能被别的企业安装。代码侧三个硬要求（[调用服务端 API](https://open.feishu.cn/document/server-side-sdk/python--sdk/invoke-server-api) 里写得很清楚）：

```python
client = lark.Client.builder() \
    .app_id(APP_ID).app_secret(APP_SECRET) \
    .app_type(lark.AppType.ISV) \      # ← 商店应用
    .app_ticket(APP_TICKET) \          # ← 应用凭证（app_access_token）
    .build()

# 每次调用还要带 tenant_key（哪个企业），否则不知道替谁办事
req_opt = lark.RequestOption.builder().tenant_key("xxx").build()
client.im.v1.message.create(request, req_opt)
```

由此带来的改造（mw 侧）：

| 现在（自建） | 商店应用要改成 |
|---|---|
| 一份 `app_id/app_secret` | 一份凭证 + **每个企业一个 `tenant_key`**，DB 里 `tenants` 表存 |
| `tenant_access_token` 全局缓存 | 缓存键要带 `tenant_key`（SDK 的 `cache` 可自定义，或用 `enable_set_token(True)` 自己管） |
| 长连接收事件 | 商店应用长连接同样可用，但事件里要按 `tenant_key` 路由到对应企业数据 |
| 用户 `open_id` | `open_id` 是**按应用**的，跨企业天然隔离，直接当 uid 用没问题 |
| 上线 = 发版 | 上线 = 资质审核 → 方案审核 → 上架 → 企业管理员安装 |

如果只是给几个固定客户用、不想走商店审核，两个更轻的替代：
- **代开发/私有化**：每家客户单独建一个自建应用（同一套代码，换凭证），部署在你这边；
- **群 + 自定义机器人**：客户拉个群，把 webhook 填进配置，只发群不单聊。

---

## 5. 部署形态（一台常开机器就够）

```
外网 HTTPS（Nginx/Caddy）
   ├─ /app/*        → webapp.py       （网页应用主页 + 免登）
   └─ /bot/*        → （不需要，长连接是出网）
内网进程
   ├─ hub_server.py / mw_watch.py     抓取 + 判定上新
   ├─ bot_gateway.py                  签名网关（127.0.0.1:8089）
   ├─ feishu_adapter.py --inbound     出站推送 + 长连接收消息
   └─ webapp.py                       订阅页（127.0.0.1:8790）
```

- 只有**网页应用**需要公网 HTTPS；机器人走长连接是**出网**，不需要公网 IP、不需要内网穿透；
- 抓取那条链路（`max_rps=4`）和飞书完全解耦，飞书限流/故障不影响抓取，反之亦然；
- 单机 CPU/内存开销可忽略（抓取是 IO 等待，飞书推送是 HTTP）。

---

## 6. 形态 C：卡片交互（下一步能做）

用户在卡片上点「订阅这个词」，比让他去网页里加更快：

1. 卡片元素加 `"behaviors": [{"type": "callback", "value": {"action": "sub", "tag": "園田智代子"}}]`
2. 订阅事件 `card.action.trigger`（长连接同样能收），回调里拿 `operator.open_id` + `action.value`
3. 直接调 `store.mutate_tags("feishu", open_id, [tag])`——和网页应用共用同一条路径
4. 回一张 toast（`"toast": {"type": "success", "content": "已订阅"}`）

因为 `webapp.py` 和 `bot_commands.py` 都已经把「身份 → 改 tag」收敛到 `mutate_tags` 一处，这步只需要加事件处理，不用动业务。

---

## 7. 用户旅程（走完这一遍就通了）

```
① 管理员：应用发版 + 可用范围 + 通知大家「工作台搜 Mercari」
② 用户：工作台点开应用（网页应用）→ 免登 → 提示「还没绑定，去机器人发 /bind」
③ 用户：点卡片上的「打开机器人」→ /bind XXXX-XXXX-XXXX-XXXX
④ 用户在网页里加词「園田智代子」→ 入库
⑤ 服务器抓到上新 → outbox → 飞书单聊卡片（价格 + 标题 + 「查看商品」按钮）
⑥ 用户点按钮 → AppLink 打开 mercari 商品页（或打开订阅页侧边栏）
```

---

## 8. 常见坑（踩过的都写在这）

| 现象 | 原因 | 处理 |
|---|---|---|
| 网页里 `tt` undefined | 在浏览器/微信里打开，不在飞书客户端内 | 只能用 AppLink 或工作台进入；调试用 `?code=` |
| 免登返回 20003/invalid code | `code` 过期或重复使用 | 每次进页面重新 `requestAccess` |
| AppLink 打开白屏 | `path` 里带了 `?`/`#`，URL 被拼坏 | 参数放后端会话或 hash |
| 消息发不出，230013 | 用户不在应用可用范围 | 加范围后**重新发版** |
| 消息发不出，99991672/230027 | 权限勾了但没发版 | 发版 + 等管理员审批 |
| 网页应用打开 404 | 主页地址填错或 HTTPS 证书不完整 | 主页填 `https://域名/app/`，证书要全链 |
| 用户在群里收不到 | 自定义机器人只能发它所在的群；应用机器人要先进群 | 拉机器人进群，或用单聊 |
| 商店应用调用报 tenant_key 缺失 | ISV 必须每请求带 `tenant_key` | `RequestOption.tenant_key(...)` |
| 同一个人收到两条 | 网页加词 + 机器人 `/add` 重复写 | 已用 `mutate_tags` 去重（同一 tag 只留一条） |

---

## 9. 文件对应表

| 文件 | 负责哪一段 |
|---|---|
| [hub/webapp.py](hub/webapp.py) | 网页应用：订阅页 HTML + JSSDK 免登 + `/api/login` `/api/tags` `/api/me` |
| [hub/feishu_adapter.py](hub/feishu_adapter.py) | 机器人：出站推送（租约/回执）+ 长连接收消息 |
| [hub/bot_commands.py](hub/bot_commands.py) | `/bind /add /del /list /status`，网页应用共用同一套身份与配额 |
| [hub/bot_gateway.py](hub/bot_gateway.py) | 签名网关，适配器与 hub 之间唯一的通道 |
| [py/mw_feishu.py](py/mw_feishu.py) | 卡片构造、发送（SDK/标准库双后端）、错误码翻译 |
| [hub/test_webapp_mock.py](hub/test_webapp_mock.py) | 网页应用离线自测（假飞书免登 + 临时库） |

测试现状：

```
python hub\test_webapp_mock.py   → OK  网页应用：免登→open_id→tag 增删全通
python hub\test_feishu_e2e.py    → OK  http/sdk 两个后端各投递成功，outbox=sent
python py\test_feishu_sdk_mock.py→ OK  sdk 后端：token=1  messages=5  images=1
```
