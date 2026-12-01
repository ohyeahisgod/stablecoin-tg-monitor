from __future__ import annotations

import json
import logging
import statistics
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from config import STABLECOINS, CoinSpec

logger = logging.getLogger("stablecoin_monitor.sources")

USER_AGENT = "StablecoinMonitor/1.0 (+https://t.me)"


@dataclass
class CoinPriceSnapshot:
    symbol: str
    name: str
    peg_usd: float
    median_price: float | None
    deviation_pct: float | None
    sources: dict[str, float] = field(default_factory=dict)
    spread_pct: float = 0.0

    @property
    def source_count(self) -> int:
        return len(self.sources)


def _http_get_json(url: str, timeout: float = 8.0) -> dict | list:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class MultiSourcePriceFetcher:
    """Fetches and cross-validates USD prices from DefiLlama, Kraken, Binance, and CoinGecko."""

    def __init__(self, coingecko_ttl_seconds: int = 120) -> None:
        self._cg_ttl = coingecko_ttl_seconds
        self._cg_cache: dict[str, float] = {}
        self._cg_cache_ts: float = 0.0

    def fetch_defillama(self, coins: tuple[CoinSpec, ...] = STABLECOINS) -> dict[str, float]:
        out: dict[str, float] = {}
        keys = ",".join(f"coingecko:{c.coingecko_id}" for c in coins)
        url = f"https://coins.llama.fi/prices/current/{keys}"
        try:
            data = _http_get_json(url)
            raw_coins = data.get("coins", {}) if isinstance(data, dict) else {}
            now = time.time()
            for c in coins:
                entry = raw_coins.get(f"coingecko:{c.coingecko_id}")
                if not entry:
                    continue
                price = float(entry.get("price", 0.0))
                conf = float(entry.get("confidence", 1.0))
                ts = float(entry.get("timestamp", now))
                # Ignore stale (>30m) or low-confidence quotes
                if 0.1 < price < 5.0 and conf >= 0.8 and (now - ts) < 1800:
                    out[c.symbol] = price
        except Exception as exc:
            logger.warning("DefiLlama fetch failed: %s", exc)
        return out

    def fetch_kraken(self, coins: tuple[CoinSpec, ...] = STABLECOINS) -> dict[str, float]:
        out: dict[str, float] = {}
        pairs = [c.kraken_pair for c in coins if c.kraken_pair]
        if not pairs:
            return out
        url = f"https://api.kraken.com/0/public/Ticker?pair={','.join(pairs)}"
        try:
            data = _http_get_json(url)
            result = data.get("result", {}) if isinstance(data, dict) else {}
            for c in coins:
                if not c.kraken_pair or c.kraken_pair not in result:
                    continue
                ticker = result[c.kraken_pair]
                ask = float(ticker["a"][0])
                bid = float(ticker["b"][0])
                if bid > 0 and ask >= bid:
                    mid = (bid + ask) / 2.0
                    rel_spread = (ask - bid) / mid
                    if 0.1 < mid < 5.0 and rel_spread < 0.025:
                        out[c.symbol] = mid
        except Exception as exc:
            logger.warning("Kraken fetch failed: %s", exc)
        return out

    def fetch_coingecko(self, coins: tuple[CoinSpec, ...] = STABLECOINS) -> dict[str, float]:
        now = time.time()
        if self._cg_cache and (now - self._cg_cache_ts) < self._cg_ttl:
            return dict(self._cg_cache)

        ids = ",".join(c.coingecko_id for c in coins)
        url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd"
        try:
            data = _http_get_json(url)
            if isinstance(data, dict):
                fresh: dict[str, float] = {}
                for c in coins:
                    val = data.get(c.coingecko_id, {}).get("usd")
                    if val is not None:
                        price = float(val)
                        if 0.1 < price < 5.0:
                            fresh[c.symbol] = price
                if fresh:
                    self._cg_cache = fresh
                    self._cg_cache_ts = now
                    return dict(fresh)
        except Exception as exc:
            logger.warning("CoinGecko fetch failed (using cache if valid): %s", exc)
            if self._cg_cache and (now - self._cg_cache_ts) < 600:
                return dict(self._cg_cache)
        return {}

    def fetch_binance_raw(self) -> dict[str, float]:
        symbols = ["USDCUSDT", "FDUSDUSDC", "FDUSDUSDT", "USDSUSDT"]
        encoded = urllib.parse.quote(json.dumps(symbols, separators=(",", ":")))
        url = f"https://data-api.binance.vision/api/v3/ticker/bookTicker?symbols={encoded}"
        mids: dict[str, float] = {}
        try:
            data = _http_get_json(url)
            if isinstance(data, list):
                for row in data:
                    sym = row.get("symbol", "")
                    bid = float(row.get("bidPrice", 0.0))
                    ask = float(row.get("askPrice", 0.0))
                    if bid > 0 and ask >= bid:
                        mid = (bid + ask) / 2.0
                        if (ask - bid) / mid < 0.025:
                            mids[sym] = mid
        except Exception as exc:
            logger.warning("Binance Vision fetch failed: %s", exc)
        return mids

    def fetch_all(self, coins: tuple[CoinSpec, ...] = STABLECOINS) -> list[CoinPriceSnapshot]:
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_llama = pool.submit(self.fetch_defillama, coins)
            f_kraken = pool.submit(self.fetch_kraken, coins)
            f_cg = pool.submit(self.fetch_coingecko, coins)
            f_bin = pool.submit(self.fetch_binance_raw)

            llama = f_llama.result()
            kraken = f_kraken.result()
            cg = f_cg.result()
            bin_mids = f_bin.result()

        # Determine true USD anchors for USDT and USDC from direct USD sources
        usdt_direct = [p for p in (llama.get("USDT"), kraken.get("USDT"), cg.get("USDT")) if p is not None]
        usdc_direct = [p for p in (llama.get("USDC"), kraken.get("USDC"), cg.get("USDC")) if p is not None]
        usdt_anchor = statistics.median(usdt_direct) if usdt_direct else 1.0
        usdc_anchor = statistics.median(usdc_direct) if usdc_direct else 1.0

        binance_usd: dict[str, float] = {}
        if "USDCUSDT" in bin_mids:
            pair_mid = bin_mids["USDCUSDT"]
            if usdt_direct:
                binance_usd["USDC"] = pair_mid * usdt_anchor
            if usdc_direct and pair_mid > 0:
                binance_usd["USDT"] = usdc_anchor / pair_mid

        fdusd_estimates: list[float] = []
        if "FDUSDUSDC" in bin_mids:
            fdusd_estimates.append(bin_mids["FDUSDUSDC"] * usdc_anchor)
        if "FDUSDUSDT" in bin_mids:
            fdusd_estimates.append(bin_mids["FDUSDUSDT"] * usdt_anchor)
        if fdusd_estimates:
            binance_usd["FDUSD"] = statistics.mean(fdusd_estimates)

        if "USDSUSDT" in bin_mids:
            binance_usd["USDS"] = bin_mids["USDSUSDT"] * usdt_anchor

        snapshots: list[CoinPriceSnapshot] = []
        for c in coins:
            src_map: dict[str, float] = {}
            if c.symbol in llama:
                src_map["DefiLlama"] = llama[c.symbol]
            if c.symbol in kraken:
                src_map["Kraken"] = kraken[c.symbol]
            if c.symbol in binance_usd:
                src_map["Binance"] = binance_usd[c.symbol]
            if c.symbol in cg:
                src_map["CoinGecko"] = cg[c.symbol]

            if src_map:
                vals = list(src_map.values())
                med = statistics.median(vals)
                dev_pct = ((med - c.peg_usd) / c.peg_usd) * 100.0
                spread_pct = ((max(vals) - min(vals)) / c.peg_usd) * 100.0 if len(vals) > 1 else 0.0
            else:
                med = None
                dev_pct = None
                spread_pct = 0.0

            snapshots.append(
                CoinPriceSnapshot(
                    symbol=c.symbol,
                    name=c.name,
                    peg_usd=c.peg_usd,
                    median_price=med,
                    deviation_pct=dev_pct,
                    sources=src_map,
                    spread_pct=spread_pct,
                )
            )
        return snapshots
