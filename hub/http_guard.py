"""Bounded HTTP parsing shared by local services."""
import json
from http.server import ThreadingHTTPServer
import threading


def read_json(handler, limit=65536):
    if handler.headers.get('Transfer-Encoding'):
        raise ValueError('Transfer-Encoding not supported')
    values = handler.headers.get_all('Content-Length', [])
    if len(values) != 1:
        raise ValueError('one Content-Length required')
    n = int(values[0])
    if not 0 < n <= limit:
        raise ValueError('invalid body size')
    raw = handler.rfile.read(n)
    if len(raw) != n:
        raise ValueError('incomplete body')
    obj = json.loads(raw.decode('utf-8'))
    if not isinstance(obj, dict):
        raise ValueError('JSON object required')
    return obj


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
