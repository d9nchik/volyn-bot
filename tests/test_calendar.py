from datetime import datetime
from http.client import HTTPResponse
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bot
from worker import WorkerHandler


class CalendarTests(unittest.TestCase):
    def test_calendar_tracks_verified_schedule_even_when_telegram_fails(self):
        now = datetime(2026, 11, 24, 7, 0, tzinfo=bot.TZ)
        schedule = {'date': '2026-11-24', 'spans': [[480, 660], [1350, 1440]], 'url': bot.SOURCE}
        with (
            TemporaryDirectory() as directory,
            patch.object(bot, 'STATE', Path(directory) / 'state.json'),
            patch.object(bot, 'schedules', return_value=[schedule]) as schedules,
            patch.object(bot, 'send', side_effect=RuntimeError('Telegram unavailable')),
            patch.object(bot, 'datetime', wraps=datetime) as clock,
            patch('bot.sys.stderr'),
        ):
            clock.now.return_value = now
            status, _, _ = self.request('GET', '/volyn-3-1.ics')
            self.assertEqual(status, 503)
            status, _, body = self.request('GET', '/healthz')
            self.assertEqual((status, body), (200, b'ok\n'))

            self.assertEqual(bot.check(), 1)
            original = self.get_calendar()
            self.assertEqual(original.count(b'BEGIN:VEVENT\r\n'), 2)
            self.assertIn(b'DTSTART:20261124T060000Z\r\n', original)
            self.assertIn(b'DTEND:20261124T220000Z\r\n', original)
            self.assertIn('SUMMARY:Відключення світла · 3.1\r\n'.encode(), original)
            for event in original.split(b'BEGIN:VEVENT\r\n')[1:]:
                event = event.split(b'END:VEVENT\r\n', 1)[0]
                self.assertEqual(event.count(b'BEGIN:VALARM\r\n'), 1)
                self.assertIn(
                    'BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT30M\r\n'
                    'DESCRIPTION:За 30 хвилин відключення світла\r\nEND:VALARM\r\n'.encode(),
                    event,
                )
            status, headers, body = self.request('HEAD', '/volyn-3-1.ics')
            self.assertEqual((status, headers['Content-Length'], body), (200, str(len(original)), b''))

            clock.now.return_value = now.replace(minute=15)
            bot.check()
            self.assertEqual(self.get_calendar(), original)
            schedule['spans'] = [[540, 690]]
            bot.check()
            changed = self.get_calendar()
            self.assertEqual(changed.count(b'BEGIN:VEVENT\r\n'), 1)
            self.assertIn(b'DTSTART:20261124T070000Z\r\n', changed)

            schedules.side_effect = ValueError('Unverified schedule')
            bot.check()
            self.assertEqual(self.get_calendar(), changed)

            schedules.side_effect = None
            schedule['spans'] = []
            bot.check()
            empty = self.get_calendar()
            self.assertNotIn(b'BEGIN:VEVENT', empty)
            self.assertTrue(empty.endswith(b'END:VCALENDAR\r\n'))

    @staticmethod
    def request(method, path):
        client, server = socket.socketpair()
        with client, server:
            client.sendall(f'{method} {path} HTTP/1.0\r\n\r\n'.encode())
            WorkerHandler(server, ('127.0.0.1', 0), None)
            server.shutdown(socket.SHUT_WR)
            with HTTPResponse(client, method=method) as response:
                response.begin()
                return response.status, response.headers, response.read()

    def get_calendar(self):
        status, headers, body = self.request('GET', '/volyn-3-1.ics')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'text/calendar; charset=utf-8')
        return body
