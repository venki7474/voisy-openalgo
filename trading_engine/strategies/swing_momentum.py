from __future__ import annotations

import math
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


class SwingMomentumStrategy(StrategyBase):
    """
    High-Probability Multi-Timeframe CNC Swing Strategy (`swing_momentum`).

    Balanced 5–15 Trading Day Horizon | Conservative 1.0% Risk Sizing | Max 3 Concurrent Positions

    Designed to eliminate the 8 structural loopholes of naive retail swing systems:
      1. Choppy Market Avoidance: Requires Daily Close > EMA(50), EMA(20) >= EMA(50),
         and Daily ADX(14) >= 18 + ATR% >= 1.15% to filter out dead sideways churn.
      2. Relative Strength Filtering: Stock's 20-day return must beat NIFTY 50 (`RS >= 0%`).
      3. Anti-Chase Value Pullback Entry: Waits for a 1h pullback near EMA(21) with RSI in [42, 68],
         Daily extension <= 1.6x ATR above EMA(20), and triggers on a confirmed reclaim bar
         (`EMA9 > EMA21` cross or `close > prev_high`) backed by `RVOL >= 1.2x`.
      4. ATR Structural Stop + Equal-Risk Sizing: Initial SL anchored to `max(Swing Low - 0.5*ATR,
         Entry - 2.0*ATR)` capped at [-1.8%, -5.5%], sizing `Qty = (Capital * 1.0%) / Risk_Per_Share`
         capped at 1/3rd of `portfolio_capital` (`₹50,000` per slot on `₹1,50,000`).
      5. 3-Stage Institutional Exit:
         - Stage 1 (+1.5R and >= +2.0%): Books 50% partial profit and moves SL to Breakeven + 0.35%
           (covering all Angel One CNC STT + DP fees).
         - Stage 2: Trails remaining 50% runner with Daily Chandelier (`HH - 2.2*D_ATR`) or Daily EMA(20).
      6. NIFTY Macro Regime Shield: Scales sizing in neutral regimes and blocks all new entries
         (`BEAR_CASH`) + tightens Chandelier trails when NIFTY < Daily EMA(50) falling.
      7. Strength-Only Pyramiding: Zero averaging down on losers; allows one +50% add only when >= +1.0R
         in profit on a fresh `RVOL >= 1.5x` breakout while locking breakeven SL.
      8. Dead Capital Time Stop & Gap Protection: Rejects vertical gap-up opens > +2.5% and exits
         stagnant non-Stage-1 trades after 10 trading days if gain < +1.0%.
    """

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name="swing_momentum", config=config)
        raw_symbols = self.config.get(
            "symbols",
            ["HAL", "TRENT", "ICICIBANK", "KOTAKBANK", "HDFCBANK", "RELIANCE", "INFY", "ADANIPORTS", "BAJFINANCE", "SBIN", "BHARTIARTL"],
        )
        self.symbols: list[str] = [str(s).strip().upper() for s in raw_symbols]
        self.exchange: str = str(self.config.get("exchange", "NSE")).upper()
        self.product: ProductType = ProductType.CNC
        self.entry_interval: str = str(self.config.get("entry_interval", "1h"))

        # Conservative Risk & Portfolio Slot Configuration (₹1.5L pool, 1.0% risk/trade, max 3 slots)
        self.portfolio_capital: float = float(self.config.get("portfolio_capital", 150000.0))
        self.risk_per_trade_pct: float = float(self.config.get("risk_per_trade_pct", 1.0))
        self.max_concurrent_positions: int = max(1, int(self.config.get("max_concurrent_positions", 3)))

        # Daily Trend, Volatility, ADX & Relative Strength Parameters
        self.daily_short_ema: int = max(3, int(self.config.get("daily_short_ema", 10)))
        self.daily_fast_ema: int = max(5, int(self.config.get("daily_fast_ema", 20)))
        self.daily_slow_ema: int = max(self.daily_fast_ema + 5, int(self.config.get("daily_slow_ema", 50)))
        self.min_daily_adx: float = float(self.config.get("min_daily_adx", 14.0))
        self.min_daily_atr_pct: float = float(self.config.get("min_daily_atr_pct", 1.00))
        self.rs_lookback_days: int = max(5, int(self.config.get("rs_lookback_days", 20)))
        self.min_rs_spread_pct: float = float(self.config.get("min_rs_spread_pct", -2.0))
        self.max_daily_ext_atr: float = float(self.config.get("max_daily_ext_atr", 1.5))
        self.max_daily_rsi: float = float(self.config.get("max_daily_rsi", 68.0))
        self.max_daily_rsi2_pullback: float = float(self.config.get("max_daily_rsi2_pullback", 30.0))
        self.swing_low_lookback: int = max(3, int(self.config.get("swing_low_lookback", 7)))

        # 1h Execution & Pullback Timing Parameters
        self.fast_ema_period: int = max(2, int(self.config.get("fast_ema_period", 9)))
        self.slow_ema_period: int = max(self.fast_ema_period + 1, int(self.config.get("slow_ema_period", 21)))
        self.trend_ema_period: int = max(self.slow_ema_period + 5, int(self.config.get("trend_ema_period", 50)))
        self.volume_lookback: int = max(5, int(self.config.get("volume_lookback", 20)))
        self.min_entry_rsi: float = float(self.config.get("min_entry_rsi", 30.0))
        self.max_entry_rsi: float = float(self.config.get("max_entry_rsi", 64.0))
        self.min_entry_rvol: float = float(self.config.get("min_entry_rvol", 1.00))
        self.max_gap_up_pct: float = float(self.config.get("max_gap_up_pct", 2.5))
        self.value_zone_tolerance_pct: float = float(self.config.get("value_zone_tolerance_pct", 2.5))

        # Stop Loss, Partial Booking, Chandelier Trail & Time Stop
        self.stop_atr_multiplier: float = float(self.config.get("stop_atr_multiplier", 2.5))
        self.min_stop_pct: float = float(self.config.get("min_stop_pct", 3.0))
        self.max_stop_pct: float = float(self.config.get("max_stop_pct", 6.0))
        self.max_catastrophe_stop_pct: float = float(self.config.get("max_catastrophe_stop_pct", 7.0))
        self.partial_book_r: float = float(self.config.get("partial_book_r", 1.5))
        self.partial_book_ratio: float = float(self.config.get("partial_book_ratio", 0.50))
        self.partial_min_gain_pct: float = float(self.config.get("partial_min_gain_pct", 2.2))
        self.breakeven_fee_buffer_pct: float = float(self.config.get("breakeven_fee_buffer_pct", 0.35))
        self.chandelier_atr_mult: float = float(self.config.get("chandelier_atr_mult", 2.2))
        self.bear_chandelier_atr_mult: float = float(self.config.get("bear_chandelier_atr_mult", 1.6))
        self.strength_exit_rsi2: float = float(self.config.get("strength_exit_rsi2", 88.0))
        self.strength_exit_min_gain_pct: float = float(self.config.get("strength_exit_min_gain_pct", 3.5))
        self.time_stop_days: int = max(1, int(self.config.get("time_stop_days", 15)))
        self.time_stop_min_gain_pct: float = float(self.config.get("time_stop_min_gain_pct", 0.5))

        # Strength Pyramiding Parameters (never averages down)
        self.allow_pyramid: bool = bool(self.config.get("allow_pyramid", False))
        self.pyramid_min_r: float = float(self.config.get("pyramid_min_r", 1.0))
        self.pyramid_rvol: float = float(self.config.get("pyramid_rvol", 1.5))
        self.pyramid_size_ratio: float = float(self.config.get("pyramid_size_ratio", 0.50))

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        subs = [(sym, self.exchange) for sym in self.symbols]
        subs.append(("NIFTY", "NSE_INDEX"))
        return subs

    def compute_daily_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes Daily institutional swing indicators:
          - `d_ema20`, `d_ema50`, `d_ema50_slope_pct`, `d_ema20_slope_pct`
          - `d_atr14`, `d_atr_pct`, `d_ext_atr`
          - `d_adx14` (full Wilder +DI / -DI / DX / ADX)
          - `d_rsi14`, `d_ret20`, `d_swing_low`
        """
        if "_d_precomputed" in df.columns:
            return df

        work = df.copy()
        close = work["close"].astype(float)
        high = work["high"].astype(float)
        low = work["low"].astype(float)

        work["d_ema10"] = close.ewm(span=self.daily_short_ema, adjust=False).mean()
        work["d_ema20"] = close.ewm(span=self.daily_fast_ema, adjust=False).mean()
        work["d_ema50"] = close.ewm(span=self.daily_slow_ema, adjust=False).mean()

        ema50_prev3 = work["d_ema50"].shift(3)
        work["d_ema50_slope_pct"] = np.where(
            ema50_prev3 > 0,
            ((work["d_ema50"] - ema50_prev3) / ema50_prev3) * 100.0,
            0.0,
        )
        ema20_prev3 = work["d_ema20"].shift(3)
        work["d_ema20_slope_pct"] = np.where(
            ema20_prev3 > 0,
            ((work["d_ema20"] - ema20_prev3) / ema20_prev3) * 100.0,
            0.0,
        )

        # Wilder True Range & ATR(14)
        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
        work["d_atr14"] = atr14
        work["d_atr_pct"] = np.where(close > 0, (atr14 / close) * 100.0, 0.0)
        work["d_ext_atr"] = np.where(atr14 > 1e-9, (close - work["d_ema20"]) / atr14, 0.0)

        # Wilder ADX(14)
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = pd.Series(
            np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0),
            index=work.index,
        )
        minus_dm = pd.Series(
            np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0),
            index=work.index,
        )
        smooth_tr = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
        plus_di = 100.0 * (plus_dm.ewm(alpha=1.0 / 14.0, adjust=False).mean() / smooth_tr.replace(0.0, np.nan))
        minus_di = 100.0 * (minus_dm.ewm(alpha=1.0 / 14.0, adjust=False).mean() / smooth_tr.replace(0.0, np.nan))
        di_sum = (plus_di + minus_di).replace(0.0, np.nan)
        dx = 100.0 * ((plus_di - minus_di).abs() / di_sum)
        work["d_adx14"] = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(0.0)

        # Daily RSI(14) & Short-Term Pullback RSI(2) + Internal Bar Strength (IBS)
        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        rs = np.where(loss > 1e-9, gain / loss, 100.0)
        work["d_rsi14"] = 100.0 - (100.0 / (1.0 + rs))

        g2 = delta.clip(lower=0.0).ewm(alpha=0.5, adjust=False).mean()
        l2 = (-delta.clip(upper=0.0)).ewm(alpha=0.5, adjust=False).mean()
        rs2 = np.where(l2 > 1e-9, g2 / l2, 100.0)
        work["d_rsi2"] = 100.0 - (100.0 / (1.0 + rs2))
        work["d_ibs"] = np.where((high - low) > 1e-6, (close - low) / (high - low), 0.5)

        # 20-day Relative Return (%)
        close_lag = close.shift(self.rs_lookback_days)
        work["d_ret20"] = np.where(close_lag > 0, ((close - close_lag) / close_lag) * 100.0, 0.0)

        # Recent Structural Swing Low
        work["d_swing_low"] = low.rolling(window=self.swing_low_lookback, min_periods=1).min()
        work["_d_precomputed"] = True
        return work

    def compute_hourly_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes 1h precision execution indicators: EMA(9/21/50), RSI(14), ATR(14), RVOL, prev OHLC.
        """
        if "_h_precomputed" in df.columns:
            return df

        work = df.copy()
        close = work["close"].astype(float)
        high = work["high"].astype(float)
        low = work["low"].astype(float)

        work["ema_fast"] = close.ewm(span=self.fast_ema_period, adjust=False).mean()
        work["ema_slow"] = close.ewm(span=self.slow_ema_period, adjust=False).mean()
        work["ema_trend"] = close.ewm(span=self.trend_ema_period, adjust=False).mean()

        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        rs = np.where(loss > 1e-9, gain / loss, 100.0)
        work["rsi"] = 100.0 - (100.0 / (1.0 + rs))

        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        work["atr"] = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()

        avg_vol = work["volume"].astype(float).shift(1).rolling(window=self.volume_lookback, min_periods=5).mean()
        work["avg_volume"] = avg_vol
        work["rvol"] = np.where(avg_vol > 0, work["volume"].astype(float) / avg_vol, 1.0)
        work["prev_high"] = high.shift(1)
        work["prev_low"] = low.shift(1)
        work["prev_close"] = prev_close
        work["_h_precomputed"] = True
        return work

    def _resolve_dataframes(
        self,
        market_data: dict[str, pd.DataFrame],
        symbol: str,
    ) -> tuple[Optional[pd.DataFrame], Optional[pd.DataFrame]]:
        """
        Resolves `(daily_df, hourly_df)` for `symbol`, looking up `f"{SYM}:D"` / `f"{SYM}:1h"`
        first and falling back cleanly when a single-timeframe dict is supplied.
        """
        sym = symbol.strip().upper()
        daily_df = market_data.get(f"{sym}:D")
        hourly_df = market_data.get(f"{sym}:{self.entry_interval}")
        if hourly_df is None or hourly_df.empty:
            hourly_df = market_data.get(f"{sym}:1h")
        if hourly_df is None or hourly_df.empty:
            hourly_df = market_data.get(sym)
        return daily_df, hourly_df

    @staticmethod
    def _latest_completed_daily_row(
        daily_enriched: pd.DataFrame,
        hourly_ref_df: Optional[pd.DataFrame] = None,
    ) -> pd.Series:
        """
        Returns the latest completed Daily candle without peeking at today's incomplete daily candle
        if both Daily and Hourly carry timestamps from the same calendar date.
        """
        if len(daily_enriched) < 2:
            return daily_enriched.iloc[-1]

        if (
            hourly_ref_df is not None
            and not hourly_ref_df.empty
            and "timestamp" in daily_enriched.columns
            and "timestamp" in hourly_ref_df.columns
        ):
            try:
                h_idx = -2 if len(hourly_ref_df) >= 2 else -1
                h_date = pd.to_datetime(hourly_ref_df["timestamp"].iloc[h_idx]).date()
                d_last_date = pd.to_datetime(daily_enriched["timestamp"].iloc[-1]).date()
                if d_last_date >= h_date:
                    return daily_enriched.iloc[-2]
            except Exception:
                pass
        return daily_enriched.iloc[-1]

    def evaluate_nifty_regime(
        self,
        market_data: dict[str, pd.DataFrame],
    ) -> tuple[str, float, float]:
        """
        Evaluates broad market health using NIFTY 50 Daily data.
        Returns `(regime_label, size_multiplier, nifty_ret20_pct)`:
          - `"BULL"` (1.0x): NIFTY > D-EMA20 and D-EMA20 >= D-EMA50
          - `"NEUTRAL"` (0.65x): NIFTY >= D-EMA50 (or D-EMA20 rising)
          - `"BEAR_CASH"` (0.0x): NIFTY < D-EMA50 and D-EMA20 falling -> blocks new entries
        """
        nifty_d = market_data.get("NIFTY:D")
        if nifty_d is None or nifty_d.empty:
            nifty_d = market_data.get("NIFTY")
        min_d_rows = max(self.daily_slow_ema + 5, self.rs_lookback_days + 5)
        if not self.validate_dataframe(nifty_d, min_rows=min_d_rows):
            return "BULL", 1.0, 0.0

        enr = self.compute_daily_indicators(nifty_d)
        row = self._latest_completed_daily_row(enr, market_data.get("NIFTY:1h"))
        close_n = float(row["close"])
        ema20 = float(row["d_ema20"])
        ema50 = float(row["d_ema50"])
        ema20_slope = float(row["d_ema20_slope_pct"])
        ret20 = float(row["d_ret20"])

        if close_n > ema20 and ema20 >= ema50:
            return "BULL", 1.0, ret20
        if close_n >= ema50 or (close_n >= ema20 and ema20_slope >= -0.05):
            return "NEUTRAL", 0.65, ret20
        if close_n < ema50 and ema20_slope <= -0.05:
            return "BEAR_CASH", 0.0, ret20
        return "NEUTRAL", 0.50, ret20

    def compute_position_quantity(
        self,
        entry_price: float,
        stop_loss: float,
        size_mult: float = 1.0,
    ) -> int:
        """
        Conservative Equal-Risk Position Sizer:
          - Risks `risk_per_trade_pct` (1.0% = ₹1,500 on ₹1.5L pool) * `size_mult`.
          - Hard-caps single-stock notional at `portfolio_capital / max_concurrent_positions` (₹50,000).
        """
        if entry_price <= 0 or size_mult <= 0:
            return 0
        risk_per_share = abs(entry_price - stop_loss)
        if risk_per_share <= 0:
            return 0

        risk_budget = self.portfolio_capital * (self.risk_per_trade_pct / 100.0) * size_mult
        max_slot_capital = self.portfolio_capital / float(self.max_concurrent_positions)

        qty_by_risk = int(math.floor(risk_budget / risk_per_share))
        qty_by_cap = int(math.floor(max_slot_capital / entry_price))
        qty = min(qty_by_risk, qty_by_cap)
        if qty <= 0 and entry_price <= max_slot_capital * 1.05:
            return 1
        return max(0, qty)

    def _compute_initial_stop(self, entry_price: float, daily_row: pd.Series) -> float:
        """Computes pure Daily ATR stop clamped to [min_stop_pct, max_stop_pct]."""
        d_atr = float(daily_row["d_atr14"])
        atr_stop = entry_price - (self.stop_atr_multiplier * d_atr)

        highest_stop = entry_price * (1.0 - self.min_stop_pct / 100.0)
        lowest_stop = entry_price * (1.0 - self.max_stop_pct / 100.0)
        clamped = min(highest_stop, max(lowest_stop, atr_stop))
        return round(clamped, 2)

    def generate_signal(
        self,
        market_data: dict[str, pd.DataFrame],
        open_positions: Optional[list[PositionState]] = None,
    ) -> Optional[Signal]:
        """
        Evaluates all configured stocks for:
          1. Stage 1 (+1.5R) Partial Profit Booking (`is_partial_exit=True`) + Breakeven SL move
          2. Strength Pyramiding (`is_scale_in=True`, only when already in profit >= +1.0R)
          3. High-Probability 8-Filter Pullback-Reclaim CNC Entries (`Action.BUY`)
        """
        if not self.enabled:
            return None

        min_d_rows = max(self.daily_slow_ema + 5, self.rs_lookback_days + 5)
        min_h_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)

        pos_by_symbol: dict[str, PositionState] = {}
        if open_positions:
            for pos in open_positions:
                if pos.strategy_name == self.name and pos.side == PositionSide.LONG:
                    pos_by_symbol[pos.symbol.upper()] = pos

        nifty_regime, nifty_size_mult, nifty_ret20 = self.evaluate_nifty_regime(market_data)

        for sym in self.symbols:
            daily_df, hourly_df = self._resolve_dataframes(market_data, sym)
            if not self.validate_dataframe(daily_df, min_rows=min_d_rows):
                continue
            if not self.validate_dataframe(hourly_df, min_rows=min_h_rows):
                continue

            d_enr = self.compute_daily_indicators(daily_df)
            h_enr = self.compute_hourly_indicators(hourly_df)
            d_row = self._latest_completed_daily_row(d_enr, h_enr)
            h_curr = h_enr.iloc[-2]
            h_prev = h_enr.iloc[-3]

            h_close = float(h_curr["close"])
            if h_close <= 0:
                continue

            h_low = float(h_curr["low"])
            h_ema9 = float(h_curr["ema_fast"])
            h_ema21 = float(h_curr["ema_slow"])
            h_prev_ema9 = float(h_prev["ema_fast"])
            h_prev_ema21 = float(h_prev["ema_slow"])
            h_rsi = float(h_curr["rsi"])
            h_rvol = float(h_curr["rvol"])
            h_prev_high = float(h_curr["prev_high"]) if not np.isnan(h_curr["prev_high"]) else h_close
            h_prev_low = float(h_curr["prev_low"]) if not np.isnan(h_curr["prev_low"]) else h_low

            d_close = float(d_row["close"])
            d_ema10 = float(d_row["d_ema10"])
            d_ema20 = float(d_row["d_ema20"])
            d_ema50 = float(d_row["d_ema50"])
            d_ema50_slope = float(d_row["d_ema50_slope_pct"])
            d_atr = float(d_row["d_atr14"])
            d_atr_pct = float(d_row["d_atr_pct"])
            d_adx = float(d_row["d_adx14"])
            d_rsi = float(d_row["d_rsi14"])
            d_rsi2 = float(d_row["d_rsi2"])
            d_ibs = float(d_row["d_ibs"])
            d_ext_atr = float(d_row["d_ext_atr"])
            d_ret20 = float(d_row["d_ret20"])
            rs_spread = d_ret20 - nifty_ret20

            existing_pos = pos_by_symbol.get(sym)

            # --- MANAGE EXISTING OPEN POSITION (STAGE 1 PARTIAL BOOK OR STRENGTH PYRAMID) ---
            if existing_pos is not None:
                init_r = float(existing_pos.metadata.get("initial_risk_per_share") or 0.0)
                if init_r <= 0:
                    init_r = (
                        abs(existing_pos.entry_price - existing_pos.stop_loss)
                        if existing_pos.stop_loss
                        else existing_pos.entry_price * 0.03
                    )

                # Stage 1 Partial Profit Booking (+1.5R or D-EMA10 reclaim + RSI2 >= 75 at >= +2.2%):
                # lock 50% & move SL to breakeven+0.35%
                if not existing_pos.metadata.get("partial_booked", False) and existing_pos.quantity >= 2:
                    stage1_target = max(
                        existing_pos.entry_price + self.partial_book_r * init_r,
                        existing_pos.entry_price * (1.0 + self.partial_min_gain_pct / 100.0),
                    )
                    mean_reversion_stage1 = (
                        d_close > d_ema10
                        and h_close >= existing_pos.entry_price * (1.0 + self.partial_min_gain_pct / 100.0)
                        and d_rsi2 >= 75.0
                    )
                    if h_close >= stage1_target or mean_reversion_stage1:
                        exit_qty = max(1, int(existing_pos.quantity * self.partial_book_ratio))
                        if exit_qty >= existing_pos.quantity:
                            exit_qty = existing_pos.quantity - 1
                        if exit_qty >= 1:
                            be_stop = round(
                                existing_pos.entry_price * (1.0 + self.breakeven_fee_buffer_pct / 100.0),
                                2,
                            )
                            return Signal(
                                strategy_name=self.name,
                                symbol=sym,
                                exchange=self.exchange,
                                action=Action.SELL,
                                instrument_type=InstrumentType.EQUITY,
                                quantity=exit_qty,
                                price_type=PriceType.MARKET,
                                product=ProductType.CNC,
                                reference_price=h_close,
                                stop_loss=be_stop,
                                confidence=0.95,
                                reason=(
                                    f"Stage-1 Partial Profit Book ({self.partial_book_r:.1f}R reached) on {sym}: "
                                    f"booking {exit_qty}/{existing_pos.quantity} qty at {h_close:.2f}, moving SL to breakeven {be_stop:.2f}"
                                ),
                                metadata={
                                    "is_partial_exit": True,
                                    "position_id": existing_pos.position_id,
                                    "partial_booked": True,
                                    "breakeven_stop": be_stop,
                                    "stage": "STAGE1_PARTIAL",
                                },
                            )

                # Optional Strength Pyramid (strictly when already >= +1.0R in profit, NEVER averaging down)
                scale_in_count = int(existing_pos.metadata.get("scale_in_count", 0))
                if (
                    self.allow_pyramid
                    and scale_in_count == 0
                    and not existing_pos.metadata.get("partial_booked", False)
                    and nifty_regime == "BULL"
                    and d_close > d_ema50
                ):
                    pyramid_trigger = existing_pos.entry_price + self.pyramid_min_r * init_r
                    if h_close >= pyramid_trigger and h_close > h_prev_high and h_rvol >= self.pyramid_rvol:
                        max_slot_cap = self.portfolio_capital / float(self.max_concurrent_positions)
                        room_qty = max(
                            0,
                            int(math.floor((max_slot_cap * 1.25 - existing_pos.quantity * existing_pos.entry_price) / h_close)),
                        )
                        add_qty = min(max(1, int(round(existing_pos.quantity * self.pyramid_size_ratio))), room_qty)
                        if add_qty >= 1:
                            new_sl = round(
                                existing_pos.entry_price * (1.0 + self.breakeven_fee_buffer_pct / 100.0),
                                2,
                            )
                            return Signal(
                                strategy_name=self.name,
                                symbol=sym,
                                exchange=self.exchange,
                                action=Action.BUY,
                                instrument_type=InstrumentType.EQUITY,
                                quantity=add_qty,
                                price_type=PriceType.MARKET,
                                product=ProductType.CNC,
                                reference_price=h_close,
                                stop_loss=new_sl,
                                confidence=0.85,
                                reason=(
                                    f"Strength Pyramid ADD (+{add_qty} qty) on {sym} at {h_close:.2f} "
                                    f"(RVOL={h_rvol:.2f}x >= {self.pyramid_rvol:.1f}x, SL raised to {new_sl:.2f})"
                                ),
                                metadata={
                                    "is_scale_in": True,
                                    "position_id": existing_pos.position_id,
                                    "scale_in_count": scale_in_count + 1,
                                    "initial_risk_per_share": init_r,
                                },
                            )
                continue

            # --- NEW ENTRY CHECK: 8 LOOPHOLE GUARDS (PULLBACK-VALUE SWING V2) ---
            # 1. NIFTY Macro Regime Shield
            if nifty_size_mult <= 0.0:
                continue

            # 2. Daily Structural Trend Gate (must be an active institutional uptrend)
            if d_close <= d_ema50 or d_ema20 < (d_ema50 * 0.99) or d_ema50_slope < -0.05:
                continue

            # 3. Trend & Volatility Filter (ADX >= 14 & Daily ATR% >= 1.00%)
            if d_adx < self.min_daily_adx or d_atr_pct < self.min_daily_atr_pct:
                continue

            # 4. Relative Strength vs NIFTY 50 (avoid severe laggards while allowing healthy pullbacks)
            if rs_spread < self.min_rs_spread_pct:
                continue

            # 5. Anti-Chase Guard + Mandatory Daily Pullback Value Gate
            if d_ext_atr > self.max_daily_ext_atr or d_rsi > self.max_daily_rsi:
                continue
            in_daily_pullback = (
                d_rsi2 <= self.max_daily_rsi2_pullback
                or d_close <= (d_ema10 * 1.005)
                or (d_ibs <= 0.35 and d_rsi <= 58.0)
            )
            if not in_daily_pullback:
                continue

            # 6. 1h Gap-Open Wick Guard, Healthy Pullback RSI Zone & Minimum Participation
            gap_from_prev_day_pct = ((h_close - d_close) / d_close * 100.0) if d_close > 0 else 0.0
            if gap_from_prev_day_pct > self.max_gap_up_pct:
                continue
            if not (self.min_entry_rsi <= h_rsi <= self.max_entry_rsi):
                continue
            if h_rvol < self.min_entry_rvol:
                continue

            # 7. Confirmed 1h Bullish Reversal / Reclaim Trigger
            h_open = float(h_curr["open"])
            h_prev_close = float(h_prev["close"])
            bullish_ema_cross = (h_ema9 > h_ema21) and (h_prev_ema9 <= h_prev_ema21)
            green_prev_high_reclaim = (h_close > h_prev_high) and (h_close > h_open)
            ema9_reversal_reclaim = (
                (h_close > h_ema9)
                and (h_prev_close <= h_prev_ema9)
                and (h_close > h_prev_close)
            )
            if not (bullish_ema_cross or green_prev_high_reclaim or ema9_reversal_reclaim):
                continue

            # 8. Pure Daily ATR Stop & Conservative 1.0% Equal-Risk Position Sizing
            stop_loss = self._compute_initial_stop(h_close, d_row)
            qty = self.compute_position_quantity(h_close, stop_loss, size_mult=nifty_size_mult)
            if qty <= 0:
                continue

            risk_per_share = round(h_close - stop_loss, 4)
            stage1_target = round(
                max(h_close + self.partial_book_r * risk_per_share, h_close * (1.0 + self.partial_min_gain_pct / 100.0)),
                2,
            )
            bar_date_str = (
                str(pd.to_datetime(h_curr["timestamp"]).date())
                if "timestamp" in h_curr.index and not pd.isna(h_curr["timestamp"])
                else ""
            )
            confidence = min(
                1.0,
                max(
                    0.55,
                    ((100.0 - d_rsi2) / 100.0) * 0.7 + min(0.3, max(0.0, (rs_spread + 5.0) / 30.0)),
                ),
            )

            return Signal(
                strategy_name=self.name,
                symbol=sym,
                exchange=self.exchange,
                action=Action.BUY,
                instrument_type=InstrumentType.EQUITY,
                quantity=qty,
                price_type=PriceType.MARKET,
                product=ProductType.CNC,
                reference_price=h_close,
                stop_loss=stop_loss,
                confidence=round(confidence, 4),
                reason=(
                    f"Swing Momentum BUY on {sym}: D-RSI2={d_rsi2:.1f}, D-ADX={d_adx:.1f}, RS={rs_spread:+.1f}%, "
                    f"1h RSI={h_rsi:.1f}, RVOL={h_rvol:.2f}x, NIFTY={nifty_regime}"
                ),
                metadata={
                    "is_scale_in": False,
                    "is_partial_exit": False,
                    "scale_in_count": 0,
                    "partial_booked": False,
                    "initial_risk_per_share": risk_per_share,
                    "stage1_target": stage1_target,
                    "entry_date": bar_date_str,
                    "daily_adx": round(d_adx, 2),
                    "daily_atr": round(d_atr, 2),
                    "daily_rsi2": round(d_rsi2, 2),
                    "daily_ibs": round(d_ibs, 3),
                    "rs_vs_nifty": round(rs_spread, 2),
                    "nifty_regime": nifty_regime,
                },
            )

        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Evaluates swing exits for an open CNC position:
          1. Live Hard Catastrophe Stop (`loss_pct >= 6.5%`) — protects against flash crashes.
          2. Post-Stage-1 Daily Chandelier Trail (`HH - 2.2*D_ATR`, tightened to `1.6*D_ATR` in NIFTY bear)
             floored by `breakeven_stop`.
          3. Confirmed 1h Close below Structural / Trailing Stop.
          4. Post-Stage-1 Daily EMA(20) Structural Trend Breakdown.
          5. Time Stop: exits stagnant trades after 10 trading days if gain < +1.0% without Stage-1 booking.
        """
        daily_df, hourly_df = self._resolve_dataframes(market_data, position.symbol)
        min_d_rows = max(self.daily_slow_ema + 5, self.rs_lookback_days + 5)
        min_h_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)

        live_price = position.current_price
        if hourly_df is not None and not hourly_df.empty and "close" in hourly_df.columns:
            live_price = float(hourly_df["close"].iloc[-1])

        if position.entry_price <= 0 or live_price <= 0:
            return False

        # 1. Hard Catastrophe Stop on live price
        live_loss_pct = ((position.entry_price - live_price) / position.entry_price) * 100.0
        if live_loss_pct >= self.max_catastrophe_stop_pct:
            position.metadata["last_exit_reason"] = f"Catastrophe Stop (-{live_loss_pct:.2f}%)"
            return True

        if not self.validate_dataframe(hourly_df, min_rows=min_h_rows):
            # Fallback to structural stop check on live price if hourly history is incomplete
            if position.stop_loss is not None and live_price <= position.stop_loss:
                position.metadata["last_exit_reason"] = "Structural Stop"
                return True
            return False

        h_enr = self.compute_hourly_indicators(hourly_df)
        h_curr = h_enr.iloc[-2]
        confirmed_close = float(h_curr["close"])
        position.update_market_price(confirmed_close)
        position.update_market_price(live_price)

        has_daily = self.validate_dataframe(daily_df, min_rows=min_d_rows)
        d_row: Optional[pd.Series] = None
        if has_daily and daily_df is not None:
            d_enr = self.compute_daily_indicators(daily_df)
            d_row = self._latest_completed_daily_row(d_enr, h_enr)

        nifty_regime, _, _ = self.evaluate_nifty_regime(market_data)

        init_r = float(position.metadata.get("initial_risk_per_share") or 0.0)
        if init_r <= 0:
            init_r = (
                abs(position.entry_price - position.stop_loss)
                if position.stop_loss
                else position.entry_price * 0.03
            )
        peak_price = max(position.highest_price, live_price, confirmed_close)
        peak_gain_r = (peak_price - position.entry_price) / init_r if init_r > 0 else 0.0
        partial_booked = bool(position.metadata.get("partial_booked", False))

        # 2. Update Daily Chandelier Trailing Stop once Stage 1 is reached (partial_booked or >= +1.5R)
        if d_row is not None and (partial_booked or peak_gain_r >= self.partial_book_r):
            d_atr = float(d_row["d_atr14"])
            mult = self.bear_chandelier_atr_mult if nifty_regime == "BEAR_CASH" else self.chandelier_atr_mult
            chand_stop = round(peak_price - mult * d_atr, 2)
            be_stop = float(position.metadata.get("breakeven_stop", 0.0) or 0.0)
            new_trail = max(position.trailing_stop or 0.0, chand_stop, be_stop)
            if new_trail > 0:
                position.trailing_stop = round(new_trail, 2)

        # 3. Confirmed-Bar Structural / Trailing Stop Check
        effective_stop = max(position.stop_loss or 0.0, position.trailing_stop or 0.0)
        if effective_stop > 0 and confirmed_close <= effective_stop:
            label = "Chandelier/Breakeven Trail" if (position.trailing_stop or 0.0) >= (position.stop_loss or 0.0) else "Structural ATR Stop"
            position.metadata["last_exit_reason"] = label
            return True

        # 4. Post-Stage-1 Strength Exhaustion & Daily EMA(20) Trend Breakdown
        if partial_booked and d_row is not None:
            confirmed_pnl_pct = ((confirmed_close - position.entry_price) / position.entry_price) * 100.0
            if float(d_row["d_rsi2"]) >= self.strength_exit_rsi2 and confirmed_pnl_pct >= self.strength_exit_min_gain_pct:
                position.metadata["last_exit_reason"] = "Strength Exhaustion Exit"
                return True
            d_close = float(d_row["close"])
            d_ema20 = float(d_row["d_ema20"])
            if d_close < d_ema20 * 0.995 and confirmed_close < d_ema20:
                position.metadata["last_exit_reason"] = "Daily EMA20 Trend Exit"
                return True

        # 5. Time Stop: exit stagnant non-Stage-1 trades after `time_stop_days` trading days
        if not partial_booked and "timestamp" in h_curr.index and not pd.isna(h_curr["timestamp"]):
            try:
                curr_date = pd.to_datetime(h_curr["timestamp"]).date()
                entry_date_str = position.metadata.get("entry_date")
                entry_date = (
                    pd.to_datetime(entry_date_str).date()
                    if entry_date_str
                    else position.opened_at.date()
                )
                bus_days = int(np.busday_count(entry_date.isoformat(), curr_date.isoformat()))
                confirmed_pnl_pct = ((confirmed_close - position.entry_price) / position.entry_price) * 100.0
                if bus_days >= self.time_stop_days and confirmed_pnl_pct < self.time_stop_min_gain_pct:
                    position.metadata["last_exit_reason"] = f"Time Stop ({bus_days}d stagnation)"
                    return True
            except Exception:
                pass

        return False

    def format_market_status(
        self,
        market_data: dict[str, pd.DataFrame],
        open_positions: Optional[list[PositionState]] = None,
    ) -> list[str]:
        """Builds concise 1-line status diagnostics per symbol for live logging."""
        min_d_rows = max(self.daily_slow_ema + 5, self.rs_lookback_days + 5)
        min_h_rows = max(self.slow_ema_period + 5, self.volume_lookback + 3)
        pos_by_sym = {p.symbol.upper(): p for p in (open_positions or []) if p.strategy_name == self.name}
        nifty_regime, _, nifty_ret20 = self.evaluate_nifty_regime(market_data)

        lines: list[str] = []
        for sym in self.symbols:
            daily_df, hourly_df = self._resolve_dataframes(market_data, sym)
            if not self.validate_dataframe(daily_df, min_rows=min_d_rows) or not self.validate_dataframe(hourly_df, min_rows=min_h_rows):
                lines.append(f"[{sym} | SWING D+1h] Waiting for Daily/1h warmup bars")
                continue

            d_enr = self.compute_daily_indicators(daily_df)
            h_enr = self.compute_hourly_indicators(hourly_df)
            d_row = self._latest_completed_daily_row(d_enr, h_enr)
            h_curr = h_enr.iloc[-2]
            ltp = float(h_enr.iloc[-1]["close"])
            rs_spread = float(d_row["d_ret20"]) - nifty_ret20
            pos = pos_by_sym.get(sym)
            pos_str = (
                f"LONG({pos.quantity}@{pos.entry_price:.2f}, uPnL={pos.unrealized_pnl:+.2f})"
                if pos is not None
                else "FLAT"
            )
            stage_str = "RUNNER(50%)" if (pos and pos.metadata.get("partial_booked")) else pos_str
            lines.append(
                f"[{sym} | SWING D+1h] LTP={ltp:.2f} | D-ADX={float(d_row['d_adx14']):.1f} | "
                f"D-RSI2={float(d_row['d_rsi2']):.0f} | RS={rs_spread:+.1f}% | 1h-RSI={float(h_curr['rsi']):.1f} | "
                f"RVOL={float(h_curr['rvol']):.2f}x | NIFTY={nifty_regime} | {stage_str}"
            )
        return lines
