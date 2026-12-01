from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from config import DATA_DIR, Settings
from sources import CoinPriceSnapshot

logger = logging.getLogger("stablecoin_monitor.alert_engine")

LEVEL_RANK = {"NORMAL": 0, "WARN": 1, "CRITICAL": 2}


@dataclass
class CoinAlertState:
    level: str = "NORMAL"
    pending_level: str = "NORMAL"
    pending_count: int = 0
    depeg_started_ts: float = 0.0
    last_alert_ts: float = 0.0
    last_alert_dev_pct: float = 0.0


@dataclass
class TriggeredAlert:
    snapshot: CoinPriceSnapshot
    event_type: str  # "ESCALATION" | "REMINDER" | "RECOVERY"
    level: str
    prev_level: str
    duration_minutes: float | None = None


class AlertEngine:
    def __init__(self, state_file: Path | None = None) -> None:
        self.state_file = state_file or (DATA_DIR / "state.json")
        self.coins: dict[str, CoinAlertState] = {}
        self.last_tg_fingerprint: str = ""
        self.load()

    def load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.last_tg_fingerprint = raw.get("last_tg_fingerprint", "")
            for sym, cdata in raw.get("coins", {}).items():
                self.coins[sym] = CoinAlertState(**cdata)
        except Exception as exc:
            logger.warning("Failed to load state file %s: %s", self.state_file, exc)

    def save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": time.time(),
            "last_tg_fingerprint": self.last_tg_fingerprint,
            "coins": {sym: asdict(st) for sym, st in self.coins.items()},
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.state_file)

    def _classify_raw_level(self, snap: CoinPriceSnapshot, settings: Settings) -> str | None:
        if snap.median_price is None or snap.deviation_pct is None:
            return None
        if snap.source_count < settings.min_sources_required:
            return None

        # Multi-source corroboration: count how many individual sources breach warn/critical
        src_abs_devs = [
            abs(((price - snap.peg_usd) / snap.peg_usd) * 100.0)
            for price in snap.sources.values()
        ]
        crit_corroborated = sum(1 for d in src_abs_devs if d >= settings.critical_threshold_pct) >= settings.min_sources_required
        warn_corroborated = sum(1 for d in src_abs_devs if d >= settings.warn_threshold_pct) >= settings.min_sources_required

        abs_med_dev = abs(snap.deviation_pct)
        if abs_med_dev >= settings.critical_threshold_pct and crit_corroborated:
            return "CRITICAL"
        if abs_med_dev >= settings.warn_threshold_pct and warn_corroborated:
            return "WARN"
        return "NORMAL"

    def evaluate(
        self,
        snapshots: list[CoinPriceSnapshot],
        settings: Settings,
        now: float | None = None,
    ) -> list[TriggeredAlert]:
        now = now if now is not None else time.time()
        alerts: list[TriggeredAlert] = []

        for snap in snapshots:
            st = self.coins.setdefault(snap.symbol, CoinAlertState())
            raw_level = self._classify_raw_level(snap, settings)
            if raw_level is None or snap.deviation_pct is None:
                continue

            abs_dev = abs(snap.deviation_pct)

            # Case 1: Escalation (NORMAL -> WARN/CRITICAL, or WARN -> CRITICAL)
            if LEVEL_RANK[raw_level] > LEVEL_RANK[st.level]:
                if st.pending_level == raw_level:
                    st.pending_count += 1
                else:
                    st.pending_level = raw_level
                    st.pending_count = 1

                if st.pending_count >= settings.confirmation_checks:
                    prev_level = st.level
                    if prev_level == "NORMAL":
                        st.depeg_started_ts = now
                    st.level = raw_level
                    st.pending_count = 0
                    st.last_alert_ts = now
                    st.last_alert_dev_pct = abs_dev
                    alerts.append(
                        TriggeredAlert(
                            snapshot=snap,
                            event_type="ESCALATION",
                            level=raw_level,
                            prev_level=prev_level,
                        )
                    )
                continue

            # Case 2: Recovery (WARN/CRITICAL -> NORMAL only when within hysteresis band)
            if st.level in ("WARN", "CRITICAL") and raw_level == "NORMAL":
                if abs_dev <= settings.recovery_threshold_pct:
                    if st.pending_level == "NORMAL":
                        st.pending_count += 1
                    else:
                        st.pending_level = "NORMAL"
                        st.pending_count = 1

                    if st.pending_count >= settings.confirmation_checks:
                        prev_level = st.level
                        duration_min = max(1.0, (now - st.depeg_started_ts) / 60.0) if st.depeg_started_ts else None
                        st.level = "NORMAL"
                        st.pending_count = 0
                        st.depeg_started_ts = 0.0
                        st.last_alert_ts = now
                        st.last_alert_dev_pct = abs_dev
                        alerts.append(
                            TriggeredAlert(
                                snapshot=snap,
                                event_type="RECOVERY",
                                level="NORMAL",
                                prev_level=prev_level,
                                duration_minutes=duration_min,
                            )
                        )
                else:
                    # Inside hysteresis deadband (e.g., 0.36% ~ 0.49%): hold current state without resetting
                    st.pending_count = 0
                continue

            # Case 3: Steady state in WARN or CRITICAL -> check periodic reminder or worsening spike
            st.pending_level = st.level
            st.pending_count = 0
            if st.level in ("WARN", "CRITICAL"):
                # Downgrade CRITICAL -> WARN quietly if below warn/critical boundary without firing false escalation
                if st.level == "CRITICAL" and raw_level == "WARN" and abs_dev < (settings.critical_threshold_pct - 0.15):
                    st.level = "WARN"

                cooldown_sec = settings.alert_cooldown_minutes * 60.0
                worsened_significantly = (abs_dev - st.last_alert_dev_pct) >= 0.5
                if (now - st.last_alert_ts) >= cooldown_sec or worsened_significantly:
                    st.last_alert_ts = now
                    st.last_alert_dev_pct = abs_dev
                    alerts.append(
                        TriggeredAlert(
                            snapshot=snap,
                            event_type="REMINDER",
                            level=st.level,
                            prev_level=st.level,
                        )
                    )

        self.save()
        return alerts
