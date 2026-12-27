"""Use synthetic monitoring data, temporary state and mocked mail delivery only."""
from contextlib import redirect_stdout
import datetime as dt
import io
import json
import tempfile
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch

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
        with self.assertRaises(ValueError):
            meter['alert_message']([])
        msg = meter['alert_message'](['08:59 < 09:05'])
        self.assertEqual(str(msg['Subject']), '【哈基米bot】机器人 Token 用量突增')
        self.assertIn('08:59 &lt; 09:05', msg.get_body('html').get_content())
        self.assertFalse(list(msg.iter_attachments()))

    def simulate(self, when, tokens, prior=None, fail=False, dry=False):
        meter = runpy.run_path(str(HOST / 'hajimi-meter-mail.py'))
        time = dt.datetime.fromisoformat(when).replace(tzinfo=meter['TZ'])
        # Model the real API and request aggregates, including the unfinished hour.
        hour = time.replace(minute=0, second=0)
        series = [[int((hour - dt.timedelta(hours=i)).timestamp() * 1000),
                   tokens if i == 0 else 0] for i in range(169)]
        row = [(time - dt.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M'),
               'other', 'completed', 1, tokens, 0, 0, 0]
        raw = dict(now=time.isoformat(), rows=[row],
                   api=dict(hourly=series, calls=1, tokens=tokens))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'run.json'
            if prior is not None:
                path.write_text(json.dumps(prior))
            send = Mock(side_effect=RuntimeError('refused') if fail else None)
            env = meter['main'].__globals__
            with patch.dict(env, W=Path(temp), emit=lambda: raw, send_alert=send), \
                    redirect_stdout(io.StringIO()) as out:
                mask = os.umask(0o077)
                try:
                    if fail:
                        with self.assertRaises(RuntimeError):
                            meter['main']('--run')
                    else:
                        meter['main']('--test' if dry else '--run')
                finally:
                    os.umask(mask)
            saved = json.loads(path.read_text()) if path.exists() else None
            if dry:
                self.assertFalse(json.loads(out.getvalue())['sent'])
                self.assertEqual(saved, prior)
            return saved, send

    def test_sunday_and_late_catchup_are_quiet(self):
        for when in ['2026-12-20T09:05', '2026-12-20T09:35', '2026-12-21T10:05']:
            for prior in [None, {'week': '2026-12-13'}]:
                state, send = self.simulate(when, 4999999, prior)
                send.assert_not_called()
                self.assertEqual(state['last']['mail'], 'none')
                self.assertEqual(state.get('week'), (prior or {}).get('week'))

    def test_sunday_spike_only_and_same_day_dedup(self):
        state, send = self.simulate('2026-12-20T09:05', 5000000, {'week': '2026-12-13'})
        send.assert_called_once()
        msg = send.call_args.args[0]
        self.assertEqual(state['last']['mail'], 'alert')
        self.assertIn('0 → 5,000,000', msg.get_body('plain').get_content())
        self.assertNotIn('周报', msg.get_body('html').get_content())
        self.assertFalse(list(msg.iter_attachments()))
        _, again = self.simulate('2026-12-20T09:35', 7500000, state)
        again.assert_not_called()
        _, tomorrow = self.simulate('2026-12-21T09:05', 5000000, state)
        tomorrow.assert_called_once()

    def test_dry_run_and_failed_send_never_acknowledge(self):
        prior = {'week': '2026-12-13', 'seen': {}}
        _, dry = self.simulate('2026-12-20T09:05', 5000000, prior, dry=True)
        dry.assert_not_called()
        state, send = self.simulate('2026-12-20T09:05', 5000000, prior, fail=True)
        send.assert_called_once()
        self.assertEqual(state, prior)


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
        self.assertFalse(signal(0, 4999999))
        self.assertFalse(signal(5000000, 7499999))
        self.assertFalse(signal(5000000, 8000000, lost=1))
        self.assertFalse(signal(5000000, 8000000, api={'error': 'timeout'}))
        self.assertFalse(signal(5000000, 8000000, api=dict(check, api_tokens=11)))
        self.assertEqual(len(signal(5000000, 7500000)), 1)
        self.assertEqual(len(signal(0, 5000000)), 1)
        self.assertFalse(signal(8000000, 7000000))


if __name__ == '__main__':
    unittest.main()
