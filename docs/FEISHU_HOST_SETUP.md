# 主机端接线：本地机器 ⇄ 飞书（用户只用飞书客户端）

> 目标形态：**你的电脑是主机端**，跑抓取 + 推送 + 收命令；用户什么都不装，只在飞书里收卡片、发 `/bind` `/add`。
> 需要你做的只有一件事：**在飞书开发者后台建一个自建应用并给我 `app_id` / `app_secret`**（或者你自己填进 `feishu.env`）。
> token 不用你准备：`tenant_access_token` 由程序自己换、自己续期；`open_id` 由用户 `/bind` 时自动拿到。

---

## 0. 一句话流程

```
你：建应用 → 发版 → 设可用范围 → 把 app_id/app_secret 给我（或自己填）
我：setup_feishu.py（校验+建用户+发绑定码）→ run_host.py（常驻）
用户：私聊机器人 /bind 码 → /add 关键词 → 从此收上新卡片
```

---

## 1. 你要在飞书后台做的（约 10 分钟，只有你能做）

打开 [开发者后台](https://open.feishu.cn/app) → **创建企业自建应用**（名字随意，比如 `MercariWatch`）。

### 1.1 拿凭证（这一页的两个值就是要给我的）

**凭证与基础信息 → 应用凭证**

| 字段 | 样子 | 说明 |
|---|---|---|
| App ID | `cli_a1b2c3d4e5f6g7h8` | 公开标识，可以贴给我 |
| App Secret | 32 位随机串 | **密钥**，贴给我之后建议之后再轮换；不想给就自己填进 `hub/feishu.env` |

### 1.2 加机器人能力

**应用能力 → 添加应用能力 → 机器人 → 添加**

### 1.3 开权限（权限管理 → API 权限）

| 权限 | 用途 | 必需 |
|---|---|---|
| `im:message:send_as_bot` | 以应用身份发消息（推上新卡片） | ✅ |
| `im:message.p2p_msg:readonly` | 读用户发给机器人的单聊消息（收 `/bind` `/add`） | ✅ |
| `contact:user.base:readonly` | 拿用户名（显示在 `/status` 里，可选） | 建议 |
| `im:message.group_at_msg:readonly` | 群里 @ 机器人（想支持群用再加） | 可选 |

### 1.4 开事件订阅（关键：用长连接，不需要公网 IP）

**事件与回调 → 事件配置 → 订阅方式 = 使用长连接接收事件** → 添加事件 `im.message.receive_v1`（接收消息）

> 长连接是**你的机器主动出网**连飞书，所以家里/公司电脑、没有公网 IP、没有域名都能用。

### 1.5 发版 + 设可用范围

1. **版本管理与发布 → 创建版本 → 申请发布**（企业若开了审核，需要管理员点同意）
2. **可用范围**：把要用的人/部门加进去（**不加 = 收不到消息，报 230013**）

> 改完权限/事件/能力都要**重新发版**才生效，这一步最容易漏。

### 1.6 把这两个值给我

```
App ID:     cli_xxxxxxxxxxxxxxxx
App Secret: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

或者你自己填：在 `mercari_watch/hub/` 下建 `feishu.env`（见 §3.2），我不需要看到密钥。

---

## 2. 我这边已经准备好的东西

| 文件 | 作用 |
|---|---|
| [hub/setup_feishu.py](hub/setup_feishu.py) | 初始化：校验凭证（真打飞书）→ 生成 `feishu.env` → 建用户/订阅 → 签发绑定码 |
| [hub/run_host.py](hub/run_host.py) | 一键起三个进程：`bot_gateway` + `feishu_adapter`（含长连接收消息）+ `hub_server`（抓取） |
| [hub/bot_gateway.py](hub/bot_gateway.py) | 本地签名网关（只监听 127.0.0.1，不外网暴露） |
| [hub/feishu_adapter.py](hub/feishu_adapter.py) | 出站：outbox → 飞书卡片；入站：长连接 → `/bot/inbound` |
| [py/mw_feishu.py](py/mw_feishu.py) | 卡片/发送/错误码；`--check` 体检，`--backend sdk|http` 双后端 |
| [hub/test_host_smoke.py](hub/test_host_smoke.py) | 冒烟测试：模拟绑定+上新，验证「网关→适配器→飞书」整条链路 |

已本地验证（假飞书，不联网）：

```
OK  主机端冒烟：run_host → 网关 → 适配器 → 飞书（interactive，uuid=mw1）
OK  网页应用：免登→open_id→tag 增删全通
[e2e] OK：http/sdk 两个后端各投递成功，共 2 条，outbox=sent
```

---

## 3. 拿到凭证后怎么跑（你也可以自己操作）

### 3.1 校验 + 初始化

```bat
cd mercari_watch\hub
python setup_feishu.py --app-id cli_xxxxxxxx --app-secret xxxxxxxx --user 张三 --days 30
```

它会输出：

```
[1/4] 数据库：...\hub\normalsql\normalsql.db
[2/4] 校验应用凭证
      [1/4] 网络 open.feishu.cn → ...  OK
      [2/4] tenant_access_token  OK（凭证有效）
      [3/4] 机器人能力  OK（MercariWatch / ou_xxx）
      [4/4] 收件人 稍后由 /bind 自动获取（跳过）
[3/4] 写 feishu.env + 建用户/订阅/绑定码
      用户 #1 「张三」 到期 2026-01-05，tag 名额 5
[4/4] 下一步（用户侧操作）
  1) 把绑定码发给用户：   A1B2-C3D4-E5F6-7890
  ...
```

### 3.2 `feishu.env` 长什么样（由脚本生成，别提交到仓库）

```ini
FEISHU_APP_ID=cli_xxxxxxxx
FEISHU_APP_SECRET=xxxxxxxx
FEISHU_BACKEND=http            # http=标准库（默认，秒开）；sdk=官方 lark-oapi（首启约 30s）
BRIDGE_SECRET=<随机 48 位>
BRIDGE_CHANNEL=feishu
PERM_DB=...\hub\normalsql\normalsql.db
GATEWAY_PORT=8089
```

> 为什么默认 `http`：本机实测 `import lark_oapi` 冷启动 ~30s（会拉 1.1 万个模块），
> 抓取主循环不能为发一条通知卡半分钟。官方 SDK 后端完全可用，设 `FEISHU_BACKEND=sdk` 即可（长连接收消息必须用它）。

### 3.3 启动主机端

```bat
cd mercari_watch\hub
python run_host.py
```

预期输出：

```
主机端启动
  应用     cli_xxxxxxxx
  权限库   ...\normalsql\normalsql.db
  网关     http://127.0.0.1:8089
  [启动] bot_gateway    pid=... log=logs\bot_gateway.log
  [就绪] 网关 http://127.0.0.1:8089/health OK
  [启动] feishu_adapter pid=... log=logs\feishu_adapter.log
  [启动] hub_server     pid=... log=logs\hub_server.log
```

排障参数：`--no-hub`（不抓取，只验飞书链路）、`--no-inbound`（不建长连接）、`--duration 20`（跑 20 秒自检）、`--interval 2`（推送更即时）。

### 3.4 用户侧三步

1. 在飞书里**私聊机器人**（工作台搜应用名，或扫应用二维码）
2. 发 `/bind A1B2-C3D4-E5F6-7890`
   → 机器人回：`绑定成功，服务到期 2026-01-05，tag 名额 5`
3. 发 `/add 園田智代子`（多个用逗号）→ 之后抓到上新就会收到卡片

用户可用命令：`/status` `/list` `/add a,b` `/del a` `/help`。

---

## 4. 验证「真的通了」的四层检查

| 层级 | 怎么查 | 通了的表现 |
|---|---|---|
| ① 凭证 | `python py\mw_feishu.py --check`（在 `py/` 里跑，或填好 config 后） | 四步全 OK |
| ② 出站 | `python py\mw_feishu.py --mode app --to ou_你自己` | 手机收到一张样例卡片 |
| ③ 入站 | 用户发 `/status` | 机器人秒回到期时间 |
| ④ 全链路 | 用户 `/add 測試詞` → 等 mercari 有新品 → 自动推卡片 | 卡片里有价格 + 「查看商品」按钮 |

日志位置：`mercari_watch/hub/logs/{bot_gateway,feishu_adapter,hub_server}.log`。

---

## 5. 常见报错对照

| 现象 | 原因 | 处理 |
|---|---|---|
| `[2/4] 失败：[10003] invalid param` | app_id / app_secret 不对 | 重新复制「凭证与基础信息」里的值 |
| `[3/4] 失败：99991668` | 没加机器人能力 | 应用能力 → 机器人 |
| `[3/4] 失败：99991672` | 权限没勾 / 勾了没发版 | 勾 `im:message:send_as_bot` → 重新发版 |
| 发出报 `230013` | 用户不在可用范围 | 可用范围加人 → 重新发版 |
| 用户发消息机器人不回 | 没开长连接 / 没订阅 `im.message.receive_v1` / 少了 `im:message.p2p_msg:readonly` | 事件与回调里改订阅方式 → 加事件 → 发版 |
| 长连接连上但收不到 | 企业开启了「事件加密」/ 用了 webhook 模式而没配 URL | 订阅方式选「长连接」；或改用请求地址（需公网 HTTPS） |
| 卡片发不出 `230020` | 同一用户超过 5 QPS | 程序已按 250ms 串行；别并发猛推 |
| `[适配器] … 里还没有 feishu 身份` | 还没人 `/bind` | 正常，绑定后下一轮自动纳入 |
| 推送延迟 5–20 秒 | 适配器轮询间隔 | `--interval 2` |

---

## 6. 安全边界（别踩）

- `feishu.env` 里有 `app_secret` 和 `BRIDGE_SECRET`：**不进仓库、不发群**；已经贴出去过就在后台「重置 Secret」。
- `bot_gateway` 只监听 `127.0.0.1`，公网访问不到；`BRIDGE_SECRET` 只在本地两个进程之间用。
- 抓取侧只读 mercari 公开搜索页，`max_rps=4` 是实测安全线，别为了「更快」调到 6 以上（会软限流）。
- 想给**别的公司**的人用，得走商店应用（ISV），见 [FEISHU_DISTRIBUTE.md](FEISHU_DISTRIBUTE.md) §4.2，不是加个可用范围就行。
