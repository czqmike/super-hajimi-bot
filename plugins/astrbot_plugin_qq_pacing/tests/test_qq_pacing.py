import asyncio
import unittest

from pacing import (
    PacingConfig,
    QQPacingController,
    install_aiocqhttp_hook,
    uninstall_aiocqhttp_hook,
)


class FakeEventCls:
    calls = []

    @classmethod
    async def send_message(cls, bot, message_chain, event=None, is_group=False, session_id=None):
        cls.calls.append((bot, message_chain, event, is_group, session_id))
        return "sent"


class TestQQPacing(unittest.TestCase):
    def test_fast_reply_gets_paced_within_range(self):
        slept = []
        now_wall = [1000.05]
        now_mono = [50.0]

        async def fake_sleep(d):
            slept.append(round(d, 4))
            now_wall[0] += d
            now_mono[0] += d

        ctrl = QQPacingController(
            PacingConfig(min_reply_delay_sec=0.5, max_reply_delay_sec=2.0),
            uniform_fn=lambda a, b: 1.25,
            wall_clock_fn=lambda: now_wall[0],
            mono_clock_fn=lambda: now_mono[0],
            sleep_fn=fake_sleep,
        )
        total = asyncio.run(ctrl.pace(event={"time": 1000}))
        self.assertAlmostEqual(total, 1.2, places=3)
        self.assertEqual(slept, [1.2])

    def test_slow_llm_reply_adds_no_extra_reply_wait(self):
        slept = []
        ctrl = QQPacingController(
            PacingConfig(min_reply_delay_sec=0.5, max_reply_delay_sec=2.0),
            uniform_fn=lambda a, b: 1.5,
            wall_clock_fn=lambda: 1008.0,
            mono_clock_fn=lambda: 100.0,
            sleep_fn=lambda d: slept.append(d) or asyncio.sleep(0),
        )
        total = asyncio.run(ctrl.pace(event={"time": 1000}))
        self.assertEqual(total, 0.0)
        self.assertEqual(slept, [])

    def test_consecutive_sends_are_spaced(self):
        slept = []
        now_mono = [200.0]

        async def fake_sleep(d):
            slept.append(round(d, 4))
            now_mono[0] += d

        ctrl = QQPacingController(
            PacingConfig(min_send_gap_sec=0.8, max_send_gap_sec=2.0),
            uniform_fn=lambda a, b: 1.4,
            wall_clock_fn=lambda: 2000.0,
            mono_clock_fn=lambda: now_mono[0],
            sleep_fn=fake_sleep,
        )

        async def run():
            await ctrl.pace(event=None)  # First send, no gap wait
            now_mono[0] += 0.2  # 0.2s later, second send arrives
            await ctrl.pace(event=None)

        asyncio.run(run())
        self.assertEqual(slept, [1.2])

    def test_disabled_sleeps_zero(self):
        slept = []
        ctrl = QQPacingController(
            PacingConfig(enabled=False),
            sleep_fn=lambda d: slept.append(d) or asyncio.sleep(0),
        )
        total = asyncio.run(ctrl.pace(event={"time": 9999999999}))
        self.assertEqual(total, 0.0)
        self.assertEqual(slept, [])

    def test_hook_install_idempotent_and_clean_uninstall(self):
        FakeEventCls.calls.clear()
        orig = FakeEventCls.__dict__["send_message"]
        slept = []

        async def fake_sleep(d):
            slept.append(round(d, 4))

        ctrl = QQPacingController(
            PacingConfig(min_reply_delay_sec=0.5, max_reply_delay_sec=2.0),
            uniform_fn=lambda a, b: 0.75,
            wall_clock_fn=lambda: 1000.0,
            mono_clock_fn=lambda: 10.0,
            sleep_fn=fake_sleep,
        )
        install_aiocqhttp_hook(FakeEventCls, ctrl)
        install_aiocqhttp_hook(FakeEventCls, ctrl)  # idempotent
        res = asyncio.run(
            FakeEventCls.send_message(
                bot="b", message_chain="m", event={"time": 1000}, is_group=True, session_id="123"
            )
        )
        self.assertEqual(res, "sent")
        self.assertEqual(slept, [0.75])
        self.assertEqual(len(FakeEventCls.calls), 1)

        uninstall_aiocqhttp_hook(FakeEventCls)
        self.assertIs(FakeEventCls.__dict__["send_message"], orig)


if __name__ == "__main__":
    unittest.main()
