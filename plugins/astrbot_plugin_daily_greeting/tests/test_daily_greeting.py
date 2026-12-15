from datetime import datetime
from pathlib import Path
import random
import tempfile
import unittest
from zoneinfo import ZoneInfo

from styles import (
    GREETING_STYLES,
    GreetingConfig,
    GreetingState,
    build_greeting_prompt,
    clean_greeting_text,
    compute_next_run,
    load_state,
    pick_next_style,
    save_state,
    should_trigger_now,
)

CST = ZoneInfo("Asia/Shanghai")


class TestDailyGreeting(unittest.TestCase):
    def test_style_rotation_never_repeats_within_7_days_and_covers_all(self):
        rng = random.Random(42)
        history = []
        picked = []
        for day in range(len(GREETING_STYLES)):
            style = pick_next_style(history, rng=rng, avoid_recent=7)
            self.assertNotIn(style.style_id, picked[-7:])
            picked.append(style.style_id)
            history.append(
                {
                    "date": f"2026-12-{day + 1:02d}",
                    "style_id": style.style_id,
                    "style_label": style.label,
                    "text": style.fallback,
                }
            )
        # Over 14 days, all 14 unique styles must appear once each
        self.assertEqual(len(set(picked)), len(GREETING_STYLES))

    def test_prompt_contains_date_weekday_style_and_anti_repeat_history(self):
        now = datetime(2026, 12, 15, 8, 10, 12, tzinfo=CST)  # Tuesday
        style = GREETING_STYLES[2]
        history = [
            {
                "date": "2026-12-14",
                "style_id": "soft_nuzzle",
                "style_label": "软萌蹭醒",
                "text": "昨天发过的示例早安问候",
            }
        ]
        prompt = build_greeting_prompt(now, style, history)
        self.assertIn("2026年12月15日 星期二", prompt)
        self.assertIn("冬季", prompt)
        self.assertIn(style.label, prompt)
        self.assertIn("昨天发过的示例早安问候", prompt)
        self.assertIn("严禁重复", prompt)

    def test_schedule_trigger_misfire_and_idempotency(self):
        cfg = GreetingConfig(hour=8, minute=10, misfire_grace_minutes=5, jitter_max_seconds=45)
        state = GreetingState()

        # Before 08:10 -> False, next run is today 08:10 + jitter
        t_before = datetime(2026, 12, 15, 8, 9, 59, tzinfo=CST)
        self.assertFalse(should_trigger_now(t_before, cfg, state))
        nxt = compute_next_run(t_before, cfg, state, jitter_seconds=23)
        self.assertEqual(nxt, datetime(2026, 12, 15, 8, 10, 23, tzinfo=CST))

        # At 08:10:00 and 08:12:30 -> True (within 5m grace)
        self.assertTrue(should_trigger_now(datetime(2026, 12, 15, 8, 10, 0, tzinfo=CST), cfg, state))
        self.assertTrue(should_trigger_now(datetime(2026, 12, 15, 8, 12, 30, tzinfo=CST), cfg, state))

        # At 08:20:00 -> False (outside 5m grace), next run is tomorrow 08:10
        t_late = datetime(2026, 12, 15, 8, 20, 0, tzinfo=CST)
        self.assertFalse(should_trigger_now(t_late, cfg, state))
        nxt2 = compute_next_run(t_late, cfg, state, jitter_seconds=17)
        self.assertEqual(nxt2, datetime(2026, 12, 16, 8, 10, 17, tzinfo=CST))

        # After already sent today -> False, next run is tomorrow
        state.last_sent_date = "2026-12-15"
        self.assertFalse(should_trigger_now(datetime(2026, 12, 15, 8, 11, 0, tzinfo=CST), cfg, state))
        nxt3 = compute_next_run(datetime(2026, 12, 15, 8, 11, 0, tzinfo=CST), cfg, state, jitter_seconds=10)
        self.assertEqual(nxt3, datetime(2026, 12, 16, 8, 10, 10, tzinfo=CST))

    def test_clean_greeting_text_strips_quotes_fences_and_prefix(self):
        self.assertEqual(clean_greeting_text("```text\n早安问候： “早安呀铲屎官！”\n```"), "早安呀铲屎官！")
        self.assertEqual(clean_greeting_text('"早安，起来喝杯水吧"'), "早安，起来喝杯水吧")

    def test_state_atomic_persistence_and_trimming(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            st = GreetingState(
                last_sent_date="2026-12-15",
                last_attempt_date="2026-12-15",
                last_attempt_status="sent",
                history=[{"date": f"2026-12-{i:02d}", "style_id": "soft_nuzzle", "text": "hi"} for i in range(1, 40)],
            )
            save_state(st, p, max_entries=10)
            loaded = load_state(p)
            self.assertEqual(loaded.last_sent_date, "2026-12-15")
            self.assertEqual(len(loaded.history), 10)
            self.assertEqual(loaded.history[-1]["date"], "2026-12-39")


if __name__ == "__main__":
    unittest.main()
