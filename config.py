from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"


@dataclass(frozen=True)
class CoinSpec:
    symbol: str
    name: str
    peg_usd: float
    coingecko_id: str
    kraken_pair: str | None = None


# 主流美元穩定幣清單
STABLECOINS: tuple[CoinSpec, ...] = (
    CoinSpec("USDT", "Tether USD", 1.0, "tether", "USDTZUSD"),
    CoinSpec("USDC", "USD Coin", 1.0, "usd-coin", "USDCUSD"),
    CoinSpec("DAI", "Multi-Collateral DAI", 1.0, "dai", "DAIUSD"),
    CoinSpec("USDS", "Sky Dollar", 1.0, "usds", "USDSUSD"),
    CoinSpec("FDUSD", "First Digital USD", 1.0, "first-digital-usd", None),
    CoinSpec("PYUSD", "PayPal USD", 1.0, "paypal-usd", "PYUSDUSD"),
)


@dataclass
class Settings:
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    poll_interval_seconds: int = 60
    warn_threshold_pct: float = 0.5
    critical_threshold_pct: float = 1.0
    recovery_threshold_pct: float = 0.35
    confirmation_checks: int = 2
    alert_cooldown_minutes: int = 60
    min_sources_required: int = 2
    send_startup_summary: bool = True

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())


def parse_env_file(path: Path = ENV_FILE) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def load_settings(env_path: Path = ENV_FILE) -> Settings:
    file_vals = parse_env_file(env_path)

    def get_val(key: str, default: str) -> str:
        # Prefer .env file for hot-reload, fallback to OS environment
        if key in file_vals:
            return file_vals[key]
        return os.environ.get(key, default)

    def get_bool(key: str, default: bool) -> bool:
        raw = get_val(key, "true" if default else "false").lower()
        return raw in ("1", "true", "yes", "on")

    return Settings(
        telegram_bot_token=get_val("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=get_val("TELEGRAM_CHAT_ID", ""),
        poll_interval_seconds=max(15, int(get_val("POLL_INTERVAL_SECONDS", "60"))),
        warn_threshold_pct=float(get_val("WARN_THRESHOLD_PCT", "0.5")),
        critical_threshold_pct=float(get_val("CRITICAL_THRESHOLD_PCT", "1.0")),
        recovery_threshold_pct=float(get_val("RECOVERY_THRESHOLD_PCT", "0.35")),
        confirmation_checks=max(1, int(get_val("CONFIRMATION_CHECKS", "2"))),
        alert_cooldown_minutes=max(5, int(get_val("ALERT_COOLDOWN_MINUTES", "60"))),
        min_sources_required=max(1, int(get_val("MIN_SOURCES_REQUIRED", "2"))),
        send_startup_summary=get_bool("SEND_STARTUP_SUMMARY", True),
    )
