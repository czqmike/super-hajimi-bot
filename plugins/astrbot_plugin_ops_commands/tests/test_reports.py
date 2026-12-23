from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
import unittest

try:
    from astrbot_plugin_ops_commands import reports
except ImportError:
    import reports


def _bucket(
    *,
    model: str,
    other: int = 0,
    cached: int = 0,
    output: int = 0,
    attempts: int = 1,
    status: str = "completed",
    unknown_usage: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        provider_model=model,
        other_tokens=other,
        cached_tokens=cached,
        output_tokens=output,
        attempts=attempts,
        status=status,
        unknown_usage=unknown_usage,
    )


class ReportsPricingTests(unittest.TestCase):
    def test_gemini_helium_and_neon_are_priced(self) -> None:
        totals = reports.UsageTotals()
        totals.add(
            _bucket(
                model="models/gemini-helium",
                other=1_000_000,
                cached=2_000_000,
                output=100_000,
                attempts=5,
            )
        )
        # 1.50 + 2 * 0.075 + 0.1 * 7.50 = 1.50 + 0.15 + 0.75 = 2.40
        self.assertEqual(totals.unpriced_requests, 0)
        self.assertEqual(totals.estimated_usd, Decimal("2.4000"))

        neon = reports.UsageTotals()
        neon.add(
            _bucket(
                model="gemini-4-neon",
                other=1_000_000,
                cached=1_000_000,
                output=100_000,
            )
        )
        # 3.00 + 0.15 + 1.50 = 4.65
        self.assertEqual(neon.unpriced_requests, 0)
        self.assertEqual(neon.estimated_usd, Decimal("4.6500"))

    def test_tts_and_image_and_floating_alias_pricing(self) -> None:
        tts = reports.UsageTotals()
        tts.add(_bucket(model="gemini-3.8-flash-tts", other=1_000_000, output=100_000))
        self.assertEqual(tts.unpriced_requests, 0)
        self.assertEqual(tts.estimated_usd, Decimal("1.4000"))

        img = reports.UsageTotals()
        img.add(_bucket(model="gemini-nano-banana-3", other=1000, output=2000))
        self.assertEqual(img.unpriced_requests, 0)
        self.assertGreater(img.estimated_usd_extra, Decimal(0))

        floating = reports.UsageTotals()
        floating.add(_bucket(model="gemini-flash-latest", other=10_000, output=1_000, attempts=2))
        self.assertEqual(floating.unpriced_requests, 2)
        self.assertEqual(floating.estimated_usd, Decimal(0))

    def test_render_usage_includes_helium_cost_and_tts_footnote(self) -> None:
        report = reports.UsageReport("2026-12-22")
        b = _bucket(model="gemini-helium", other=100_000, cached=100_000, output=10_000, attempts=3)
        report.requests.today.add(b)
        report.requests.seven_days.add(b)
        report.requests.month.add(b)
        mw = reports.UsageWindow()
        mw.today.add(b)
        mw.seven_days.add(b)
        mw.month.add(b)
        report.models[("google_gemini/gemini-helium", "gemini-helium")] = mw

        rendered = reports.render_usage(report)
        self.assertIn("gemini-helium", rendered)
        self.assertIn("≈$0.2325", rendered)
        self.assertIn("不含旁路 TTS 合成", rendered)


if __name__ == "__main__":
    unittest.main()
