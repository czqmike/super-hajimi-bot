"""Exercise real AstrBot message chains and plugin state using local fake I/O."""
import asyncio
import copy
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    import astrbot.api.event
except ImportError:
    raise unittest.SkipTest('Run these integration checks inside the AstrBot container')

PACKAGE = 'bilibili_duration_candidate'
module = types.ModuleType(PACKAGE)
module.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[PACKAGE] = module
main = importlib.import_module(PACKAGE + '.main')
from bilibili_session import DEFAULT_END_TEMPLATE
from test_bilibili_session import UID, START, END, INFO

MONITOR = {'uname': INFO['uname'], 'room_id': 123, 'at_all': False}

def plugin(path):
    p = main.BiliLiveNoticePlugin.__new__(main.BiliLiveNoticePlugin)
    p.context = SimpleNamespace(send_message=AsyncMock())
    p.config = {'end_notify_template': DEFAULT_END_TEMPLATE}
    p.monitored_uids = {'group1': {UID: copy.deepcopy(MONITOR)}}
    p.live_status_cache = {}
    p.bilibili_live_sessions = {}
    p.youtube_monitors = {'group2': {'channel': {'name': 'retained'}}}
    p.youtube_status_cache = {}
    p.enable_notifications = p.enable_end_notifications = True
    p._save_lock = asyncio.Lock()
    p.config_file = str(path)
    p._admin_origin = ''
    p.login_manager = SimpleNamespace(set_admin_id=Mock())
    p.uid_error_counts = {}
    p.uid_skip_until = {}
    p._last_rate_limited = False
    p.check_interval = p.current_interval = 60
    return p

def text(chain):
    return '\n'.join(x.text for x in chain.chain if hasattr(x, 'text'))

class DurationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'state.json'
        self.p = plugin(self.path)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_restart_retains_start_and_last_live_title_then_sends_once(self):
        await self.p._process_bilibili_status(UID, INFO, 'group1', MONITOR, START + 60)
        await self.p._process_bilibili_status(UID, {**INFO, 'title': '最后直播标题'}, 'group1', MONITOR, END - 60)
        await self.p.save_config()
        loaded = plugin(self.path)
        await loaded.load_config()
        self.assertEqual(loaded.monitored_uids, self.p.monitored_uids)
        self.assertEqual(loaded.youtube_monitors, self.p.youtube_monitors)
        await loaded._process_bilibili_status(UID, {'live_status': 2, 'uname': INFO['uname'], 'title': '轮播标题'}, 'group1', MONITOR, END)
        args = loaded.context.send_message.await_args.args
        self.assertEqual(args[0], 'group1')
        output = text(args[1])
        for wanted in ('下播时间：2026-12-12 21:11', '直播时长：2 小时 54 分钟', '开播时间：2026-12-12 18:17', '直播标题：最后直播标题', 'https://space.bilibili.com/' + UID):
            self.assertIn(wanted, output)
        await loaded._process_bilibili_status(UID, {'live_status': 2}, 'group1', MONITOR, END + 60)
        self.assertEqual(loaded.context.send_message.await_count, 1)
        self.assertNotIn('group1', loaded.bilibili_live_sessions)

    async def test_two_groups_get_independent_end_notifications(self):
        for group in ('group1', 'group2'):
            await self.p._process_bilibili_status(UID, INFO, group, MONITOR, START)
        self.p.context.send_message.reset_mock()
        await self.p._process_bilibili_status(UID, {'live_status': 0}, 'group1', MONITOR, END)
        self.assertIn(UID, self.p.bilibili_live_sessions['group2'])
        await self.p._process_bilibili_status(UID, {'live_status': 0}, 'group2', MONITOR, END)
        self.assertEqual([c.args[0] for c in self.p.context.send_message.await_args_list], ['group1', 'group2'])

    async def test_disabled_end_notifications_still_finish_the_session(self):
        await self.p._process_bilibili_status(UID, INFO, 'group1', MONITOR, START)
        self.p.context.send_message.reset_mock()
        self.p.enable_end_notifications = False
        await self.p._process_bilibili_status(UID, {'live_status': 0}, 'group1', MONITOR, END)
        self.p.context.send_message.assert_not_awaited()
        self.assertFalse(self.p.bilibili_live_sessions)

    async def test_missing_live_status_does_not_end_or_change_session(self):
        await self.p._process_bilibili_status(UID, INFO, 'group1', MONITOR, START)
        before = copy.deepcopy(self.p.bilibili_live_sessions)
        self.p.context.send_message.reset_mock()
        changed = await self.p._process_bilibili_status(UID, {'uname': INFO['uname']}, 'group1', MONITOR, END)
        self.assertFalse(changed)
        self.assertEqual(self.p.bilibili_live_sessions, before)
        self.p.context.send_message.assert_not_awaited()

    async def test_failed_request_preserves_cached_live_session(self):
        await self.p._process_bilibili_status(UID, INFO, 'group1', MONITOR, START)
        before = copy.deepcopy(self.p.bilibili_live_sessions)
        self.p.context.send_message.reset_mock()
        self.p.get_live_status_batch = AsyncMock(return_value=None)
        class StopAfterPoll(BaseException):
            pass
        with patch.object(main.asyncio, 'sleep', AsyncMock(side_effect=StopAfterPoll)):
            with self.assertRaises(StopAfterPoll):
                await self.p.monitor_live_status()
        self.assertEqual(self.p.live_status_cache['group1'][UID], 1)
        self.assertEqual(self.p.bilibili_live_sessions, before)
        self.p.context.send_message.assert_not_awaited()

    async def test_batch_api_dict_and_list_both_keep_live_time(self):
        row = {**INFO, 'uid': int(UID)}
        for data in ({UID: row}, [row]):
            class Response:
                status = 200
                async def __aenter__(self): return self
                async def __aexit__(self, *args): pass
                async def json(self): return {'code': 0, 'data': data}
            self.p.ensure_session = AsyncMock()
            self.p.session = SimpleNamespace(post=Mock(return_value=Response()))
            result = await self.p.get_live_status_batch([UID])
            self.assertEqual(result[UID]['live_time'], START)

    async def test_end_message_preserves_at_all_and_cover(self):
        info = {**INFO, 'cover': 'https://example.com/cover.jpg'}
        await self.p._process_bilibili_status(UID, info, 'group1', MONITOR, START)
        self.p.context.send_message.reset_mock()
        await self.p._process_bilibili_status(UID, {'live_status': 0}, 'group1', {**MONITOR, 'at_all': True}, END)
        chain = self.p.context.send_message.await_args.args[1].chain
        self.assertEqual([type(x).__name__ for x in chain], ['AtAll', 'Plain', 'Image'])

    async def test_upgrade_from_old_state_has_no_fake_start(self):
        data = {'monitored_uids': self.p.monitored_uids, 'live_status_cache': {'group1': {UID: 1}}, 'enable_notifications': True, 'enable_end_notifications': True}
        self.path.write_text(json.dumps(data))
        await self.p.load_config()
        self.assertEqual(json.loads(self.path.read_text())['bilibili_live_sessions'], {})
        await self.p._process_bilibili_status(UID, {'live_status': 0}, 'group1', MONITOR, END)
        self.assertIn('直播时长：未知', text(self.p.context.send_message.await_args.args[1]))

    async def test_remove_clears_only_current_groups_session(self):
        await self.p._process_bilibili_status(UID, INFO, 'group1', MONITOR, START)
        await self.p._process_bilibili_status(UID, INFO, 'group2', MONITOR, START)
        event = SimpleNamespace(message_str='/移除监控 ' + UID, unified_msg_origin='group1', plain_result=lambda x: x)
        replies = [x async for x in self.p.remove_monitor(event)]
        self.assertIn('已移除', replies[0])
        self.assertNotIn('group1', self.p.bilibili_live_sessions)
        self.assertIn(UID, self.p.bilibili_live_sessions['group2'])

if __name__ == '__main__':
    unittest.main()
