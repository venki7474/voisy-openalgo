from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd


IST = ZoneInfo("Asia/Kolkata")


def normalize_history_response(response: Any) -> pd.DataFrame:
    """
    Mandatory OpenAlgo history response normalizer.
    Handles DataFrame, dict with 'data' key (list or single dict), or list of dicts,
    coerces OHLCV columns to numeric, drops rows with NaN close, and resets index.
    """
    if isinstance(response, pd.DataFrame):
        df = response.copy()
        if "timestamp" not in df.columns and (
            df.index.name in {"timestamp", "datetime", "date"}
            or isinstance(df.index, pd.DatetimeIndex)
        ):
            df = df.reset_index()
            if df.columns[0] != "timestamp":
                df = df.rename(columns={df.columns[0]: "timestamp"})
    elif isinstance(response, dict) and "data" in response:
        raw = response["data"]
        if isinstance(raw, list) and len(raw) > 0:
            df = pd.DataFrame(raw)
        elif isinstance(raw, dict) and len(raw) > 0:
            df = pd.DataFrame([raw])
        else:
            df = pd.DataFrame()
    elif isinstance(response, list):
        df = pd.DataFrame(response)
    else:
        df = pd.DataFrame()

    if not df.empty:
        # Normalize column names to lowercase if needed while preserving original columns
        col_map = {
            c: str(c).lower()
            for c in df.columns
            if str(c).lower() in {"open", "high", "low", "close", "volume", "timestamp", "datetime", "date"}
        }
        if col_map:
            df = df.rename(columns=col_map)

    required_cols = {"open", "high", "low", "close", "volume"}
    if not df.empty and required_cols.issubset(df.columns):
        for col in required_cols:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["close"])
        return df.reset_index(drop=True)
    return pd.DataFrame()


class FeedManager:
    """
    Fetches, normalizes, and caches historical/intraday OHLCV DataFrames from OpenAlgo.
    Implements exponential backoff retry logic and short-lived in-memory caching.
    """

    def __init__(
        self,
        client: Any,
        default_interval: str = "1m",
        lookback_days: int = 5,
        cache_ttl_seconds: float = 2.0,
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
    ) -> None:
        self.client = client
        self.default_interval = default_interval
        self.lookback_days = lookback_days
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.logger = logging.getLogger("Data.FeedManager")

        # Cache structure: {(symbol, exchange, interval): (fetched_monotonic_ts, DataFrame)}
        self._cache: dict[tuple[str, str, str], tuple[float, pd.DataFrame]] = {}

    def fetch_ohlcv(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        force_refresh: bool = False,
    ) -> pd.DataFrame:
        """
        Fetches normalized OHLCV data for `(symbol, exchange, interval)` using `client.history`.
        Retries transient network/API errors with exponential backoff.
        """
        sym = symbol.strip().upper()
        exch = exchange.strip().upper()
        tf = (interval or self.default_interval).strip()
        cache_key = (sym, exch, tf)

        now_mono = time.monotonic()
        if not force_refresh and cache_key in self._cache:
            cached_ts, cached_df = self._cache[cache_key]
            if (now_mono - cached_ts) <= self.cache_ttl_seconds and not cached_df.empty:
                return cached_df.copy()

        today_ist: date = datetime.now(IST).date()
        resolved_end = end_date or today_ist.strftime("%Y-%m-%d")
        resolved_start = start_date or (today_ist - timedelta(days=self.lookback_days)).strftime("%Y-%m-%d")

        last_err: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.client.history(
                    symbol=sym,
                    exchange=exch,
                    interval=tf,
                    start_date=resolved_start,
                    end_date=resolved_end,
                )
                df = normalize_history_response(response)
                if not df.empty:
                    self._cache[cache_key] = (time.monotonic(), df)
                    return df.copy()

                # Check if broker returned an explicit error status dict
                if isinstance(response, dict) and response.get("status") == "error":
                    self.logger.warning(
                        "OpenAlgo history error for %s (%s) [attempt %d/%d]: %s",
                        sym,
                        exch,
                        attempt,
                        self.max_retries,
                        response.get("message", response),
                    )
                else:
                    return pd.DataFrame()
            except Exception as exc:
                last_err = exc
                self.logger.warning(
                    "Exception fetching history for %s (%s) [attempt %d/%d]: %s",
                    sym,
                    exch,
                    attempt,
                    self.max_retries,
                    exc,
                )

            if attempt < self.max_retries:
                sleep_time = self.base_backoff_seconds * (2 ** (attempt - 1))
                time.sleep(sleep_time)

        if last_err is not None:
            self.logger.error(
                "Exhausted %d retries fetching OHLCV for %s (%s): %s",
                self.max_retries,
                sym,
                exch,
                last_err,
            )

        # Return stale cached copy only if available and non-empty, else empty DataFrame
        if cache_key in self._cache:
            return self._cache[cache_key][1].copy()
        return pd.DataFrame()

    def fetch_market_bundle(
        self,
        subscriptions: list[tuple[str, str]],
        interval: Optional[str] = None,
        force_refresh: bool = False,
        symbol_intervals: Optional[dict[str, str]] = None,
    ) -> dict[str, pd.DataFrame]:
        """
        Fetches a dictionary mapping `symbol -> normalized DataFrame` (and `f"{symbol}:{tf}"`
        when `symbol_intervals` is provided) for a list of `(symbol, exchange)` pairs.
        """
        bundle: dict[str, pd.DataFrame] = {}
        seen: set[tuple[str, str]] = set()
        sym_tf_map = {k.upper(): v for k, v in (symbol_intervals or {}).items()}

        for symbol, exchange in subscriptions:
            key = (symbol.strip().upper(), exchange.strip().upper())
            if key in seen:
                continue
            seen.add(key)
            tf = sym_tf_map.get(key[0], interval)
            df = self.fetch_ohlcv(
                symbol=key[0],
                exchange=key[1],
                interval=tf,
                force_refresh=force_refresh,
            )
            if not df.empty:
                bundle[key[0]] = df
                if tf:
                    bundle[f"{key[0]}:{tf}"] = df

        # If per-stock intervals are active, ensure NIFTY is also available for each active interval
        if sym_tf_map and any(s[0].upper() == "NIFTY" for s in subscriptions):
            for active_tf in sorted(set(sym_tf_map.values())):
                nifty_key = f"NIFTY:{active_tf}"
                if nifty_key not in bundle:
                    n_df = self.fetch_ohlcv(
                        symbol="NIFTY",
                        exchange="NSE_INDEX",
                        interval=active_tf,
                        force_refresh=force_refresh,
                    )
                    if not n_df.empty:
                        bundle[nifty_key] = n_df

        return bundle

    def get_latest_price(self, symbol: str, exchange: str = "NSE") -> Optional[float]:
        """Returns the most recent close price (`iloc[-1]['close']`) for `symbol`."""
        df = self.fetch_ohlcv(symbol=symbol, exchange=exchange)
        if df.empty:
            return None
        return float(df["close"].iloc[-1])

    def clear_cache(self) -> None:
        self._cache.clear()

