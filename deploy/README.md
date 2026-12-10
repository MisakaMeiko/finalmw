# 部署到服务器（Linux）

目标形态：

```
外网 443（可选，仅网页应用）      Nginx ──▶ 127.0.0.1:8790  webapp.py
内网进程（全部只监听 127.0.0.1）
   hub_server.py    :8787   抓 mercari → 判定上新 → 写 outbox
   bot_gateway.py   :8089   签名网关（HMAC + 租约）
   feishu_adapter.py  ──出网──▶ open.feishu.cn（发卡片）/ msg-frontier.feishu.cn（wss 收消息）
```

## 1. 准备机器

- 1 vCPU / 1 GB 起（抓 100 个 tag 够用），系统盘 20 GB
- 需要能访问：`api.mercari.jp`、`open.feishu.cn`、`msg-frontier.feishu.cn`
- 时钟必须准（HMAC 时间窗 ±300s）：装 `chrony` 或开 `systemd-timesyncd`

```bash
sudo useradd -r -s /usr/sbin/nologin -d /opt/mercari_watch mercari
sudo mkdir -p /opt/mercari_watch /var/log/mercari
sudo chown -R mercari:mercari /opt/mercari_watch /var/log/mercari
# 上传代码（py/ + hub/ + requirements.txt）
```

## 2. 装依赖

```bash
cd /opt/mercari_watch
sudo -u mercari python3 -m pip install -r requirements.txt   # 只有长连接需要
```

> 出站推送用的是标准库；`lark-oapi` 只给长连接收消息用。想省内存就别装，只跑出站。

## 3. 初始化

```bash
cd /opt/mercari_watch/hub
sudo -u mercari python3 setup_feishu.py \
  --app-id cli_xxxxxxxx --app-secret xxxxxxxx \
  --user alice --days 30
# 输出里的 XXXX-XXXX-XXXX-XXXX 就是让用户发给机器人的 /bind 码
```

它会生成 `/opt/mercari_watch/hub/feishu.env`（600），里面是 app 凭证 + 随机 `BRIDGE_SECRET`。

## 4. 预检（不启动服务）

```bash
cd /opt/mercari_watch/hub
sudo -u mercari python3 setup_feishu.py --check-only      # 凭证 + 六步体检，不写文件
sudo -u mercari python3 run_host.py --duration 20         # 真起三个进程跑 20 秒后自停
```

第一条查：env 是否完整、飞书凭证/机器人/发消息/传图权限、目标 open_id。
第二条查：8089 与 8787 能否起来、日志尾部有没有 `[就绪]` / `[抓取]` / `connected to wss://`。

出网自检（可提前做）：

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://api.mercari.jp/
```

（`run_host.py` 没有 `--check` 参数，旧文档里的写法已废弃。）

## 5. 装服务

```bash
sudo cp deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mercari-gateway mercari-adapter mercari-hub
# 需要网页应用：
sudo systemctl enable --now mercari-webapp
sudo cp deploy/nginx-webapp.conf /etc/nginx/conf.d/mercari.conf   # 改域名和证书路径
sudo nginx -t && sudo systemctl reload nginx
```

查看状态：

```bash
systemctl status mercari-gateway mercari-adapter mercari-hub --no-pager
journalctl -u mercari-adapter -n 50 --no-pager
tail -f /var/log/mercari/adapter.log     # 应能看到 connected to wss://…
```

## 6. 切用户 & 验收

1. 用户私聊机器人 `/bind XXXX-XXXX-XXXX-XXXX` → 回"绑定成功"
2. `/add 詞` → 回"已添加"
3. 抓到上新 → 飞书单聊收到卡片
4. 断网/重启：`systemctl restart mercari-adapter`，未发完的 outbox 会自动补
5. 网页应用（如开）：工作台点开 → 免登 → 改 tag 生效

## 7. 运维要点

| 事项 | 做法 |
|---|---|
| 备份 | `sqlite3 normalsql/normalsql.db ".backup /backup/perms-$(date +%F).db"`，每天一次；`feishu.env` 单独备份（含密钥，加密存） |
| 日志 | systemd 已 append 到 `/var/log/mercari/`，配 `logrotate` 按周切 |
| 升级 | 停 `mercari-hub` → 换代码 → 起；`mercari-adapter` 可滚动重启（长连接会自动重连） |
| 只跑一个适配器 | 长连接是集群模式，**不要**多副本/多实例，否则消息随机分给其中一个 |
| 不改权限就改抓取 | `config.hub.sql.ini` 的 `max_rps` 别超过 4（mercari 软限流线） |
| 密钥轮换 | 后台重置 Secret → 改 `feishu.env` → `systemctl restart mercari-adapter mercari-hub` |

## 8. 排障顺序（从下往上）

```
1. systemctl status 三个服务是否 active
2. curl -s http://127.0.0.1:8089/health            → {"ok":true}
3. tail /var/log/mercari/adapter.log               → 有 connected to wss://
4. python3 ../py/mw_feishu.py --check              → 六步全绿
5. 用户 /status                                    → 有回话 = 入站通
6. tail /var/log/mercari/hub.log                   → [抓取] 有 N 条/新增 M
7. outbox 里看 state：pending 堆积 = 发送失败，看 attempts / last_error
```

常见错误码对照见 [../FEISHU_HOST_SETUP.md](../FEISHU_HOST_SETUP.md) §5。
