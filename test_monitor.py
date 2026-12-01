import tempfile
import unittest
from pathlib import Path

from alert_engine import AlertEngine
from config import Settings
from sources import CoinPriceSnapshot


class AlertEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "state.json"
        self.settings = Settings(
            warn_threshold_pct=0.5,
            critical_threshold_pct=1.0,
            recovery_threshold_pct=0.35,
            confirmation_checks=2,
            alert_cooldown_minutes=60,
            min_sources_required=2,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_single_rogue_source_never_triggers_alert(self) -> None:
        engine = AlertEngine(self.state_path)
        # Only 2 sources available, 1 says $0.9800 (-2.0%), 1 says $1.0000 (0%) -> median is $0.9900 (-1.0%)
        # Must NOT trigger because only 1 source breached threshold!
        snap = CoinPriceSnapshot(
            symbol="FDUSD",
            name="First Digital USD",
            peg_usd=1.0,
            median_price=0.9900,
            deviation_pct=-1.0,
            sources={"DefiLlama": 0.9800, "Binance": 1.0000},
            spread_pct=2.0,
        )
        self.assertEqual(engine.evaluate([snap], self.settings, now=1000.0), [])
        self.assertEqual(engine.evaluate([snap], self.settings, now=1060.0), [])
        self.assertEqual(engine.coins["FDUSD"].level, "NORMAL")

    def test_escalation_hysteresis_and_recovery(self) -> None:
        engine = AlertEngine(self.state_path)
        warn_snap = CoinPriceSnapshot(
            symbol="USDC",
            name="USD Coin",
            peg_usd=1.0,
            median_price=0.9940,
            deviation_pct=-0.60,
            sources={"DefiLlama": 0.9940, "Kraken": 0.9939, "Binance": 0.9941},
            spread_pct=0.02,
        )
        # Check 1 -> pending
        self.assertEqual(engine.evaluate([warn_snap], self.settings, now=1000.0), [])
        # Check 2 -> triggers WARN escalation
        alerts = engine.evaluate([warn_snap], self.settings, now=1060.0)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].event_type, "ESCALATION")
        self.assertEqual(alerts[0].level, "WARN")

        # Inside hysteresis deadband (-0.42%) -> must NOT recover yet (prevents flip-flop)
        hysteresis_snap = CoinPriceSnapshot(
            symbol="USDC",
            name="USD Coin",
            peg_usd=1.0,
            median_price=0.9958,
            deviation_pct=-0.42,
            sources={"DefiLlama": 0.9958, "Kraken": 0.9958},
            spread_pct=0.0,
        )
        self.assertEqual(engine.evaluate([hysteresis_snap], self.settings, now=1120.0), [])
        self.assertEqual(engine.evaluate([hysteresis_snap], self.settings, now=1180.0), [])
        self.assertEqual(engine.coins["USDC"].level, "WARN")

        # True recovery (-0.10%) for 2 consecutive checks -> fires RECOVERY
        ok_snap = CoinPriceSnapshot(
            symbol="USDC",
            name="USD Coin",
            peg_usd=1.0,
            median_price=0.9990,
            deviation_pct=-0.10,
            sources={"DefiLlama": 0.9990, "Kraken": 0.9990},
            spread_pct=0.0,
        )
        self.assertEqual(engine.evaluate([ok_snap], self.settings, now=1240.0), [])
        rec = engine.evaluate([ok_snap], self.settings, now=1300.0)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0].event_type, "RECOVERY")
        self.assertEqual(rec[0].prev_level, "WARN")
        self.assertAlmostEqual(rec[0].duration_minutes or 0.0, 4.0, places=1)


if __name__ == "__main__":
    unittest.main()
