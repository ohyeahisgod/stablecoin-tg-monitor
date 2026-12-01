from __future__ import annotations

import html
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from config import Settings
from sources import CoinPriceSnapshot

logger = logging.getLogger("stablecoin_monitor.notifier")

TZ_TAIPEI = timezone(timedelta(hours=8))


def now_taipei_str() -> str:
    return datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def format_alert_message(
    snap: CoinPriceSnapshot,
    event_type: str,
    level: str,
    prev_level: str,
    duration_minutes: float | None = None,
    settings: Settings | None = None,
) -> str:
    assert snap.median_price is not None and snap.deviation_pct is not None
    dev = snap.deviation_pct
    sign = "+" if dev >= 0 else ""
    direction = "折價 (低於 $1)" if dev < 0 else "溢價 (高於 $1)"

    if event_type == "RECOVERY":
        header = f"✅ <b>【恢復錨定】{html.escape(snap.symbol)} 已回歸正常區間</b>"
    elif level == "CRITICAL":
        header = f"🚨 <b>【嚴重脫鉤警報】{html.escape(snap.symbol)} 偏離達 {sign}{dev:.2f}%</b>"
    else:
        header = f"⚠️ <b>【穩定幣脫鉤警報】{html.escape(snap.symbol)} 偏離達 {sign}{dev:.2f}%</b>"

    if event_type == "REMINDER":
        header += " <i>(持續脫鉤提醒)</i>"

    src_lines = []
    for src_name, price in sorted(snap.sources.items()):
        s_dev = ((price - snap.peg_usd) / snap.peg_usd) * 100.0
        s_sign = "+" if s_dev >= 0 else ""
        src_lines.append(f"  • {html.escape(src_name)}: <code>${price:.5f}</code> ({s_sign}{s_dev:.2f}%)")

    lines = [
        header,
        "",
        f"🪙 <b>幣種：</b>{html.escape(snap.symbol)} ({html.escape(snap.name)})",
        f"💵 <b>聚合中位價：</b><code>${snap.median_price:.5f}</code> (目標錨定 ${snap.peg_usd:.2f})",
        f"📉 <b>偏離幅度：</b><code>{sign}{dev:.3f}%</code> ({direction})",
    ]

    if event_type == "RECOVERY" and duration_minutes is not None:
        lines.append(f"⏱️ <b>脫鉤持續時間：</b>約 {duration_minutes:.0f} 分鐘 (原狀態：{prev_level})")
    elif settings is not None:
        lines.append(
            f"🎯 <b>警報門檻：</b>警告 ±{settings.warn_threshold_pct:.1f}% / 嚴重 ±{settings.critical_threshold_pct:.1f}%"
        )

    lines.append("")
    lines.append(f"🔍 <b>多源交叉報價 ({snap.source_count} 個獨立來源，價差 {snap.spread_pct:.2f}%)：</b>")
    lines.extend(src_lines)
    lines.append("")
    lines.append(f"🕒 <code>{now_taipei_str()}</code>")
    return "\n".join(lines)


def format_summary_message(
    snapshots: list[CoinPriceSnapshot],
    settings: Settings,
    title: str = "🟢 <b>【穩定幣價格監控總覽】</b>",
) -> str:
    lines = [
        title,
        f"監控門檻：警告 <code>±{settings.warn_threshold_pct:.1f}%</code> ｜ 嚴重 <code>±{settings.critical_threshold_pct:.1f}%</code>",
        "",
    ]
    for s in snapshots:
        if s.median_price is None or s.deviation_pct is None:
            lines.append(f"⚪ <b>{html.escape(s.symbol)}</b>: <code>暫無報價</code>")
            continue
        abs_dev = abs(s.deviation_pct)
        if abs_dev >= settings.critical_threshold_pct:
            icon = "🚨"
        elif abs_dev >= settings.warn_threshold_pct:
            icon = "⚠️"
        else:
            icon = "🟢"
        sign = "+" if s.deviation_pct >= 0 else ""
        lines.append(
            f"{icon} <b>{html.escape(s.symbol):<5}</b> <code>${s.median_price:.4f}</code> "
            f"(<code>{sign}{s.deviation_pct:.2f}%</code> | {s.source_count}源)"
        )

    lines.append("")
    lines.append("📡 報價來源：DefiLlama · Kraken · Binance · CoinGecko")
    lines.append(f"🕒 <code>{now_taipei_str()}</code>")
    return "\n".join(lines)


class TelegramNotifier:
    def send_message(self, token: str, chat_id: str, text: str) -> tuple[bool, str]:
        token = token.strip()
        chat_id = chat_id.strip()
        if not token or not chat_id:
            return False, "TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 尚未設定"
        if not chat_id.startswith("@") and not chat_id.lstrip("-").isdigit():
            chat_id = "@" + chat_id

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "StablecoinMonitor/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                if resp_data.get("ok"):
                    return True, "OK"
                return False, f"Telegram API 回傳失敗: {resp_data}"
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return False, f"HTTP {exc.code}: {err_body}"
        except Exception as exc:
            return False, str(exc)
