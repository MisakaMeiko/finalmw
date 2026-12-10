Mercari Watch 用户端（userpy）
================================================================

这个目录是「客户电脑上跑的那部分」的源码与模板。
它不抓数据、不碰数据库 —— 只负责：填 tag → 发给主机 → 收推送 → 弹气泡。

目录内容
----------------------------------------------------------------
client_app.py        用户端程序（窗口 + `--cli` 命令行）
mw_license.py        验签：确认 license.json 是主机签的、没过期
mw_dpop.py           P-256/ES256 实现（mw_license 依赖，纯标准库）
mw_notify.py         托盘气泡（PowerShell + .NET NotifyIcon）
客户使用手册.md        面向客户的手册模板（打包时填授权信息，生成 使用说明.txt）
client.ini.example   主机地址模板（打包时生成真正的 client.ini）

运行需要什么
----------------------------------------------------------------
1. Python 3.9+（只用标准库，不需要 pip install）
2. 主机发来的两个文件放在**同一目录**：
      license.json   授权（改一个字节就验签失败）
      hub_pub.json   主机公钥
3. client.ini       里面是 hub_url（打包时自动写）

直接跑：

    python client_app.py                    :: 图形界面
    python client_app.py --cli status       :: 命令行看授权
    python client_app.py --cli submit "園田智代子,genshin"
    python client_app.py --cli pull --since 0 --notify

⚠ 缺 license.json / hub_pub.json 时会提示缺哪个文件，不会甩一堆异常。

和 hub 的关系
----------------------------------------------------------------
- **只有 hub 会打包**：`hub\make_license.py` 会把本目录的
  client_app.py / mw_license.py / mw_dpop.py / mw_notify.py / 客户使用手册.md
  复制进 `dist\<用户>\`，再填入 license.json、hub_pub.json、client.ini、使用说明.txt。
- 本目录里的 `mw_license.py` / `mw_dpop.py` / `mw_notify.py` 是**副本**，
  真源分别在 `..\hub\` 和 `..\py\`；`make_license.py` 每次打包前会自动同步，
  不要在这里单独改（改了下次打包会被覆盖）。

安全边界
----------------------------------------------------------------
- 本目录**不含**主机私钥 hub_key.json，也不含任何用户数据；
- license 用主机公钥验签，客户改 tag 数量/配额/有效期 → 验签失败，连请求都不发；
- 客户端只发送：用户名 + token + tag 列表。
