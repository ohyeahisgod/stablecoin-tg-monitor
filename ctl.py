#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys

from config import BASE_DIR, DATA_DIR, ENV_FILE, load_settings
from notifier import TelegramNotifier, format_alert_message, format_summary_message
from sources import CoinPriceSnapshot, MultiSourcePriceFetcher

LOCK_FILE = DATA_DIR / "monitor.lock"
PID_FILE = DATA_DIR / "monitor.pid"
LATEST_FILE = DATA_DIR / "latest_prices.json"


def is_daemon_running() -> tuple[bool, int | None]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    pid = None
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        except Exception:
            pid = None

    if not LOCK_FILE.exists():
        return False, None

    fp = LOCK_FILE.open("a+")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        return False, None
    except BlockingIOError:
        return True, pid
    finally:
        fp.close()


def upsert_env_vars(updates: dict[str, str]) -> None:
    if not ENV_FILE.exists():
        example = BASE_DIR / ".env.example"
        if example.exists():
            ENV_FILE.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            ENV_FILE.write_text("", encoding="utf-8")

    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        matched_key = None
        for k in list(remaining.keys()):
            if re.match(rf"^\s*{re.escape(k)}\s*=", line):
                matched_key = k
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)


def cmd_status(_args: argparse.Namespace) -> int:
    running, pid = is_daemon_running()
    settings = load_settings()

    print("=" * 68)
    print("📡 穩定幣價格異動監控系統 (test1 雲端狀態)")
    print("=" * 68)
    print(f"• 背景常駐程序：{'🟢 運行中 (PID: ' + str(pid) + ')' if running else '🔴 未啟動'}")
    if settings.telegram_configured:
        masked = settings.telegram_bot_token[:8] + "..." + settings.telegram_bot_token[-4:]
        print(f"• Telegram 推播：🟢 已設定 (頻道: {settings.telegram_chat_id}, Token: {masked})")
    else:
        print("• Telegram 推播：🟡 待設定 (目前為本地即時監控模式，設定後自動熱載入推播)")
    print(
        f"• 警報門檻設定：警告 ±{settings.warn_threshold_pct:.1f}% ｜ 嚴重 ±{settings.critical_threshold_pct:.1f}% "
        f"｜ 恢復 ±{settings.recovery_threshold_pct:.2f}% (連續 {settings.confirmation_checks} 次確認)"
    )
    print("-" * 68)

    if LATEST_FILE.exists():
        data = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        print(f"最新報價快照時間：{data.get('updated_at_str', 'N/A')}")
        print(f"{'幣種':<7} {'中位價 (USD)':<14} {'偏離幅度':<11} {'狀態':<10} {'多源明細'}")
        print("-" * 68)
        for c in data.get("coins", []):
            med = c.get("median_price")
            dev = c.get("deviation_pct")
            lvl = c.get("alert_level", "NORMAL")
            srcs = ", ".join(f"{k}:${v:.4f}" for k, v in c.get("sources", {}).items())
            if med is not None and dev is not None:
                print(f"{c['symbol']:<7} ${med:<13.5f} {dev:+8.3f}%   {lvl:<10} {srcs}")
            else:
                print(f"{c['symbol']:<7} {'N/A':<14} {'N/A':<11} {lvl:<10} 無可用報價")
    else:
        print("正在即時抓取多源報價...")
        snaps = MultiSourcePriceFetcher().fetch_all()
        for s in snaps:
            srcs = ", ".join(f"{k}:${v:.4f}" for k, v in s.sources.items())
            if s.median_price is not None and s.deviation_pct is not None:
                print(f"{s.symbol:<7} ${s.median_price:<13.5f} {s.deviation_pct:+8.3f}%   {srcs}")
    print("=" * 68)
    return 0


def cmd_set_telegram(args: argparse.Namespace) -> int:
    token = args.bot_token.strip()
    chat_id = args.chat_id.strip()

    print(f"正在驗證 Telegram Bot 與頻道 ({chat_id}) 推播權限...")
    settings = load_settings()
    snaps = MultiSourcePriceFetcher().fetch_all()
    msg = format_summary_message(
        snaps,
        settings,
        title="✅ <b>【Telegram 頻道綁定成功｜即時匯率總覽】</b>",
    )
    ok, detail = TelegramNotifier().send_message(token, chat_id, msg)
    if not ok:
        print(f"❌ 測試發送失敗：{detail}")
        print("請確認：\n  1. Bot Token 是否正確\n  2. 是否已將 Bot 加入該 TG 頻道並設為「管理員 (開啟發送訊息權限)」\n  3. 頻道 ID 是否正確（公開頻道為 @名稱，私人頻道為 -100 開頭）")
        if not args.force:
            return 1

    upsert_env_vars({"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id})
    print(f"✅ 已寫入 {ENV_FILE}！背景監控程序將自動套用設定，無需重啟。")
    return 0


def cmd_push_summary(_args: argparse.Namespace) -> int:
    settings = load_settings()
    snaps = MultiSourcePriceFetcher().fetch_all()
    msg = format_summary_message(snaps, settings)
    if not settings.telegram_configured:
        print("⚠️ 尚未設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，以下為預覽訊息：\n")
        print(msg)
        return 0
    ok, detail = TelegramNotifier().send_message(settings.telegram_bot_token, settings.telegram_chat_id, msg)
    if ok:
        print(f"✅ 已成功推播即時匯率總覽至 {settings.telegram_chat_id}")
        return 0
    print(f"❌ 推播失敗：{detail}")
    return 1


def cmd_simulate_alert(_args: argparse.Namespace) -> int:
    settings = load_settings()
    mock = CoinPriceSnapshot(
        symbol="USDC",
        name="USD Coin [測試演練]",
        peg_usd=1.0,
        median_price=0.98850,
        deviation_pct=-1.150,
        sources={
            "DefiLlama": 0.98840,
            "Kraken": 0.98850,
            "Binance": 0.98860,
            "CoinGecko": 0.98890,
        },
        spread_pct=0.05,
    )
    msg = "🧪 <i>[系統演練測試訊息 — 非真實脫鉤]</i>\n\n" + format_alert_message(
        snap=mock,
        event_type="ESCALATION",
        level="CRITICAL",
        prev_level="NORMAL",
        settings=settings,
    )
    if not settings.telegram_configured:
        print("⚠️ 尚未設定 Telegram，以下為脫鉤警報訊息排版預覽：\n")
        print(msg)
        return 0
    ok, detail = TelegramNotifier().send_message(settings.telegram_bot_token, settings.telegram_chat_id, msg)
    if ok:
        print(f"✅ 已發送演練警報至 {settings.telegram_chat_id}")
        return 0
    print(f"❌ 發送失敗：{detail}")
    return 1


def cmd_start(_args: argparse.Namespace) -> int:
    import subprocess
    import time

    running, pid = is_daemon_running()
    if running:
        print(f"🟢 背景監控已在運行中 (PID: {pid})")
        return 0
    loop_cmd = f"while true; do python3 -u {BASE_DIR / 'monitor.py'}; sleep 5; done"
    subprocess.run(["tmux", "kill-session", "-t", "stablecoin-monitor"], stderr=subprocess.DEVNULL)
    subprocess.run(["tmux", "new-session", "-d", "-s", "stablecoin-monitor", loop_cmd], check=True)
    time.sleep(1.5)
    running, pid = is_daemon_running()
    print(f"✅ 已透過 tmux 常駐啟動穩定幣監控程序 (PID: {pid})")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    import subprocess

    subprocess.run(["tmux", "kill-session", "-t", "stablecoin-monitor"], stderr=subprocess.DEVNULL)
    print("🛑 已停止穩定幣背景監控程序")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="穩定幣 TG 頻道監控管理工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="查看背景監控狀態與即時穩定幣多源報價")
    p_status.set_defaults(func=cmd_status)

    p_start = sub.add_parser("start", help="啟動背景常駐監控程序 (tmux 自動重啟保護)")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="停止背景常駐監控程序")
    p_stop.set_defaults(func=cmd_stop)

    p_set = sub.add_parser("set-telegram", help="設定並驗證 Telegram Bot Token 與頻道 ID")
    p_set.add_argument("bot_token", help="從 @BotFather 取得的 Bot Token")
    p_set.add_argument("chat_id", help="頻道 ID (@channel_name 或 -100xxxxxxxxxx)")
    p_set.add_argument("--force", action="store_true", help="即使測試推播失敗仍強制寫入 .env")
    p_set.set_defaults(func=cmd_set_telegram)

    p_sum = sub.add_parser("push-summary", help="立即手動推播一則穩定幣即時總覽到 TG 頻道")
    p_sum.set_defaults(func=cmd_push_summary)

    p_sim = sub.add_parser("simulate-alert", help="預覽或發送一則模擬脫鉤警報到 TG 頻道")
    p_sim.set_defaults(func=cmd_simulate_alert)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
