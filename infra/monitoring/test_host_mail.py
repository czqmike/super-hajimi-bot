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


if __name__ == '__main__':
    unittest.main()
