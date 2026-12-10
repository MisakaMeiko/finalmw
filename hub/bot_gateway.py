#!/usr/bin/env python3
"""Signed Bot gateway. All private routes use method/path/body-bound HMAC.
POST /bot/inbound: platform message; channel+uid derive owner, never user_id.
POST /bot/pending: {channel,uid}; leases, does NOT delete notifications.
POST /bot/ack: {channel,uid,id,receipt,success,error}; confirms or retries.
Legacy GET /bot/pending is disabled. Secret is trusted-adapter only, not users.
"""
import json
from http_guard import BoundedHTTPServer
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bot_commands
import bridge
from reliable_store import ReliableStore

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 64 * 1024


def request_signature(method, path, raw, ts, secret):
    return bridge.sign(method.upper().encode() + b'\n' + path.encode() + b'\n' + raw, ts, secret)


class Gateway(BaseHTTPRequestHandler):
    server_version = 'MWBotGateway/2.0'
    protocol_version = 'HTTP/1.1'
    store = None
    secret = ''
    channel = 'bridge'

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/health':
            return self._send(200, {'ok': True, 'ts': int(time.time())})
        # No UID-only read, ACK, or deletion through GET.
        return self._send(405, {'ok': False, 'error': '使用已签名 POST；GET 不提供用户服务'})

    def do_POST(self):
        if self.path not in ('/bot/inbound', '/bot/pending', '/bot/ack'):
            return self._send(404, {'ok': False, 'error': 'no such endpoint'})
        try:
            if self.headers.get('Transfer-Encoding'):
                raise ValueError('不支持 Transfer-Encoding')
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1:
                raise ValueError('需要唯一 Content-Length')
            size = int(lengths[0])
            if not 0 < size <= MAX_BODY:
                return self._send(413, {'ok': False, 'error': 'body size invalid'})
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError('请求不完整')
            bound = b'POST\n' + self.path.encode() + b'\n' + raw
            ok, why = bridge.verify(bound, self.headers.get('X-Bridge-Ts'),
                                    self.headers.get('X-Bridge-Sig'), self.secret)
            if not ok:
                return self._send(403, {'ok': False, 'error': why})
            body = json.loads(raw.decode('utf-8'))
            # 白名单校验：用户端只能传这几种字段，权限/频率/期限一律拒收
            bridge.check_keys(body, self.path)
            channel, uid = body.get('channel'), body.get('uid')
            if channel != self.channel or channel not in bridge.CHANNELS:
                raise ValueError('渠道与网关配置不一致')
            if not isinstance(uid, str) or not 0 < len(uid.strip()) <= 256:
                raise ValueError('无效 uid')
            if self.path == '/bot/inbound':
                ib = bridge.parse(body)
                if not ib.msg_id or len(ib.msg_id) > 200:
                    raise ValueError('需要稳定且唯一的 msg_id')
                reply, duplicate = self.store.inbound_once(ib, raw, bot_commands.dispatch)
                return self._send(200, {'ok': True, 'reply': reply, 'drop': duplicate or not reply})
            if self.path == '/bot/pending':
                messages = self.store.lease(channel, uid)
                return self._send(200, {'ok': True, 'messages': decorate(messages)})
            if type(body.get('success')) is not bool:
                raise ValueError('success 必须是布尔值')
            self.store.ack(channel, uid, int(body['id']), body.get('receipt'),
                           body['success'], body.get('error', ''))
            return self._send(200, {'ok': True})
        except (ValueError, KeyError, TypeError, OverflowError) as e:
            return self._send(400, {'ok': False, 'error': str(e)})
        except Exception:
            # Database transaction rolls back on errors, allowing inbound retry.
            return self._send(500, {'ok': False, 'error': '内部错误，请重试'})


def decorate(messages):
    """把 outbox 行整理成适配器要的形状。

    普通行：item 是商品，text 给旧客户端用；
    管理员直发（payload 里 __kind__=text）：标成 kind=text、item 置空，
    适配器看到没有 item 就会走「发文本」而不是「拼卡片」。
    """
    for msg in messages:
        item = msg.get('item')
        if isinstance(item, dict) and item.get('__kind__') == 'text':
            msg['kind'] = 'text'
            msg['text'] = str(item.get('text') or '')
            msg['item'] = None
        else:
            msg['text'] = _format(msg)
    return messages


def _format(msg):
    it = msg['item']
    return f"【{msg['tag']}】上新\n¥{it.get('price', 0)} {it.get('title', it.get('id', ''))}\n{it.get('url', '')}"


def main():
    secret = os.environ.get('BRIDGE_SECRET', '')
    if len(secret) < 32:
        raise SystemExit('BRIDGE_SECRET 必须至少32字符，只交给可信 Bot 适配器')
    channel = os.environ.get('BRIDGE_CHANNEL', 'bridge')
    if channel not in bridge.CHANNELS:
        raise SystemExit('BRIDGE_CHANNEL 无效')
    path = os.environ.get('PERM_DB', os.path.join(HERE, 'hub_data', 'perms.db'))
    handler = type('ConfiguredGateway', (Gateway,), {
        'secret': secret, 'channel': channel, 'store': ReliableStore(path)})
    srv = BoundedHTTPServer((os.environ.get('GATEWAY_HOST', '127.0.0.1'),
                              int(os.environ.get('GATEWAY_PORT', '8089'))), handler)
    srv.daemon_threads = True
    print(f'Gateway listening on {srv.server_address}; DB={path}')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == '__main__':
    main()
