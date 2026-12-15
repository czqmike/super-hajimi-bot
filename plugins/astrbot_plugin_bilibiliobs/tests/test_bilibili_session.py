import unittest
from datetime import datetime

from bilibili_session import (
    BEIJING, DEFAULT_END_TEMPLATE, end_fields, format_duration,
    remember_live, render_end, start_timestamp,
)

UID = '1000000000000001'

def stamp(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=BEIJING).timestamp()

START = stamp('2026-12-12 18:17')
END = stamp('2026-12-12 21:11')
INFO = {'uname': '示例主播', 'title': '【杂谈】今晚一起聊天打游戏', 'room_id': 123, 'live_time': START, 'live_status': 1}

class SessionTests(unittest.TestCase):
    def test_user_example_exact_output(self):
        session = remember_live(None, INFO, START + 30)
        fields = end_fields(UID, {'live_status': 2, 'title': '下播后新标题'}, {}, session, END)
        expected = (
            '⚪ 【下播提醒】示例主播 下播了\n'
            '下播时间：2026-12-12 21:11\n'
            '直播时长：2 小时 54 分钟\n'
            '开播时间：2026-12-12 18:17\n'
            '直播标题：【杂谈】今晚一起聊天打游戏\n'
            '> UID 1000000000000001 · 个人主页：https://space.bilibili.com/1000000000000001 · 2026-12-12 21:11'
        )
        self.assertEqual(render_end(DEFAULT_END_TEMPLATE, fields), expected)

    def test_midstream_monitor_uses_api_start_and_updates_title(self):
        session = remember_live(None, INFO, START + 3600)
        session = remember_live(session, {**INFO, 'title': '最后直播标题'}, END - 60)
        self.assertEqual(session['start_time'], START)
        self.assertEqual(end_fields(UID, {}, {}, session, END)['title'], '最后直播标题')

    def test_later_missing_api_start_keeps_known_start(self):
        session = remember_live(None, INFO, START + 60)
        saved = remember_live(session, {**INFO, 'live_time': 0}, START + 120)
        self.assertEqual(saved['start_time'], START)

    def test_unknown_start_is_labeled_as_minimum_observed_duration(self):
        session = remember_live(None, {**INFO, 'live_time': 0}, END - 600)
        session = remember_live(session, {**INFO, 'live_time': 0}, END - 60)
        fields = end_fields(UID, {}, {}, session, END)
        self.assertEqual(fields['duration'], '至少 10 分钟（自监测起）')
        self.assertIn('未知', fields['start_time'])

    def test_missing_prior_session_never_invents_a_duration(self):
        fields = end_fields(UID, INFO, {}, None, END)
        self.assertIn('未知', fields['duration'])
        self.assertIn('未知', fields['start_time'])

    def test_new_broadcast_timestamp_replaces_previous_broadcast(self):
        old = remember_live(None, INFO, END)
        new = remember_live(old, {**INFO, 'live_time': END}, END + 60)
        self.assertEqual(new['start_time'], END)
        self.assertEqual(end_fields(UID, {}, {}, new, END + 600)['duration'], '10 分钟')

    def test_invalid_and_future_timestamps_rejected(self):
        for value in (True, -1, 0, 10000, END + 60, 'nan', 'inf', 'bad', {}, []):
            self.assertIsNone(start_timestamp(value, END), repr(value))
        self.assertEqual(start_timestamp('2026-12-12 18:17:00', END), START)
        self.assertEqual(start_timestamp(str(int(START)), END), START)

    def test_bad_custom_template_falls_back_to_end_notice(self):
        fields = end_fields(UID, INFO, {}, remember_live(None, INFO, START), END)
        self.assertTrue(render_end('{unknown}', fields).startswith('⚪ 【下播提醒】'))
        self.assertEqual(render_end('{uname}|{title}|{room_id}|{cover}', fields), INFO['uname'] + '|' + INFO['title'] + '|123|')

    def test_duration_rounds_down_to_minutes_and_supports_long_streams(self):
        self.assertEqual(format_duration(59), '0 分钟')
        self.assertEqual(format_duration(25 * 3600 + 60), '25 小时 1 分钟')

if __name__ == '__main__':
    unittest.main()
