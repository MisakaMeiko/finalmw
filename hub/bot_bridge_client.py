"""Trusted-adapter client. Keep secret server-side, never distribute to end users."""
import argparse
import json
import os
import time
import urllib.request
from bot_gateway import request_signature


def call(base, secret, path, body):
    raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
    ts = int(time.time())
    req = urllib.request.Request(base.rstrip('/')+path, data=raw, headers={
        'Content-Type':'application/json', 'X-Bridge-Ts':str(ts),
        'X-Bridge-Sig':request_signature('POST',path,raw,ts,secret)})
    with urllib.request.urlopen(req,timeout=15) as r:
        return json.load(r)


def main():
    ap=argparse.ArgumentParser(description='localhost测试/可信Bot适配器客户端')
    ap.add_argument('action',choices=['pending','ack','say'])
    ap.add_argument('--uid',required=True)
    ap.add_argument('--channel',default='bridge')
    ap.add_argument('--url',default='http://127.0.0.1:18089')
    ap.add_argument('--secret-file',default=os.path.join(os.path.dirname(__file__),'testsql','bridge_secret.txt'))
    ap.add_argument('--id',type=int)
    ap.add_argument('--receipt')
    ap.add_argument('--failed',action='store_true')
    ap.add_argument('--text',default='/status')
    ap.add_argument('--msg-id',default=None)
    a=ap.parse_args()
    with open(a.secret_file,encoding='utf-8') as f: secret=f.read().strip()
    body={'channel':a.channel,'uid':a.uid}
    if a.action=='say':
        body.update(text=a.text,msg_id=a.msg_id or str(time.time_ns())); path='/bot/inbound'
    elif a.action=='ack':
        if not a.id or not a.receipt: ap.error('ack 需要 --id 和 --receipt')
        body.update(id=a.id,receipt=a.receipt,success=not a.failed);path='/bot/ack'
    else:path='/bot/pending'
    print(json.dumps(call(a.url,secret,path,body),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
