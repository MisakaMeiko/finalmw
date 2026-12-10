# py/ — Mercari 监测（Python 直连 API 版）

C 版（`..\src\`、`..\MercariWatch.exe`）保留不动，当对照/回退。这里是新路线：
**不再接管浏览器**，纯 Python 直接 `POST https://api.mercari.jp/v2/entities:search`。

- 零第三方依赖（只用 stdlib：`http.client` / `ssl` / `hashlib` / `hmac` / `secrets` / `gzip` / `json`）
- 不需要浏览器、不需要 cookie、不需要登录态、不需要 token
- 鉴权只有 DPoP proof（ES256），密钥本地自己生成 —— 原因与证据见 `..\capture\FINDINGS.md`

---

## 快速开始

```bat
cd mercari_watch\py

python mw_dpop.py                     :: 密码学自检（P-256 / ES256 / JWT 往返）
python mw_api.py --capture-test 園田智代子   :: 抓 ≥100 条，打印条数/耗时/是否翻页
python mw_watch.py --once             :: 单轮：首轮建基线，不推送
python mw_watch.py                    :: 常驻轮询（30 s ±25%），弹托盘气泡 + 写记录页
```

或者双击 `run.bat`（等价于 `python mw_watch.py`）。

常用参数：

| 命令 | 作用 |
|---|---|
| `mw_watch.py --rounds 10 --interval 5000` | 连跑 10 轮、5 s 间隔（压测用） |
| `mw_watch.py --tag genshin --once` | 只跑指定 tag |
| `mw_watch.py --no-notify` | 不弹气泡 |
| `mw_watch.py --no-feishu` | 不推飞书（临时关掉 `[feishu]`） |
| `mw_feishu.py --dry-run` | 打印飞书卡片 JSON（不发请求） |
| `mw_feishu.py --backend sdk --to ou_xxx` | 用官方 SDK 真发一条样例卡片 |
| `mw_push.py --test` | 用 `config.ini` 的 `[feishu]` 真发一条样例卡片 |
| `python test_feishu_mock.py` | 飞书通道离线自测（http 后端，本地假服务器，不联网） |
| `python test_feishu_sdk_mock.py` | 飞书通道离线自测（sdk 后端，`.domain()` 指向假服务器） |
| `mw_watch.py --json` | 每轮输出一行 JSON 统计（给脚本/看板用） |
| `mw_api.py 園田智代子 --json` | 单页原始结果 |
| `mw_api.py 園田智代子 --after 1796100000` | 只要该时间之后上架的（`createdAfterDate`） |
| `mw_auth.py --reset` | 换一对新密钥（不需要，纯保险） |
| `mw_report.py` | 重新生成所有 tag 的记录页（默认 `data\history`） |
| `mw_notify.py` | 单独测一下托盘气泡能不能弹 |
| `mw_store.py --selftest` | 存储层自测（追加日志 / 重放 / 压实 / 去重） |
| `mw_store.py --sync` | **手动更新所有商品**：追加日志合并进快照 + 刷新记录页（`--no-report` 只合并） |
| `mw_store.py` | 看每个 tag 有多少条、快照多大、日志攒了多少行 |
| `mw_tags.py add ポケモンカード` | 加 tag（`list` / `remove` / `set` 同理，见下） |
| `mw_ratelimit.py --dry-run` | 频率上限压测（默认走代理，见下「限流与频率」） |
| `stop.bat` | 结束所有 `mw_watch.py` 实例（按命令行匹配，不误杀别的 python） |
| `fix_history_dir.bat` | 旧版（12-02 00:00 之前启动的）监测窗口关掉后，跑一次清掉根目录遗留的 `history\` |

> 只有一个实例能跑：`mw_watch.py` 启动时占住 `127.0.0.1:49731` 当单实例锁，
> 第二个实例会直接退出并提示（确实要并行加 `--allow-multi`）。

## 限流与频率（实测数据）

2026-12-02 用 `mw_ratelimit.py` 从 0.5 一路压到实际 ~13 req/s，约 800 次请求：

| 实际频率 | 结果 |
|---|---|
| ≤ 2.5 req/s | **完全干净**：几百次请求，零错误、零空结果 |
| ~8 req/s | 仍无 429/403，但开始出现 `HTTP 200` + **空 items**（软限流） |
| ~13 req/s | 空结果连续 5~13 次；仍然**没有** 429/403，也没有 IP 封禁 |
| 压测后 | 单发立刻恢复 `200 / items=3`，无残留惩罚 |

结论：**硬封禁没触发过，真正的风险是「静默降级」——200 但返回空列表**。
当前 `interval_ms=30000`（2 tag = 0.067 req/s）比干净上限低 37 倍，安全余量极大；
间隔压到 5 s（0.4 req/s）仍在干净区间。完整表格见 `data\logs\ratelimit_summary.md`。

内置防护：主循环遇到 **429/403** 会写 `[限流] … 当前频率 X req/s` 日志 + 弹气泡，
并把间隔 ×2（最多 ×16）；成功后每轮 ×0.75 回落。

重测：

```bat
python mw_ratelimit.py --dry-run                              :: 看计划
python mw_ratelimit.py --ladder 0.5,1,2 --step-seconds 15     :: 低档复核（默认走代理）
python mw_ratelimit.py --ladder 5,10 --concurrency 8          :: 并发上压
python mw_ratelimit.py --route direct                         :: 直连（烧本机 IP）
```

## 容量：N 个 tag 需要多大频率

`req/s = tag 数 ÷ 轮询间隔(秒)`（每个 tag 每轮 1 个请求，`pages=1`）。实测：

| tag 数 | 间隔 | 需要 req/s | 落在哪 |
|---|---|---|---|
| 2 | 30 s | 0.067 | 干净区（余量 37×） |
| 10 | 30 s | 0.33 | 干净区 |
| 100 | 90 s | 1.11 | 干净区（≈ 串行自然速度） |
| 100 | 60 s | 1.67 | 干净区 |
| 100 | 30 s | **3.33** | 灰区：不封，但接近软限流 |
| 100 | 10 s | 10.0 | 软限流区：`200` 但开始返回空 items（静默失败） |

**关键：现在的 `mw_watch.py` 是串行抓的**，100 个 tag 实跑一轮 **88.4 s / 1.13 req/s**、
100 次请求 0 错误 0 空结果。也就是说把 `interval_ms` 配成 30000 **也不会真的打到 3.3 req/s** ——
串行本身就是限速器，实际节奏是「88 s 抓完 + 30 s 休息」，每个 tag 约 2 分钟刷新一次。

所以：

- 只想要「安全不掉线」→ 就这样跑，100 个 tag 也不会被封；
- 想要「100 个 tag 都 30 s 刷新」→ 必须并发（约 4~8 线程），会进灰区（3.3 req/s），
  需要在客户端加「连续空结果告警」，因为软限流不报错；
- 首轮基线 `baseline_pages=2` 会给每个 tag 打 2 个请求，100 个 tag = 200 次突发，
  建议 tag 数 >20 时把它改成 `1`。

## 并发、限速与每 tag 独立频率

主循环是「调度器 + 线程池 + 全局令牌桶」：

```
[最小堆调度] 按每个 tag 的 next_due 到点派活
      ↓
[线程池 workers] 每线程一个独立 http.client 连接
      ↓ 取令牌
[全局令牌桶 max_rps] 一键限速，所有线程加起来不超过这个速率
      ↓
抓取 → 去重落盘 → 推送 → 记录页 → 排下一次
```

三层频率控制：

| 层 | 配置项 | 作用 |
|---|---|---|
| 每 tag 周期 | `[tags]` 里 `名前\|毫秒` | 单个 tag 想多快多快（如 `1=園田智代子\|10000`） |
| 全局上限 | `max_rps` | **一键限速**：整体不超过 N req/s（0=不限） |
| 自适应 | 自动 | 429/403 → 该 tag 间隔 ×2；连续 `200+0条` → 也 ×2；成功后 ×0.75 回落 |

实测（100 个 tag）：`workers=8` + `max_rps=4` → 全量一轮 **25 秒**，零错误、零空结果；
`max_rps=6` 开始出现「200 但空列表」的软限流（37%），所以默认给 4。

命令行临时覆盖：

```bat
python mw_watch.py --max-rps 2          :: 临时全局压到 2 req/s
python mw_watch.py --workers 4          :: 临时改并发
python mw_watch.py --tag "原神|10000"   :: 临时用这个 tag、10 秒一次
```

改配置**不用重启**（每 2 秒检查 `config.ini`）：tag 增删、周期、`max_rps`、`page_size` 都会热重载；
只有 `workers`（线程数）改了需要重启。

## 部署与容量（实测画像）

单个请求的真实开销（2026-12-02 实测）：

| 项 | pageSize=30 | pageSize=120 |
|---|---|---|
| 传输体积（gzip） | 3.8 KB | 10.3 KB |
| 解压后 | 25.7 KB | 91.2 KB |
| 请求体 | 1.1 KB | 1.1 KB |
| DPoP 签名（纯 Python P-256） | 2.8 ms | 2.8 ms |

进程本身：空载 ~10 MB，每条档案记录约 0.5~1 KB（5 万条时 33 MB）。

### 选什么机器

| 规模 | 配置 | 说明 |
|---|---|---|
| ≤ 20 个 tag（30 s 周期） | **1 vCPU / 512 MB** | 任何小 VPS、旧笔记本、树莓派、NAS 都能跑；流量 < 1 GB/天 |
| **100 个 tag（4 req/s）** | **1~2 vCPU / 1 GB / 20 GB SSD** | 流量约 3.5 GB/天（pageSize 30 时 1.3 GB/天）；CPU 占用 < 5% 单核 |
| 500 个 tag | 2 vCPU / 2 GB + SQLite | 必须先把 TSV 换成数据库（见下） |

不需要 GPU、不需要装任何第三方库（纯 stdlib，Python 3.9+）。

### 两个真正会先撑不住的地方

1. **出网 IP 的速率**，不是机器性能。单 IP 实测安全线 4 req/s；
   要多开就得多出口（多台机器/多个代理），不是堆 CPU。
2. ~~磁盘写放大~~ **（2026-12-02 已解决，见下节「存储」）**：
   以前每抓一次就把该 tag 的整份 TSV 重写一遍，100 tag × 2000 条 ≈ 140 GB/天。
   现在只写上新的那几条，同一份数据实测写量降到 1/50 以下。

## 存储：快照 + 追加日志（2026-12-02）

每个 tag 两个文件：

```
data\history\
├─ <tag>.tsv       快照：一行一条、id 唯一、格式与 C 版完全一致（人类可读/Excel 可开）
└─ <tag>.journal   追加日志：每轮只写「变化了的那几条」
```

journal 每行一个操作（`\t` 分隔）：

```
A  <首次发现> <最近见到> <id> <价格> <标题> <缩略图> <商品页>   新上架（上新必写，落盘带 fsync）
U  <最近见到> <id> <价格>                                      在售商品的「最近见到」/ 改价
T  <id> <标题> <缩略图> <商品页>                                文案/图片/链接变了
S  <本轮抓取时间>                                              用来算「已消失」
```

- **加载** = 快照 + 按顺序重放 journal，所以内存里永远是完整的一份；
- **写入** = 只 append 那几行。实测两个 tag 一轮：`A 17 条 + U 191 条 + S 2 条` ≈ **9.7 KB**，
  以前同样一轮要重写 **532 KB**（TSV 121 KB + HTML 411 KB），差 50 倍；
- **压实**：journal 攒到 `max(64 KB, 快照的 1/4)` 就自动重写成快照并清空 journal
  （534 条的 tag 大约每 20 轮一次，摊下来每轮几个 KB）。崩溃时最多丢 journal 里那几行，
  而「上新」那几行是 fsync 过的，不会丢；
- **手动更新所有商品**：`python mw_store.py --sync` —— 把日志合并进快照、重写整本档案、
  顺带刷新记录页。`--sync 園田智代子` 只同步一个，`--no-report` 不刷页面。
  想确认日志有没有在攒：`python mw_store.py` 会显示 `快照 121.6 KB, 日志 109 行/6.5 KB`。

记录页 HTML 也做了节流：`report_min_interval_ms`（默认 **300000 = 5 分钟**）——**有上新立即写**，
没上新最多 5 分钟写一次（HTML 是整份重写，一个 550 条的 tag 就 400 KB，每轮都写等于白扔磁盘；
按 30 s 一轮算，每轮写 ≈ 1.7 GB/天，压到 5 分钟 ≈ 170 MB/天）。
设 `0` 恢复老行为（每轮都写）；想更实时就调到 `15000`，代价是写盘按比例涨。
页面自带的 30 秒自动刷新不受影响，只是「没上新时」内容最多滞后 5 分钟。

> journal 是 Python 版私有文件，C 版读不懂也不影响；C 版只读 `.tsv` 快照，格式没变，
> 所以两边仍然可以共用同一批档案。

### Windows 托管的注意点

托盘气泡依赖桌面会话：Windows Server 要用「自动登录 + 保持 RDP 会话」，
计划任务里勾「不管用户是否登录都运行」是弹不出来的。
不想折腾就把 `notify_toast=0`，改用 webhook（Bark / TG / 企微），
那样 Linux VPS 也能跑，机器还能更小。

## 增删 tag 与设置频率（不用重启）

常驻进程每轮都会看一眼 `config.ini` 的修改时间，变了就热重载，所以**改完下一轮自动生效**：

```bat
python mw_tags.py                          :: 看当前列表（含每个 tag 的周期）
python mw_tags.py add ポケモンカード          :: 加一个（用默认周期）
python mw_tags.py add ポケモンカード --interval 20000   :: 加一个，20 秒一次
python mw_tags.py interval genshin 45000   :: 改某个 tag 的周期（毫秒，0=恢复默认）
python mw_tags.py remove genshin           :: 按名字删
python mw_tags.py remove 2                 :: 按编号删
python mw_tags.py set 園田智代子 genshin 原神  :: 整组替换
```

也可以直接编辑 `config.ini` 的 `[tags]` 段（UTF-8）：

```ini
[tags]
1=園田智代子        ← 用 interval_ms（默认 30 s）
2=genshin|45000     ← 这个 tag 单独 45 秒一次
3=ポケモンカード|12000  ← 12 秒一次
```

新加的 tag 第一轮只建基线（不刷屏），之后正常推新；删 tag 只从列表移除，
`data\history\<tag>.tsv` 档案保留，重新加回来还能接着用。

也可以直接编辑 `config.ini` 的 `[tags]` 段（UTF-8，一行一个 `编号=关键词`），效果一样。
命令行一次性的临时 tag：`python mw_watch.py --tag 原神 --once`（`--tag` 会覆盖整个列表）。

---

## 飞书推送（可选，2026-12-05）

托盘气泡只在电脑前有用。要在手机 / 群里收上新，填 `config.ini` 的 `[feishu]` 段即可，
**默认 `mode=off`，不填就跟以前完全一样**。

| mode | 能力 | 需要 |
|---|---|---|
| `off` | 只弹托盘 | — |
| `webhook` | 发到某个群（自定义机器人） | 群 → 群机器人 → 自定义机器人 → 复制 hook 地址 |
| `app` | **给指定用户单聊**发卡片，按钮跳商品页 | 自建应用 + 机器人能力 + `im:message:send_as_bot` + 发布版本 + 可用范围 |

```ini
[feishu]
mode=app
backend=auto                 ; sdk=官方 lark-oapi，http=纯标准库，auto=装了 SDK 就用
app_id=cli_xxxxxxxx
app_secret=xxxxxxxx          ; 或留空，用环境变量 FEISHU_APP_SECRET
to_opens=ou_aaa,ou_bbb       ; open_id，逗号分隔
max_items=4                  ; 一次最多发几张卡（一件商品一张卡）
one_card_per_item=1          ; 1=一件一卡（默认）；0=同一批合并成一张卡
with_image=0                 ; 1 = 缩略图先上传飞书（多一次 API）
alerts=1                     ; 限流/软限流也推一条飞书文本
```

- **一条卡片 = 一个商品**：价格 + 标题 + 上新时间 + 商品号 + 「一键打开商品页」按钮 + 明文商品网址；
  需要原来的合并形态就写 `one_card_per_item=0`（>10 件表头变红、超 `max_items` 折叠）；
- **两个后端可互换**：`sdk` 走官方 `lark.Client`（token 由 SDK 缓存，图片用 `io.BytesIO` 上传，长连接也靠它）；`http` 是项目自带的 `urllib` 实现，目标机器不能装包时用；`make_client()` 负责选路，接口完全一致；
- 飞书限 **同一用户 5 QPS**、接口 1000 次/分钟 → 代码按接收人 250 ms 间隔串行发；
- 每张卡片算一个 `uuid`（`tag + 商品号` 哈希，飞书 1 小时幂等窗口），重试不会刷屏；合并模式下按整批算；
- 错误码直接翻成人话（`99991672` = 没权限、`230013` = 不在可用范围 …）。

完整方案（含多用户版接 `hub`、频控表、坑位清单）：[../FEISHU_PLAN.md](../FEISHU_PLAN.md)
可选依赖：`python -m pip install -r ../requirements.txt`（只有长连接/想用 SDK 才需要）

---

## 模块

| 文件 | 职责 |
|---|---|
| `mw_dpop.py` | P-256 曲线运算、ECDSA + RFC6979 确定性 nonce、ES256 JWS、DPoP proof 生成。自带 `es256_verify` 与 `__main__` 自测 |
| `mw_auth.py` | 设备身份（`data\identity.json`：私钥 + 固定 device uuid）、连接复用（keep-alive）、gzip、代理/直连切换、指数退避重试 |
| `mw_api.py` | `search()` 单页 / `fetch()` 按需翻页 / `pick_client()` 直连↔代理选路；商品字段归一化（含 Shops 商品 URL）；`--capture-test` 验收入口 |
| `mw_store.py` | `History`：每 tag 一份快照 TSV（格式与 C 版逐字段一致）+ 追加日志 `.journal`（只写上新增量，攒够自动压实，`sync_all()` 手动合并）+ `Seen`：等价 `seen.dat` 的 ID 去重表 |
| `mw_watch.py` | 主循环：调度/抖动、首轮基线、差集、推送、记录页刷新、日志 |
| `mw_notify.py` | 托盘气泡：.NET `NotifyIcon.ShowBalloonTip`（powershell -EncodedCommand），失败降级 `msg` / 控制台 |
| `mw_feishu.py` | 飞书通道：`Feishu`（纯标准库）/ `FeishuSDK`（官方 lark-oapi）/ `make_client()` 选后端；卡片构造 / 群 webhook 签名 / 错误码翻译；`--dry-run` 看卡片 JSON、`--backend` 切后端 |
| `mw_push.py` | 推送门面：托盘 + 飞书互不影响，`--test` 自测，限流告警 `push_alert()` |
| `mw_report.py` | 记录页 HTML：卡片 + 缩略图 + `新增·在售`/`在售`/`已消失` 徽标 + 统计 + 实时筛选 + 30 s 自动刷新 |
| `config.ini` | UTF-8 配置，键沿用 C 版语义（`interval_ms` / `jitter_pct` / `retry_max` / `proxy` / `tags`），新增 `page_size` / `pages` / `data_dir` 等 |

数据落点（**py 版自包含，所有产物都在 `py\` 里，仓库根目录不再产生任何文件**）：

```
mercari_watch\py\
├─ mw_*.py / config.ini / run.bat / README.md
└─ data\
   ├─ identity.json          DPoP 私钥 + device uuid（换掉即换身份）
   ├─ logs\watch.log         运行日志（含每轮条数/耗时/推送记录）
   └─ history\               商品档案
      ├─ 園田智代子.tsv        # tag=… last=… count=…   ← 格式与 C 版逐字段一致（快照）
      ├─ 園田智代子.journal    ← 追加日志：只写变化（上新/最近见到/改价），攒够自动压实
      ├─ 園田智代子.html       记录页（浏览器打开，30 s 自动刷新）
      ├─ genshin.tsv / .journal
      ├─ genshin.html
      └─ _seen.json          可选：独立去重表
```

想换位置：改 `config.ini` 的 `data_dir`（相对路径按 `py\` 解析）。
C 版默认在 `%APPDATA%\MercariWatch\history`，两版互不干扰；要共用就两边指到同一个目录。

---

## 实测结果（2026-12-01，本机 Windows 10 + TUN 代理）

| 项 | 结果 |
|---|---|
| `mw_api.py --capture-test 園田智代子` | **193 条**（2 页，去重后唯一 id 193），端到端 **0.70 s** |
| 翻页 | `pageToken` 生效：第 1 页 95 条 → 第 2 页 98 条，无重复 id |
| 单 tag 一轮 | **0.33 ~ 1.76 s**（C 版 10~87 s） |
| 连跑 10 轮（5 s 间隔，23 次请求） | **0 次 401/403/429**，0 重试，0 失败；期间真实抓到 3 件新上架并推送 |
| 全新密钥 | 删掉 `identity.json` 重新生成，立刻可用（同样 193 条） |
| 托盘气泡 | `python mw_notify.py` → `toast: OK`（真实弹出） |

对照 C 版基线（`run.log` 2026-12-01 22:51）：`園田智代子` 104 条 / 10.0 s、`genshin` 115 条 / 86.6 s。
同一量级，快 30~100 倍。

---

## 为什么快

1. 不再渲染页面，只发一个 JSON POST；
2. 连接复用（`http.client` keep-alive），TLS 只握手一次；
3. `searchCondition.createdAfterDate` / `SORT_CREATED_TIME` 可以只要新的，payload 更小；
4. 启动时现测「直连 vs 代理」谁快用谁（本机直连 0.3~0.6 s，显式代理 0.3~17 s 抖动很大）。

---

## 故障排查

| 现象 | 处理 |
|---|---|
| `400 failed to unmarshal … unknown value "SORT_xxx"` | `sort` 只接受 `SORT_CREATED_TIME` / `SORT_SCORE` / `SORT_PRICE` |
| `400 UnsupportedVersionException` | 少了 `X-Platform: web`（`mw_auth._once` 里固定带了，除非被改掉） |
| `401 unauthorized: missing auth token` | DPoP 头没发出去（检查 `mw_auth` 的 headers）；不是 token 过期 |
| `401 unauthorized: invalid token` | proof 的 `htu`/`htm` 与实际请求不符（签名必须绑定完整 URL + 方法） |
| `403` + HTML | Cloudflare 人机挑战，见 `..\capture\FINDINGS.md` §6 |
| 首包 20~50 s 然后成功 | 走到抖动很大的代理了；`config.ini` 里 `proxy=none` 强制直连 |
| 气泡不弹 | 无桌面会话（服务/计划任务）时不会弹；`mw_notify` 会降级成日志 |

---

## 和 C 版的关系

- 没动 `src\`、`tests\`、`MercariWatch.exe`、`browser-profile\`；
- TSV 格式与 C 版逐字段一致，把 `py\data\history\*.tsv` 拷到 C 版的数据目录（或设 `MW_HISTORY_DIR`）
  就能让 C 版接着看同一批记录页；
- C 版随时可以双击 `run.bat` 回退。
