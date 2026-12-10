"""Security regressions, localhost/temporary stores only, no live credentials."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'py'))
import bridge
import perms
import webapp
import mw_feishu
import safe_network
from reliable_store import ReliableStore
from http_guard import read_json, BoundedHTTPServer


class Security(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReliableStore(os.path.join(self.tmp.name, 'security.db'))
        self.user = self.store.create_user('security')
        perms.grant(self.store, 'security', max_tags=5)
        code, _ = self.store.issue_code(self.user)
        self.store.redeem_code(code, 'feishu', 'ou_security')

    def tearDown(self):
        self.tmp.cleanup()

    def test_xss_dom_and_script_embedding(self):
        html = webapp.page_html('</script><img src=x onerror=alert(1)>', '</script><script>alert(1)</script>')
        self.assertNotIn('</script><img', html)
        self.assertNotIn("box.innerHTML", html)
        self.assertNotIn("ui('who').innerHTML", html)
        self.assertIn('createTextNode(t)', html)
        self.assertIn('addEventListener', html)
        self.assertNotIn('/api/me?session=', html)

    def test_http_sizes_and_json_types(self):
        from email.message import Message
        def handler(length, raw=b'{}'):
            headers=Message();headers.add_header('Content-Length',str(length))
            return Mock(headers=headers,rfile=io.BytesIO(raw))
        for length in (-1, 0, 65537):
            with self.assertRaises(ValueError): read_json(handler(length))
        with self.assertRaises(ValueError): read_json(handler(2,b'[]'))
        h=handler(2);h.headers.add_header('Content-Length','2')
        with self.assertRaises(ValueError): read_json(h)
        h=handler(2);h.headers.add_header('Transfer-Encoding','chunked')
        with self.assertRaises(ValueError): read_json(h)
        self.assertEqual(read_json(handler(2)),{})

    def test_image_ssrf_and_size(self):
        for url in ('file:///etc/passwd','http://127.0.0.1:8089/health','https://169.254.169.254/', 'https://static.mercdn.net.attacker.example/a', 'https://user:pw@static.mercdn.net/a'):
            self.assertIsNone(safe_network.fetch_product_image(url))
        with patch('safe_network.socket.getaddrinfo',return_value=[(None,None,None,None,('127.0.0.1',443))]):
            self.assertFalse(safe_network.safe_image_url('https://static.mercdn.net/a'))
        with self.assertRaises(ValueError):safe_network.limited_read(io.BytesIO(b'x'*11),10)
        self.assertEqual(safe_network.product_url('javascript:alert(1)'),'')
        for base in ('http://attacker.example','https://attacker.example','https://open.feishu.cn@attacker.example'):
            with self.assertRaises(ValueError):mw_feishu.Feishu('id','secret',base=base)

    def test_error_response_never_acknowledged_as_success(self):
        client=mw_feishu.Feishu('id','secret',min_interval=0)
        client._token='test'; client._token_exp=time.time()+600
        for status, body in ((500,{}),(200,{}),(400,{'code':0})):
            with patch('mw_feishu._post',return_value=(status,body)):
                with self.assertRaises(mw_feishu.FeishuError):client.send_text('ou_security','hello')

    def test_web_session_types_and_cleanup(self):
        app=webapp.App(None,store=self.store)
        app.exchange_code=lambda code:('ou_security','name')
        for code in ([],{},1,None):
            with self.assertRaises(ValueError):app.login(code)
        app._sessions['old']={'open_id':'ou_security','exp':0}
        token=app.login('ok')['session']
        self.assertNotIn('old',app._sessions)
        for bad in ([],{},'x'*200):
            with self.assertRaises(ValueError):app.me(bad)
        with self.assertRaises(ValueError):app.change_tags(token,'add','string')
        self.store.set_user_status(self.user,'banned')
        with self.assertRaises(ValueError):app.me(token)

    def test_inbound_retry_transport_timestamp_dedup(self):
        a=bridge.Inbound(channel='feishu',uid='ou_security',msg_id='stable',text='/status',ts=10)
        dispatch=Mock(return_value='ok')
        self.assertEqual(self.store.inbound_once(a,b'{"ts":10}',dispatch),('ok',False))
        a.ts=20
        self.assertEqual(self.store.inbound_once(a,b'{"ts":20}',dispatch),('ok',True))
        dispatch.assert_called_once()
        a.text='/del other'
        with self.assertRaises(ValueError):self.store.inbound_once(a,b'{}',dispatch)

    def test_disabled_account_binding_rejected(self):
        code,_=self.store.issue_code(self.user)
        self.store.set_user_status(self.user,'banned')
        self.assertFalse(self.store.redeem_code(code,'feishu','ou_other')[0])
        self.assertEqual(perms.sub_state({'status':'expired','expire_at':int(time.time())+600}),'expired')

    def test_local_web_blocks_url_token_and_handles_invalid_body(self):
        app=webapp.App(None,store=self.store)
        app.exchange_code=lambda code:('ou_security','name')
        token=app.login('ok')['session']
        handler=type('SecurityWeb',(webapp.Handler,),{'app':app,'app_id':'test'})
        srv=BoundedHTTPServer(('127.0.0.1',0),handler)
        thread=threading.Thread(target=srv.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{srv.server_port}'
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:urllib.request.urlopen(base+'/api/me?session='+token)
            self.assertEqual(ctx.exception.code,401);ctx.exception.close()
            req=urllib.request.Request(base+'/api/me',headers={'Authorization':'Bearer '+token})
            with urllib.request.urlopen(req) as r:self.assertTrue(json.load(r)['ok'])
            req=urllib.request.Request(base+'/api/login',data=b'[]',headers={'Content-Type':'application/json'})
            with self.assertRaises(urllib.error.HTTPError) as ctx:urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code,400);ctx.exception.close()
        finally:
            srv.shutdown();srv.server_close();thread.join()


if __name__=='__main__':unittest.main()
