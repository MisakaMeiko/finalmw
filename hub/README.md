# hub/ — 授权式多用户框架（主机端 + 用户端）

把 `py/` 那套"单机自用"的监测程序，改造成**主机统一抓取、按授权分发给用户**的形态：

- **主机（你）**：配置配额（req 次数）和 tag 数量上限 → 签许可证 → 打包发给用户 → 随时删 tag / 停用账号
- **用户（客户）**：只能填 tag，填完同步；有新货主机推给他；**不能**改间隔、改配额、删档案
- **抓取**：主机统一做，同一个 tag 被多个用户订阅时只请求一次，结果分发

> 这一层只做「授权 + 分发」，抓取内核仍然是 `..\py\` 里那套（DPoP 自签、`entities:search`、`SORT_CREATED_TIME`）。
> 单独的 C 版（`..\src\`）与此无关，仍可独立使用。

---

## 1. 文件

| 文件 | 谁的 | 作用 |
|---|---|---|
| `mw_license.py` | 两端 | 许可证签发 / 验签（ES256，复用 `..\py\mw_dpop.py`，零第三方依赖） |
| `make_license.py` | 主机 | 一条命令：签发 + 打包 `dist\<user>\` |
| `hub_server.py` | 主机 | HTTP API + 调度抓取 + 分发队列 |
| `hub_admin.py` | 主机 | 命令行管理：`state` / `remove_tag` / `disable` / `enable` |
| `config.hub.ini` | 主机 | 端口、admin_key、轮询间隔、全局限速 |
| `client_app.py` | 用户 | 图形界面（只能填 tag）+ `--cli` 模式。**源码在 `..\userpy\`**，打包时从那里复制 |
| `mw_notify.py` / `mw_dpop.py` | 用户 | 打包时从 `..\py\` 复制过去（气泡 + 密码学实现） |
| `hub_key.json` | 主机 | **签名私钥，绝不外发** |
| `hub_pub.json` | 两端 | 公钥，用户端用它验 license |
| `hub_data\` | 主机 | `users\` `queues\` `seen\` `history\` `logs\` |
| `dist\<user>\` | 发给用户 | license.json + hub_pub.json + client_app.py + mw_dpop.py + mw_license.py + mw_notify.py + client.ini + **使用说明.txt** |
| `..\userpy\` | 用户端源码 | client_app.py / mw_license.py / mw_dpop.py / mw_notify.py / 客户使用手册.md / client.ini.example。`make_license.py` 打包前自动同步最新实现进来 |
| `bot_gateway.py` | 主机 | 平台无关的签名 Bot 网关：`/bot/inbound` `/bot/pending` `/bot/ack`（HMAC + 租约 + 回执重试） |
| `bot_commands.py` | 主机 | Bot 命令路由：`/bind` `/status` `/list` `/add` `/del` `/help` |
| `feishu_adapter.py` | 主机 | ★飞书外壳：出站租约→飞书卡片→ack；入站长连接（`lark-oapi`）→ `/bot/inbound` |
| `webapp.py` | 主机 | ★飞书网页应用：订阅页 + JSSDK 免登（code→open_id）+ tag 增删；`/api/login` `/api/tags` `/api/me` |
| `test_webapp_mock.py` | 自测 | 网页应用离线自测（假飞书免登 + 临时权限库） |
| `test_feishu_e2e.py` | 自测 | 网关 + 适配器 + 假飞书全链路（不联网） |

---

## 1.5 飞书渠道（2026-12-05 新增）

hub 的 Bot 层本来就平台无关，飞书只是多写一个外壳：

```bat
set BRIDGE_SECRET=<32 字符以上，必须与网关一致>
set BRIDGE_CHANNEL=feishu
python bot_gateway.py                       :: 签名网关（默认 127.0.0.1:8089）

set FEISHU_APP_ID=cli_xxxx
set FEISHU_APP_SECRET=xxxx
set FEISHU_BACKEND=sdk                      :: sdk=官方 lark-oapi / http=纯标准库 / auto
pip install -r ..\requirements.txt          :: 长连接（收 /bind /add）必须
python feishu_adapter.py --inbound --uids ou_a,ou_b
```

- 出站：`/bot/pending` 租约 → 飞书 `im/v1/messages`（卡片）→ `/bot/ack`，失败按 outbox 退避重试（最多 8 次）；
  **一件商品一张卡片**（不合并）：卡片带「一键打开商品页」按钮 + 明文商品网址；`FEISHU_CARD_MERGE=1` 回退成同 tag 合并卡；
- 入站：长连接收 `im.message.receive_v1`，`open_id` 即身份 `uid`，走原有 `bot_commands` 路由；
- 不需要公网 IP、不需要内网穿透（长连接只要机器能出网）；
- 全链路自测：`python test_feishu_e2e.py`（本地假飞书，不联网）。

完整方案与飞书后台配置步骤见 [../FEISHU_PLAN.md](../FEISHU_PLAN.md)。

---

## 1.6 网页应用（2026-12-05 新增）

用户不装 exe，从飞书工作台点开就是订阅页：

```bat
set FEISHU_APP_ID=cli_xxxx
set FEISHU_APP_SECRET=xxxx
set PERM_DB=hub_data\perms.db
python webapp.py                 :: 127.0.0.1:8790
```

- 页面用 JSAPI `tt.requestAccess({appID})` 拿 `code` → 后端 `authen.v1.access_token` 换 `open_id` → 查 `identities`，**全程没有登录框**；
- 只信飞书返回的 `open_id`，会话 token 后端自己签（30 分钟）；
- 开发者后台要开「网页应用」能力，填桌面端/移动端主页 `https://域名/app/`，并在安全设置里加 H5 可信域名；
- 卡片里跳转用 AppLink：`https://applink.feishu.cn/client/web_app/open?appId=cli_xxx&path=/&mode=sidebar`；
- 离线自测：`python test_webapp_mock.py`（假飞书免登 + 临时库）。

完整的分发说明（企业内 vs 商店应用、用户旅程、坑位）见 [../FEISHU_DISTRIBUTE.md](../FEISHU_DISTRIBUTE.md)。

---

## 2. 主机：四步开张

```bat
cd mercari_watch\hub

:: 0) 先改配置里的 admin_key（别用默认值）
notepad config.hub.ini

:: 1) 起服务（前台跑，Ctrl+C 停）
python hub_server.py

:: 2) 签一个用户：最多 3 个 tag、总额度 5000 次、每分钟 6 次、30 天有效
python make_license.py --user alice --tags 3 --req-total 5000 --req-per-min 6 --days 30

:: 3) 把 dist\alice\ 整个目录压缩发给用户
```

### 新增：启动认证（十分钟随机 license）

先按原流程签发用户安装包，再由主机生成该用户的认证码：

```bat
python hub_admin.py issue_license alice
```

把输出的随机 license 单独发给用户。它绑定用户名，生成后 **10 分钟内有效、仅可兑换一次**；重新生成会使该用户旧码失效。用户每次启动必须手动输入；空码、无效码和过期码均不能使用服务。GUI 认证通过前不显示 tag 输入界面，CLI 认证失败直接退出。客户端需要原来的签名 license.json 和公钥，以及本次输入的认证码。

主机对 status、submit、pull 强制验证 X-Session 会话，不接受旧客户端仅凭 X-Token 调用。会话不落盘，主机重启后需要重新签发认证码并让客户端重新登录。10 分钟是认证码兑换期限，不是成功登录后的使用时长；成功登录仍受原授权期限、配额和停用状态约束。

认证码验证的是用户身份，不能证明某个 tag 在 Mercari 有商品结果。未改动原 tag 搜索与清洗规则。必须使用非默认 admin_key，并为外网访问配置 HTTPS。

日常管理：

```bat
python hub_admin.py state                          :: 谁在用 / 配额 / 队列积压 / 备注
python hub_admin.py remove_tag alice 園田智代子    :: 删 tag —— 立刻停推
python hub_admin.py remove_tag alice 園田智代子 --ban  :: 删掉并拉黑，防止用户自己加回来
python hub_admin.py clear_tags alice               :: 清空该用户全部 tag
python hub_admin.py disable alice                  :: 停用账号（待发消息一并清空）
python hub_admin.py enable alice
python hub_admin.py quota alice --total 20000 --per-min 8 --reset   :: 续费 / 调速
python hub_admin.py quota alice --max-tags 5       :: 扩容名额（缩容会截断并停推被截掉的 tag）
python hub_admin.py reset_device alice             :: 解绑，让用户换机后重新激活
```

调试用：

```bat
python hub_server.py --once                :: 只跑一轮抓取就退出
python hub_server.py --config config.hub.test.ini   :: 换配置（测试端口 8799）
```

---

## 3. 用户：只能填 tag

打包目录里双击 `client_app.py`（需要 Python 3.9+，无需任何第三方库）：

1. 顶部显示主机签的授权：用户、可加几个 tag、剩余配额、主机地址
2. 输入框填关键词 → 「添加」（到上限会拒绝，并提示联系主机）
3. 「同步到主机」
4. 之后主机抓到的**新上架**会弹右下角气泡；历史记录留在主机，不占用户硬盘

命令行（调试/无桌面环境）：

```bat
python client_app.py --cli status
python client_app.py --cli submit "園田智代子,genshin"
python client_app.py --cli pull --since 0 --notify
```

> 用户端能看到的只有 license 里的数字；改 `license.json` 任何一个字节 → 验签失败 → 连请求都不发。

---

## 4. API

| 方法 | 路径 | 鉴权 | 作用 |
|---|---|---|---|
| GET | `/health` | — | 存活检查 |
| POST | `/api/activate` | license 签名 | 首启登记（token 由 license 下发，绑定这台安装） |
| POST | `/api/submit` | X-User + X-Token | 交 tag 列表（≤ max_tags、去重、禁词拒收） |
| GET | `/api/pull?since=N` | 同上 | 取消息（取走即 ACK） |
| GET | `/api/status` | 同上 | 配额 / 名额 / 当前 tags |
| GET | `/api/admin/state` | X-Admin-Key | 全量概览 |
| POST | `/api/admin/remove_tag` | 同上 | 删 tag（`ban=true` 顺便拉黑） |
| POST | `/api/admin/clear_tags` | 同上 | 清空该用户全部 tag |
| POST | `/api/admin/set_quota` | 同上 | 续费 / 改额度 / 改 tag 名额 |
| POST | `/api/admin/set_active` | 同上 | 停用 / 启用账号 |
| POST | `/api/admin/reset_device` | 同上 | 解绑设备，允许换机重新激活 |

请求体都是 JSON；错误统一 `{"ok": false, "error": "..."}`。

---

## 5. 配额口径

| 项 | 含义 | 落点 |
|---|---|---|
| `req_total` | 总请求额度 | `users\<user>.json` 的 `quota_used`，签在 license 里作为初始值 |
| `req_per_min` | 每分钟上限 | 60 秒滑动窗口 `win[]` |
| 计一次的单位 | **一个（用户, tag）每轮** | 共享 tag 只发一次 HTTP，但每个订阅者各扣一次（公平且简单） |

用尽后：该用户所有 tag 从调度计划里消失，`/api/status` 与 `/api/pull` 都返回
`quota_exhausted: true`，用户界面提示"配额已用尽，请联系主机"。

**续费**（不用重发安装包）：

```bat
python hub_admin.py quota alice --total 20000 --per-min 8 --reset
```

`--reset` 把 `quota_used` 归零；不 reset 就是"追加额度"（`--total` 直接抬高上限）。
改完下一轮就恢复抓取，用户端无需重启。

> 注意：`activate` **不会**用 license 里的数字覆盖主机端配额 —— 配额以主机账本为准，
> 否则主机调过的值会被用户重启冲回去。license 只决定「最初授权」和「有效期」。

`--max-tags` 缩小是**立即生效**的授权收缩：超出的 tag 按提交顺序截断，被截掉的 tag
走和 `remove_tag` 一样的"立刻停推"路径（队列里它的消息一并丢弃）。

全局还有一层 `max_rps`（默认 4）：实测站点安全线，超过 6 会出现 **200 但空列表**的静默限流。

---

## 6. 「删除即停」是怎么保证的

主机删 tag（`remove_tag`）时同时做三件事：

1. 从 `users\<user>.json` 的 `tags` 里移除（调度计划下次重建时就不再抓）；
2. **立刻**把 `queues\<user>.jsonl` 里该 tag 的待发消息删掉（`dropped` 会打印出来）；
3. 可选加入 `banned`，用户再提交也会被拒（返回 `banned` 列表）。

即使出现极端时序（队列刚写进去、还没来得及清），`pull` 返回前还有第二道闸：

```python
allowed = set(rec["tags"])
for msg in queue:
    if msg["tag"] not in allowed: continue   # 不在授权里 → 丢弃，不推给用户
```

所以「主机端删了 tag 之后，这个 tag 的任何内容都不会再到用户手上」，也不会因为
用户端还拿着旧 tag 名而报错——用户端下次 `status`/`pull` 拿到的 `tags` 已经是新的。

---

## 7. 安全须知（自己部署时）

- **`hub_key.json` 是唯一的信任根**：泄露了，别人就能签任意 license。它不会被复制进 `dist\`；
  主机上也建议只放在管理员账户可读的目录。
- **`admin_key` 必须改**（默认 `change-me`）。管理接口只认这个头，没有二次验证。
- **默认只听 127.0.0.1**。要给外网用户用：改成 `0.0.0.0` 并**务必**套 TLS 反代
  （Caddy/nginx），否则 license 和 token 明文过网。
- `client_token` = 设备绑定：同一份 license 在第二台机器 activate 会被 409 拒绝
  （换机就重新签一张）。
- 用户端不下载你的档案、不碰别人的数据；主机只回该用户自己的队列。

---

## 8. 已知 TODO（上生产前）

1. `hub_data` 现在是 JSON 文件 + 进程内锁，单进程够用；多进程/多机要换 SQLite 或 Redis。
2. 推送是轮询（默认 20 s）。要"秒级"改成 SSE / 长轮询 / Webhook。
3. 配额只在内存 + json 里记，进程崩溃会丢最后几秒的计数（可接受，量级小）。
4. 用户端没有自动更新机制；改协议就要重发安装包。
5. ~~没有续费/改配额接口~~ → 已实现 `POST /api/admin/set_quota` + `hub_admin.py quota`；
   还缺一个"用户自助续费页"（现在由主机代为操作）。
6. 用户端只有"添加"，没有"移除"入口（按需求刻意如此：删 tag 只能主机做）。

---

## 9. 实测记录（2026-12-02）

测试配置 `config.hub.test.ini`（端口 8799、轮询 8 s、`archive=0`），真站点数据：

```
[激活] test1: 上限 2 个 tag, 额度 60 次 / 6 每分钟
[提交] test1: 2 个 tag -> 園田智代子 | genshin
[基线] 園田智代子: 登记 99 件在售商品（不推送）
[基线] genshin: 登记 111 件在售商品（不推送）
[上新] 園田智代子: 96 件（327 ms）→ 1 个用户 ['test1']
[删tag] test1: 園田智代子（已存在, 丢弃 2 条待发消息）
[配额] quota: 用尽（2/2），此后不再抓取
```

| 验收项 | 结果 |
|---|---|
| license 验签 / 改字段后拒绝 | PASS |
| 激活（token 绑定） | PASS |
| 提交超上限 | 拒绝并提示（`最多 N 个 tag`） |
| 首轮只建基线、不推送 | PASS（99 / 111 件只登记） |
| 有上新 → 入队 → 客户端 pull 收到 | PASS（1 件 / 96 件两批） |
| pull ACK 语义（第二次拉空） | PASS |
| **删 tag 后立刻停推** | PASS（队列丢弃 2 条，客户端只收到 genshin） |
| 删 tag 后调度不再抓该 tag | PASS（后续轮次只抓 genshin） |
| `--ban` 后用户再提交 | PASS（被拒收，tags 只留 genshin） |
| 配额用尽 | PASS（`charge` 返回 False，从计划里消失） |
| 每分钟窗口 | PASS（同一分钟超过 6 次后该轮 `抓了 0 个 tag`） |
| 续费 `quota --reset` | PASS（21/60 → 0/200，备注写入） |
| 缩容 `quota --max-tags 1` | PASS（截断 `初音ミク`，队列同步清理） |
| `clear_tags` | PASS（清空 tag + 丢弃 2 条待发消息） |
| `reset_device` 后重新激活 | PASS（token 自动重绑，配额与 tag 保留） |
| `disable` 后提交 | PASS（`账号已被主机停用`） |

`dist_test\test1\` 这一份是测试产物，可以留着直接双击看界面，也可以删掉重新签。
