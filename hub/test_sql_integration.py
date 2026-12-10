"""localhost integration with isolated SQLite and real HTTP search requests."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from unittest.mock import patch

import bot_gateway
import bridge
import hub_server
import perms
from reliable_store import ReliableStore
from sandbox import local_client_factory, MockMercari
from tag_rules import split_tags


class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'testsql.db')
        self.store = ReliableStore(self.path)
        self.ids = {}
        for name in ('alice', 'bob'):
            uid = self.store.create_user(name)
            self.ids[name] = uid
            perms.grant(self.store, name, max_tags=5)
            code, _ = self.store.issue_code(uid)
            self.store.redeem_code(code, 'bridge', name)
            self.store.mutate_tags('bridge', name, [name+' word'])
        handler = type('LocalGateway', (bot_gateway.Gateway,), {'store': self.store, 'secret': 'integration-secret', 'channel': 'bridge'})
        self.server = bot_gateway.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.tmp.cleanup()

    def call(self, path, body=None, signed=True, sign_path=None):
        raw = json.dumps(body or {}, ensure_ascii=False).encode()
        ts = int(time.time())
        headers = {'Content-Type':'application/json'}
        if signed:
            headers.update({'X-Bridge-Ts':str(ts), 'X-Bridge-Sig':bot_gateway.request_signature('POST', sign_path or path, raw, ts, 'integration-secret')})
        req = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}'+path,data=raw,headers=headers)
        try: r=urllib.request.urlopen(req,timeout=5)
        except urllib.error.HTTPError as e: r=e
        with r: return r.status,json.load(r)

    def say(self, uid, text, msg='1', **extra):
        return self.call('/bot/inbound', {'channel':'bridge','uid':uid,'text':text,'msg_id':msg,**extra})

    def seed_event(self):
        uid=self.ids['alice']
        self.store.observe_and_enqueue('alice word',[{'id':'old'}],[uid])
        self.store.observe_and_enqueue('alice word',[{'id':'old'},{'id':'new','price':100}],[uid])

    def test_uid_attack_and_sql_injection(self):
        body={'channel':'bridge','uid':'alice','msg_id':'x','text':'/del alice word'}
        self.assertEqual(self.call('/bot/inbound',body,signed=False)[0],403)
        self.assertEqual(self.say('bob','/del alice word')[0],200)
        self.assertEqual(self.store.tags(self.ids['alice']),['alice word'])
        self.assertEqual(self.say('bob','/del alice word','2',user_id=self.ids['alice'])[0],400)
        self.assertEqual(self.say('alice',"/add x'); DROP TABLE tags;--",'3')[0],200)
        self.assertIsNotNone(self.store.user(self.ids['alice']))
        self.assertIn('alice word',self.store.tags(self.ids['alice']))
        self.assertEqual(self.call('/bot/pending',{'channel':'bridge','uid':'alice'},sign_path='/bot/ack')[0],403)
        try: urllib.request.urlopen(f'http://127.0.0.1:{self.server.server_port}/bot/pending?uid=alice')
        except urllib.error.HTTPError as e: self.assertEqual(e.code,405); e.close()
        else: self.fail('unsigned GET accepted')

    def test_delivery_retry_ack_dedup(self):
        self.seed_event(); self.seed_event()
        status,data=self.call('/bot/pending',{'channel':'bridge','uid':'alice'})
        self.assertEqual(status,200); self.assertEqual(len(data['messages']),1)
        event=data['messages'][0]
        self.assertEqual(self.call('/bot/pending',{'channel':'bridge','uid':'bob'})[1]['messages'],[])
        ack={'channel':'bridge','uid':'bob','id':event['id'],'receipt':event['receipt'],'success':True}
        self.assertEqual(self.call('/bot/ack',ack)[0],400)
        ack['uid']='alice'; ack['success']=False
        self.assertEqual(self.call('/bot/ack',ack)[0],200)
        self.assertEqual(self.call('/bot/pending',{'channel':'bridge','uid':'alice'})[1]['messages'],[])
        with self.store._tx() as c: c.execute('UPDATE outbox SET next_at=0')
        event2=self.call('/bot/pending',{'channel':'bridge','uid':'alice'})[1]['messages'][0]
        self.assertEqual(event2['id'],event['id']); self.assertNotEqual(event2['receipt'],event['receipt'])
        ack['success']=True
        self.assertEqual(self.call('/bot/ack',ack)[0],400)
        ack['receipt']=event2['receipt']
        self.assertEqual(self.call('/bot/ack',ack)[0],200)
        self.assertEqual(self.call('/bot/ack',ack)[0],200)
        self.assertEqual(self.call('/bot/pending',{'channel':'bridge','uid':'alice'})[1]['messages'],[])
        reopened=ReliableStore(self.path)
        with reopened._conn() as c: self.assertEqual(c.execute("SELECT COUNT(*) FROM outbox WHERE state='sent'").fetchone()[0],1)

    def test_inbound_retry_rollback(self):
        import bot_commands
        real=bot_commands.dispatch
        def fail(store,ib):
            store.mutate_tags('bridge','alice',['rollback'])
            raise RuntimeError('transient')
        with patch.object(bot_commands,'dispatch',side_effect=fail):
            self.assertEqual(self.say('alice','/add retry')[0],500)
        self.assertNotIn('rollback',self.store.tags(self.ids['alice']))
        self.assertEqual(self.say('alice','/add retry')[0],200)
        self.assertTrue(self.say('alice','/add retry')[1]['drop'])
        self.assertEqual(self.say('alice','/del retry')[0],400)

    def test_lease_timeout_and_delete(self):
        self.seed_event()
        event=self.store.lease('bridge','alice',lease_seconds=-1)[0]
        event2=self.store.lease('bridge','alice')[0]
        self.assertNotEqual(event['receipt'],event2['receipt'])
        self.say('alice','/del alice word')
        self.assertEqual(self.store.lease('bridge','alice'),[])
        with self.assertRaises(ValueError): self.store.ack('bridge','alice',event2['id'],event2['receipt'],True)

    def test_real_http_fetch_routes_to_sql_owner(self):
        mock=bot_gateway.ThreadingHTTPServer(('127.0.0.1',0),MockMercari)
        thread=threading.Thread(target=mock.serve_forever,daemon=True);thread.start()
        cfg={**hub_server.DEFAULTS,'data_dir':os.path.join(self.tmp.name,'runtime'), 'perm_db':self.path,'baseline_pages':'1'}
        hub=hub_server.Hub(cfg)
        client=local_client_factory('127.0.0.1',mock.server_port,os.path.join(self.tmp.name,'identity'),hub.pacer)
        hub.get_fetch_client=lambda:client
        try:
            self.assertEqual(set(hub.plan()),{'alice word','bob word'})
            task={'tag':'alice word','users':[self.ids['alice']],'freq':1}
            hub.scrape_tag(task); hub.scrape_tag(task)
            self.assertTrue(self.store.lease('bridge','alice'))
            self.assertEqual(self.store.lease('bridge','bob'),[])
            perms.suspend(self.store,'alice')
            self.assertNotIn('alice word',hub.plan())
        finally:
            client.close();hub.shutdown();hub.logf.close();mock.shutdown();mock.server_close();thread.join()

    def test_http_retry_and_pagination_use_request_pacer(self):
        import mw_api
        mock=bot_gateway.ThreadingHTTPServer(('127.0.0.1',0),MockMercari)
        thread=threading.Thread(target=mock.serve_forever,daemon=True); thread.start()
        from unittest.mock import Mock
        pacer=Mock()
        client=local_client_factory('127.0.0.1',mock.server_port,os.path.join(self.tmp.name,'identity'),pacer)
        try:
            mw_api.search(client,'keyword',page_size=1)
            mw_api.search(client,'keyword',page_size=1,page_token='next')
            self.assertEqual(pacer.wait.call_count,2)
            # Network failure retries must each pass through _once and the limiter.
            client.close(); client.retry_max=1
            import http.client
            with patch.object(client,'_connect',side_effect=OSError('transient')), patch('mw_auth.time.sleep'):
                with self.assertRaises(Exception): mw_api.search(client,'keyword')
            self.assertEqual(pacer.wait.call_count,4)
        finally:
            client.close();mock.shutdown();mock.server_close();thread.join()

    def test_pending_status_is_not_usable(self):
        uid=self.ids['alice']
        sub=self.store.sub(uid)
        self.store.set_sub(uid,sub['expire_at'],status='pending')
        self.assertNotIn('alice word',self.store.scrape_plan())
        with self.assertRaises(ValueError):self.store.lease('bridge','alice')

    def test_tag_rules_and_concurrent_quota(self):
        self.assertEqual(split_tags(' ｐｏｋｅｍｏｎ card，原神 '),['pokemon card','原神'])
        with self.assertRaises(ValueError): self.store.mutate_tags('bridge','alice',['bad\nword'])
        def add(i):
            try:self.store.mutate_tags('bridge','bob',[f't{i}'])
            except ValueError:pass
        threads=[threading.Thread(target=add,args=(i,)) for i in range(10)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(len(self.store.tags(self.ids['bob'])),5)


if __name__=='__main__':unittest.main()
