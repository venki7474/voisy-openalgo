from __future__ import annotations

from typing import Any, Optional

import numpy as np
import pandas as pd

from core.models import (
    Action,
    InstrumentType,
    PositionSide,
    PositionState,
    PriceType,
    ProductType,
    Signal,
)
from core.strategy_base import StrategyBase


class EMACrossoverStrategy(StrategyBase):
    """
    Intelligent Position-Aware EMA 9/21 Crossover Strategy (`ema_crossover.py`).

    Core Rules & Quantitative Enhancements:
      1. Indicators (evaluated on confirmed bar `iloc[-2]` vs `iloc[-3]`):
         - Fast EMA: 9-period (`ema_fast`)
         - Slow EMA: 21-period (`ema_slow`)
         - Trend Regime EMA: 50-period (`ema_trend`) + 3-bar slope
         - RSI(14) and ATR(14) for exhaustion and volatility awareness
         - Relative Volume (`rvol`) vs 20-period rolling mean volume
      2. Initial Entry (No Existing Position + Bullish EMA 9 > 21 Crossover):
         - Anti-Chase Filter: Rejects overextended vertical spike candles where price
           is stretched > `max_extension_pct` above EMA(21) with RSI > `max_entry_rsi`.
         - Directly places a `BUY` signal for `base_quantity` shares.
      3. Intelligent Exit / Hold on Bearish EMA 9 < 21 Crossover (Existing LONG Position):
         - Dynamic Peak-Profit Trailing Ratchet: Once unrealized profit reaches
           `trailing_activation_pct` (+2.0%), ratchets a trailing stop at `peak * (1 - trailing_drop_pct)`.
         - Regime-Aware Loss Protection:
           - In a normal/bullish regime (`close >= ema_trend` or flat/rising trend slope),
             holds through shallow dips (`loss_pct < min_loss_exit_pct`, i.e. < 5%) and waits
             for the next BUY signal; exits if loss is in the `5% - 8%+` band.
           - In a confirmed Bear Downtrend (`close < ema_trend` and `ema_trend` falling > `bear_slope_threshold_pct`),
             tightens the bearish crossover exit threshold to `bear_regime_loss_exit_pct` (1.5%)
             to avoid holding a falling knife down to -5%.
         - Profit Harvesting: Exits on a bearish EMA 9 < 21 crossover whenever
           `pnl_pct >= min_profit_exit_pct`.
      4. Smart Scale-In & Rebasing on Subsequent BUY Crossovers While Holding:
         - Requires volume confirmation (`rvol >= volume_increase_ratio` and `vol >= prev_entry_volume * volume_increase_ratio`,
           plus extra confirmation if NIFTY index is bearish).
         - Price-Improvement Gate: Only scales in if the new BUY crossover either:
           (a) Averages down at a meaningful discount (`close <= entry_price * (1 - min_discount_for_scale_in_pct)`), OR
           (b) Pyramids into a confirmed winner (`close >= entry_price * (1 + min_pyramid_profit_pct)`).
         - If volume is not increased (or price improvement gate is not met), holds and
           rebases `rebased_quantity` for the next BUY signal.
    """

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name="ema_crossover", config=config)
        raw_symbols = self.config.get(
            "symbols",
            ["RELIANCE", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "INFY"],
        )
        self.symbols: list[str] = [str(s).upper() for s in raw_symbols]
        self.exchange: str = str(self.config.get("exchange", "NSE")).upper()

        # Unified Swing vs. Intraday mode switch (`intraday: true` or `product: "MIS"`)
        self.intraday: bool = bool(
            self.config.get("intraday", False)
            or str(self.config.get("product", "CNC")).upper() == "MIS"
        )
        self.product: ProductType = (
            ProductType.MIS
            if self.intraday
            else ProductType(str(self.config.get("product", "CNC")).upper())
        )

        self.fast_ema_period: int = max(2, int(self.config.get("fast_ema_period", 9)))
        self.slow_ema_period: int = max(
            self.fast_ema_period + 1,
            int(self.config.get("slow_ema_period", 21)),
        )
        self.trend_ema_period: int = max(
            self.slow_ema_period + 5,
            int(self.config.get("trend_ema_period", 50)),
        )
        self.volume_lookback: int = max(5, int(self.config.get("volume_lookback", 20)))

        self.base_quantity: int = max(1, int(self.config.get("base_quantity", 10)))
        self.add_quantity: int = max(1, int(self.config.get("add_quantity", 10)))
        self.max_scale_ins: int = max(
            0,
            int(self._mode_param("max_scale_ins", swing_default=3, intraday_default=2)),
        )
        self.rebase_step_factor: float = float(self.config.get("rebase_step_factor", 1.25))

        # Volume expansion requirement for adding to an existing position on a BUY signal
        self.volume_increase_ratio: float = float(
            self._mode_param("volume_increase_ratio", swing_default=1.2, intraday_default=1.25)
        )

        # Loss percentage thresholds (Swing: 5%-8% | Intraday: 0.85%-1.5%)
        self.min_loss_exit_pct: float = float(
            self._mode_param("min_loss_exit_pct", swing_default=5.0, intraday_default=0.85)
        )
        self.max_loss_stop_pct: float = float(
            self._mode_param("max_loss_stop_pct", swing_default=8.0, intraday_default=1.50)
        )
        self.min_profit_exit_pct: float = float(
            self._mode_param("min_profit_exit_pct", swing_default=0.5, intraday_default=0.25)
        )

        # Dynamic profit trailing parameters
        self.trailing_activation_pct: float = float(
            self._mode_param("trailing_activation_pct", swing_default=2.0, intraday_default=0.75)
        )
        self.trailing_drop_pct: float = float(
            self._mode_param("trailing_drop_pct", swing_default=0.75, intraday_default=0.28)
        )

        # Regime filter & Smart Scale-In / Anti-Chase parameters
        self.use_regime_filter: bool = bool(self.config.get("use_regime_filter", True))
        self.allow_short: bool = bool(self.config.get("allow_short", self.intraday))
        self.bear_slope_threshold_pct: float = float(
            self._mode_param("bear_slope_threshold_pct", swing_default=-0.20, intraday_default=-0.10)
        )
        self.bear_regime_loss_exit_pct: float = float(
            self._mode_param("bear_regime_loss_exit_pct", swing_default=1.6, intraday_default=0.55)
        )
        self.min_discount_for_scale_in_pct: float = float(
            self._mode_param("min_discount_for_scale_in_pct", swing_default=0.35, intraday_default=0.25)
        )
        self.min_pyramid_profit_pct: float = float(
            self._mode_param("min_pyramid_profit_pct", swing_default=0.80, intraday_default=0.40)
        )
        self.max_extension_pct: float = float(
            self._mode_param("max_extension_pct", swing_default=2.5, intraday_default=1.20)
        )
        self.max_entry_rsi: float = float(self.config.get("max_entry_rsi", 78.0))
        self.min_short_rsi: float = float(self.config.get("min_short_rsi", 22.0))

        # On-command post-crossover catch-up entry parameters (when user spots a recent crossover on chart)
        self.allow_recent_crossover: bool = bool(self.config.get("allow_recent_crossover", False))
        self.recent_crossover_lookback_bars: int = max(
            1, int(self.config.get("recent_crossover_lookback_bars", 8))
        )
        self.post_crossover_tolerance_pct: float = float(
            self._mode_param("post_crossover_tolerance_pct", swing_default=2.0, intraday_default=1.25)
        )

        # Intraday-specific session guardrails (avoid opening 10m noise & late-day dead zone)
        self.intraday_entry_start: str = str(self.config.get("intraday_entry_start", "09:25"))
        self.intraday_entry_cutoff: str = str(self.config.get("intraday_entry_cutoff", "14:45"))
        self.intraday_square_off_time: str = str(self.config.get("intraday_square_off_time", "15:15"))
        self.intraday_min_entry_rvol: float = float(self.config.get("intraday_min_entry_rvol", 1.05))
        self.intraday_min_adx: float = float(self.config.get("intraday_min_adx", 0.0))
        self.intraday_min_ema_spread_pct: float = float(self.config.get("intraday_min_ema_spread_pct", 0.0))
        self.intraday_use_atr_stop: bool = bool(self.config.get("intraday_use_atr_stop", False))
        self.intraday_atr_stop_mult: float = float(self.config.get("intraday_atr_stop_mult", 2.0))
        self.intraday_max_atr_stop_pct: float = float(self.config.get("intraday_max_atr_stop_pct", 3.0))
        self.intraday_breakeven_pct: float = float(self.config.get("intraday_breakeven_pct", 0.0))

        # Pre-Market News Stock opening volatility & gap-up guards + Directional Bias (LONG / SHORT / BOTH)
        self.is_news_stock: bool = bool(self.config.get("is_news_stock", False))
        self.news_stocks: set[str] = {
            str(s).strip().upper() for s in (self.config.get("news_stocks") or []) if str(s).strip()
        }
        self.news_min_opening_wait_minutes: int = max(
            0, int(self.config.get("news_min_opening_wait_minutes", 10))
        )
        self.news_max_gap_up_pct: float = float(self.config.get("news_max_gap_up_pct", 6.5))
        default_news_start_min = 15 + self.news_min_opening_wait_minutes
        default_news_hhmm = f"{9 + (default_news_start_min // 60):02d}:{default_news_start_min % 60:02d}"
        self.news_entry_start: str = str(self.config.get("news_entry_start", default_news_hhmm))
        self.direction_bias: str = str(self.config.get("direction_bias", "BOTH")).strip().upper()
        raw_biases = self.config.get("symbol_biases", {}) or {}
        self.symbol_biases: dict[str, str] = {
            str(k).strip().upper(): str(v).strip().upper() for k, v in raw_biases.items()
        }

        # Per-stock adaptive interval mapping (e.g. {"BAJFINANCE": "15m", "HDFCBANK": "1h"})
        default_tf = "15m" if self.intraday else "1h"
        self.default_interval: str = str(self.config.get("default_interval", default_tf))
        raw_sym_intervals = self.config.get("symbol_intervals", {}) or {}
        self.symbol_intervals: dict[str, str] = (
            {}
            if self.intraday and not self.config.get("intraday_symbol_intervals")
            else {
                str(k).upper(): str(v)
                for k, v in (
                    self.config.get("intraday_symbol_intervals", raw_sym_intervals)
                    if self.intraday
                    else raw_sym_intervals
                ).items()
            }
        )

    def _mode_param(self, key: str, swing_default: Any, intraday_default: Any) -> Any:
        """
        Resolves a parameter based on `self.intraday`:
          - In intraday mode: checks `intraday_<key>` first, else returns `intraday_default`.
          - In swing mode: checks `<key>` first, else returns `swing_default`.
        """
        if self.intraday:
            intraday_key = f"intraday_{key}"
            if intraday_key in self.config:
                return self.config[intraday_key]
            return intraday_default
        return self.config.get(key, swing_default)

    def set_symbol_intervals(self, symbol_interval_map: dict[str, str]) -> None:
        """Updates the per-stock optimal interval map calibrated from the 54-week backtest."""
        self.symbol_intervals = {str(k).upper(): str(v) for k, v in symbol_interval_map.items()}

    def get_interval_for_symbol(self, symbol: str) -> str:
        """Returns the calibrated interval (`15m`, `30m`, or `1h`) for `symbol`."""
        return self.symbol_intervals.get(symbol.upper(), self.default_interval)

    def get_bias_for_symbol(self, symbol: str) -> str:
        """Returns the directional bias (`LONG`, `SHORT`, or `BOTH`) for `symbol`."""
        bias = self.symbol_biases.get(symbol.upper(), self.direction_bias).upper()
        return bias if bias in {"LONG", "SHORT", "BOTH"} else "BOTH"

    def _get_symbol_dataframe(
        self,
        market_data: dict[str, pd.DataFrame],
        symbol: str,
    ) -> Optional[pd.DataFrame]:
        """
        Resolves the OHLCV DataFrame for `symbol`. If a per-stock interval is configured
        and `f"{symbol}:{interval}"` is present in `market_data`, returns that interval's DataFrame;
        otherwise falls back to `market_data.get(symbol)`.
        """
        sym = symbol.upper()
        tf = self.symbol_intervals.get(sym)
        if tf:
            keyed_df = market_data.get(f"{sym}:{tf}")
            if keyed_df is not None and not keyed_df.empty:
                return keyed_df
        return market_data.get(sym)

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        subs = [(sym, self.exchange) for sym in self.symbols]
        subs.append(("NIFTY", "NSE_INDEX"))
        return subs

    def compute_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes EMA(9), EMA(21), EMA(50), 3-bar trend slope, RSI(14), ATR(14), and RVOL.
        If indicators were already precomputed on the full series (`_precomputed` column),
        returns `df` directly for fast walk-forward backtesting.
        """
        if "_precomputed" in df.columns:
            return df

        work = df.copy()
        close = work["close"]
        high = work["high"]
        low = work["low"]

        work["ema_fast"] = close.ewm(span=self.fast_ema_period, adjust=False).mean()
        work["ema_slow"] = close.ewm(span=self.slow_ema_period, adjust=False).mean()
        work["ema_trend"] = close.ewm(span=self.trend_ema_period, adjust=False).mean()

        # 3-bar percentage slope of the trend EMA
        trend_prev = work["ema_trend"].shift(3)
        work["trend_slope_pct"] = np.where(
            trend_prev > 0,
            ((work["ema_trend"] - trend_prev) / trend_prev) * 100.0,
            0.0,
        )

        # Extension above slow EMA (%)
        work["extension_pct"] = np.where(
            work["ema_slow"] > 0,
            ((close - work["ema_slow"]) / work["ema_slow"]) * 100.0,
            0.0,
        )

        # RSI(14)
        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        rs = np.where(loss > 1e-9, gain / loss, 100.0)
        work["rsi"] = 100.0 - (100.0 / (1.0 + rs))

        # ATR(14) & ATR%
        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        work["atr"] = tr.ewm(span=14, adjust=False).mean()
        work["atr_pct"] = np.where(close > 0, (work["atr"] / close) * 100.0, 0.0)

        # ADX(14) for intraday chop / range filtering
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
        atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
        plus_di = 100.0 * pd.Series(plus_dm, index=work.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr14.replace(0.0, np.nan)
        minus_di = 100.0 * pd.Series(minus_dm, index=work.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr14.replace(0.0, np.nan)
        dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)).fillna(0.0)
        work["adx"] = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(0.0)

        # Volume & RVOL
        avg_vol = work["volume"].shift(1).rolling(window=self.volume_lookback, min_periods=5).mean()
        work["avg_volume"] = avg_vol
        work["rvol"] = np.where(avg_vol > 0, work["volume"] / avg_vol, 1.0)
        return work

    @staticmethod
    def _detect_crossover(enriched: pd.DataFrame) -> tuple[bool, bool]:
        """
        Evaluates confirmed candle `iloc[-2]` vs `iloc[-3]`.
        Returns `(bullish_buy_cross, bearish_sell_cross)`.
        """
        curr = enriched.iloc[-2]
        prev = enriched.iloc[-3]

        fast_curr = float(curr["ema_fast"])
        slow_curr = float(curr["ema_slow"])
        fast_prev = float(prev["ema_fast"])
        slow_prev = float(prev["ema_slow"])

        if any(np.isnan(x) for x in (fast_curr, slow_curr, fast_prev, slow_prev)):
            return False, False

        bullish_buy_cross = (fast_curr > slow_curr) and (fast_prev <= slow_prev)
        bearish_sell_cross = (fast_curr < slow_curr) and (fast_prev >= slow_prev)
        return bullish_buy_cross, bearish_sell_cross

    def _detect_recent_or_live_crossover(
        self,
        enriched: pd.DataFrame,
    ) -> tuple[bool, bool, Optional[dict[str, Any]]]:
        """
        When a user identifies a stock that ALREADY made an EMA 9/21 crossover recently
        (on the live candle `iloc[-1]` or within the last `recent_crossover_lookback_bars` candles)
        and commands an entry, checks whether:
          1. EMA(fast) is currently aligned in the crossover direction on the latest candle,
          2. A crossover occurred within `recent_crossover_lookback_bars` (or EMA alignment holds), and
          3. The current price differs from the crossover bar's close by at most `post_crossover_tolerance_pct`.
        """
        n = len(enriched)
        if n < 4:
            return False, False, None

        live_row = enriched.iloc[-1]
        conf_row = enriched.iloc[-2]
        live_close = float(live_row["close"])
        if live_close <= 0:
            return False, False, None

        fast_live = float(live_row["ema_fast"])
        slow_live = float(live_row["ema_slow"])
        fast_conf = float(conf_row["ema_fast"])
        slow_conf = float(conf_row["ema_slow"])

        if any(np.isnan(x) for x in (fast_live, slow_live, fast_conf, slow_conf)):
            return False, False, None

        max_lookback = min(self.recent_crossover_lookback_bars, n - 2)

        # Check Bullish Post-Crossover State (EMA9 > EMA21)
        if fast_live > slow_live and fast_conf >= slow_conf:
            cross_idx: Optional[int] = None
            # Scan from live bar (-1) backwards up to max_lookback bars to find exact crossover candle
            for offset in range(1, max_lookback + 2):
                idx = n - offset
                if idx <= 0:
                    break
                f_c = float(enriched.iloc[idx]["ema_fast"])
                s_c = float(enriched.iloc[idx]["ema_slow"])
                f_p = float(enriched.iloc[idx - 1]["ema_fast"])
                s_p = float(enriched.iloc[idx - 1]["ema_slow"])
                if (f_c > s_c) and (f_p <= s_p):
                    cross_idx = idx
                    break

            if cross_idx is not None:
                cross_close = float(enriched.iloc[cross_idx]["close"])
                bars_ago = (n - 1) - cross_idx
            else:
                # Crossover occurred slightly prior to lookback window; anchor reference to current slow EMA
                cross_close = slow_conf
                bars_ago = max_lookback

            if cross_close > 0:
                diff_pct = ((live_close - cross_close) / cross_close) * 100.0
                if abs(diff_pct) <= self.post_crossover_tolerance_pct:
                    return (
                        True,
                        False,
                        {
                            "is_catchup_entry": True,
                            "bars_since_cross": bars_ago,
                            "crossover_price": round(cross_close, 2),
                            "price_diff_pct": round(diff_pct, 2),
                            "tolerance_pct": self.post_crossover_tolerance_pct,
                        },
                    )

        # Check Bearish Post-Crossover State (EMA9 < EMA21) when shorting is allowed
        if self.allow_short and fast_live < slow_live and fast_conf <= slow_conf:
            cross_idx = None
            for offset in range(1, max_lookback + 2):
                idx = n - offset
                if idx <= 0:
                    break
                f_c = float(enriched.iloc[idx]["ema_fast"])
                s_c = float(enriched.iloc[idx]["ema_slow"])
                f_p = float(enriched.iloc[idx - 1]["ema_fast"])
                s_p = float(enriched.iloc[idx - 1]["ema_slow"])
                if (f_c < s_c) and (f_p >= s_p):
                    cross_idx = idx
                    break

            if cross_idx is not None:
                cross_close = float(enriched.iloc[cross_idx]["close"])
                bars_ago = (n - 1) - cross_idx
            else:
                cross_close = slow_conf
                bars_ago = max_lookback

            if cross_close > 0:
                diff_pct = ((live_close - cross_close) / cross_close) * 100.0
                if abs(diff_pct) <= self.post_crossover_tolerance_pct:
                    return (
                        False,
                        True,
                        {
                            "is_catchup_entry": True,
                            "bars_since_cross": bars_ago,
                            "crossover_price": round(cross_close, 2),
                            "price_diff_pct": round(diff_pct, 2),
                            "tolerance_pct": self.post_crossover_tolerance_pct,
                        },
                    )

        return False, False, None

    def _is_bear_downtrend_regime(self, confirmed_row: pd.Series) -> bool:
        """
        Returns True if the stock is in a confirmed structural downtrend:
        - Price is below EMA(50) (`ema_trend`),
        - Slow EMA(21) is below EMA(50) (or 3-bar trend slope is strongly negative),
        - And EMA(50) is sloping downward.
        """
        if not self.use_regime_filter:
            return False
        close_p = float(confirmed_row["close"])
        ema_slow = float(confirmed_row["ema_slow"])
        ema_trend = float(confirmed_row["ema_trend"])
        slope_pct = float(confirmed_row["trend_slope_pct"])
        if close_p >= ema_trend:
            return False
        return (slope_pct <= self.bear_slope_threshold_pct) or (ema_slow < ema_trend and slope_pct < -0.04)

    def _is_nifty_bullish(
        self,
        market_data: dict[str, pd.DataFrame],
        interval: Optional[str] = None,
    ) -> bool:
        """Checks whether NIFTY index is in a bullish EMA(9) >= EMA(21) state when available."""
        nifty_df = market_data.get(f"NIFTY:{interval}") if interval else None
        if nifty_df is None or nifty_df.empty:
            nifty_df = market_data.get("NIFTY")
        if nifty_df is None or len(nifty_df) < 3:
            return True
        if "_ema_f" in nifty_df.columns and "_ema_s" in nifty_df.columns:
            return bool(nifty_df["_ema_f"].iloc[-2] >= nifty_df["_ema_s"].iloc[-2])
        if not self.validate_dataframe(nifty_df, min_rows=self.slow_ema_period + 3):
            return True
        ema_f = nifty_df["close"].ewm(span=self.fast_ema_period, adjust=False).mean().iloc[-2]
        ema_s = nifty_df["close"].ewm(span=self.slow_ema_period, adjust=False).mean().iloc[-2]
        return bool(ema_f >= ema_s)

    def _compute_rebased_quantity(self, position: PositionState, current_price: float) -> int:
        """
        Rebases the next BUY share quantity when a BUY crossover occurs on weak volume.
        Adjusts the target order size based on the current price discount relative to
        `entry_price` and `rebase_step_factor`, capped at `2 * base_quantity`.
        """
        current_rebased = int(position.metadata.get("rebased_quantity", self.add_quantity))
        price_ratio = (position.entry_price / current_price) if current_price > 0 else 1.0
        scaled = max(
            current_rebased + 1,
            int(round(current_rebased * max(1.0, price_ratio) * self.rebase_step_factor)),
        )
        max_allowed = max(self.base_quantity * 2, self.add_quantity * 2)
        return min(scaled, max_allowed)

    @staticmethod
    def _extract_bar_hhmm(row: pd.Series) -> Optional[str]:
        """Extracts `HH:MM` from a bar's `timestamp` if present; returns None otherwise."""
        if "timestamp" not in row.index or pd.isna(row["timestamp"]):
            return None
        try:
            ts = pd.to_datetime(row["timestamp"])
            return ts.strftime("%H:%M")
        except Exception:
            return None

    def _effective_stop_loss_pct(self, atr_pct: float) -> float:
        """Returns the effective hard stop-loss percentage (widened by ATR in volatile intraday stocks if enabled)."""
        if self.intraday and self.intraday_use_atr_stop and atr_pct > 0:
            atr_stop = min(self.intraday_max_atr_stop_pct, atr_pct * self.intraday_atr_stop_mult)
            return max(self.max_loss_stop_pct, round(atr_stop, 2))
        return self.max_loss_stop_pct

    def _passes_intraday_quality_filter(self, confirmed_row: pd.Series) -> bool:
        """Rejects flat/choppy intraday crossovers using ADX(14) and minimum EMA 9/21 separation."""
        if not self.intraday:
            return True
        if self.intraday_min_adx > 0 and "adx" in confirmed_row.index:
            adx_val = float(confirmed_row["adx"])
            if not np.isnan(adx_val) and adx_val < self.intraday_min_adx:
                return False
        if self.intraday_min_ema_spread_pct > 0:
            ema_f = float(confirmed_row["ema_fast"])
            ema_s = float(confirmed_row["ema_slow"])
            spread_pct = (abs(ema_f - ema_s) / ema_s * 100.0) if ema_s > 0 else 0.0
            if spread_pct < self.intraday_min_ema_spread_pct:
                return False
        return True

    def _is_within_intraday_entry_window(self, confirmed_row: pd.Series) -> bool:
        """
        In intraday mode, avoids the opening 10-minute noise (< 09:25) and
        late-day dead zone (>= 14:45) before 15:15 EOD square-off.
        Returns True if not in intraday mode or if timestamp is unavailable.
        """
        if not self.intraday:
            return True
        hhmm = self._extract_bar_hhmm(confirmed_row)
        if hhmm is None:
            return True
        return self.intraday_entry_start <= hhmm <= self.intraday_entry_cutoff

    def _passes_news_stock_guards(
        self,
        symbol: str,
        enriched: pd.DataFrame,
        confirmed_row: pd.Series,
    ) -> tuple[bool, Optional[str]]:
        """
        Enforces two protective rules for symbols originating from `news_stocks`:
          1. Opening Stabilization: Do not enter before `09:25 IST` (`09:15 + min_opening_wait_minutes`).
          2. Over-Extended Gap-Up Guard: Compare today's opening price against previous day's close;
             if gap-up exceeds `news_max_gap_up_pct` (default 6.5%), skip entry.
        """
        sym = symbol.strip().upper()
        if not self.is_news_stock and sym not in self.news_stocks:
            return True, None

        # 1. Opening Stabilization Wait (default 09:25 IST)
        hhmm = self._extract_bar_hhmm(confirmed_row)
        if hhmm is not None and hhmm < self.news_entry_start:
            return (
                False,
                f"News stock opening wait active until {self.news_entry_start} IST (bar={hhmm})",
            )

        # 2. Over-Extended Gap-Up Guard vs previous session close
        prev_day_close: Optional[float] = None
        today_open: Optional[float] = None

        if "prev_day_close" in confirmed_row.index and not pd.isna(confirmed_row["prev_day_close"]):
            prev_day_close = float(confirmed_row["prev_day_close"])
            today_open = float(confirmed_row["open"])
        elif "timestamp" in enriched.columns:
            try:
                ts_series = pd.to_datetime(enriched["timestamp"])
                dates = ts_series.dt.date
                latest_date = dates.iloc[-1]
                today_mask = dates == latest_date
                prev_mask = dates < latest_date
                if prev_mask.any() and today_mask.any():
                    prev_day_close = float(enriched.loc[prev_mask, "close"].iloc[-1])
                    today_open = float(enriched.loc[today_mask, "open"].iloc[0])
            except Exception:
                pass

        if prev_day_close and prev_day_close > 0 and today_open and today_open > 0:
            gap_up_pct = ((today_open - prev_day_close) / prev_day_close) * 100.0
            if gap_up_pct > self.news_max_gap_up_pct:
                return (
                    False,
                    f"News stock gap-up +{gap_up_pct:.2f}% exceeds {self.news_max_gap_up_pct:.1f}% guard "
                    f"(prev_close=₹{prev_day_close:.2f}, open=₹{today_open:.2f})",
                )

        return True, None

    def generate_signal(
        self,
        market_data: dict[str, pd.DataFrame],
        open_positions: Optional[list[PositionState]] = None,
    ) -> Optional[Signal]:
        """
        Evaluates EMA 9/21 crossovers across configured stock symbols with:
          - Anti-chase extension filter on initial entry
          - Volume confirmation + Discount/Pyramiding price gate on scale-in
          - Automatic BUY quantity rebasing when waiting through low-volume crossovers
        """
        if not self.enabled:
            return None

        min_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)
        pos_by_symbol: dict[str, PositionState] = {}
        if open_positions:
            for pos in open_positions:
                if pos.strategy_name == self.name and pos.side in (PositionSide.LONG, PositionSide.SHORT):
                    pos_by_symbol[pos.symbol.upper()] = pos

        for sym in self.symbols:
            sym_interval = self.get_interval_for_symbol(sym)
            sym_bias = self.get_bias_for_symbol(sym)
            can_long = sym_bias in {"LONG", "BOTH"}
            can_short = (self.allow_short or sym_bias == "SHORT") and (sym_bias in {"SHORT", "BOTH"})
            nifty_bullish = self._is_nifty_bullish(market_data, interval=sym_interval)
            df = self._get_symbol_dataframe(market_data, sym)
            if not self.validate_dataframe(df, min_rows=min_rows):
                continue

            enriched = self.compute_indicators(df)
            existing_pos = pos_by_symbol.get(sym)
            bullish_buy_cross, bearish_sell_cross = self._detect_crossover(enriched)
            catchup_info: Optional[dict[str, Any]] = None
            if (
                not (can_long and bullish_buy_cross)
                and not (can_short and bearish_sell_cross)
                and self.allow_recent_crossover
                and existing_pos is None
            ):
                bullish_buy_cross, bearish_sell_cross, catchup_info = self._detect_recent_or_live_crossover(enriched)

            if not (can_long and bullish_buy_cross) and not (can_short and bearish_sell_cross):
                continue

            confirmed = enriched.iloc[-1] if catchup_info is not None else enriched.iloc[-2]
            close_curr = float(confirmed["close"])
            vol_curr = float(confirmed["volume"])
            avg_vol_curr = float(confirmed["avg_volume"]) if not np.isnan(confirmed["avg_volume"]) else vol_curr
            rvol_curr = float(confirmed["rvol"])
            ema_fast_curr = float(confirmed["ema_fast"])
            ema_slow_curr = float(confirmed["ema_slow"])
            extension_pct = float(confirmed["extension_pct"])
            rsi_curr = float(confirmed["rsi"])
            in_bear_regime = self._is_bear_downtrend_regime(confirmed)

            if close_curr <= 0:
                continue

            # --- BRANCH B: Bidirectional SHORT Entry / Scale-In (Bear Regime or explicit SHORT catalyst bias) ---
            if can_short and bearish_sell_cross:
                if existing_pos is None and (in_bear_regime or sym_bias == "SHORT"):
                    ok_news, news_reject = self._passes_news_stock_guards(sym, enriched, confirmed)
                    if not ok_news:
                        self.logger.info("EMACrossover news guard skipped SHORT %s: %s", sym, news_reject)
                        continue
                    if not self._is_within_intraday_entry_window(confirmed):
                        continue
                    if not self._passes_intraday_quality_filter(confirmed):
                        continue
                    if self.intraday and catchup_info is None and rvol_curr < self.intraday_min_entry_rvol:
                        continue
                    if extension_pct < -self.max_extension_pct and rsi_curr < self.min_short_rsi:
                        continue
                    eff_sl_pct = self._effective_stop_loss_pct(
                        float(confirmed["atr_pct"]) if "atr_pct" in confirmed.index else 0.0
                    )
                    stop_loss = round(close_curr * (1.0 + eff_sl_pct / 100.0), 2)
                    meta_short: dict[str, Any] = {
                        "is_scale_in": False,
                        "scale_in_count": 0,
                        "entry_volume": vol_curr,
                        "rebased_quantity": self.add_quantity,
                        "held_through_sell_cross": False,
                        "ema_fast": round(ema_fast_curr, 2),
                        "ema_slow": round(ema_slow_curr, 2),
                        "rvol": round(rvol_curr, 2),
                        "interval": sym_interval,
                    }
                    if catchup_info:
                        meta_short.update(catchup_info)
                        short_reason = (
                            f"Post-crossover SHORT entry on {sym} ({sym_interval}): "
                            f"EMA{self.fast_ema_period}={ema_fast_curr:.2f} < EMA{self.slow_ema_period}={ema_slow_curr:.2f} "
                            f"at ₹{close_curr:.2f} ({catchup_info['bars_since_cross']} bars after crossover @ ₹{catchup_info['crossover_price']:.2f}, "
                            f"diff={catchup_info['price_diff_pct']:+.2f}% within ±{catchup_info['tolerance_pct']:.2f}%)"
                        )
                    else:
                        short_reason = (
                            f"Initial SHORT EMA({self.fast_ema_period}/{self.slow_ema_period}) bearish crossover in Bear Regime on {sym}: "
                            f"EMA{self.fast_ema_period}={ema_fast_curr:.2f} < EMA{self.slow_ema_period}={ema_slow_curr:.2f} "
                            f"at close={close_curr:.2f} (RVOL={rvol_curr:.2f}x, RSI={rsi_curr:.1f})"
                        )
                    return Signal(
                        strategy_name=self.name,
                        symbol=sym,
                        exchange=self.exchange,
                        action=Action.SELL,
                        instrument_type=InstrumentType.EQUITY,
                        quantity=self.base_quantity,
                        price_type=PriceType.MARKET,
                        product=self.product,
                        reference_price=close_curr,
                        stop_loss=stop_loss,
                        confidence=min(1.0, max(0.5, rvol_curr / 2.0)),
                        reason=short_reason,
                        metadata=meta_short,
                    )
                elif existing_pos is not None and existing_pos.side == PositionSide.SHORT:
                    scale_in_count = int(existing_pos.metadata.get("scale_in_count", 0))
                    if scale_in_count >= self.max_scale_ins:
                        continue
                    prev_entry_vol = float(existing_pos.metadata.get("entry_volume", avg_vol_curr) or avg_vol_curr)
                    volume_increased = (
                        rvol_curr >= self.volume_increase_ratio
                        and vol_curr >= (prev_entry_vol * self.volume_increase_ratio)
                    )
                    # For SHORT: price > entry_price is averaging at a better (higher) short price; price < entry_price is pyramiding profit
                    short_gain_pct = ((existing_pos.entry_price - close_curr) / existing_pos.entry_price) * 100.0
                    qualifies_better_short = short_gain_pct <= -self.min_discount_for_scale_in_pct
                    qualifies_short_pyramid = short_gain_pct >= self.min_pyramid_profit_pct
                    if volume_increased and (qualifies_better_short or qualifies_short_pyramid):
                        order_qty = int(existing_pos.metadata.get("rebased_quantity", self.add_quantity))
                        stop_loss = round(close_curr * (1.0 + self.max_loss_stop_pct / 100.0), 2)
                        return Signal(
                            strategy_name=self.name,
                            symbol=sym,
                            exchange=self.exchange,
                            action=Action.SELL,
                            instrument_type=InstrumentType.EQUITY,
                            quantity=order_qty,
                            price_type=PriceType.MARKET,
                            product=self.product,
                            reference_price=close_curr,
                            stop_loss=stop_loss,
                            confidence=min(1.0, rvol_curr / (self.volume_increase_ratio * 1.5)),
                            reason=(
                                f"Scale-in SHORT EMA({self.fast_ema_period}/{self.slow_ema_period}) on {sym}: "
                                f"adding {order_qty} short shares at {close_curr:.2f} (avg={existing_pos.entry_price:.2f})"
                            ),
                            metadata={
                                "is_scale_in": True,
                                "position_id": existing_pos.position_id,
                                "scale_in_count": scale_in_count + 1,
                                "entry_volume": vol_curr,
                                "rebased_quantity": self.add_quantity,
                                "held_through_sell_cross": False,
                                "ema_fast": round(ema_fast_curr, 2),
                                "ema_slow": round(ema_slow_curr, 2),
                                "rvol": round(rvol_curr, 2),
                            },
                        )
                    else:
                        new_rebased = self._compute_rebased_quantity(existing_pos, close_curr)
                        existing_pos.metadata["rebased_quantity"] = new_rebased
                continue

            if not (can_long and bullish_buy_cross):
                continue

            # Case 1: No existing position -> Direct BUY (subject to Anti-Chase & Regime sanity check)
            if existing_pos is None:
                ok_news, news_reject = self._passes_news_stock_guards(sym, enriched, confirmed)
                if not ok_news:
                    self.logger.info("EMACrossover news guard skipped %s: %s", sym, news_reject)
                    continue
                if not self._is_within_intraday_entry_window(confirmed):
                    continue
                if not self._passes_intraday_quality_filter(confirmed):
                    continue
                if self.intraday and catchup_info is None and rvol_curr < self.intraday_min_entry_rvol:
                    continue
                # When bidirectional shorting is enabled, do not open LONG positions in a confirmed Bear Downtrend
                if self.allow_short and in_bear_regime:
                    continue
                if extension_pct > self.max_extension_pct and rsi_curr > self.max_entry_rsi:
                    self.logger.info(
                        "EMACrossover anti-chase filter skipped overextended entry on %s (ext=+%.2f%%, RSI=%.1f)",
                        sym,
                        extension_pct,
                        rsi_curr,
                    )
                    continue

                # In a steep bear downtrend regime, require at least 1.15x RVOL to initiate a counter-trend long
                if in_bear_regime and catchup_info is None and rvol_curr < 1.15:
                    continue

                eff_sl_pct = self._effective_stop_loss_pct(
                    float(confirmed["atr_pct"]) if "atr_pct" in confirmed.index else 0.0
                )
                stop_loss = round(close_curr * (1.0 - eff_sl_pct / 100.0), 2)
                meta_long: dict[str, Any] = {
                    "is_scale_in": False,
                    "scale_in_count": 0,
                    "entry_volume": vol_curr,
                    "rebased_quantity": self.add_quantity,
                    "held_through_sell_cross": False,
                    "ema_fast": round(ema_fast_curr, 2),
                    "ema_slow": round(ema_slow_curr, 2),
                    "rvol": round(rvol_curr, 2),
                    "interval": sym_interval,
                }
                if catchup_info:
                    meta_long.update(catchup_info)
                    long_reason = (
                        f"Post-crossover entry on {sym} ({sym_interval}): "
                        f"EMA{self.fast_ema_period}={ema_fast_curr:.2f} > EMA{self.slow_ema_period}={ema_slow_curr:.2f} "
                        f"at ₹{close_curr:.2f} ({catchup_info['bars_since_cross']} bars after crossover @ ₹{catchup_info['crossover_price']:.2f}, "
                        f"diff={catchup_info['price_diff_pct']:+.2f}% within ±{catchup_info['tolerance_pct']:.2f}%)"
                    )
                else:
                    long_reason = (
                        f"Initial EMA({self.fast_ema_period}/{self.slow_ema_period}) bullish crossover on {sym}: "
                        f"EMA{self.fast_ema_period}={ema_fast_curr:.2f} > EMA{self.slow_ema_period}={ema_slow_curr:.2f} "
                        f"at close={close_curr:.2f} (RVOL={rvol_curr:.2f}x, RSI={rsi_curr:.1f})"
                    )
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.base_quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_curr,
                    stop_loss=stop_loss,
                    confidence=min(1.0, max(0.5, rvol_curr / 2.0)),
                    reason=long_reason,
                    metadata=meta_long,
                )

            # Case 2: Existing LONG position exists when a new BUY crossover occurs
            if existing_pos.side != PositionSide.LONG:
                continue
            scale_in_count = int(existing_pos.metadata.get("scale_in_count", 0))
            if scale_in_count >= self.max_scale_ins:
                continue

            # Never average down into a confirmed falling-knife bear regime
            if in_bear_regime and close_curr < existing_pos.entry_price:
                new_rebased_qty = self._compute_rebased_quantity(existing_pos, close_curr)
                existing_pos.metadata["rebased_quantity"] = new_rebased_qty
                continue

            prev_entry_vol = float(existing_pos.metadata.get("entry_volume", avg_vol_curr) or avg_vol_curr)
            required_vol_ratio = self.volume_increase_ratio * (1.0 if nifty_bullish else 1.2)
            volume_increased = (
                rvol_curr >= required_vol_ratio
                and vol_curr >= (prev_entry_vol * self.volume_increase_ratio)
            )

            # Smart Price Improvement Gate: either averaging down at a discount OR pyramiding in profit
            price_diff_pct = ((close_curr - existing_pos.entry_price) / existing_pos.entry_price) * 100.0
            qualifies_discount = price_diff_pct <= -self.min_discount_for_scale_in_pct
            qualifies_pyramid = price_diff_pct >= self.min_pyramid_profit_pct

            if volume_increased and (qualifies_discount or qualifies_pyramid):
                order_qty = int(existing_pos.metadata.get("rebased_quantity", self.add_quantity))
                stop_loss = round(close_curr * (1.0 - self.max_loss_stop_pct / 100.0), 2)
                mode_label = "Discount-Add" if qualifies_discount else "Profit-Pyramid"
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=order_qty,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_curr,
                    stop_loss=stop_loss,
                    confidence=min(1.0, rvol_curr / (required_vol_ratio * 1.5)),
                    reason=(
                        f"Scale-in [{mode_label}] EMA({self.fast_ema_period}/{self.slow_ema_period}) BUY on {sym}: "
                        f"vol={vol_curr:.0f} (RVOL={rvol_curr:.2f}x) at {close_curr:.2f} vs avg={existing_pos.entry_price:.2f} "
                        f"({price_diff_pct:+.2f}%) -> adding {order_qty} shares"
                    ),
                    metadata={
                        "is_scale_in": True,
                        "position_id": existing_pos.position_id,
                        "scale_in_count": scale_in_count + 1,
                        "entry_volume": vol_curr,
                        "rebased_quantity": self.add_quantity,
                        "held_through_sell_cross": False,
                        "ema_fast": round(ema_fast_curr, 2),
                        "ema_slow": round(ema_slow_curr, 2),
                        "rvol": round(rvol_curr, 2),
                    },
                )
            else:
                # Volume not increased or price hasn't moved enough -> wait and rebase BUY amount
                new_rebased_qty = self._compute_rebased_quantity(existing_pos, close_curr)
                existing_pos.metadata["rebased_quantity"] = new_rebased_qty
                existing_pos.metadata["last_rebased_at_price"] = round(close_curr, 2)
                self.logger.info(
                    "EMACrossover BUY signal on %s held for rebase (vol=%.0f, RVOL=%.2fx, price_diff=%+.2f%%): "
                    "rebased next BUY quantity to %d shares.",
                    sym,
                    vol_curr,
                    rvol_curr,
                    price_diff_pct,
                    new_rebased_qty,
                )

        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Evaluates whether an active LONG stock position should be sold or held:
          1. Hard catastrophe loss stop (`loss_pct >= max_loss_stop_pct`, 8%).
          2. Dynamic Peak-Profit Trailing Ratchet (`peak_gain_pct >= trailing_activation_pct`, 2%).
          3. On a confirmed bearish EMA 9 < 21 SELL crossover (`iloc[-2]`):
             - Normal/Bull Regime:
               * If loss >= `min_loss_exit_pct` (5%–8% band) -> SELL.
               * If loss < `min_loss_exit_pct` (< 5%) -> HOLD and wait for next BUY signal.
             - Confirmed Bear Downtrend Regime (`close < EMA50` and falling slope):
               * Tightens loss cut threshold to `bear_regime_loss_exit_pct` (1.6%) to prevent riding a crash to -5%.
             - Profitable position (`pnl_pct >= min_profit_exit_pct`) -> SELL to harvest gains.
        """
        df = self._get_symbol_dataframe(market_data, position.symbol)
        min_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)

        live_price = position.current_price
        if df is not None and not df.empty and "close" in df.columns:
            live_price = float(df["close"].iloc[-1])
            if self.intraday:
                live_hhmm = self._extract_bar_hhmm(df.iloc[-1])
                if live_hhmm is not None and live_hhmm >= self.intraday_square_off_time:
                    self.logger.info(
                        "EMACrossover intraday EOD square-off triggered on %s (%s) at %s",
                        position.symbol,
                        position.side.value,
                        live_hhmm,
                    )
                    return True

        if position.entry_price <= 0 or live_price <= 0:
            return False

        is_short = position.side == PositionSide.SHORT
        if is_short:
            pnl_pct = ((position.entry_price - live_price) / position.entry_price) * 100.0
        else:
            pnl_pct = ((live_price - position.entry_price) / position.entry_price) * 100.0
        loss_pct = -pnl_pct

        # Compute ATR-adaptive hard stop-loss floor when enabled
        atr_pct_curr = 0.0
        if self.intraday and self.intraday_use_atr_stop and self.validate_dataframe(df, min_rows=min_rows):
            enr_sl = self.compute_indicators(df)
            if "atr_pct" in enr_sl.columns:
                atr_pct_curr = float(enr_sl["atr_pct"].iloc[-2])
        eff_hard_stop_pct = self._effective_stop_loss_pct(atr_pct_curr)

        # 1. Hard catastrophe loss limit (ATR-adaptive in intraday when enabled)
        if loss_pct >= eff_hard_stop_pct:
            position.metadata["last_exit_reason"] = f"Hard Stop Loss (-{loss_pct:.2f}% >= {eff_hard_stop_pct:.2f}%)"
            self.logger.warning(
                "EMACrossover hard stop loss triggered on %s (%s): loss=%.2f%% >= eff_stop=%.2f%% (entry=%.2f, curr=%.2f)",
                position.symbol,
                position.side.value,
                loss_pct,
                eff_hard_stop_pct,
                position.entry_price,
                live_price,
            )
            return True

        # 2. Intraday Breakeven Protection & Dynamic Profit-Lock Trailing Stop
        if is_short:
            trough_price = min(position.lowest_price if position.lowest_price > 0 else live_price, live_price)
            peak_gain_pct = ((position.entry_price - trough_price) / position.entry_price) * 100.0
            if self.intraday and self.intraday_breakeven_pct > 0 and peak_gain_pct >= self.intraday_breakeven_pct:
                be_stop = round(position.entry_price * 0.999, 2)
                if position.stop_loss is None or be_stop < position.stop_loss:
                    position.stop_loss = be_stop
                    position.metadata["breakeven_locked"] = True
                if live_price >= be_stop:
                    position.metadata["last_exit_reason"] = f"Intraday Breakeven Stop @ ₹{be_stop:.2f}"
                    return True
            if self.trailing_activation_pct > 0 and peak_gain_pct >= self.trailing_activation_pct:
                trail_stop_price = round(trough_price * (1.0 + self.trailing_drop_pct / 100.0), 2)
                if position.trailing_stop is None or trail_stop_price < position.trailing_stop:
                    position.trailing_stop = trail_stop_price
                if live_price >= position.trailing_stop and pnl_pct > 0:
                    position.metadata["last_exit_reason"] = f"Trailing Profit Lock (+{pnl_pct:.2f}%)"
                    return True
        else:
            peak_price = max(position.highest_price, live_price)
            peak_gain_pct = ((peak_price - position.entry_price) / position.entry_price) * 100.0
            if self.intraday and self.intraday_breakeven_pct > 0 and peak_gain_pct >= self.intraday_breakeven_pct:
                be_stop = round(position.entry_price * 1.001, 2)
                if position.stop_loss is None or be_stop > position.stop_loss:
                    position.stop_loss = be_stop
                    position.metadata["breakeven_locked"] = True
                if live_price <= be_stop:
                    position.metadata["last_exit_reason"] = f"Intraday Breakeven Stop @ ₹{be_stop:.2f}"
                    return True
            if self.trailing_activation_pct > 0 and peak_gain_pct >= self.trailing_activation_pct:
                trail_stop_price = round(peak_price * (1.0 - self.trailing_drop_pct / 100.0), 2)
                if position.trailing_stop is None or trail_stop_price > position.trailing_stop:
                    position.trailing_stop = trail_stop_price
                if live_price <= position.trailing_stop and pnl_pct > 0:
                    position.metadata["last_exit_reason"] = f"Trailing Profit Lock (+{pnl_pct:.2f}%)"
                    self.logger.info(
                        "EMACrossover trailing profit lock hit on %s: price=%.2f <= trail=%.2f (peak=%.2f, entry=%.2f, gain=+%.2f%%)",
                        position.symbol,
                        live_price,
                        position.trailing_stop,
                        peak_price,
                        position.entry_price,
                        pnl_pct,
                    )
                    return True

        if not self.validate_dataframe(df, min_rows=min_rows):
            return False

        enriched = self.compute_indicators(df)
        bullish_buy_cross, bearish_sell_cross = self._detect_crossover(enriched)

        if is_short:
            if not bullish_buy_cross:
                return False
            confirmed_row = enriched.iloc[-2]
            confirmed_close = float(confirmed_row["close"])
            confirmed_pnl_pct = ((position.entry_price - confirmed_close) / position.entry_price) * 100.0
            confirmed_loss_pct = -confirmed_pnl_pct
            in_bear_regime = self._is_bear_downtrend_regime(confirmed_row)
            effective_loss_threshold = (
                self.min_loss_exit_pct if in_bear_regime else min(self.min_loss_exit_pct, self.bear_regime_loss_exit_pct)
            )
            if confirmed_loss_pct >= effective_loss_threshold or confirmed_pnl_pct >= self.min_profit_exit_pct:
                return True
            position.metadata["held_through_sell_cross"] = True
            return False

        if not bearish_sell_cross:
            return False

        confirmed_row = enriched.iloc[-2]
        confirmed_close = float(confirmed_row["close"])
        confirmed_pnl_pct = ((confirmed_close - position.entry_price) / position.entry_price) * 100.0
        confirmed_loss_pct = -confirmed_pnl_pct
        in_bear_regime = self._is_bear_downtrend_regime(confirmed_row)

        effective_loss_threshold = (
            min(self.min_loss_exit_pct, self.bear_regime_loss_exit_pct)
            if in_bear_regime
            else self.min_loss_exit_pct
        )

        # 3. Bearish EMA 9 < 21 SELL crossover with loss exceeding regime threshold -> SELL
        if confirmed_loss_pct >= effective_loss_threshold:
            self.logger.info(
                "EMACrossover SELL signal on %s with loss %.2f%% >= %.2f%% (bear_regime=%s): exiting at %.2f (entry=%.2f)",
                position.symbol,
                confirmed_loss_pct,
                effective_loss_threshold,
                in_bear_regime,
                confirmed_close,
                position.entry_price,
            )
            return True

        # 4. Bearish EMA 9 < 21 SELL crossover while in profit -> SELL to harvest gains
        if confirmed_pnl_pct >= self.min_profit_exit_pct:
            self.logger.info(
                "EMACrossover SELL signal on %s in profit (+%.2f%% >= +%.2f%%): booking profit at %.2f (entry=%.2f)",
                position.symbol,
                confirmed_pnl_pct,
                self.min_profit_exit_pct,
                confirmed_close,
                position.entry_price,
            )
            return True

        # 5. Bearish EMA 9 < 21 SELL crossover with small loss (< threshold) -> HOLD and wait for next BUY signal
        position.metadata["held_through_sell_cross"] = True
        position.metadata["last_held_loss_pct"] = round(confirmed_loss_pct, 2)
        self.logger.info(
            "EMACrossover SELL signal on %s with small loss (%.2f%% < %.2f%% threshold): "
            "HOLDING %d shares (entry=%.2f, close=%.2f) and waiting for next BUY crossover.",
            position.symbol,
            max(0.0, confirmed_loss_pct),
            effective_loss_threshold,
            position.quantity,
            position.entry_price,
            confirmed_close,
        )
        return False

    def format_market_status(
        self,
        market_data: dict[str, pd.DataFrame],
        open_positions: Optional[list[PositionState]] = None,
    ) -> list[str]:
        """
        Builds concise, human-readable 1-line status summaries per symbol for live terminal logging.
        """
        min_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)
        pos_by_sym = {
            p.symbol.upper(): p
            for p in (open_positions or [])
            if p.strategy_name == self.name
        }
        lines: list[str] = []
        for sym in self.symbols:
            tf = self.get_interval_for_symbol(sym)
            df = self._get_symbol_dataframe(market_data, sym)
            if not self.validate_dataframe(df, min_rows=min_rows):
                rows_count = 0 if df is None else len(df)
                lines.append(f"[{sym} | {tf}] Waiting for warmup bars ({rows_count}/{min_rows})")
                continue

            enriched = self.compute_indicators(df)
            bull_cross, bear_cross = self._detect_crossover(enriched)
            confirmed = enriched.iloc[-2]
            live_ltp = float(enriched.iloc[-1]["close"])
            ema_f = float(confirmed["ema_fast"])
            ema_s = float(confirmed["ema_slow"])
            ema_t = float(confirmed["ema_trend"])
            rsi_val = float(confirmed["rsi"])
            rvol_val = float(confirmed["rvol"])
            spread_pct = ((ema_f - ema_s) / ema_s * 100.0) if ema_s > 0 else 0.0
            trend_lbl = "BULL" if ema_f > ema_s else "BEAR"
            regime_lbl = "BEAR_REGIME" if self._is_bear_downtrend_regime(confirmed) else "BULL/NORMAL"
            bar_hhmm = self._extract_bar_hhmm(confirmed) or "--:--"

            pos = pos_by_sym.get(sym)
            if pos is not None:
                pos_str = f"{pos.side.value}({pos.quantity}@{pos.entry_price:.2f}, uPnL={pos.unrealized_pnl:+.2f})"
            else:
                pos_str = "FLAT"

            if bull_cross:
                if self.intraday and not self._is_within_intraday_entry_window(confirmed):
                    status_note = f"SKIP BUY (outside {self.intraday_entry_start}-{self.intraday_entry_cutoff})"
                elif self.intraday and rvol_val < self.intraday_min_entry_rvol:
                    status_note = f"SKIP BUY (RVOL {rvol_val:.2f}x < {self.intraday_min_entry_rvol:.2f}x)"
                else:
                    status_note = "TRIGGER: BULLISH CROSSOVER"
            elif bear_cross:
                status_note = "TRIGGER: BEARISH CROSSOVER"
            else:
                status_note = "WAIT (no crossover)"

            lines.append(
                f"[{sym} | {tf} | {bar_hhmm}] LTP={live_ltp:.2f} | "
                f"EMA9={ema_f:.2f} vs EMA21={ema_s:.2f} ({trend_lbl} {spread_pct:+.2f}%) | "
                f"EMA50={ema_t:.2f} ({regime_lbl}) | RSI={rsi_val:.1f} | RVOL={rvol_val:.2f}x | "
                f"Pos={pos_str} | {status_note}"
            )
        return lines
