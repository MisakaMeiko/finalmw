# finalmw 操作指南（PowerShell 版）

> 适用：Windows + PowerShell 5.1 / PowerShell 7，Python 3.11（实测 3.11.9）
> 程序：`finalmw` = Mercari 抓取内核 + 多用户权限 + 飞书投递 + 网页订阅页
> 文档里的路径一律以 `finalmw\` 为根；命令都在 PowerShell 里执行。

---

## 一、这个程序是什么

四个进程、一个 SQLite 库：

```
飞书用户（手机/PC）
   │  /bind /add /del /list /status
   ▼
feishu_adapter.py ──长连接收消息──▶ bot_gateway.py:8089（HMAC 签名网关）
   ▲                                      │
   └── 拉 outbox → 发卡片 ◀───────────────┘
                                          ▼
                              hub_server.py:8787（抓 mercari → 判上新 → 写 outbox）
                                          │
                              normalsql\normalsql.db（权限 + 队列 + 去重）
                                          ▲
                              webapp.py:8790（可选，飞书网页订阅页）
```

| 进程 | 监听 | 必需 | 作用 |
|---|---|---|---|
| `hub\hub_server.py` | 127.0.0.1:8787 | 是 | 抓取 + 判定上新 + 写 outbox + 旧 license API |
| `hub\bot_gateway.py` | 127.0.0.1:8089 | 是 | 适配器与业务之间的唯一通道，签名 + 幂等 + 租约 |
| `hub\feishu_adapter.py` | 无（出网 wss） | 是 | 出站发卡片、入站收命令 |
| `hub\webapp.py` | 127.0.0.1:8790 | 否 | 飞书网页应用（需公网 HTTPS + Nginx） |

**生产配置只有一个**：`hub\config.hub.sql.ini`（SQL 模式，`perm_db=normalsql\normalsql.db`）。
`hub\config.hub.ini` 是旧 JSON 模式（`hub_data\`），单独 `python hub_server.py` 会走它 —— 两套数据不要混用。

**卡片形态**：**一件商品一张卡片，不合并**（2026-12-07 起）。每张卡有商品图、价格、标题、上新时间、
商品号、「一键打开商品页」按钮和明文商品网址。想回到合并卡：启动适配器前设 `FEISHU_CARD_MERGE=1`。

---

## 二、文档索引（按使用顺序）

| 文件 | 什么时候看 |
|---|---|
| [01-环境与初始化.md](01-环境与初始化.md) | 第一次在新机器上跑：装依赖、写凭证、建第一个用户 |
| [02-启动停止与进程管理.md](02-启动停止与进程管理.md) | 日常开关机、后台常驻、开机自启、看日志 |
| [03-权限与用户管理.md](03-权限与用户管理.md) | 发码、续费、加急、停用、删号、审计（最常用） |
| [04-自检与测试.md](04-自检与测试.md) | 改完代码/换机器后验证，含已验证的测试结果 |
| [05-排障运维与数据.md](05-排障运维与数据.md) | 出问题：端口、日志、outbox 积压、备份恢复 |
| [06-单机版与旧客户端.md](06-单机版与旧客户端.md) | 只在自己电脑上抓（`py\mw_watch.py`）或旧 `userpy\` 客户端 |
| [07-全部指令速查.md](07-全部指令速查.md) | 只想复制命令，一页看完 |
| [文件用途清单.md](文件用途清单.md) | 每个文件干什么用的（全量） |
| [快捷命令.ps1](快捷命令.ps1) | 可选：dot-source 后得到 `mw-start` / `mw-stop` / `mw-status` / `mw-db` / `mw-backup` 等 |
| [备份脚本.ps1](备份脚本.ps1) | 每日备份用（在线备份库 + 凭证/配置），可直接挂计划任务 |

> 本机 PowerShell 默认执行策略是 `Restricted`，跑任何 `.ps1` 前先开一个会话级放行：
> ```powershell
> Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
> . .\操作指南\快捷命令.ps1        # 注意前面的点
> ```

---

## 三、最短路径（已经初始化过的机器）

```powershell
Set-Location C:\path\to\finalmw\hub
$env:PYTHONIOENCODING = 'utf-8'
python run_host.py
```

看到 `[就绪] 网关 http://127.0.0.1:8089/health OK` 就是跑起来了；Ctrl+C 停。
用户侧：飞书私聊机器人发 `/status`，有回复 = 双向通。

新机器从零开始 → [01-环境与初始化.md](01-环境与初始化.md)。

---

## 四、当前实测状态（2026-12-07 核对）

| 项目 | 结果 |
|---|---|
| `hub` 单元测试 | **114 个用例全过**（`Ran 114 tests ... OK`） |
| `hub\test_host_smoke.py` | 过（真起 run_host + 假飞书，收到卡片） |
| `hub\test_webapp_mock.py` | 过（免登 → open_id → tag 增删） |
| `hub\test_feishu_e2e.py` | 过（一件一卡 + uuid 幂等，http/sdk 双后端） |
| `py\test_feishu_mock.py`、`py\test_feishu_sdk_mock.py` | **断言过期**：仍在找旧字符串 `im:message:send_as_bot`（错误文案已改通用提示） |
| 现有库内容 | 测试数据，已脱敏（不含真实用户与队列数据） |

> 唯一红点是 `py\` 的两个脚本式自测，**测试期望值没跟上代码**，不是运行缺陷。修法见 [04-自检与测试.md](04-自检与测试.md) §6。

---

## 五、文档与代码的对应关系（2026-12-07 已对齐 `finalmw\README.md`）

已修正的旧说法（现在 README 里都是对的）：

| 旧写法 | 现在 |
|---|---|
| `python run_host.py --check` | 不存在此参数 → `run_host.py --duration 20` + `setup_feishu.py --check-only` |
| "59 个用例" | **103 个**（`test_*.py` 10 个文件） |
| `requirements-feishu.txt` | 只有 `requirements.txt`（顶层、`hub\README.md`、`deploy\README.md`、`py\README.md` 都已改） |
| `admin_key` 是空的 | 已填（见 `config.hub.sql.ini`），`hub_admin.py` 可直接用 |
| `poll_interval=2` | 现在是 5（每轮预算 `4×5=20`） |

仍然要注意的（代码行为，不是文档笔误）：

1. `python hub_server.py` 不带 `--config` 时读 `config.hub.ini`（**旧 JSON 模式**，数据在 `hub_data\`）。生产用 `run_host.py` 或显式 `--config config.hub.sql.ini`。
2. `docs\HANDOVER_FEISHU_HOST.md`、`docs\FEISHU_HOST_SETUP.md` 是当时的交接记录，里面的 `--check` 属历史写法，未回改（保留原貌）。
3. 三处过期测试断言仍在（见 §四）。

---

## 六、安全底线（照做就行）

- `feishu.env`、`normalsql\normalsql.db`、`config.hub.sql.ini` 的 `admin_key` 都是密钥，别提交、别外发、别放进截图。
- 8787 / 8089 / 8790 **只监听 127.0.0.1**；要给外网用就套 Nginx + 证书。
- 飞书长连接**只能单实例**：同时跑两份会让同一条消息随机落到其中一个客户端，表现为"一会儿有人回、一会儿没人回"。
- `max_rps` 不要超过 4（mercari 软限流线，超过会出现"200 但空列表"）。
