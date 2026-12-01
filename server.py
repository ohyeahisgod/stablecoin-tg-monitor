#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from config import DATA_DIR, load_settings
from monitor import main as monitor_main

LATEST_FILE = DATA_DIR / "latest_prices.json"


class HealthHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/health", "/ping"):
            settings = load_settings()
            snapshot = {}
            if LATEST_FILE.exists():
                try:
                    snapshot = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
                except Exception:
                    snapshot = {}
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "stablecoin-tg-monitor",
                    "telegram_configured": settings.telegram_configured,
                    "updated_at_str": snapshot.get("updated_at_str", "initializing"),
                    "coins": {
                        c["symbol"]: {
                            "median_price": c.get("median_price"),
                            "deviation_pct": c.get("deviation_pct"),
                            "alert_level": c.get("alert_level", "NORMAL"),
                        }
                        for c in snapshot.get("coins", [])
                    },
                },
            )
            return
        self._send_json(404, {"status": "not_found"})

    def log_message(self, format: str, *args: object) -> None:
        # Suppress noisy per-request HTTP access logs
        return


def main() -> int:
    t = threading.Thread(target=lambda: monitor_main(install_signals=False), name="monitor-loop", daemon=True)
    t.start()

    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    print(f"HTTP health/keep-alive server listening on 0.0.0.0:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
