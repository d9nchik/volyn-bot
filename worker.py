"""Run scheduled checks and serve health, calendar, and analytics dashboard endpoints."""

import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event, Thread
import time
from urllib.parse import parse_qs, urlsplit

import bot
import history


INTERVAL = 15 * 60
OFFSET = 7 * 60
DASHBOARD_FILE = Path(__file__).with_name('dashboard.html')
FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<rect width="64" height="64" rx="16" fill="#0b1220"/>'
    b'<circle cx="32" cy="27" r="17" fill="#f59e0b" fill-opacity="0.16"/>'
    b'<path d="M32 10a15 15 0 0 0-9.6 26.5c1.8 1.5 2.8 3.6 3.1 5.9h13c.3-2.3 1.3-4.4 3.1-5.9A15 15 0 0 0 32 10Z"'
    b' fill="#162238" stroke="#38bdf8" stroke-width="2.5"/>'
    b'<path d="M34 15 24 29h8l-2 11 10-14h-8l2-11Z" fill="#fbbf24"/>'
    b'<rect x="25" y="45" width="14" height="4" rx="2" fill="#94a3b8"/>'
    b'<rect x="27" y="51" width="10" height="3.5" rx="1.75" fill="#64748b"/>'
    b'</svg>'
)


def _parse_range_days(raw_value):
    if not raw_value:
        return history.DEFAULT_RANGE_DAYS
    lowered = raw_value.strip().lower()
    if lowered == 'all':
        return None
    try:
        days = int(lowered)
    except ValueError as exc:
        raise ValueError('Invalid days parameter') from exc
    if not 7 <= days <= 365:
        raise ValueError('Days must be between 7 and 365')
    return days


class WorkerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.serve_resource()

    def do_HEAD(self):
        self.serve_resource()

    def do_POST(self):
        parsed = urlsplit(self.path)
        if parsed.path != '/api/sync':
            self.send_error(404)
            return
        try:
            result = history.sync_history_rate_limited(min_interval_seconds=60)
        except Exception:
            self._send_json(502, {'error': 'Failed to sync archive from Volyn API'})
            return
        self._send_json(200, result)

    def _send_bytes(self, status, content_type, body):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self._send_bytes(status, 'application/json; charset=utf-8', body)

    def serve_resource(self):
        parsed = urlsplit(self.path)
        route = parsed.path

        if route == '/healthz':
            self._send_bytes(200, 'text/plain', b'ok\n')
            return

        if route == '/favicon.svg':
            self._send_bytes(200, 'image/svg+xml', FAVICON_SVG)
            return

        if route == '/volyn-3-1.ics':
            try:
                snapshot = json.loads(bot.STATE.read_text()).get('calendar')
            except FileNotFoundError:
                snapshot = None
            if snapshot is None:
                self.send_error(503, 'Waiting for a verified schedule')
                return
            self._send_bytes(200, 'text/calendar; charset=utf-8', bot.calendar_feed(snapshot))
            return

        if route in ('/', '/dashboard'):
            try:
                body = DASHBOARD_FILE.read_bytes()
            except FileNotFoundError:
                self.send_error(503, 'Dashboard asset missing')
                return
            self._send_bytes(200, 'text/html; charset=utf-8', body)
            return

        if route == '/api/dashboard':
            params = parse_qs(parsed.query)
            queue = (params.get('queue') or [history.DEFAULT_QUEUE])[0].strip()
            days_raw = (params.get('days') or [''])[0]
            try:
                range_days = _parse_range_days(days_raw)
                payload = history.build_dashboard_payload(queue=queue, range_days=range_days)
            except ValueError as exc:
                self._send_json(400, {'error': str(exc)})
                return
            self._send_json(200, payload)
            return

        self.send_error(404)

    def log_message(self, format, *args):
        pass


def sync_history_safe():
    try:
        result = history.sync_history()
        if result.get('downloaded'):
            print(f"History synced: +{result['downloaded']} days ({result['total_days']} total).")
    except Exception:
        print('History archive sync failed; serving cached history.', file=sys.stderr)


def check_with_lock(lock):
    # Both containers can be alive briefly during a Coolify rolling update.
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    try:
        if bot.check() == 0:
            print('Schedule check completed.')
        sync_history_safe()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)


def main():
    parser = argparse.ArgumentParser(description='VolynBot worker and analytics dashboard server.')
    parser.add_argument(
        '--dashboard-only',
        action='store_true',
        help='Serve the dashboard locally without Telegram credentials or notifications.',
    )
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--no-sync', action='store_true', help='Skip initial archive sync in dashboard-only mode.')
    args = parser.parse_args()

    if not args.dashboard_only:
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

    if args.dashboard_only:
        host = '127.0.0.1' if args.host == '0.0.0.0' else args.host
        if not args.no_sync:
            Thread(target=sync_history_safe, daemon=True).start()
        with ThreadingHTTPServer((host, args.port), WorkerHandler) as server:
            print(f'VolynBot dashboard running at http://{host}:{args.port}/')
            web = Thread(target=server.serve_forever, daemon=True)
            web.start()
            try:
                while not stop.is_set():
                    stop.wait(1)
            finally:
                server.shutdown()
                web.join()
        return

    with bot.STATE.with_suffix('.lock').open('a') as lock:
        with ThreadingHTTPServer((args.host, args.port), WorkerHandler) as server:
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
