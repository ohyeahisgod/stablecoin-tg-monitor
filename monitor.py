#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import signal
import sys
import time
from dataclasses import asdict

from alert_engine import AlertEngine
from config import DATA_DIR, ENV_FILE, LOG_DIR, load_settings
from notifier import (
    TelegramNotifier,
    format_alert_message,
    format_summary_message,
    now_taipei_str,
)
from sources import CoinPriceSnapshot, MultiSourcePriceFetcher

PID_FILE = DATA_DIR / "monitor.pid"
LOCK_FILE = DATA_DIR / "monitor.lock"
LATEST_FILE = DATA_DIR / "latest_prices.json"
HISTORY_FILE = DATA_DIR / "alert_history.jsonl"


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("stablecoin_monitor")
    log.setLevel(logging.INFO)
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = RotatingFileHandler(LOG_DIR / "monitor.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


def tg_fingerprint(token: str, chat_id: str) -> str:
    if not token.strip() or not chat_id.strip():
        return ""
    raw = f"{token.strip()}:{chat_id.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def save_latest_snapshot(snapshots: list[CoinPriceSnapshot], engine: AlertEngine, tg_ready: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": time.time(),
        "updated_at_str": now_taipei_str(),
        "telegram_configured": tg_ready,
        "coins": [
            {
                **asdict(s),
                "alert_level": engine.coins.get(s.symbol).level if s.symbol in engine.coins else "NORMAL",
            }
            for s in snapshots
        ],
    }
    tmp = LATEST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(LATEST_FILE)


def append_alert_history(event_type: str, level: str, symbol: str, median_price: float | None, dev_pct: float | None, sent_tg: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": time.time(),
        "time_str": now_taipei_str(),
        "symbol": symbol,
        "event_type": event_type,
        "level": level,
        "median_price": median_price,
        "deviation_pct": dev_pct,
        "sent_telegram": sent_tg,
    }
    with HISTORY_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(install_signals: bool = True) -> int:
    log = setup_logging()
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Ensure single daemon instance via flock
    lock_fp = LOCK_FILE.open("w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.error("Another stablecoin-monitor instance is already running. Exiting.")
        return 1

    PID_FILE.write_text(str(os_pid := __import__("os").getpid()), encoding="utf-8")
    log.info("Starting Stablecoin Price Monitor (PID=%s, env=%s)", os_pid, ENV_FILE)

    stop_requested = False

    if install_signals:
        def _handle_sig(signum: int, _frame: object) -> None:
            nonlocal stop_requested
            log.info("Received signal %s, shutting down gracefully...", signum)
            stop_requested = True

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

    fetcher = MultiSourcePriceFetcher()
    engine = AlertEngine()
    notifier = TelegramNotifier()

    while not stop_requested:
        cycle_start = time.time()
        try:
            settings = load_settings()
            snapshots = fetcher.fetch_all()

            summary_parts = []
            for s in snapshots:
                if s.median_price is not None and s.deviation_pct is not None:
                    summary_parts.append(f"{s.symbol}=${s.median_price:.4f}({s.deviation_pct:+.2f}%,{s.source_count}s)")
                else:
                    summary_parts.append(f"{s.symbol}=N/A")
            log.info("Prices: %s", " | ".join(summary_parts))

            cur_fp = tg_fingerprint(settings.telegram_bot_token, settings.telegram_chat_id)
            if cur_fp and cur_fp != engine.last_tg_fingerprint:
                log.info("Detected newly configured Telegram channel (%s). Preparing initial push...", settings.telegram_chat_id)
                if settings.send_startup_summary:
                    msg = format_summary_message(
                        snapshots,
                        settings,
                        title="🟢 <b>【穩定幣價格異動監控已連線】</b>",
                    )
                    ok, detail = notifier.send_message(settings.telegram_bot_token, settings.telegram_chat_id, msg)
                    if ok:
                        log.info("Sent startup summary to Telegram channel %s", settings.telegram_chat_id)
                        engine.last_tg_fingerprint = cur_fp
                        # Force immediate alert push if any coin is already in WARN/CRITICAL state
                        for st in engine.coins.values():
                            if st.level in ("WARN", "CRITICAL"):
                                st.last_alert_ts = 0.0
                        engine.save()
                    else:
                        log.error("Failed to send startup summary to Telegram: %s", detail)
                else:
                    engine.last_tg_fingerprint = cur_fp
                    engine.save()

            triggered = engine.evaluate(snapshots, settings)
            save_latest_snapshot(snapshots, engine, settings.telegram_configured)

            for alert in triggered:
                text = format_alert_message(
                    snap=alert.snapshot,
                    event_type=alert.event_type,
                    level=alert.level,
                    prev_level=alert.prev_level,
                    duration_minutes=alert.duration_minutes,
                    settings=settings,
                )
                sent_ok = False
                if settings.telegram_configured:
                    sent_ok, detail = notifier.send_message(
                        settings.telegram_bot_token,
                        settings.telegram_chat_id,
                        text,
                    )
                    if sent_ok:
                        log.warning(
                            "ALERT SENT [%s/%s] %s median=$%.5f (%+.3f%%)",
                            alert.event_type,
                            alert.level,
                            alert.snapshot.symbol,
                            alert.snapshot.median_price or 0.0,
                            alert.snapshot.deviation_pct or 0.0,
                        )
                    else:
                        log.error("Failed to push alert for %s: %s", alert.snapshot.symbol, detail)
                else:
                    log.warning(
                        "ALERT DETECTED (Dry-Run, TG not configured yet) [%s/%s] %s median=$%.5f (%+.3f%%)",
                        alert.event_type,
                        alert.level,
                        alert.snapshot.symbol,
                        alert.snapshot.median_price or 0.0,
                        alert.snapshot.deviation_pct or 0.0,
                    )

                append_alert_history(
                    event_type=alert.event_type,
                    level=alert.level,
                    symbol=alert.snapshot.symbol,
                    median_price=alert.snapshot.median_price,
                    dev_pct=alert.snapshot.deviation_pct,
                    sent_tg=sent_ok,
                )

        except Exception as exc:
            log.exception("Unexpected error in monitor loop: %s", exc)

        elapsed = time.time() - cycle_start
        sleep_for = max(1.0, settings.poll_interval_seconds - elapsed) if "settings" in locals() else 60.0
        end_sleep = time.time() + sleep_for
        while not stop_requested and time.time() < end_sleep:
            time.sleep(min(1.0, end_sleep - time.time()))

    PID_FILE.unlink(missing_ok=True)
    log.info("Stablecoin Price Monitor stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
