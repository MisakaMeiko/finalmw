# finalmw — Mercari Watch 主机端（飞书形态）

封装时间：2026-12-06　来源目录：`mercari_watch`（原目录保持不动）
最近核对：2026-12-07（bug 修复与测试补齐后，`hub` 单元测试 **103 个全过**）

> **所有操作指令（PowerShell）见 [操作指南/README.md](操作指南/README.md)。**
> 本文件只讲"这是什么、怎么摆、为什么这么拆"；具体敲什么命令去操作指南。

这是把「抓取内核 + 多用户权限 + 飞书投递 + 网页订阅页」抽出来的一份**独立可部署包**。
原来的 `mercari_watch` 里有 C 版桌面程序、CDP 抓包实验、旧微信客户端等大量历史文件，
这里只保留**新程序运行所需的东西**，其余归到 `legacy/`。

---

## 一、运行架构（4 个进程 + 1 个库）

```
                 ┌──────────── 服务器 / 本机 ────────────┐
 飞书客户端  ←──→ │ feishu_adapter.py   长连接收消息 + 发卡片 │
 （用户侧）       │        ↓ 签名 HTTP                      │
                 │ bot_gateway.py  127.0.0.1:8089（HMAC 网关）│
                 │        ↓                                │
                 │ hub_server.py   抓 mercari → 判上新 → outbox│
                 │        ↓                                │
                 │ reliable_store.py  SQLite（权限 + 队列）   │
                 │        ↑                                │
                 │ webapp.py  订阅页（可选，需公网 HTTPS）    │
                 └────────────────────────────────────────┘
```

| 进程 | 监听 | 必需 | 说明 |
|---|---|---|---|
| `hub/hub_server.py` | 127.0.0.1:8787 | ✅ | 抓取 + 判定 + 写 outbox + 旧 license API |
| `hub/bot_gateway.py` | 127.0.0.1:8089 | ✅ | 适配器与业务之间的唯一通道，签名 + 幂等 + 租约 |
| `hub/feishu_adapter.py` | 无（出网 wss） | ✅ | 出站推卡片、入站收 `/bind /add` |
| `hub/webapp.py` | 127.0.0.1:8790 | 可选 | 飞书内的订阅页，需 Nginx + 证书 |
| `hub/normalsql/normalsql.db` | — | ✅ | 权限（users/identities/subscriptions/tags/bind_codes）+ 队列（outbox） |

生产配置只有一份：`hub/config.hub.sql.ini`（SQL 模式，`perm_db=normalsql/normalsql.db`）。
`hub/config.hub.ini` 是旧 JSON 模式（`hub_data/`），**单独跑 `python hub_server.py` 会走它**，两套数据不要混用。

**卡片形态（2026-12-07 起）**：**一件商品一张卡片，不合并**。每张卡含商品图、价格、标题、
上新时间、商品号，以及「一键打开商品页」按钮 + 明文商品网址（可复制）。
要回到旧的「同一 tag 一个窗口合并成一张卡」，启动适配器前设 `FEISHU_CARD_MERGE=1`（单机版写 `one_card_per_item=0`）。

---

## 二、目录

```
finalmw/
├─ README.md                 本文件
├─ 操作指南/                 ★全部 PowerShell 指令（先看这里）
│  ├─ README.md              索引 + 架构 + 实测状态
│  ├─ 01~07-*.md             环境/启动/权限/测试/运维/单机版/速查
│  ├─ 文件用途清单.md        每个文件干什么用（全量）
│  ├─ 快捷命令.ps1           mw-start / mw-stop / mw-status / mw-db / mw-backup
│  └─ 备份脚本.ps1           在线备份库 + 凭证，可挂计划任务
├─ requirements.txt          只给长连接用（lark-oapi）；其余全 stdlib
├─ hub/                      ★ 主机端全部代码
│  ├─ hub_server.py          抓取 + HTTP API + 记账（SQL / 旧 JSON 双模式）
│  ├─ reliable_store.py      SQL：users/subscriptions/tags/outbox/due_at/幂等/配额
│  ├─ db.py perms.py         ★身份表、唯一权限判定、期限调控（guard）
│  ├─ sched.py               抓取调度：scan_interval + 预算 Σ(1/间隔)≤max_rps + 并发
│  ├─ bridge.py              渠道协议（feishu / wecom_kf / mp / wx / bridge）
│  ├─ bot_commands.py        /bind /status /list /add /del /help（频率类固定拒绝）
│  ├─ bot_gateway.py         签名网关（/bot/inbound /bot/pending /bot/ack）
│  ├─ feishu_adapter.py      飞书出站租约推送 + 长连接入站（一件商品一张卡）
│  ├─ webapp.py              飞书网页应用（免登订阅页）
│  ├─ http_guard.py          body 上限 + 连接数上限
│  ├─ tag_rules.py           tag 归一化
│  ├─ setup_feishu.py        ★一键初始化：凭证 → feishu.env → 建号 → 发绑定码
│  ├─ issue_bind_code.py     建号 + 开通 + 发码（一条命令）
│  ├─ perm_admin.py          ★权限管理 CLI（20 个子命令）
│  ├─ run_host.py            ★一键拉起全部进程（单实例保护 + 日志落盘）
│  ├─ hub_admin.py           旧 HTTP 管理 CLI（走 /api/admin/*）
│  ├─ online_test.py         真链路自测（发图片/卡片/outbox）
│  ├─ sandbox.py             本地沙盒（假 mercari + 真网关，testsql）
│  ├─ _reconcile.py          对账：平台 vs 已见 vs 已推
│  ├─ _agecheck.py           上架时间分布，评估 max_item_age_hours
│  ├─ mw_license.py          旧 license 签名（hub_server 仍 import，勿删）
│  ├─ make_license.py        旧单机版签发 + 打包
│  ├─ config.hub.sql.ini     ★SQL 生产配置
│  ├─ config.hub.ini         旧 JSON 配置
│  ├─ config.hub.test.ini    测试配置（8799）
│  ├─ feishu.env(.example)   ★凭证（真文件不进仓库）
│  ├─ README.md / LOCAL_SQL_GUIDE.md / HANDOVER_AUTH_ONLINE_2026-12-03.md
│  ├─ logs/                  运行日志（gateway / adapter / hub / webapp）
│  ├─ normalsql/             库 + runtime（history / seen / queues / identity）
│  └─ test_*.py              10 个文件、103 个用例（见第七节）
├─ py/                       抓取内核 + 飞书客户端（被 hub 引用）
│  ├─ mw_api.py mw_auth.py mw_store.py mw_dpop.py   抓取 / DPoP / 去重
│  ├─ mw_feishu.py           飞书客户端（stdlib + SDK 双后端，--check 六步体检）
│  ├─ mw_push.py             推送门面（托盘 + 飞书）
│  ├─ mw_watch.py            单机主循环（--no-feishu 可关）
│  ├─ mw_tags.py mw_report.py mw_ratelimit.py        改 tag / 记录页 / 限流压测
│  ├─ safe_network.py        出网地址校验（SSRF 防线）
│  ├─ config.ini             [general] [feishu] [tags]
│  └─ test_feishu_mock.py / test_feishu_sdk_mock.py
├─ deploy/                   systemd ×4 + nginx + 服务器部署说明
├─ docs/
│  ├─ HANDOVER_FEISHU_HOST.md    ★思路 + 改了哪些文件 + 验收 12 项
│  ├─ FEISHU_PLAN.md             接口与频控事实
│  ├─ FEISHU_DISTRIBUTE.md       客户端形态与分发
│  └─ FEISHU_HOST_SETUP.md       开放平台后台点击步骤
├─ userpy/                   旧桌面客户端（legacy，仅 test_login_license 用）
└─ legacy/
   ├─ patches/               一次性源码修改脚本（已并入现码，勿运行）
   └─ docs/HANDOVER.md       旧 C/桌面版交接
```

---

## 三、快速开始

### 3.1 只验证代码（不需要任何凭证）

```powershell
cd hub
python -m unittest discover -s . -p "test_*.py"     # 期望 Ran 158 tests ... OK
python test_host_smoke.py                            # 真起 run_host + 假飞书
python test_webapp_mock.py                           # 网页应用免登
```

### 3.2 本机跑通飞书链路

```powershell
cd hub
python setup_feishu.py --app-id cli_xxx --app-secret xxx --user alice --days 30
python setup_feishu.py --check-only     # 六步体检，不写任何文件
python run_host.py --duration 20        # 起 20 秒自检，自动退出
python run_host.py                      # 前台常驻（Ctrl+C 停）
```

然后在飞书里私聊机器人发 `/bind <setup 输出的绑定码>`，再 `/add 关键词`。

### 3.3 部署到服务器

见 [deploy/README.md](deploy/README.md)。要点：`pip install -r requirements.txt`（不是 `requirements-feishu.txt`，那个名字已不存在）、
`run_host.py --duration 20` 做预检、systemd 三个 unit、**适配器只跑单副本**。

---

## 四、日常操作（最常做的几件事）

完整命令在 [操作指南/03-权限与用户管理.md](操作指南/03-权限与用户管理.md)，这里只列高频：

```powershell
cd hub
python perm_admin.py list                                   # 谁在用、到期、频率、tags
python perm_admin.py add alice --days 30 --max-tags 3       # 建号 + 开通
python perm_admin.py code alice --ttl 72h                   # 发一次性绑定码
python perm_admin.py interval alice --secs 10s              # 只改频率（立即生效）
python perm_admin.py renew alice --days 30                  # 续期
python perm_admin.py expire alice --at "2026-12-31 23:59"   # 指定到期 / 缩短
python perm_admin.py suspend alice                          # 暂停（恢复用 resume）
python perm_admin.py audit alice                            # 看每次改动
python issue_bind_code.py --user bob --days 30 --max-tags 2 --interval 15s
```

**检测频率**（`subscriptions.scan_interval`，秒；0 = 自动）：

- 只影响该用户的关键词多久抓一次；同一 tag 有多个订阅者时取**最快**的那个抓，抓到的结果按各自频率下发（outbox `due_at`）。
- 下限 5 秒（站点安全线 4 req/s），上限 24 小时；`auto` = 用 `default_scan`（30）。
- 预算约束：`Σ(1 ÷ 间隔) ≤ max_rps`。4 req/s 下 10 秒档每人占 0.1 rps，最多约 40 人；超预算不报错，按超期倍数排队，最旧的先抓。
- 用户端改不了：发 `/interval` `/fast` 会收到固定拒绝话术。

期限只存在 `subscriptions.expire_at` 一张表里，改完立刻生效；抓取调度同步跳过过期用户。

---

## 五、这个包里**没有**什么（刻意排除）

| 排除项 | 原因 | 需要时去哪找 |
|---|---|---|
| `feishu.env`（真实凭证） | 含密钥 | 让 `setup_feishu.py` 重新生成；本机现有一份，别外发 |
| `hub_key.json` / `hub_pub.json` | 私钥 | 原目录 `mercari_watch/hub/` |
| `normalsql/` `hub_data*/` `testsql/` | 运行数据 | 新环境首次运行自动创建（本机已有现成库） |
| `src/` `MercariWatch.exe` `capture/` `probe/` `build/` `browser-profile/` | C 版桌面程序与抓包实验 | 原目录 |
| `_backup/`、`__pycache__`、各类日志 | 垃圾 | — |
| 5 个一次性补丁脚本 | 会直接改源码 | `legacy/patches/`（只读参考） |

---

## 六、已知事项（上线前逐条确认）

1. **`admin_key` 已填**（见 `config.hub.sql.ini`，38 位随机串）。要轮换就改这里 + 重启 hub，并同步 `hub_admin.py --key`；`config.hub.ini` 里仍是 `change-me-please`（旧 JSON 模式用）。
2. **`poll_interval=5`** → 每轮预算 `max_rps × poll_interval = 4×5 = 20` 个请求。tag 很多时再往上调（5~10 都合理），不要靠调大 `max_rps` 提速度。
3. **两处测试断言过期**（业务功能正常，只是期望值没跟上）：
   - `py/test_feishu_mock.py`、`py/test_feishu_sdk_mock.py` 仍在找旧字符串 `im:message:send_as_bot`。
   `hub/test_feishu_e2e.py` 的 uuid 断言已随「一件一卡」对齐（`uid:outbox_id`），现为全绿。
   修法见 [操作指南/04-自检与测试.md](操作指南/04-自检与测试.md) §6。
4. `feishu_adapter.py` 的长连接**只能跑单副本**（飞书集群模式会把消息随机给一个客户端）。
5. 时钟必须同步（HMAC 有 ±300s 时间窗），Windows 开 `w32time` / 服务器开 `chrony`。
6. 旧认证栈（`/api/activate` + `license.json` + `userpy/`）仍并存于 `hub_server.py`，与新飞书 `/bind` 两套身份不要混用。
7. `python hub_server.py` 不带 `--config` 时读 `config.hub.ini`（**旧 JSON 模式**，数据在 `hub_data/`）。生产要么用 `run_host.py`，要么显式 `--config config.hub.sql.ini`。
8. `max_item_age_hours=24`：只推 24 小时内上架的；改成 0 会连改价/重新上架的老货一起推。

---

## 七、测试清单（`hub/`，共 158 个 unittest + 3 个脚本式）

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `test_perms.py` | 34 | 权限库 / 判定 / 绑定码一次性 / Bot 路由 / 桥接协议 |
| `test_sched.py` | 19 | 调度分层、预算上限、优先级、并发限速、配额推导 |
| `test_delivery_pacing.py` | 12 | 抓取共享一次、下发按各自频率（`due_at`） |
| `test_card_delivery.py` | 11 | **一件一卡**：3 件 → 3 张卡、按钮 url = 明文网址、缺 url 按商品号还原、单件失败不牵连、`FEISHU_CARD_MERGE=1` 回退 |
| `test_quota.py` | 11 | 请求额度：NULL=不限、额度用尽即停、调大立即生效、`--reset` 灌满、每分钟窗口、CLI 端到端 |
| `test_admin_bot.py` | 33 | **飞书管理命令**：`/help` 分级、`/sql` 总览、`/new license` 发码、`/set tags\|interval\|expire\|quota`、`/tag add\|del`、非管理员越权拦截、管理员自身过期仍可用 |
| `test_user_rights.py` | 17 | 用户三条写入路径都改不了频率（Bot / 网关 / 网页） |
| `test_security.py` | 8 | body 上限、字段白名单、签名与重放 |
| `test_sql_integration.py` | 8 | localhost + 隔离 SQLite + 真 HTTP 搜索 |
| `test_login_license.py` | 5 | 旧 license / `/api/activate` 离线校验 |
| `test_host_smoke.py` | 脚本 | 真起 `run_host` + 假飞书：绑定 → 上新 → 收到卡 |
| `test_webapp_mock.py` | 脚本 | 网页应用免登 → open_id → tag 增删 |
| `test_feishu_e2e.py` | 脚本 | 网关 + 适配器 + 假飞书全链路（一件一卡、uuid 幂等） |

跑法（`hub/` 下）：

```powershell
python -m unittest discover -s . -p "test_*.py"      # 158 tests
python -m unittest test_card_delivery -v             # 只跑卡片形态
python test_host_smoke.py; python test_webapp_mock.py
```

---

## 八、安全底线

- `feishu.env`、`normalsql/normalsql.db`、`admin_key` 都是密钥：不进仓库、不外发、不进截图。
- 8787 / 8089 / 8790 只监听 `127.0.0.1`；要给外网用就套 Nginx + 证书。
- `max_rps` 保持 4（mercari 软限流线，≥6 会出现"200 但空列表"）。
- 删 tag = 两道闸（入队时查、`pull` 返回前再查），删完该 tag 的任何内容都不会再到用户手上。

---

## 九、开源说明与许可

本项目以 [MIT](LICENSE) 协议开源，按现状提供，不附带任何担保。

- 仅用于个人学习与技术研究。使用前请自行确认目标站点的服务条款、robots 约定与当地法律要求，风险自负。
- 仓库内**不含**任何真实凭证、用户数据或运行数据库；`feishu.env`、`normalsql/`、`logs/` 等均由 `.gitignore` 排除。
- 首次部署请复制模板自行填写：`hub/feishu.env.example` → `hub/feishu.env`，`hub/config.hub.sql.example.ini` → `hub/config.hub.sql.ini`（`admin_key` 换成随机串）。
- 默认限速 `max_rps=4` 是实测安全线，请不要为提高速度调大；引发站点风控或封禁与本项目无关。

