"""Exercise message builders only. No state, production settings, login logs or SMTP."""
import datetime as dt
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[1] / 'systemd'


class MailTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            'MONITOR_SMTP_HOST': 'smtp.example.org', 'AUDIT_SENDER': 'bot@example.org',
            'AUDIT_TO': 'ops@example.org', 'METER_HOST': os.uname().nodename,
            'METER_FROM_HASH': 'unused', 'METER_TO_HASH': 'unused',
        })
        env.start()
        self.addCleanup(env.stop)

    def test_audit(self):
        audit = runpy.run_path(str(HOST / 'hajimi-root-audit.py'))
        msg = audit['digest']([])
        self.assertTrue(str(msg['Subject']).startswith('【哈基米bot】登录告警'))

    def test_usage(self):
        meter = runpy.run_path(str(HOST / 'hajimi-meter-mail.py'))
        when = dt.datetime(2025, 2, 9, 10, tzinfo=meter['TZ'])
        snapshot = dict(rows=[], now=when.isoformat(), check={'error': 'unavailable'})
        days = meter['reconcile'](snapshot, {}, {}, meter['window'](when))
        for weekly, notes in [(True, []), (False, ['Token'])]:
            msg = meter['letter'](snapshot, days, notes, weekly)
            self.assertTrue(str(msg['Subject']).startswith('【哈基米bot】'))
            self.assertIsNotNone(msg.get_body('html'))


    def test_token_growth_gate(self):
        meter = runpy.run_path(str(HOST / 'hajimi-meter-mail.py'))
        when = dt.datetime(2025, 2, 9, 10, 5, tzinfo=meter['TZ'])
        check = dict(db_tokens=10, api_tokens=10, db_calls=2, api_calls=2)
        def signal(before, after, lost=0, api=None):
            rows = [
                ['2025-02-09 08:20', 'grok-4.7', 'completed', 1, before, 0, 0, lost],
                ['2025-02-09 10:01', 'other', 'error', 120, after, 0, 0, 0],
            ]
            return meter['token_spikes'](dict(rows=rows, check=api or check, now=when.isoformat()), None)
        self.assertFalse(signal(0, 999999))
        self.assertFalse(signal(1000000, 1499999))
        self.assertFalse(signal(1000000, 2000000, lost=1))
        self.assertFalse(signal(1000000, 2000000, api={'error': 'timeout'}))
        self.assertFalse(signal(1000000, 2000000, api=dict(check, api_tokens=11)))
        self.assertEqual(len(signal(1000000, 1500000)), 1)
        self.assertEqual(len(signal(0, 1000000)), 1)
        self.assertFalse(signal(3000000, 2500000))


if __name__ == '__main__':
    unittest.main()
