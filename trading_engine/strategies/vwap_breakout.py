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


class VWAPBreakoutStrategy(StrategyBase):
    """
    Anchored Intraday VWAP + Volume Sigma Band Expansion Strategy.

    Computes session-anchored VWAP, volume-weighted standard deviation bands (+/- 1.5 sigma),
    and Relative Volume (RVOL > 1.8) on confirmed candles (`iloc[-2]`).
    Triggers entries on high-volume band breakouts and dynamically trails stops along
    the central session VWAP.
    """

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name="vwap_breakout", config=config)
        raw_symbols = self.config.get("symbols", ["RELIANCE", "HDFCBANK", "ICICIBANK"])
        self.symbols: list[str] = [str(s).upper() for s in raw_symbols]
        self.exchange: str = str(self.config.get("exchange", "NSE")).upper()
        self.product: ProductType = ProductType(str(self.config.get("product", "MIS")).upper())
        self.default_quantity: int = max(1, int(self.config.get("default_quantity", 25)))
        self.band_sigma: float = float(self.config.get("band_sigma", 1.5))
        self.target_sigma: float = float(self.config.get("target_sigma", 3.0))
        self.rvol_threshold: float = float(self.config.get("rvol_threshold", 1.8))
        self.rvol_lookback: int = max(5, int(self.config.get("rvol_lookback", 20)))
        self.min_session_bars: int = max(5, int(self.config.get("min_session_bars", 10)))

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        return [(sym, self.exchange) for sym in self.symbols]

    def compute_session_vwap_bands(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes session-anchored VWAP, volume-weighted standard deviation (sigma),
        upper/lower sigma bands, and Relative Volume (RVOL).
        """
        work = df.copy()

        # Identify session boundary if timestamp/datetime column exists
        time_col = None
        for candidate in ("timestamp", "datetime", "date"):
            if candidate in work.columns:
                time_col = candidate
                break

        if time_col is not None:
            parsed_dt = pd.to_datetime(work[time_col], errors="coerce", utc=False)
            if parsed_dt.notna().any():
                work["_session_date"] = parsed_dt.dt.date
                latest_date = work["_session_date"].iloc[-1]
                session_mask = work["_session_date"] == latest_date
            else:
                session_mask = pd.Series(True, index=work.index)
        else:
            session_mask = pd.Series(True, index=work.index)

        typical_price = (work["high"] + work["low"] + work["close"]) / 3.0
        vol = work["volume"].clip(lower=1.0)

        # Compute cumulative session VWAP and volume-weighted variance within the active session
        session_tp = typical_price.where(session_mask, np.nan)
        session_vol = vol.where(session_mask, np.nan)

        cum_pv = (session_tp * session_vol).cumsum()
        cum_vol = session_vol.cumsum()
        vwap = cum_pv / cum_vol

        # Volume-weighted cumulative variance around session VWAP
        cum_pv2 = ((session_tp ** 2) * session_vol).cumsum()
        variance = (cum_pv2 / cum_vol) - (vwap ** 2)
        rolling_std = typical_price.rolling(window=min(self.rvol_lookback, len(work)), min_periods=2).std()
        sigma = np.sqrt(variance.clip(lower=0.0)).fillna(0.0)
        sigma = np.where(sigma > 1e-6, sigma, rolling_std.fillna(0.0))

        work["vwap"] = vwap
        work["vwap_sigma"] = sigma
        work["upper_band"] = vwap + (self.band_sigma * sigma)
        work["lower_band"] = vwap - (self.band_sigma * sigma)

        # Compute RVOL relative to trailing mean volume (shifted by 1 so the current bar isn't self-diluting)
        avg_vol = work["volume"].shift(1).rolling(window=self.rvol_lookback, min_periods=5).mean()
        work["rvol"] = np.where(avg_vol > 0, work["volume"] / avg_vol, 0.0)
        work["in_current_session"] = session_mask
        return work

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        """
        Evaluates confirmed candle (`iloc[-2]`) across configured symbols for a
        high-volume breakout outside `VWAP +/- band_sigma * sigma` with `RVOL > rvol_threshold`.
        """
        if not self.enabled:
            return None

        min_rows = max(self.min_session_bars, self.rvol_lookback + 3)

        for sym in self.symbols:
            df = market_data.get(sym)
            if not self.validate_dataframe(df, min_rows=min_rows):
                continue

            enriched = self.compute_session_vwap_bands(df)
            session_bars = int(enriched["in_current_session"].sum())
            if session_bars < self.min_session_bars:
                continue

            # Evaluate confirmed bar iloc[-2] vs previous bar iloc[-3]
            confirmed = enriched.iloc[-2]
            prev = enriched.iloc[-3]

            close_curr = float(confirmed["close"])
            open_curr = float(confirmed["open"])
            vwap_curr = float(confirmed["vwap"])
            sigma_curr = float(confirmed["vwap_sigma"])
            upper_curr = float(confirmed["upper_band"])
            lower_curr = float(confirmed["lower_band"])
            rvol_curr = float(confirmed["rvol"])

            close_prev = float(prev["close"])
            upper_prev = float(prev["upper_band"])
            lower_prev = float(prev["lower_band"])

            if np.isnan(vwap_curr) or np.isnan(sigma_curr) or sigma_curr <= 0 or vwap_curr <= 0:
                continue

            if rvol_curr <= self.rvol_threshold:
                continue

            # Bullish Breakout: confirmed candle closes above Upper Band (+1.5 sigma) with bullish body
            if close_curr > upper_curr and close_prev <= upper_prev and close_curr > open_curr:
                stop_loss = round(vwap_curr, 2)
                take_profit = round(vwap_curr + (self.target_sigma * sigma_curr), 2)
                if stop_loss >= close_curr:
                    continue

                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.default_quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_curr,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    confidence=min(1.0, rvol_curr / (self.rvol_threshold * 1.5)),
                    reason=(
                        f"Anchored VWAP Upper Band (+{self.band_sigma} sigma) breakout on {sym}: "
                        f"close={close_curr:.2f} > upper={upper_curr:.2f}, VWAP={vwap_curr:.2f}, RVOL={rvol_curr:.2f}x"
                    ),
                    metadata={
                        "vwap": round(vwap_curr, 2),
                        "sigma": round(sigma_curr, 4),
                        "upper_band": round(upper_curr, 2),
                        "rvol": round(rvol_curr, 2),
                    },
                )

            # Bearish Breakout: confirmed candle closes below Lower Band (-1.5 sigma) with bearish body
            if close_curr < lower_curr and close_prev >= lower_prev and close_curr < open_curr:
                stop_loss = round(vwap_curr, 2)
                take_profit = round(max(0.05, vwap_curr - (self.target_sigma * sigma_curr)), 2)
                if stop_loss <= close_curr:
                    continue

                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.SELL,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.default_quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=close_curr,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    confidence=min(1.0, rvol_curr / (self.rvol_threshold * 1.5)),
                    reason=(
                        f"Anchored VWAP Lower Band (-{self.band_sigma} sigma) breakdown on {sym}: "
                        f"close={close_curr:.2f} < lower={lower_curr:.2f}, VWAP={vwap_curr:.2f}, RVOL={rvol_curr:.2f}x"
                    ),
                    metadata={
                        "vwap": round(vwap_curr, 2),
                        "sigma": round(sigma_curr, 4),
                        "lower_band": round(lower_curr, 2),
                        "rvol": round(rvol_curr, 2),
                    },
                )

        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Trails the stop along the central session VWAP and evaluates whether
        the position should exit due to VWAP breakdown/breakout or target hit.
        """
        df = market_data.get(position.symbol)
        if not self.validate_dataframe(df, min_rows=3):
            hit, _ = self.check_standard_stops(position.current_price, position)
            return hit

        enriched = self.compute_session_vwap_bands(df)
        live_price = float(enriched["close"].iloc[-1])
        confirmed_close = float(enriched["close"].iloc[-2])
        confirmed_vwap = float(enriched["vwap"].iloc[-2])

        # Ratchet trailing stop along the central session VWAP
        if not np.isnan(confirmed_vwap) and confirmed_vwap > 0:
            if position.side == PositionSide.LONG:
                if position.trailing_stop is None or confirmed_vwap > position.trailing_stop:
                    position.trailing_stop = round(confirmed_vwap, 2)
                # Confirmed candle close below central VWAP invalidates bullish momentum
                if confirmed_close < confirmed_vwap:
                    self.logger.info(
                        "VWAPBreakout LONG exit on %s: confirmed close %.2f crossed below VWAP %.2f",
                        position.symbol,
                        confirmed_close,
                        confirmed_vwap,
                    )
                    return True
            elif position.side == PositionSide.SHORT:
                if position.trailing_stop is None or confirmed_vwap < position.trailing_stop:
                    position.trailing_stop = round(confirmed_vwap, 2)
                # Confirmed candle close above central VWAP invalidates bearish momentum
                if confirmed_close > confirmed_vwap:
                    self.logger.info(
                        "VWAPBreakout SHORT exit on %s: confirmed close %.2f crossed above VWAP %.2f",
                        position.symbol,
                        confirmed_close,
                        confirmed_vwap,
                    )
                    return True

        hit, reason = self.check_standard_stops(live_price, position)
        if hit:
            self.logger.info("VWAPBreakout stop/target exit on %s: %s", position.symbol, reason)
            return True

        return False

