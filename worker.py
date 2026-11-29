"""Run scheduled checks and serve health and calendar endpoints."""

import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
from threading import Event, Thread
import time

import bot


INTERVAL = 15 * 60
OFFSET = 7 * 60


class WorkerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.serve_resource()

    def do_HEAD(self):
        self.serve_resource()

    def serve_resource(self):
        if self.path == '/healthz':
            content_type, body = 'text/plain', b'ok\n'
        elif self.path == '/volyn-3-1.ics':
            try:
                snapshot = json.loads(bot.STATE.read_text()).get('calendar')
            except FileNotFoundError:
                snapshot = None
            if snapshot is None:
                self.send_error(503, 'Waiting for a verified schedule')
                return
            content_type, body = 'text/calendar; charset=utf-8', bot.calendar_feed(snapshot)
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        if self.command == 'GET':
            self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def check_with_lock(lock):
    # Both containers can be alive briefly during a Coolify rolling update.
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    try:
        if bot.check() == 0:
            print('Schedule check completed.')
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)


def main():
    required = ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
    missing = [name for name in required if not os.environ.get(name, '').strip()]
    if missing:
        raise SystemExit('Missing runtime variables: ' + ', '.join(missing))

    stop = Event()

    def request_stop(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    bot.STATE.parent.mkdir(exist_ok=True)
    with bot.STATE.with_suffix('.lock').open('a') as lock:
        with ThreadingHTTPServer(('0.0.0.0', 8080), WorkerHandler) as server:
            health = Thread(target=server.serve_forever, daemon=True)
            health.start()
            try:
                while not stop.is_set():
                    check_with_lock(lock)
                    stop.wait((OFFSET - time.time()) % INTERVAL)
            finally:
                server.shutdown()
                health.join()


if __name__ == '__main__':
    main()
