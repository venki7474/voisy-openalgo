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


class LiquiditySweepStrategy(StrategyBase):
    """
    Liquidity Sweep & Volume Absorption Strategy (`liquidity_sweep.py`).

    Identifies N-period swing highs/lows and session extremes, then detects stop-runs
    on the confirmed candle (`iloc[-2]`) where price sweeps beyond a key swing extreme,
    absorbs resting stop liquidity on elevated Relative Volume (RVOL), prints a
    rejection wick, and closes back inside the prior range.
    """

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name="liquidity_sweep", config=config)
        raw_symbols = self.config.get("symbols", ["RELIANCE", "ICICIBANK", "INFY"])
        self.symbols: list[str] = [str(s).upper() for s in raw_symbols]
        self.exchange: str = str(self.config.get("exchange", "NSE")).upper()
        self.product: ProductType = ProductType(str(self.config.get("product", "MIS")).upper())
        self.default_quantity: int = max(1, int(self.config.get("default_quantity", 25)))
        self.swing_lookback: int = max(5, int(self.config.get("swing_lookback", 15)))
        self.rvol_absorption_threshold: float = float(self.config.get("rvol_absorption_threshold", 1.5))
        self.min_wick_to_body_ratio: float = float(self.config.get("min_wick_to_body_ratio", 1.4))
        self.reward_risk_ratio: float = float(self.config.get("reward_risk_ratio", 2.0))
        self.max_stop_pct: float = float(self.config.get("max_stop_pct", 0.008))
        self.stop_buffer_pct: float = float(self.config.get("stop_buffer_pct", 0.0005))

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        return [(sym, self.exchange) for sym in self.symbols]

    def _analyze_confirmed_bar(self, df: pd.DataFrame) -> Optional[dict[str, float]]:
        """
        Extracts N-period prior swing high/low, session extremes, candle geometry,
        and RVOL for the confirmed candle (`iloc[-2]`).
        """
        min_rows = self.swing_lookback + 3
        if not self.validate_dataframe(df, min_rows=min_rows):
            return None

        # Slice the N completed bars immediately preceding iloc[-2]
        prior_window = df.iloc[-2 - self.swing_lookback : -2]
        if prior_window.empty:
            return None

        swing_high = float(prior_window["high"].max())
        swing_low = float(prior_window["low"].min())
        avg_volume = float(prior_window["volume"].mean())

        confirmed = df.iloc[-2]
        open_p = float(confirmed["open"])
        high_p = float(confirmed["high"])
        low_p = float(confirmed["low"])
        close_p = float(confirmed["close"])
        vol_p = float(confirmed["volume"])

        candle_range = max(high_p - low_p, 1e-6)
        body_size = max(abs(close_p - open_p), candle_range * 0.05)
        upper_wick = high_p - max(open_p, close_p)
        lower_wick = min(open_p, close_p) - low_p
        rvol = (vol_p / avg_volume) if avg_volume > 0 else 0.0

        return {
            "swing_high": swing_high,
            "swing_low": swing_low,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "candle_range": candle_range,
            "body_size": body_size,
            "upper_wick": upper_wick,
            "lower_wick": lower_wick,
            "rvol": rvol,
        }

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        """
        Detects bullish sell-side liquidity sweeps (stop-run below swing_low with reclaim)
        and bearish buy-side liquidity sweeps (stop-run above swing_high with rejection)
        on the confirmed candle (`iloc[-2]`).
        """
        if not self.enabled:
            return None

        for sym in self.symbols:
            df = market_data.get(sym)
            metrics = self._analyze_confirmed_bar(df) if df is not None else None
            if metrics is None:
                continue

            swing_high = metrics["swing_high"]
            swing_low = metrics["swing_low"]
            high_p = metrics["high"]
            low_p = metrics["low"]
            close_p = metrics["close"]
            body_size = metrics["body_size"]
            upper_wick = metrics["upper_wick"]
            lower_wick = metrics["lower_wick"]
            candle_range = metrics["candle_range"]
            rvol = metrics["rvol"]

            if rvol < self.rvol_absorption_threshold or close_p <= 0:
                continue

            # 1. Bullish Liquidity Sweep (Sell-Side Stop-Run & Absorption)
            # Low sweeps below N-period swing_low, closes back above swing_low, with dominant lower rejection wick
            lower_wick_ratio = lower_wick / body_size
            lower_wick_share = lower_wick / candle_range
            if (
                low_p < swing_low
                and close_p > swing_low
                and (lower_wick_ratio >= self.min_wick_to_body_ratio or lower_wick_share >= 0.45)
            ):
                stop_loss = round(low_p * (1.0 - self.stop_buffer_pct), 2)
                risk_per_share = close_p - stop_loss
                if risk_per_share <= 0 or (risk_per_share / close_p) > self.max_stop_pct:
                    continue

                take_profit = round(close_p + (risk_per_share * self.reward_risk_ratio), 2)
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.default_quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_p,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    confidence=min(1.0, (rvol / self.rvol_absorption_threshold) * 0.7),
                    reason=(
                        f"Bullish liquidity sweep & absorption on {sym}: "
                        f"low={low_p:.2f} swept swing_low={swing_low:.2f} and reclaimed close={close_p:.2f}, "
                        f"wick/body={lower_wick_ratio:.2f}, RVOL={rvol:.2f}x"
                    ),
                    metadata={
                        "swept_level": round(swing_low, 2),
                        "sweep_extreme": round(low_p, 2),
                        "wick_to_body_ratio": round(lower_wick_ratio, 2),
                        "rvol": round(rvol, 2),
                        "initial_risk": round(risk_per_share, 2),
                    },
                )

            # 2. Bearish Liquidity Sweep (Buy-Side Stop-Run & Absorption)
            # High sweeps above N-period swing_high, closes back below swing_high, with dominant upper rejection wick
            upper_wick_ratio = upper_wick / body_size
            upper_wick_share = upper_wick / candle_range
            if (
                high_p > swing_high
                and close_p < swing_high
                and (upper_wick_ratio >= self.min_wick_to_body_ratio or upper_wick_share >= 0.45)
            ):
                stop_loss = round(high_p * (1.0 + self.stop_buffer_pct), 2)
                risk_per_share = stop_loss - close_p
                if risk_per_share <= 0 or (risk_per_share / close_p) > self.max_stop_pct:
                    continue

                take_profit = round(max(0.05, close_p - (risk_per_share * self.reward_risk_ratio)), 2)
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.SELL,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.default_quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_p,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    confidence=min(1.0, (rvol / self.rvol_absorption_threshold) * 0.7),
                    reason=(
                        f"Bearish liquidity sweep & absorption on {sym}: "
                        f"high={high_p:.2f} swept swing_high={swing_high:.2f} and rejected close={close_p:.2f}, "
                        f"wick/body={upper_wick_ratio:.2f}, RVOL={rvol:.2f}x"
                    ),
                    metadata={
                        "swept_level": round(swing_high, 2),
                        "sweep_extreme": round(high_p, 2),
                        "wick_to_body_ratio": round(upper_wick_ratio, 2),
                        "rvol": round(rvol, 2),
                        "initial_risk": round(risk_per_share, 2),
                    },
                )

        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Evaluates stop-loss, take-profit, and automatic breakeven stop ratcheting once
        the trade reaches +1R unrealized excursion.
        """
        df = market_data.get(position.symbol)
        live_price = position.current_price
        if self.validate_dataframe(df, min_rows=2):
            live_price = float(df["close"].iloc[-1])

        # Ratchet trailing_stop to breakeven (entry_price) once unrealized gain >= 1R
        initial_risk = float(position.metadata.get("initial_risk", 0.0) or 0.0)
        if initial_risk <= 0 and position.stop_loss is not None:
            initial_risk = abs(position.entry_price - position.stop_loss)

        if initial_risk > 0:
            if position.side == PositionSide.LONG and live_price >= (position.entry_price + initial_risk):
                if position.trailing_stop is None or position.trailing_stop < position.entry_price:
                    position.trailing_stop = round(position.entry_price, 2)
            elif position.side == PositionSide.SHORT and live_price <= (position.entry_price - initial_risk):
                if position.trailing_stop is None or position.trailing_stop > position.entry_price:
                    position.trailing_stop = round(position.entry_price, 2)

        hit, reason = self.check_standard_stops(live_price, position)
        if hit:
            self.logger.info("LiquiditySweep exit on %s: %s", position.symbol, reason)
            return True

        return False

