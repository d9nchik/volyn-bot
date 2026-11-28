"""Run scheduled checks and serve an internal container health endpoint."""

import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import signal
from threading import Event, Thread
import time

import bot


INTERVAL = 15 * 60
OFFSET = 7 * 60


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/healthz':
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', '3')
        self.end_headers()
        self.wfile.write(b'ok\n')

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
        with ThreadingHTTPServer(('0.0.0.0', 8080), HealthHandler) as server:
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
