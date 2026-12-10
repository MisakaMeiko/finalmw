# Mercari Watch — 项目交接文档

> 用途：把本项目的全部上下文交给新的对话，让接手方无需重新摸索。
> 生成时间：2026-11-30 21:25（Asia/Shanghai）

---

## 1. 项目是什么

用 **C 语言 + Win32 GUI** 写一个桌面工具：监测 **煤炉（Mercari，日本站 jp.mercari.com）** 上某个 tag 的新上架商品，发现新增时弹 **Windows 托盘气泡**推送。

**用户已确认的规格（不要改动）**

| 项 | 选择 |
|---|---|
| 站点 | 日本站 `jp.mercari.com` |
| 数据源 | 最初要求"网页 SSR"，实测后改为 **浏览器渲染 + CDP 截获**（C 方案） |
| UA | 伪装 PC 端 Chrome（`Windows NT 10.0; Win64; x64 ... Chrome/131.0.0.0`） |
| 推送 | 托盘气泡（`Shell_NotifyIcon` NIF_INFO），一次上新合并成一条 |
| 频率 | 基准 30 秒，抖动 ±25% |
| 通知内容 | 标题 + 价格 + 链接 |
| 附加功能 | 不做（价格过滤、静音时段、开机自启都没有） |

---

## 2. 代码位置

```
C:\path\to\mercari_watch\
├─ MercariWatch.exe        # 主程序（最新：2026-11-30 21:14:07，165,977 字节）
├─ run.bat                 # 启动程序（会先杀掉旧实例）
├─ start_browser.bat       # 启动带调试端口的 Edge（端口 9223）
├─ build.bat / Makefile    # MinGW 编译
├─ README.md               # 用户向说明
├─ ui_preview.png          # 界面截图
├─ config.ini / seen.dat / run.log / trace.log   # 运行时产物
└─ src/
   ├─ app.h                全局常量 / MwConfig / MwItem / MwEvent / 控件 ID
   ├─ main.c               入口、DPI、日志、--selftest
   ├─ ui.c                 窗口、控件、列表、日志、托盘
   ├─ watcher.c            监测线程：调度、两条数据源分流、差集、推送
   ├─ http.c               WinHTTP：连接复用、gzip、ETag/304、错误码中文
   ├─ parser.c             HTML 解析（DOM 卡片 + 内嵌 JSON/RSC）
   ├─ json.c               递归下降 JSON 解析器
   ├─ cdp.c                自建 WebSocket + select 超时 + CDP 命令/事件
   ├─ browser.c            浏览器启动（有头/无头回退链）+ 附着
   ├─ mercari.c            搜索流程：建/复用标签页 → 导航 → 截获 → 解析
   ├─ store.c              已见 ID 哈希表 + seen.dat
   ├─ notify.c             托盘气泡 + Webhook（默认关）
   ├─ config.c             UTF-8 INI 读写
   ├─ ratelimit.c          令牌桶 + 抖动 + 退避
   └─ util.c               时间/随机/编码/日志/trace
└─ tests/
   ├─ mock_cdp.py / mock_mercari.py      # CDP 模拟服务器
   ├─ test_cdp.c / test_mercari.c        # 协议与端到端测试
   ├─ test_parser.c / test_config.c
   ├─ probe_http.py / api_probe.py / analyze_js.py / probe_cdp_client.py
   └─ TEST_RESULT.md                     # 早期网站探测报告
```

编译命令（已验证 0 警告）：

```bat
gcc -O2 -std=gnu99 -Wall -Wextra -municode -DUNICODE -D_UNICODE ^
    -finput-charset=UTF-8 -fexec-charset=UTF-8 -mwindows ^
    -o MercariWatch.exe src\*.c ^
    -lwinhttp -lcomctl32 -lshell32 -lshlwapi -lole32 -luser32 -lgdi32 -lws2_32
```

---

## 3. 技术路线是怎么定下来的（重要背景）

### 3.1 最初方案：网页 SSR 解析 HTML —— 实测行不通

- 抓 `https://jp.mercari.com/search?keyword=園田智代子` 返回 **HTTP 200 / 567 KB**，页面标题正确。
- 但商品区 15 个位置**全是 `data-testid="item-cell-skeleton"` 骨架屏**；
- `__NEXT_DATA__` 出现 **0 次**（站点已迁到 Next.js App Router + Turbopack）；
- 页面里 `/item/m…` 商品链接 **0 个**。

结论：商品完全由客户端 JS 渲染，SSR 里没有数据。

### 3.2 分析站点 JS，确认数据接口

扫描 45 个 JS chunk 发现：

- API：`POST https://api.mercari.jp/v2/entities:search`
- 鉴权：`Authorization` + `DPoP`（ES256 JWT）
- DPoP 密钥对存在 **IndexedDB**（`db.put("keyPairs", e, "dpop")`）
- 响应头 `x-platform` 必需

实测 API 行为：

| 请求 | 结果 |
|---|---|
| 无 `x-platform` | 400 `UnsupportedVersionException` |
| 带 `x-platform: web` | **401 `unauthorized: missing auth token`** |

→ 纯 C 直调需要完整复现 DPoP 签名，脆弱且工作量大，因此选了 **C 方案**。

### 3.3 最终方案（C 方案）

浏览器负责发请求（自带 cookie + DPoP 签名），程序用 **CDP 截获**页面发出的 `entities:search` 响应 JSON，再解析、去重、推送。

```
watcher 线程
  └─ 启动/附着 Edge（端口 9223）
       ├─ Target.createTarget(about:blank) → 连 /devtools/page/<id>
       ├─ Network.enable（缓冲 20MB）
       ├─ Network.setUserAgentOverride（覆盖 HeadlessChrome UA）
       ├─ Page.bringToFront / Page.navigate(搜索 URL)
       ├─ 等 Network.responseReceived（url 含 /v2/entities:search）
       ├─ 等 Network.loadingFinished（同一个 requestId）
       ├─ Network.getResponseBody → JSON（失败则重试 4 次）
       ├─ 仍为空 → Runtime.evaluate 读 DOM 商品卡片（兜底）
       └─ Target.closeTarget
```

---

## 4. 踩过的坑与对应解法（接手必读）

| # | 现象 | 根因 | 已做处理 |
|---|---|---|---|
| 1 | 直连 mercari 超时、DNS 返回 `173.252.105.21` | DNS 污染；本机是 TUN 代理（fake-ip `198.18.0.0/15`），ICMP 不通属正常 | 靠 TCP 443 + TLS 判断可达性 |
| 2 | WinHTTP/curl 报 `SEC_E_NO_CREDENTIALS` | 运行进程拿不到 Windows 证书密钥容器（沙箱限制）；连 baidu 的 HTTPS 也失败 | 程序侧无解，只能在正常桌面会话运行 |
| 3 | Edge 启动即崩 `mojo platform_channel.cc 拒绝访问 0x5` | 沙箱禁止命名管道，Edge 进程间通信失败 | 已验证 6 组启动参数全失败；结论是"只能在用户桌面环境跑" |
| 4 | 手写 WebSocket 连上 Edge 但命令无响应 | ① Edge 在该环境响应极慢（>8 秒）② 当时的超时只有 5 秒 | 超时放宽；命令超时不再中断流程 |
| 5 | 改用 WinHTTP WebSocket 后**线程挂死 2 分钟无日志** | `WinHttpWebSocketReceive` **没有超时参数**，数据不来就永久阻塞 | 改回自建 WebSocket + `select()` 精确超时 |
| 6 | 有头模式也"端口 20 秒未就绪" | 程序启动浏览器被安全策略/环境拦截 | 增加：启动失败时读取浏览器 stderr 并写进错误信息；有头→headless=new→headless=old 三次回退 |
| 7 | 页面只产生 **2 个网络事件**，无 `entities:search` | headless 模式下渲染进程崩溃（`Target crashed`），HTML 下来但 JS 没执行 | 默认改**有头模式**（窗口移到 `-32000,-32000`）；UA 双重伪装 |
| 8 | 截获到 `entities:search` 但 `响应体为空 (HTTP 200)` | CDP 的 body 必须等 `loadingFinished` 后才可取 | 等 `loadingFinished` + 重试 4 次 + **DOM 兜底** |
| 9 | GUI 程序一启动，`Start-Process` 让 pwsh 卡死 | 子进程持有 stdout 管道 | 改用 `& .\x.exe` 或后台 job |
| 10 | 用 PowerShell `Set-Content` 批量改源码，中文全部损坏 | 编码处理错误 | **教训：只用 edit/write 工具改源码，不要用 PowerShell 改文件** |
| 11 | mock 服务器让 C 端 MISMATCH（实际是 mock 太宽松） | mock 的 `recv` 没读满、JSON 带空格导致匹配失败 | mock 加 `recv_exact`；匹配函数容忍 `"key": value` 的空格 |

---

## 5. 当前状态（2026-11-30 21:14 版本）

### 已完成并验证

| 项 | 结果 |
|---|---|
| 编译 | 0 警告 0 错误，165,977 字节 |
| JSON 解析器 | PASS |
| WebSocket/CDP 协议（对 mock） | PASS |
| CDP 端到端（对 mock，3 条商品） | PASS，422 ms |
| HTML 解析器 4 项 | PASS |
| 配置 UTF-8 往返（含日文） | PASS |
| UI 自检 `--selftest` | PASS |
| 真实站点可达性（OpenSSL 参考栈） | HTTP 200 / 567 KB / 1.2 s（走 7890 代理） |

### 用户实测进展（关键时间线）

```
21:04:12 [浏览器] 已附着到现有实例 (端口 9223)      ← 手动启动浏览器后附着成功
21:0x:xx [错误] 園田智代子: 90 秒未截获 entities:search(收到 2 个网络事件)
21:2x:xx [错误] 園田智代子: 响应体为空 (HTTP 200)    ← 已截获接口，只差 body
21:25:10 [抓取] 園田智代子: 截获 107 条商品(HTTP 200, 耗时 3094 ms)   ← ✅ 成功
21:25:10 [基线] 園田智代子: 登记 107 件在售商品, 之后只推新上架
```

**结论：主链路已跑通。** 浏览器渲染 → CDP 截获 → JSON 解析 → 建基线，全程 3.1 秒。

### 已知待优化点

1. **退避恢复慢**：连续失败会把 `eff_interval` 翻倍（上限 10 min），成功一次只 ×0.85 回落。
   实测中同一个 tag 成功了，另一个 tag 仍显示"约 122 秒后检查"。
   建议改成：成功时直接回到 `cfg.interval_ms`（或至少 ×0.5）。
   位置：`watcher.c` 里 `mw_rl_apply_result()` 的调用与 `ratelimit.c` 的实现。
2. **tag 间串扰**：多 tag 共用全局令牌桶，且 `eff_interval` 按槽位而非按 tag 记忆，
   增删 tag 时已用 `tag_name[]` 比对做了重置，但退避值仍可能带过去。
3. **长时间挂机未验证**：连续失败 3 次会关闭浏览器重建，重建后是否稳定需要观察。

---

## 6. 待办与下一步

### 已解决

- 浏览器渲染链路打通，`園田智代子` 成功截获 **107 条商品**（3.1 秒）
- 基线与差集逻辑正常工作（首轮登记 107 件，新增 0）

### 待办

1. **验证推送**：等真实上新出现时，确认托盘气泡是否会弹、内容是否为"标题+价格+链接"。
   也可以手动测试：删掉 `seen.dat` 里某条 ID，下一轮应把它当新商品推送。
2. **修复退避恢复慢**（见第 5 节优化点 1），否则失败几次后要等十几分钟才恢复。
3. **多 tag 并发验证**：用户已添加 `genshin` 作为第二个 tag，需确认交替抓取正常。
4. **长时间运行**：观察 30 分钟以上，确认浏览器不会泄漏/卡死。
5. **可选**：复用浏览器已有 page target（`Target.getTargets`），减少每次新建标签页的开销。

---

## 7. 环境事实（判断问题时要用）

| 项 | 值 |
|---|---|
| 系统 | Windows 10 x64 (10.0.19045) |
| 编译器 | MinGW-w64 gcc 16.2.0，`C:\Program Files\mingw64\bin\gcc.exe` |
| 浏览器 | Microsoft Edge 158.0.4370.45（`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`） |
| 代理 | 用户已开启：`127.0.0.1:7890`，系统代理 `ProxyEnable=1` |
| 代理下速度 | 页面 1.2 秒（比 TUN 直连的 59 秒快 50 倍） |
| 沙箱限制 | 该进程内 Edge 起不来（mojo 命名管道）；WinHTTP TLS 报 `SEC_E_NO_CREDENTIALS` |
| 程序调试端口 | **9223**（避开用户可能自开的 9222） |
| 程序数据目录 | `%APPDATA%\MercariWatch\`，不可写时回退到 exe 目录 |

**重要**：用户是在桌面会话里双击运行程序的，那里**没有**沙箱限制。开发/测试时在这个受限 shell 里能复现的失败（Edge 起不来、WinHTTP TLS 失败）不代表用户环境也失败——但反过来，也**不能**在这里直接验证浏览器链路，只能用 Python 客户端连用户已开的浏览器做诊断。

---

## 8. 诊断手段（接手后直接用）

```bat
:: 1) 看程序自己记录的时间线
type run.log

:: 2) CDP 每一步的细节
type trace.log

:: 3) 独立验证浏览器 CDP 是否可用（不依赖 C 程序）
python tests\probe_cdp_client.py 9223

:: 4) mock 回归（验证代码逻辑，不碰真实站点）
python tests\mock_mercari.py 9395
tests\test_mercari.exe 9395
```

`trace.log` 里会出现这些标记，用它们定位断点：

```
ws: connected /devtools/browser/...
cdp: port=9223 target=...
ws: connected /devtools/page/...
cdp: network.enable ok / no reply, continue anyway
cdp: navigate ok / no reply, continue anyway
cdp: ev status=200 url=https://jp.mercari.com/search?keyword=...
cdp: hit requestId=...
cdp: loadingFinished ...
cdp: DOM fallback got N items
```

---

## 9. 关键设计决策（不要轻易推翻）

| 决策 | 理由 |
|---|---|
| 三层限速（令牌桶 0.5 req/s + 30s±25% 抖动 + 失败指数退避） | 用户要求"尽量高频但不触发风控" |
| 首轮只建基线不推送 | 否则第一次运行会把整页旧商品当新商品弹窗 |
| 一次上新合并成一条气泡 | 用户要求；避免刷屏 |
| `seen.dat` 落盘去重 | 重启后不重复推送 |
| 气泡在 UI 线程弹，webhook 在工作线程发 | `Shell_NotifyIcon` 必须在 UI 线程 |
| 浏览器优先"附着"再"启动" | 用户手动开的浏览器最稳，程序只当 CDP 客户端 |
| 端口固定 9223 | 避开 9222 与用户自开实例冲突 |
| 命令超时只记录不中断 | 该站 about:blank 阶段响应可能迟到 8 秒以上 |

---

## 10. 给接手方的一段话

这个项目的瓶颈从来不是"C 写不出来"，而是**目标站点的反爬与渲染形态**：

- 网页 SSR 是空壳 → 只能走浏览器；
- 浏览器 headless 在该机器上渲染进程会崩 → 只能有头或复用用户浏览器；
- CDP 的响应体有时效性 → 必须等 `loadingFinished`，还得准备 DOM 兜底。

目前链路已经推进到"能截获 `entities:search` 且是 HTTP 200"，只剩把 JSON 落成商品数组这一步。**继续按第 6 节分诊即可，不要回退去重写架构。**

---

## 11. 变更记录 · 2026-11-30 21:45（渲染未完成自动重试）

### 需求

日志里 `响应体为空, 且页面 DOM 中无商品(页面可能未渲染完成)` 这类"截图时机"错误，
不要直接算失败、等下一轮并把间隔翻倍；应把**上一条抓取命令在同一轮内原样重跑，直到成功**。

### 改了什么

| 文件 | 改动 |
|---|---|
| `src/mercari.h` | 引入返回码契约 `MW_CDP_OK / MW_CDP_FAIL / MW_CDP_RETRY` |
| `src/mercari.c` | 把"时机类"失败标成 `MW_CDP_RETRY`：body 为空且 DOM 无商品、90 s 没等到 `entities:search`、`getResponseBody` 超时、body 非法 JSON / 商品解析失败。浏览器与 CDP 通道本身的故障仍是 `MW_CDP_FAIL` |
| `src/watcher.c` | 抽出 `browser_fetch_loop()`：成功即退出；`MW_CDP_RETRY` 则 `Sleep(2s+抖动)` 后重跑同一条抓取；`MW_CDP_FAIL` 立即放弃；次数上限 `cfg.retry_max`（0=不限）；可被停止标志中断。`check_one_browser()` = 调度等待 + 该循环 + 差集推送 |
| `src/app.h` | `MwConfig.retry_max`（默认 12）、`MW_RETRY_MAX_LIMIT=50`、`MW_RETRY_DELAY_MS=2000` |
| `src/config.c` | 新增 INI 键 `retry_max`（读写；UTF-8 INI 格式不变） |
| `tests/mock_mercari.py` | 新增 `--flaky N`（前 N 次 body 返回空）；并补推 `Network.loadingFinished`（缺这条 C 端会白等 20 s，单次抓取要 23 s） |
| `tests/test_retry.c` | 新增：`#include ../src/watcher.c` 直接驱动 `browser_fetch_loop`，断言端口 / `retry_max` / 期望 rc / 商品数 |
| `tests/test_parser.c` | 修陈旧枚举 `MW_SRC_WEB_SSR` → `MW_SRC_SSR_HTTP`（此前根本编不过） |
| `tests/test_config.c` | 增加 `retry_max` 往返断言 |
| `run.bat` / `build.bat` | 程序在运行时 exe 被锁：`build.bat` 改写到 `MercariWatch.exe.new`，`run.bat` 启动前自动换上。两个 bat 全改纯 ASCII（UTF-8 中文注释会让 cmd 错行解析） |

### 验证结果（全部在本机 mock 上跑通）

| 场景 | 结果 |
|---|---|
| `--flaky 2` + `retry_max=3` | `attempts=3`，第 3 次成功拿到 3 条，6.7 s，`RESULT: PASS` |
| `--flaky 999` + `retry_max=2` | 3 次尝试后放弃，`rc=-2`，错误原文保留，`RESULT: PASS` |
| 正常 mock | `attempts=1`，485 ms，无额外开销 |
| 配置往返 | `retry_max=5` 存读一致，`RESULT: PASS` |
| 全量编译 | 0 警告 0 错误，`167,513` 字节（旧版 `165,977`） |

### 注意

- 重试是**串行**的：某个 tag 一直渲染失败只会占住它自己这一轮，不会影响其它 tag 的轮次（每轮之间仍按 30 s ±25% 调度）。所以默认给上限 12 次，避免坏 tag 长期饿死别的 tag；要严格"无限直到成功"就把 `retry_max` 设 0。
- 新 exe 落在 `MercariWatch.exe.new`（旧实例占着 `MercariWatch.exe`，本沙箱里 `taskkill` 被拒）。**双击 `run.bat` 会自动替换并启动**；旧版备份在 `build\MercariWatch.prev.exe`。
- 老问题仍在：`ratelimit.c` 里 `mw_rl_acquire()` 还是空实现（直接 `return 0`），文档宣称的 L1 令牌桶并未生效，目前靠 2 s 重试间隔 + 30 s 调度天然限速。要补真限速只改这一处。

---

## 12. 回滚记录 · 2026-11-30 22:21（一键启动改动已撤销）

### 发生了什么

22:10 那版做过"一键启动"：`autostart`（启动即开始监测）、`start_minimized`、
`ui_set_autostart()`、`main.c` 单实例锁、以及 `browser.c` 里"以 `/json/version` 应答为就绪判据 + 僵尸端口换
`-alt` profile 重试"的改动。用户实测反馈这版**有问题**，要求退回上一版。

### 已回滚到（当前状态）

- 源码回到 **§11 渲染未完成自动重试**那一版：`browser.c` / `ui.c` / `main.c` / `app.h` / `config.c` /
  `tests/test_config.c` 全部还原，`config.ini` 移除 `autostart` / `start_minimized`。
- 二进制 `MercariWatch.exe` = `167,513` 字节（22:21 重建；与备份 `build\MercariWatch.prev2.exe`
  逐字节仅差 4 个构建时间戳字节，代码等同）。
- 回归：`test_config` PASS、`test_parser` PASS、`test_retry` 编译通过、全量编译 0 警告 0 错误。

### 保留的东西

- §11 的**同轮重试**仍然在（`retry_max`，默认 12）——那是一键启动之前就做好的。
- `run.bat` 的"自动安装 `.new`"和 `build.bat` 的"锁定时改写 `.new`"仍在（纯构建便利，不影响运行逻辑）。

### 若还想做一键启动

先拿到失败现象再动：日志里到底是 `自动开始监测` 之后卡在哪一步（`[浏览器] 启动失败: ...` / `创建标签页失败` /
`截获 N 条`），以及是不是不想要"启动即跑"这个行为本身。这两类问题的改法完全不同。

---

## 13. 变更记录 · 2026-12-01 22:45（本地商品档案 + 记录页）

### 需求

在原有文件基础上加本地记录：保留每个 tag 的**所有商品链接**，并能用**一个新链接指向新窗口**查看某个 tag
的全部商品、更新状况、时间，且**有图片和商品页链接**。

### 做了什么

| 文件 | 改动 |
|---|---|
| `src/history.c` / `src/history.h` | **新增模块**。内存里按 tag 维护全部商品记录，落盘 `history\<tag>.tsv`（UTF-8/TSV，首行 `# tag=… last=… count=…`）；`mw_hist_write_html()` 生成记录页；`mw_hist_open()` 用 `ShellExecuteW` 在默认浏览器新窗口打开；整个模块一把 `CRITICAL_SECTION`（watcher 线程写、UI 线程读） |
| `src/app.h` | `MwItem` 增加 `thumb[512]`（缩略图 URL）；新增 `IDC_BTN_HISTORY` |
| `src/mercari.c` | 从截获的 JSON 取 `thumbnails[0]`（兼容 `thumbnail` 字符串形态），缺失时按 CDN 约定拼 `static.mercdn.net/c!/w=240/thumb/photos/<id>_1.jpg`；DOM 兜底也取 `img.currentSrc` |
| `src/watcher.c` | 两条通道抓取成功后都调 `mw_hist_observe()`；线程启动 `mw_hist_init()`，退出 `mw_hist_shutdown()` |
| `src/ui.c` | 新增「查看记录页」按钮 + **双击 tag 行**同样打开；启动时 `mw_hist_init()` |
| `src/ratelimit.c` 相关 | 见下面的 bug 修复 |
| `tests/` | 新增 `test_history.c`（13 项断言）、`test_hist_e2e.c`（12 项，走真实 CDP 调用链）；`mock_mercari.py` 增加 `--extra-after N`（第 N 次之后多返回一条商品，模拟上新） |
| `build.bat` / `Makefile` | 加入 `src/history.c` |

### 顺手修掉的严重 bug（不是新功能，但必须说）

`check_one_*()` 里 `mw_rl_apply_result(&eff_interval[idx], &w->primed[idx], ...)` 把「是否已建基线」
当成了 `fail_streak` 传进去；成功时该函数执行 `(*fail_streak)--`，于是 `primed` 刚置 1 就被减回 0。

后果：**每一轮都被当成首轮** → 重新登记基线 → `新增` 恒为 0 → **托盘气泡永远不会弹**。
日志里每轮都出现 `[基线] … 新增 0` 就是这个 bug 的指纹。
修法：`MwWatcher` 增加独立的 `fail_streak[MW_MAX_TAGS]`，所有 `mw_rl_apply_result` 改传它，
tag 变更时一并清零。

### 记录页长什么样

- 卡片流（自适应多列）：缩略图（Mercari CDN）+ 标题（链接到商品页）+ 价格 + 商品 ID
- 两个时间：首次发现 / 最近见到；状态徽标 `新增·在售` / `在售` / `已消失`
- 顶部：累计 / 24h 新增 / 在售 / 已消失 / 最后抓取 / 页面生成；搜索框实时筛选（存 sessionStorage）
- `<meta http-equiv="refresh" content="30">` 自动刷新；程序每轮 `observe` 后若 `.html` 已存在就重写，
  所以页面开着就等于实时面板
- 数据目录可用环境变量 `MW_HISTORY_DIR` 覆盖（测试用）

### 验证

| 场景 | 结果 |
|---|---|
| `test_history.exe` | 13 项 PASS：首轮 3 条、重复不重复计数、按 tag 分开、合计 5、页面含链接/图片/标题/刷新/筛选/统计 |
| `test_history.exe verify`（新进程） | PASS：重启后仍是 4 条（持久化） |
| `test_hist_e2e.exe`（mock + 两轮） | 12 项 PASS：3 条入库 → 第二轮 4 条；`primed` 保持 1（证明基线不再被清零） |
| UI `--selftest` | PASS：窗口 1000×700 正常渲染，「查看记录页」按钮就位（`ui_preview.png` 已更新） |
| 全量编译 | 0 警告 0 错误，`185,105` 字节 |

### 注意 / 后续

- 记录只增不减（用户要求"保留所有链接"），一个 tag 抓几个月会到几千条；TSV 每轮整文件重写，
  几千条时约几十 KB，30 秒一次可以接受；再大就该换成追加日志 + 定期压缩。
- 图片是热链 Mercari CDN，离线时页面只有文字和链接。
- `mw_rl_acquire()` 仍是空实现（见 §11 注意），重试期间的节奏靠 2 s 固定间隔。

---

## 14. 变更记录 · 2026-12-01 23:50（新路线：纯 Python 直连 API，放弃 CDP 轮询）

### 用户决定

「我计划放弃 CDP 接管浏览器轮询，直接使用 API 抓取数据」——技术上完全可行，已在本次落地。
**没有删改任何 C 代码**，`src\` / `tests\` / `MercariWatch.exe` / `browser-profile\` 原样保留，随时回退。

### 先纠正一个旧结论（§3.2 是错的）

| 旧 | 实 |
|---|---|
| 鉴权 = `Authorization` + `DPoP` | **只有 `DPoP`，没有 `Authorization`**。`entities:search` 请求一个 cookie 都不带 |
| DPoP 私钥在 IndexedDB，需要导出 | 私钥 `extractable:false` **导不出**，但**不需要导**：服务端只用 proof header 里自带的 `jwk` 验签，**不校验密钥是否注册过** |

§3.2 的结论来自 45 个 JS chunk 的静态扫描，把「Auth SDK 支持 Authorization」读成了「本站用了 Authorization」。

### Phase A：怎么取样的

`capture\capture_cdp.py`（纯 stdlib 手写 WebSocket + CDP）：起有头 Edge
（`--remote-debugging-port=9223 --user-data-dir=browser-profile`）→ `Target.createTarget`
→ 连 page ws → `Network.enable` → 导航搜索页 → 收 `requestWillBeSent / requestWillBeSentExtraInfo /
responseReceived / loadingFinished` → `getResponseBody` → 再 `Runtime.evaluate` 导
IndexedDB / localStorage / sessionStorage → `Network.getAllCookies`。

产物：`capture\requests.jsonl`（164 个请求）、`capture\bodies\`、`capture\cookies.json`、
`capture\dpop_keys.json`（已裁到只留 `auth-sdk`）、`capture\raw_events.jsonl`、
**结论文档 `capture\FINDINGS.md`**。

抓到的 DPoP（唯一凭证）：

```
header : {"typ":"dpop+jwt","alg":"ES256","jwk":{"crv":"P-256","kty":"EC","x":"xK8j…","y":"OzRI…"}}
payload: {"iat":1796138543,"jti":"cd2c8515-…","htu":"https://api.mercari.jp/v2/entities:search",
          "htm":"POST","uuid":"4d41f586-…"}
sig    : 64 字节（r||s）
```

### Phase B：`py\` 里有什么

| 文件 | 职责 |
|---|---|
| `py\mw_dpop.py` | P-256 + ECDSA(RFC6979) + ES256 JWS + DPoP proof，纯 stdlib；带 `es256_verify` 自测 |
| `py\mw_auth.py` | 设备身份落盘（`py\data\identity.json`）、keep-alive 连接复用、gzip、直连↔代理切换、指数退避 |
| `py\mw_api.py` | `search()/fetch()/pick_client()`、字段归一化（Shops 商品走 `/shops/product/<id>`）、`--capture-test` |
| `py\mw_store.py` | 每 tag TSV（字段与 `src\history.c` 一致）+ `Seen`（等价 seen.dat） |
| `py\mw_watch.py` | 主循环（30 s ±25%、首轮基线、差集、推送、记录页、日志） |
| `py\mw_notify.py` | 托盘气泡（.NET `NotifyIcon.ShowBalloonTip`），降级 `msg` / 控制台 |
| `py\mw_report.py` | 记录页 HTML（卡片/缩略图/`新增·在售`·`在售`·`已消失`/统计/筛选/30 s 刷新） |
| `py\config.ini` / `py\README.md` / `py\run.bat` | 配置、说明、一键启动 |

**Python 版自包含**：代码、配置、身份、日志、商品档案全部在 `py\` 里
（`py\data\identity.json`、`py\data\logs\watch.log`、`py\data\history\<tag>.tsv/.html`），
仓库根目录不再产生任何运行产物；C 版仍走自己的 `%APPDATA%\MercariWatch\history`，两版互不干扰。
TSV 格式逐字段一致，要共用就把 `data_dir` 指到同一个目录。

### 实测（本机，TUN 直连）

| 项 | 结果 |
|---|---|
| `mw_api.py --capture-test 園田智代子` | 193 条（2 页，唯一 id 193），端到端 **699 ms** |
| 翻页 | `pageToken` 生效：95 + 98 = 193，无重复 |
| 单 tag 一轮 | **0.33~1.76 s**（C 版 10~87 s） |
| 连跑 10 轮（5 s 间隔、23 请求） | **0 次 401/403/429**，0 重试 0 失败，期间真实推送 3 件新上架 |
| 换全新密钥 | `mw_auth.py --reset` 后立刻 193 条（证明不绑定密钥） |
| 托盘气泡 | `python mw_notify.py` → `toast: OK` |
| 自测 | `mw_dpop.py` PASS、`mw_store.py --selftest` PASS |

### 踩坑 / 事实（补进第 4 节）

| # | 现象 | 根因 | 处理 |
|---|---|---|---|
| 12 | `SORT_CREATED_TIME_DESC` 等 17 个候选全 400 | 枚举只有 `SORT_CREATED_TIME` / `SORT_SCORE` / `SORT_PRICE` | 用 `SORT_CREATED_TIME` + `ORDER_DESC` |
| 13 | 显式代理下单请求 0.3~17 s 抖动，甚至 TLS EOF | Clash 显式代理链路不稳 | 默认直连（TUN），启动时现测两条路谁快用谁；连续失败自动切换 |
| 14 | 本沙箱里 Edge 起不来（`mojo platform_channel` 0x5） | 沙箱禁命名管道 | 本次取样在 `danger-full-access` 下启动，属开发环境限制，与用户桌面无关 |
| 15 | 私钥 `extractable:false` 导致导不出 JWK | 站点安全设计 | 不用导：自己生成一对 P-256 即可（实测 200） |

### 后续注意

- `items[].created` 是 unix 秒字符串，`price` 也是字符串，解析时都要 `int(float())`。
- 接口变更（路径/必填字段/改成真 OAuth/CF 挑战）时的重取样流程写在 `capture\FINDINGS.md` §6，
  目前没有任何一条触发，**不需要定时重取样**。
- `py\data\identity.json` 可以随项目拷走；换机不影响，丢掉也只是换一对新密钥。

---

## 15. 变更记录 · 2026-12-02（并发 + 全局限速 + 工具链；此前只写在 `py\README.md`）

### 15.1 频率这件事被量透了

两份实测报告（`py\data\logs\`）：

- `ratelimit_summary.md`：单线程从 0.5 压到实际 ~13 req/s，约 800 次请求；
- `concurrency_summary.md`：100 个真实关键词 × 4/8/16 线程，含全局限速档。

| 实际速率 | 结果 |
|---|---|
| ≤ 2.5 req/s | 完全干净（几百次，0 错误 0 空结果） |
| ~4 req/s | 稳定：100 tag × 8 线程 → 全量一轮 **25.4 s**，0 错误 0 空 |
| ~6 req/s | 开始 **`HTTP 200` + 空 `items`**（静默降级，37%） |
| ~13 req/s | 空结果 5~13 连 |
| 任何档位 | **0 次 429 / 403 / 401，0 次 IP 封禁**；压完立刻恢复 |

**最重要的结论**：风险不是封禁，是「200 但空」的静默失败——程序会以为没上新。
所以 `empty_guard`（连续 N 次空 → 告警 + 降速）是必需项，不是装饰。

另：决定降级的是**总速率**，不是线程数；而且短时间内反复压会叠加
（同样 4 线程，冷启动 4.5 req/s 干净，紧接着第二轮 7.9 req/s 就 66/100 空）。
所以上量前**必须先有全局令牌桶再加并发**。

### 15.2 代码改了什么

| 文件 / 项 | 改动 |
|---|---|
| `py\mw_watch.py` | 改成「最小堆调度 + 线程池 + 全局令牌桶」：每 tag 一个 `next_due`；`Pacer` 保证所有线程加总 ≤ `max_rps`；每线程独立 `http.client`（共享会串包）；自适应（429/403 → 间隔 ×2 上限 ×16；连续空 → ×2 上限 ×8；成功 ×0.75 回落）；`config.ini` 热重载（tag / 周期 / max_rps / page_size 改完 2 秒生效，`workers` 需重启）；单实例锁 `127.0.0.1:49731`（`--allow-multi` 可绕过） |
| `py\mw_tags.py` | **新增**。安全增删改 tag 与每 tag 周期，保留 config.ini 注释 |
| `py\mw_ratelimit.py` | **新增**。频率阶梯压测，识别 429/403/CF 挑战/连续 neterr/`200+0`，出 md+json 报告 |
| `py\mw_bench_concurrency.py` | **新增**。N tag × 多线程基准，逐档对比 `items` 判静默降级，遇 429/403 立刻全停 |
| `py\stop.bat` | **新增**。按命令行匹配结束 `mw_watch.py`，不误杀其它 python |
| `py\fix_history_dir.bat` | **新增**。清掉旧版（12-02 00:00 前启动的）留在仓库根目录的 `history\` |
| `py\config.ini` | 新增 `workers` / `max_rps` / `empty_guard`；`[tags]` 支持 `名前\|毫秒` 单独指定周期 |
| `py\README.md` | 新增「限流与频率」「容量」「并发、限速与每 tag 独立频率」「增删 tag」四节 |

### 15.3 容量画像（可直接抄）

`req/s ≈ tag 数 ÷ 间隔(秒)`，`pages=1` 时每 tag 每轮 1 个请求：

| tag 数 | 间隔 | 需要 req/s | 结论 |
|---|---|---|---|
| 2 / 10 | 30 s | 0.067 / 0.33 | 干净区，余量 37~12 倍 |
| 100 | 30 s | 3.33 | 灰区边缘；加 `max_rps=4` + 8 线程 → 实测 25 s 一轮、0 错误 |
| 100 | 10 s | 10 | 软限流区，`200` 但开始空 |

部署：≤20 tag 用 1 vCPU/512 MB 随便什么机器；100 tag（4 req/s）用 1~2 vCPU/1 GB；
不需要 GPU、不需要第三方库（Python 3.9+）。
托盘气泡依赖桌面会话——计划任务「不管用户是否登录」跑不出气泡，那种场景把
`notify_toast=0` 改用 webhook。

### 15.4 注意

- `workers` 实际取 `min(workers, tag 数)`，所以 2 个 tag 时日志显示 `workers=2` 是正常的；
- 首轮基线 `baseline_pages=2` 会让每个 tag 打 2 个请求，tag 数 >20 时代码已自动降为 1 页
  （`do_fetch` 里 `bp = 1 if (first and len(specs) > 20) else ...`）；
- 2026-12-02 21:33 那段日志里 `HTTP 429 Too Many Requests (simulated)` 是**注入联调**
  （临时桩验证「429 → 间隔翻倍 + 气泡」这条链路），不是真实限流，仓库里已无该字串。

---

## 16. 变更记录 · 2026-12-02 22:10（只写上新增量 + 手动更新所有商品 + 记录页节流）

### 16.1 需求

「每次只添入上新的内容」，并给用户一个**手动更新所有商品**的入口。
（另一项候选「`pages=1` 改 2」经用户判断：现有 req 频率足以覆盖上新速度，**本次不做**。）

### 16.2 原来的问题

`History.observe()` 每轮把该 tag 的整份 TSV 重写一遍；`mw_report` 每轮再整份重写 HTML。
实测 `genshin`（534 条）一轮写 **121 KB + 411 KB = 532 KB**，两个 tag ≈ **2 GB/天**，
而且随记录条数线性增长。

### 16.3 改了什么

| 文件 | 改动 |
|---|---|
| `py\mw_store.py` | **重构存储层为「快照 + 追加日志」**。`<tag>.tsv` 仍是唯一 id 的完整快照、格式与 C 版逐字段一致；新文件 `<tag>.journal` 每轮只 append 变化：`A`=新上架（含 `fsync`）、`U`=最近见到/改价、`T`=文案图片链接变化、`S`=本轮抓取时间。加载 = 快照 + 顺序重放 journal；`journal` 攒到 `max(64 KB, 快照/4)` 自动压实（重写快照 + 清空日志）。新增 `History.sync_all()`（手动合并 + 返回统计）、`disk_usage()`、`discover_tags()`；`observe()` 签名与返回值不变，`mw_watch.py` 无需改调用 |
| `py\mw_store.py` CLI | 新增 `--sync [tag...]`（手动更新所有商品，默认顺带刷新记录页，`--no-report` 只合并）、不带参数时显示 `条数 / 快照大小 / 日志行数`；`--selftest` 扩到 6 组断言（journal-only 首轮、重放一致、sync 压实、自动压实、seen 去重） |
| `py\mw_watch.py` | 记录页 HTML 节流：新配置 `report_min_interval_ms`（默认 **300000 = 5 分钟**，`0`=每轮都写）。**有上新立即写，没上新最多 5 分钟写一次**；退出时多打一行 `[存储] 追加 N 行日志, 压实 M 次` |
| `py\config.ini` | 新增 `report_min_interval_ms=300000`（带注释） |
| `py\README.md` | 新增「存储：快照 + 追加日志」一节；更新「写放大」旧结论、模块表、数据落点、常用命令 |
| `py\_backup\` | **新增**。改动前的 `mw_store.py` / `mw_watch.py` / `config.ini` 原样备份（`*_20261202_2210.*`），要回滚直接覆盖回去 |

### 16.4 验证（真站点，非 mock）

| 项 | 结果 |
|---|---|
| `mw_store.py --selftest` | PASS（6 组断言） |
| 单轮实跑（2 tag） | `園田 99 条 新增 0`、`genshin 108 条 新增 17`，共用 1.1 s；`[存储] 追加 209 行日志, 压实 0 次` |
| 写量对比 | 同一轮：`genshin.journal 6.6 KB + 園田.journal 3.1 KB = 9.7 KB`；旧版同轮要写 **532 KB**（快照 mtime 未变，证明真的没重抄） |
| `--sync` | `2 个 tag, 13 ms`；日志行数如实报（109 / 100），快照头 `count=551 / 210` 与数据行数一致，journal 清空 |
| 手动校验快照 | 新上架 3 条抽查在 `.tsv` 里，`.html` 551 张卡片、标题/链接/缩略图齐全 |
| HTML 节流 | 同进程连 2 轮（间隔 3 s、0 上新）：页面只写 1 次，第 2 轮跳过；`.tsv` mtime 全程未变 |
| `mw_report.py` 单独跑 | 正常，551 / 210 条 |

### 16.5 注意

- **journal 是 py 版私有文件**：C 版不读它。C 版只读 `.tsv` 快照，格式没变，所以两边仍可共用档案
  （把 `py\data\history\*.tsv` 拷到 C 版数据目录即可；但 C 版看不到 journal 里未压实的最后几轮）。
- 崩溃语义：上新那几行 `A` 是 `fsync` 过的，不会重复推送；`U/T/S` 丢了最多是「最近见到」时间偏旧。
- 记录页有 5 分钟节流后，**没上新时**的「最后抓取」最多滞后 5 分钟（有新上架的瞬间就会写）；
  嫌慢把 `report_min_interval_ms` 调到 15000，嫌写得多调到 900000。
- 真要让磁盘再省一个数量级，下一步是 SQLite（当前 `551 条 / 121 KB` 还远没到必须换的程度）。

---

## 17. 新增 · 2026-12-02 23:40（`hub\`：授权式多用户框架）

### 17.1 需求

主机（我）设定「tag 数量上限 + req 次数配额」→ 签许可证打包发给用户；用户端**只能填 tag**；
填完回传主机；主机按 tag 抓取并推送；**主机删 tag 后立刻停推**（防止后续报错/越权）。

### 17.2 目录

```
mercari_watch\hub\
├─ mw_license.py       许可证签发/验签（ES256，复用 ..\py\mw_dpop.py）
├─ make_license.py     签发 + 打包 dist\<user>\（先从 ..\userpy\ 同步最新实现）
├─ hub_server.py       HTTP API + 调度抓取 + 分发队列 + 配额
├─ hub_admin.py        state / remove_tag / clear_tags / set_quota / disable / reset_device
├─ config.hub.ini      端口 / admin_key / 轮询 / 限速
├─ hub_key.json        签名私钥（绝不外发）  hub_pub.json 公钥
├─ hub_data\           users\ queues\ seen\ history\ logs\
├─ dist\<user>\        打包产物（压缩后发给用户）
└─ README.md           完整说明（流程 / API / 配额口径 / 安全 / 实测）

mercari_watch\userpy\        ← 用户端源码目录（客户端机器的内容都在这里）
├─ client_app.py       Tkinter 只能填 tag；另有 --cli
├─ mw_license.py       验签（副本，真源在 hub\）
├─ mw_dpop.py          P-256/ES256（副本，真源在 py\）
├─ mw_notify.py        托盘气泡（副本，真源在 py\）
├─ 客户使用手册.md       面向用户的手册模板（打包时填授权信息 → 使用说明.txt）
├─ client.ini.example  主机地址模板
└─ README.md           说明：缺 license 时的提示、与 hub 的关系、安全边界
```

> 用户端源码**只有 `userpy\` 一处**；`make_license.py` 每次打包前把 `hub\mw_license.py`、
> `py\mw_dpop.py`、`py\mw_notify.py` 同步进 `userpy\`，再从那里复制进 `dist\<user>\`，
> 避免两份代码漂移。`userpy\` 里**没有** `hub_key.json`，也没有任何用户数据。

### 17.3 关键设计

- **授权 = 主机签名的 license**（不是加密）：用户可读，改一字节验签即失败。
  `client_token` 绑定一台安装（换机要 `hub_admin.py reset_device`）。
- **配额以主机账本为准**：`activate` 不覆盖 `max_tags / req_total / req_per_min`，
  否则主机调过的值会被用户重启冲回去；license 只表达初始授权与有效期。
- **计费口径**：一个 (用户, tag) 每轮记 1 次；同一 tag 多用户订阅只发一次 HTTP，但每人各扣一次。
  全局另有 `max_rps=4`（站点安全线，超过 6 会出现 200 但空列表）。
- **删除即停三道闸**：① 从 users 的 tags 移除（调度不再抓）② 立刻清队列里该 tag 的消息
  ③ `pull` 返回前再校验一次 tags，不在授权里直接丢弃。`--ban` 进一步阻止用户加回。
- 首轮只建基线（不推送）；之后按每 tag 的 `seen` 做差集。抓取内核仍是 `py\` 那套 DPoP 直连。

### 17.4 实测（真站点，2026-12-02 23:26–23:40）

| 验收项 | 结果 |
|---|---|
| license 验签 / 改字段拒绝 | PASS |
| 激活、token 绑定、reset_device 后重绑 | PASS |
| 超 tag 上限被拒 / `--ban` 后拒收 | PASS |
| 首轮只建基线（99 / 111 件只登记） | PASS |
| 上新 → 入队 → pull 收到（1 件、96 件、13 件三批） | PASS |
| **删 tag 后立刻停推**（队列丢 2 条，客户端只收到另一个 tag） | PASS |
| 删 tag 后调度不再抓该 tag | PASS |
| 配额用尽 / 每分钟窗口 / `quota --reset` 续费 | PASS |
| `--max-tags` 缩容截断 + `clear_tags` | PASS |
| `disable` 后提交被拒 | PASS |

### 17.5 注意

- `config.hub.ini` 的 `admin_key` 必须改；默认只听 `127.0.0.1`，对外务必套 TLS。
- 推送是轮询（默认 20 s），要秒级改 SSE/长连接。
- 数据是 JSON 文件 + 进程内锁，单机单进程够用；多机要换 SQLite/Redis。
- 测试产物：`dist_test\test1\`（可直接双击看界面）、`hub_data_test\`、`config.hub.test.ini`；
  正式使用前删掉，用 `make_license.py` 重新签发。


