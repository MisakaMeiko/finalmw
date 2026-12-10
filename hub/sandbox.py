#!/usr/bin/env python3
"""Local-only sandbox. Fixed testsql path; no production DB override accepted."""
import argparse
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from reliable_store import ReliableStore
import bot_gateway
import hub_server
import mw_auth
import perms

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, 'testsql')
DB = os.path.join(ROOT, 'testsql.db')


class MockMercari(BaseHTTPRequestHandler):
    counter = 0
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_POST(self):
        query = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        keyword = query['searchCondition']['keyword']
        with self.lock:
            type(self).counter += 1
            seq = type(self).counter
        items = [{'id': f'local-{keyword}-{i}', 'name': f'{keyword} 沙盒商品 {i}',
                  'price': i * 100, 'created': int(time.time())}
                 for i in range(1, seq + 1)]
        data = json.dumps({'items': items, 'meta': {}}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def local_client_factory(host, port, state_dir, pacer):
    import http.client
    class LocalClient(mw_auth.Client):
        def _connect(self):
            if self.conn is None:
                self.conn = http.client.HTTPConnection(host, port, timeout=5)
            return self.conn
    client = LocalClient(state_dir, retry_max=0)
    client.request_pacer = pacer
    return client


def main():
    ap = argparse.ArgumentParser(description='testsql 沙盒，仅localhost，不连接Mercari')
    sub = ap.add_subparsers(dest='action', required=True)
    seed = sub.add_parser('add', help='手动添加测试微信userid与tag；--user为内部账号名')
    seed.add_argument('--user', required=True)
    seed.add_argument('--userid', required=True)
    seed.add_argument('--tag', action='append', required=True)
    seed.add_argument('--manual-userid', action='store_true', help='允许沙盒中手动指定测试userid')
    sub.add_parser('list')
    serve = sub.add_parser('serve')
    serve.add_argument('--port', type=int, default=18089)
    a = ap.parse_args()
    st = ReliableStore(DB)
    if a.action == 'add':
        if not a.manual_userid:
            raise SystemExit('沙盒 userid 需显式指定 --manual-userid；仅限测试库')
        u = st.user_by_name(a.user)
        if u is None:
            user_id = st.create_user(a.user)
        else:
            user_id = u['id']
        perms.grant(st, a.user, days=30, max_tags=max(10, len(a.tag)))
        existing = st.identity('bridge', a.userid)
        if not existing:
            code, _ = st.issue_code(user_id, ttl_sec=600)
            ok, msg, _ = st.redeem_code(code, 'bridge', a.userid)
            if not ok:
                raise SystemExit(msg)
        elif existing['user_id'] != user_id:
            raise SystemExit('该测试userid已绑定其他账号')
        st.mutate_tags('bridge', a.userid, a.tag)
        print(f'testsql: {a.user} / {a.userid} / {st.tags(user_id)}')
        return
    if a.action == 'list':
        for u in st.list_users():
            print(u['id'], u['name'], st.identities_of(u['id']), st.tags(u['id']))
        return
    ident_dir = os.path.join(ROOT, 'identity')
    os.makedirs(ident_dir, exist_ok=True)
    secret_file = os.path.join(ROOT, 'bridge_secret.txt')
    if os.path.exists(secret_file):
        with open(secret_file, encoding='utf-8') as f:
            secret = f.read().strip()
    else:
        secret = secrets.token_hex(32)
        with open(secret_file, 'w', encoding='utf-8') as f:
            f.write(secret)
    mock = ThreadingHTTPServer(('127.0.0.1', 0), MockMercari)
    threading.Thread(target=mock.serve_forever, daemon=True).start()
    cfg = {**hub_server.DEFAULTS, 'data_dir': os.path.join(ROOT, 'runtime'),
           'perm_db': DB, 'poll_interval': '2', 'default_scan': '2', 'pages': '1',
           'baseline_pages': '1', 'archive': '0'}
    hub = hub_server.Hub(cfg)
    clients = []
    local = threading.local()
    def get_client():
        if not getattr(local, 'client', None):
            local.client = local_client_factory('127.0.0.1', mock.server_port, ident_dir, hub.pacer)
            clients.append(local.client)
        return local.client
    # Initialize shared signing identity serially before workers.
    get_client()
    hub.get_fetch_client = get_client
    gateway = type('SandboxGateway', (bot_gateway.Gateway,), {'store': st, 'secret': secret, 'channel': 'bridge'})
    srv = ThreadingHTTPServer(('127.0.0.1', a.port), gateway)
    worker = threading.Thread(target=hub.run, daemon=True)
    worker.start()
    print(f'LOCAL SANDBOX http://127.0.0.1:{a.port}; DB={DB}; secret file={secret_file}')
    print('Only local mock products; no real Mercari requests. Ctrl+C stops.')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop.set()
        srv.server_close()
        mock.shutdown()
        mock.server_close()
        worker.join(timeout=15)
        if hub.runner._pool is not None:
            hub.runner._pool.shutdown(wait=True)
        hub.runner.close()
        for c in clients:
            c.close()
        hub.logf.close()


if __name__ == '__main__':
    main()
