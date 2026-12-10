# SQLite / localhost 改造与运行

2026-12-04。全套51项测试通过；实际sandbox serve的localhost健康检查、首轮基线、次轮上新入队已验证。验证只访问本机mock，不代表Mercari真站或微信投递已验证。

## 变化

- reliable_store.py：SQLite身份范围内的tag增删、原子名额检查、商品去重、SQLite outbox、60秒租约、显式确认、失败指数退避、最多8次后failed；入站命令业务写入与幂等结果同事务，异常回滚后允许重试。
- bot_gateway.py：关闭uid-only GET；inbound/pending/ack均要求HMAC，签名覆盖时间戳、方法、完整路径、原始body；300秒时间窗。身份由channel+uid查库，不接受user_id/userid/target_user/sql字段。一个网关只接受配置的渠道。
- tag_rules.py：NFKC归一化、保留关键词内部空格、逗号分隔、拒绝控制字符、1～40字符。规范化不等于证明关键词存在商品；空结果不写基线。
- hub_server.py：配置perm_db时，plan、charge和结果分发使用SQLite；每线程独立HTTP Client。原桌面JSON模式仍保留，不自动迁移。
- mw_auth.py/mw_api.py：每次实际HTTP尝试经共享pacer，包括翻页、重试和启动探测；等待限速后才生成DPoP。Hub不再在任务层重复限速。max_rps=4代表各线程共享约250毫秒启动间隔；不是每tag四次，也不是一次fetch只算一次。连接预热不计搜索请求。
- sched.py：单worker路径也遵守其自身限速；Hub使用传输层限速避免双重等待。

## 数据隔离

- 沙盒固定：hub/testsql/testsql.db；runtime、签名身份与沙盒密钥都在testsql内；不接受--db切换。
- 正式SQLite profile：hub/config.hub.sql.ini → hub/normalsql/normalsql.db。
- 原hub_data/perms.db不自动迁移；不要启动时误以为旧用户已迁移。
- 正式网关必须设置PERM_DB为与Hub一致的绝对路径；不设置时其默认仍是旧hub_data/perms.db。

## 沙盒操作（项目根目录PowerShell）

```powershell
cd "C:\path\to\mercari_watch"
python hub/sandbox.py add --user alice --userid wx-alice --tag "pokemon card" --tag "原神" --manual-userid
python hub/sandbox.py list
python hub/sandbox.py serve --port 18089
```

沙盒只绑定127.0.0.1，使用本机mock搜索接口，持续产生测试商品，不请求真实Mercari。已有smoke/smoke-uid测试记录可留作示例。

另一个窗口：

```powershell
python hub/bot_bridge_client.py pending --uid wx-alice
python hub/bot_bridge_client.py say --uid wx-alice --text "/list"
python hub/bot_bridge_client.py ack --uid wx-alice --id 1 --receipt "从pending返回复制"
```

失败报告在ack后加--failed。失败后按2^attempt秒重试，最大300秒。pending领取后不会删除，未确认60秒后可重新领取；新receipt使旧receipt失效。适配器只在渠道成功接受消息后success=true；超时按可能重复投递处理，用id作为渠道幂等键（若渠道支持）。这是至少一次投递机制，不能保证外部渠道绝对只送达一次。

## 正式SQLite启动配置（未在本次运行）

```powershell
python hub/perm_admin.py --db hub/normalsql/normalsql.db add alice --days 30 --max-tags 3
python hub/perm_admin.py --db hub/normalsql/normalsql.db code alice --ttl 1h
python hub/hub_server.py --config hub/config.hub.sql.ini
```

另一个窗口设置BRIDGE_SECRET（至少32字符随机秘密）、BRIDGE_CHANNEL（与适配器一致）、PERM_DB（normalsql绝对路径），再运行python hub/bot_gateway.py。生产profile管理员密钥为空，旧管理HTTP接口默认禁用；权限管理通过本机perm_admin进行。

桥接密钥只给可信服务器适配器；持有此密钥可替平台声明uid，不能下发普通用户。适配器必须从微信已验证消息提取真实uid，不能采信用户输入的uid。公网仍需HTTPS/反向代理。改版签名协议不兼容旧Bot请求，必须更新适配器。

## 测试

```powershell
python -m unittest discover -s hub -p 'test_*.py' -v
```

51项通过，包括原43项和新8项：userid越权、SQL注入字面值、路径错签、租约和ACK、过期重试、持久化去重、失败事务回滚、真实localhost HTTP抓取到SQL用户分发、并发名额、逐次请求限速、pending权限。

## 范围与限制

- 本次完成localhost验证，没有完成真实微信适配器、HTTPS或公网部署。
- 正式数据未迁移或启用；SQLite新profile需明确选用。
- 删除订阅会撤销未发送投递，但无法撤回已经被外部微信接口接受的消息。
- quota_usage目前按成功取得抓取资格计费，网络失败不会退款；数据保留/归档和后台failed任务人工重发界面属于后续工作。
- outbox保存sent/failed记录用于追踪与去重，后续应按业务制定归档策略。
- apply_local_hardening.py为一次性开发补丁脚本，不是运行入口，勿重复执行。
