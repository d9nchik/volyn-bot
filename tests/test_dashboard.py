from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import bot
import history
from worker import WorkerHandler

FIXTURE = Path(__file__).parent / 'fixtures/2026-11-24.png'


class DashboardTests(unittest.TestCase):
    def test_parse_all_queues_matches_parse_png(self):
        data = FIXTURE.read_bytes()
        parsed = bot.parse_all_queues(data)
        self.assertEqual(len(parsed), 12)
        self.assertEqual(parsed['3.1'], [[480, 660]])
        self.assertEqual(parsed['1.2'], [[1350, 1440]])
        self.assertEqual(parsed['4.1'], [[840, 930]])
        self.assertEqual(parsed['6.2'], [[1140, 1350]])

    def test_sync_history_caches_and_updates_revisions(self):
        fixture_bytes = FIXTURE.read_bytes()
        now = datetime(2026, 11, 25, 10, 0, tzinfo=bot.TZ)
        page1 = [
            {
                'id': 102,
                'dateGraph': '2026-11-24T00:00:00+00:00',
                'imageUrl': {'contentUrl': '/media/2026/11/rev2.png', 'uploadTimestamp': '2026-11-24T12:00:00+00:00'},
            },
            {
                'id': 101,
                'dateGraph': '2026-11-24T00:00:00+00:00',
                'imageUrl': {'contentUrl': '/media/2026/11/rev1.png', 'uploadTimestamp': '2026-11-24T08:00:00+00:00'},
            },
        ]

        with (
            TemporaryDirectory() as directory,
            patch.object(bot, 'STATE', Path(directory) / 'state.json'),
            patch.object(bot, 'api', side_effect=[page1, [], page1, []]),
            patch.object(bot, 'get', return_value=fixture_bytes) as fetch_png,
        ):
            first = history.sync_history(now=now, max_pages=2)
            self.assertEqual(first['downloaded'], 1)
            self.assertEqual(first['total_days'], 1)
            self.assertEqual(fetch_png.call_count, 1)

            store = history.load_history()
            self.assertEqual(store['days']['2026-11-24']['record_id'], 102)
            self.assertEqual(store['days']['2026-11-24']['revisions'], 2)
            self.assertEqual(store['days']['2026-11-24']['queues']['3.1'], [[480, 660]])

            # Second sync with same record_id does not re-download PNG.
            second = history.sync_history(now=now, max_pages=2)
            self.assertEqual(second['downloaded'], 0)
            self.assertEqual(fetch_png.call_count, 1)

    def test_midnight_crossing_outage_merged_for_duration_and_gaps(self):
        records = [
            {'date': '2026-11-24', 'spans': [[1350, 1440]]},  # 22:30-24:00 (1.5h)
            {'date': '2026-11-25', 'spans': [[0, 90], [900, 1020]]},  # 00:00-01:30 (+1.5h=3h), then 15:00-17:00
        ]
        events = history._extract_outage_events(records)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]['duration_hours'], 3.0)
        self.assertEqual(events[1]['duration_hours'], 2.0)
        gap_hours = (events[1]['start_dt'] - events[0]['end_dt']).total_seconds() / 3600.0
        self.assertEqual(gap_hours, 13.5)

    def test_empty_history_returns_valid_payload(self):
        now = datetime(2026, 12, 6, 10, 15, tzinfo=bot.TZ)
        with (
            TemporaryDirectory() as directory,
            patch.object(bot, 'STATE', Path(directory) / 'state.json'),
        ):
            payload = history.build_dashboard_payload(queue='3.1', range_days=30, now=now)
            self.assertEqual(payload['live']['status'], 'unknown')
            self.assertEqual(payload['summary']['total_hours'], 0.0)
            self.assertEqual(payload['summary']['uptime_pct'], 100.0)
            self.assertEqual(len(payload['forecast']['days']), 7)
            self.assertEqual(len(payload['hourly_profile']['slots']), 48)
            self.assertEqual(len(payload['queue_comparison']), 12)

    def test_dashboard_analytics_forecast_and_http_endpoints(self):
        now = datetime(2026, 12, 6, 10, 15, tzinfo=bot.TZ)
        days_store = {}
        # Populate 14 days of synthetic outage history + today (with active outage at 10:15) + tomorrow official.
        for offset in range(14, 0, -1):
            d = (now.date() - timedelta(days=offset)).isoformat()
            q31 = [[540, 660]] if offset % 2 == 0 else [[900, 1080]]
            queues = {q: [[600, 720]] for q in bot.QUEUES}
            queues['3.1'] = q31
            days_store[d] = {
                'record_id': 500 - offset,
                'published_at': f'{d}T06:00:00Z',
                'revisions': 4,
                'url': f'{bot.BASE}/media/{d}.png',
                'queues': queues,
            }
        # Today: 09:30-11:30 outage (active right now at 10:15!)
        today_str = now.date().isoformat()
        tomorrow_str = (now.date() + timedelta(days=1)).isoformat()
        days_store[today_str] = {
            'record_id': 600,
            'published_at': f'{today_str}T06:00:00Z',
            'revisions': 2,
            'url': f'{bot.BASE}/media/{today_str}.png',
            'queues': {q: ([[570, 690]] if q == '3.1' else [[480, 600]]) for q in bot.QUEUES},
        }
        days_store[tomorrow_str] = {
            'record_id': 601,
            'published_at': f'{today_str}T18:00:00Z',
            'revisions': 1,
            'url': f'{bot.BASE}/media/{tomorrow_str}.png',
            'queues': {q: ([[780, 900]] if q == '3.1' else []) for q in bot.QUEUES},
        }

        with (
            TemporaryDirectory() as directory,
            patch.object(bot, 'STATE', Path(directory) / 'state.json'),
            patch.object(history, '_LAST_MANUAL_SYNC', None),
            patch.object(history.time, 'monotonic', return_value=12.0),
        ):
            history.save_history({'version': 1, 'synced_at': '2026-12-06T08:00:00Z', 'days': days_store})

            payload = history.build_dashboard_payload(queue='3.1', range_days=14, now=now)
            self.assertEqual(payload['live']['status'], 'off')
            self.assertEqual(payload['live']['current_span']['remaining_minutes'], 75)
            self.assertEqual(payload['summary']['window_days'], 14)
            self.assertGreater(payload['summary']['total_hours'], 0)
            self.assertIsNotNone(payload['summary']['median_gap_hours'])
            self.assertEqual(len(payload['hourly_profile']['slots']), 48)
            self.assertEqual(len(payload['queue_comparison']), 12)

            fc_days = payload['forecast']['days']
            self.assertEqual(len(fc_days), 7)
            self.assertEqual(fc_days[0]['source'], 'official')
            self.assertEqual(fc_days[0]['expected_hours'], 2.0)
            for fc in fc_days[1:]:
                self.assertEqual(fc['source'], 'forecast')
                self.assertLessEqual(fc['low_hours'], fc['expected_hours'])
                self.assertLessEqual(fc['expected_hours'], fc['high_hours'])
                self.assertTrue(0.0 <= fc['outage_probability'] <= 1.0)
                self.assertEqual(len(fc['slot_probabilities']), 48)

            # Test HTTP endpoints via WorkerHandler
            status, headers, body = self.request('GET', '/')
            self.assertEqual(status, 200)
            self.assertIn('text/html', headers['Content-Type'])
            self.assertIn(b'VolynBot', body)

            status, headers, body = self.request('GET', '/favicon.svg')
            self.assertEqual(status, 200)
            self.assertIn('image/svg+xml', headers['Content-Type'])

            status, headers, body = self.request('GET', '/api/dashboard?queue=3.1&days=14')
            self.assertEqual(status, 200)
            self.assertIn('application/json', headers['Content-Type'])
            parsed = json.loads(body)
            self.assertEqual(parsed['meta']['queue'], '3.1')
            self.assertEqual(len(parsed['forecast']['days']), 7)

            status, _, _ = self.request('GET', '/api/dashboard?queue=9.9')
            self.assertEqual(status, 400)

            status, _, _ = self.request('GET', '/api/dashboard?days=999')
            self.assertEqual(status, 400)

            with patch.object(history, 'sync_history', return_value={'downloaded': 0, 'total_days': 16, 'synced_at': '2026-12-06T08:15:00Z'}):
                status, _, body = self.request('POST', '/api/sync')
                self.assertEqual(status, 200)
                self.assertFalse(json.loads(body)['rate_limited'])
                # Immediate second POST should be rate-limited.
                status2, _, body2 = self.request('POST', '/api/sync')
                self.assertEqual(status2, 200)
                self.assertTrue(json.loads(body2)['rate_limited'])

    @staticmethod
    def request(method, path):
        with ThreadingHTTPServer(('127.0.0.1', 0), WorkerHandler) as server:
            port = server.server_address[1]
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    conn.request(method, path)
                    response = conn.getresponse()
                    return response.status, response.headers, response.read()
                finally:
                    conn.close()
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    unittest.main()
