"""离线 HTTP 集成测试，不连接 Mercari、不使用生产数据或密钥。"""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import hub_server


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = hub_server.Hub({**hub_server.DEFAULTS, 'data_dir': self.tmp.name})
        key = hub_server.mw_license.mw_dpop.keygen()
        self.lic = hub_server.mw_license.issue('alice', max_tags=3, req_total=100,
                                              req_per_min=6, days=1, key=key)
        self.pub = {name: key[name] for name in ('x', 'y')}
        verify = hub_server.mw_license.verify
        self.verify = patch.object(hub_server.mw_license, 'verify',
                                   side_effect=lambda lic: verify(lic, pub=self.pub))
        self.verify.start()
        handler = type('TestHandler', (hub_server.Handler,), {'hub': self.hub, 'admin_key': 'test-admin'})
        self.server = hub_server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.verify.stop()
        self.hub.logf.close()
        self.tmp.cleanup()

    def call(self, path, body=None, session='', admin=''):
        req = urllib.request.Request('http://127.0.0.1:%s%s' % (self.server.server_port, path),
              data=json.dumps(body).encode() if body is not None else None,
              headers={'X-User': 'alice', 'X-Token': self.lic['client_token'],
                       'X-Session': session, 'X-Admin-Key': admin})
        try:
            response = urllib.request.urlopen(req)
        except urllib.error.HTTPError as e:
            response = e
        with response:
            return response.status, json.load(response)

    def issue(self):
        status, data = self.call('/api/admin/issue_license', {'user': 'alice'}, admin='test-admin')
        self.assertEqual(status, 200)
        self.assertEqual(data['expires_in'], 600)
        return data['license_code']

    def activate(self, code):
        return self.call('/api/activate', {'user': 'alice', 'license': self.lic, 'license_code': code})

    def test_authentication_and_replay(self):
        self.assertEqual(self.call('/api/admin/issue_license', {'user': 'alice'})[0], 403)
        self.assertEqual(self.activate('')[0], 403)
        self.assertEqual(self.activate('A' * 32)[0], 403)
        code = self.issue()
        status, data = self.activate(code)
        self.assertEqual(status, 200)
        session = data['session_token']
        self.assertEqual(self.activate(code)[0], 403)
        for path, body in [('/api/status', None), ('/api/pull', None), ('/api/submit', {'tags': ['test']})]:
            self.assertEqual(self.call(path, body)[0], 403)
            self.assertEqual(self.call(path, body, session=session)[0], 200)
        rec = self.hub.load_user('alice')
        rec['active'] = False
        self.hub.save_user(rec)
        self.assertEqual(self.call('/api/status', session=session)[0], 403)

    def test_expiry_reissue_and_binding(self):
        old = self.issue()
        code = self.issue()
        self.assertNotEqual(old, code)
        self.assertEqual(self.activate(old)[0], 403)
        self.assertEqual(self.call('/api/activate', {'user': 'bob', 'license': self.lic, 'license_code': code})[0], 403)
        digest = hashlib.sha256(code.encode()).hexdigest()
        self.hub.login_codes[digest]['expire'] = time.time() - 1
        self.assertEqual(self.activate(code)[0], 403)
        self.assertIsNone(self.hub.load_user('alice'))

    def test_concurrent_redemption(self):
        code = self.issue()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.activate(code)[0])) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(sorted(results), [200, 403])

    def test_tampered_license_does_not_consume_code(self):
        code = self.issue()
        original = self.lic
        self.lic = dict(original, max_tags=999)
        self.assertEqual(self.activate(code)[0], 403)
        self.lic = original
        self.assertEqual(self.activate(code)[0], 200)

    def test_real_client(self):
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), '..', 'userpy', 'client_app.py')
        spec = importlib.util.spec_from_file_location('test_client_app', path)
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        api = client.Api('http://127.0.0.1:%s' % self.server.server_port,
                         'alice', self.lic['client_token'])
        with patch.object(client.urllib.request, 'urlopen', side_effect=AssertionError('must not send')):
            self.assertFalse(api.activate(self.lic, '').get('ok'))
            self.assertFalse(api.status().get('ok'))
            self.assertFalse(api.submit(['test']).get('ok'))
            self.assertFalse(api.pull().get('ok'))
        self.assertTrue(api.activate(self.lic, self.issue()).get('ok'))
        self.assertTrue(api.status().get('ok'))
        self.assertTrue(api.submit(['test']).get('ok'))
        self.assertTrue(api.pull().get('ok'))
        self.hub.sessions.clear()
        self.assertFalse(api.status().get('ok'))


if __name__ == '__main__':
    unittest.main()
