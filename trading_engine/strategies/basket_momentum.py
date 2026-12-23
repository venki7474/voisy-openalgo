from __future__ import annotations

from typing import Any, Optional

import numpy as np
import pandas as pd

from core.expiry_calculator import ExpiryCalculator
from core.models import (
    Action,
    InstrumentType,
    OptionOffset,
    OptionType,
    PositionState,
    PriceType,
    ProductType,
    Signal,
)
from core.strategy_base import StrategyBase


DEFAULT_CONSTITUENT_WEIGHTS: dict[str, float] = {
    "RELIANCE": 0.098,
    "HDFCBANK": 0.115,
    "ICICIBANK": 0.078,
    "BHARTIARTL": 0.042,
    "INFY": 0.058,
}


class BasketMomentumStrategy(StrategyBase):
    """
    Nifty 50 Heavyweight Basket Lead-Lag Momentum Strategy.

    Tracks the top Nifty 50 constituents (`RELIANCE`, `HDFCBANK`, `ICICIBANK`,
    `BHARTIARTL`, `INFY`) weighted by free-float index impact.
    Evaluates confirmed candle closes (`iloc[-2]`) to avoid intrabar repainting,
    and fires `ATM CE` or `ATM PE` option signals on `NIFTY` (`NSE_INDEX`) when:
      1. Aggregate weighted basket return over `lookback_bars` crosses `+/- momentum_threshold_pct` (default 0.25%), OR
      2. Basket momentum exceeds threshold while Nifty index return lags by at least `divergence_threshold_pct`.
    """

    def __init__(
        self,
        config: Optional[dict[str, Any]] = None,
        expiry_calculator: Optional[ExpiryCalculator] = None,
    ) -> None:
        super().__init__(name="basket_momentum", config=config)
        self.underlying: str = str(self.config.get("underlying", "NIFTY")).upper()
        self.exchange: str = str(self.config.get("exchange", "NSE_INDEX")).upper()
        self.product: ProductType = ProductType(str(self.config.get("product", "MIS")).upper())
        self.lots: int = max(1, int(self.config.get("lots", 1)))
        self.lot_size: int = max(1, int(self.config.get("lot_size", 65)))
        self.lookback_bars: int = max(1, int(self.config.get("lookback_bars", 3)))
        self.momentum_threshold_pct: float = float(self.config.get("momentum_threshold_pct", 0.25))
        self.divergence_threshold_pct: float = float(self.config.get("divergence_threshold_pct", 0.15))
        self.stop_loss_pct: float = float(self.config.get("stop_loss_pct", 0.35))
        self.take_profit_pct: float = float(self.config.get("take_profit_pct", 0.70))
        self.reversal_exit_pct: float = float(self.config.get("reversal_exit_pct", 0.10))

        raw_weights = self.config.get("constituents", DEFAULT_CONSTITUENT_WEIGHTS)
        self.constituents: dict[str, float] = {
            str(k).upper(): float(v) for k, v in raw_weights.items() if float(v) > 0
        }
        self.expiry_calculator = expiry_calculator or ExpiryCalculator()

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        subs: list[tuple[str, str]] = [(self.underlying, self.exchange)]
        for sym in self.constituents:
            subs.append((sym, "NSE"))
        return subs

    def _compute_basket_metrics(
        self,
        market_data: dict[str, pd.DataFrame],
        end_bar_idx: int = -2,
    ) -> Optional[dict[str, float]]:
        """
        Computes normalized free-float weighted percentage return of the constituent
        basket up to `end_bar_idx` (default `-2`, last completed candle) over `lookback_bars`.
        """
        min_required = abs(end_bar_idx) + self.lookback_bars + 1
        weighted_return_sum = 0.0
        active_weight_sum = 0.0
        bullish_count = 0
        bearish_count = 0
        available_count = 0

        for sym, weight in self.constituents.items():
            df = market_data.get(sym)
            if not self.validate_dataframe(df, min_rows=min_required):
                continue

            close_now = float(df["close"].iloc[end_bar_idx])
            close_prev = float(df["close"].iloc[end_bar_idx - self.lookback_bars])
            if close_prev <= 0 or np.isnan(close_now) or np.isnan(close_prev):
                continue

            ret_pct = ((close_now - close_prev) / close_prev) * 100.0
            weighted_return_sum += ret_pct * weight
            active_weight_sum += weight
            available_count += 1
            if ret_pct > 0:
                bullish_count += 1
            elif ret_pct < 0:
                bearish_count += 1

        # Require at least 3 of the 5 constituents (or >= 60% of configured constituents)
        min_constituents = max(1, int(np.ceil(len(self.constituents) * 0.6)))
        if available_count < min_constituents or active_weight_sum <= 0:
            return None

        basket_return_pct = weighted_return_sum / active_weight_sum

        # Compute underlying index return over the same window if available
        index_return_pct = 0.0
        index_close = 0.0
        idx_df = market_data.get(self.underlying)
        if self.validate_dataframe(idx_df, min_rows=min_required):
            idx_now = float(idx_df["close"].iloc[end_bar_idx])
            idx_prev = float(idx_df["close"].iloc[end_bar_idx - self.lookback_bars])
            index_close = idx_now
            if idx_prev > 0:
                index_return_pct = ((idx_now - idx_prev) / idx_prev) * 100.0

        divergence_pct = basket_return_pct - index_return_pct
        breadth_ratio = (
            max(bullish_count, bearish_count) / float(available_count)
            if available_count > 0
            else 0.0
        )

        return {
            "basket_return_pct": basket_return_pct,
            "index_return_pct": index_return_pct,
            "divergence_pct": divergence_pct,
            "index_close": index_close,
            "breadth_ratio": breadth_ratio,
            "available_count": float(available_count),
        }

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        """
        Evaluates confirmed candle (`iloc[-2]`) vs prior candle (`iloc[-3]`) for
        weighted basket momentum crossover or lead-lag index divergence.
        """
        if not self.enabled:
            return None

        current_metrics = self._compute_basket_metrics(market_data, end_bar_idx=-2)
        prev_metrics = self._compute_basket_metrics(market_data, end_bar_idx=-3)
        if current_metrics is None:
            return None

        curr_mom = current_metrics["basket_return_pct"]
        prev_mom = prev_metrics["basket_return_pct"] if prev_metrics is not None else 0.0
        div_pct = current_metrics["divergence_pct"]
        ref_price = current_metrics["index_close"]

        if ref_price <= 0:
            # Estimate reference price from weighted constituent closes if index series was omitted
            first_sym = next(iter(self.constituents))
            if first_sym in market_data and not market_data[first_sym].empty:
                ref_price = float(market_data[first_sym]["close"].iloc[-2])
            else:
                return None

        threshold = self.momentum_threshold_pct
        div_threshold = self.divergence_threshold_pct

        # Bullish crossover on confirmed bar iloc[-2] OR strong bullish lead-lag divergence
        bullish_crossover = (curr_mom >= threshold) and (prev_mom < threshold)
        bullish_divergence = (curr_mom >= threshold * 0.8) and (div_pct >= div_threshold) and (prev_mom < threshold * 0.8)

        # Bearish crossover on confirmed bar iloc[-2] OR strong bearish lead-lag divergence
        bearish_crossover = (curr_mom <= -threshold) and (prev_mom > -threshold)
        bearish_divergence = (curr_mom <= -threshold * 0.8) and (div_pct <= -div_threshold) and (prev_mom > -threshold * 0.8)

        option_type: Optional[OptionType] = None
        reason = ""

        if bullish_crossover or bullish_divergence:
            option_type = OptionType.CE
            stop_loss = round(ref_price * (1.0 - self.stop_loss_pct / 100.0), 2)
            take_profit = round(ref_price * (1.0 + self.take_profit_pct / 100.0), 2)
            reason = (
                f"Bullish basket momentum ({curr_mom:+.3f}%, div={div_pct:+.3f}%, "
                f"breadth={current_metrics['breadth_ratio']:.0%}) -> BUY ATM CE"
            )
        elif bearish_crossover or bearish_divergence:
            option_type = OptionType.PE
            stop_loss = round(ref_price * (1.0 + self.stop_loss_pct / 100.0), 2)
            take_profit = round(ref_price * (1.0 - self.take_profit_pct / 100.0), 2)
            reason = (
                f"Bearish basket momentum ({curr_mom:+.3f}%, div={div_pct:+.3f}%, "
                f"breadth={current_metrics['breadth_ratio']:.0%}) -> BUY ATM PE"
            )
        else:
            return None

        expiry_str = self.expiry_calculator.get_expiry(self.underlying)
        quantity = self.lots * self.lot_size

        return Signal(
            strategy_name=self.name,
            symbol=self.underlying,
            exchange=self.exchange,
            action=Action.BUY,
            instrument_type=InstrumentType.OPTION,
            quantity=quantity,
            price_type=PriceType.MARKET,
            product=self.product,
            reference_price=ref_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            underlying=self.underlying,
            expiry_date=expiry_str,
            offset=OptionOffset.ATM,
            option_type=option_type,
            confidence=min(1.0, abs(curr_mom) / (threshold * 2.0)),
            reason=reason,
            metadata={
                "basket_return_pct": round(curr_mom, 4),
                "index_return_pct": round(current_metrics["index_return_pct"], 4),
                "divergence_pct": round(div_pct, 4),
                "breadth_ratio": round(current_metrics["breadth_ratio"], 2),
            },
        )

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Evaluates whether an active ATM CE or ATM PE position should be exited:
          1. Underlying reference price breaches stop_loss or take_profit levels.
          2. Constituent basket momentum reverses against the option direction on confirmed bar `iloc[-2]`.
        """
        idx_df = market_data.get(self.underlying)
        current_ref_price = position.current_price
        if self.validate_dataframe(idx_df, min_rows=2):
            current_ref_price = float(idx_df["close"].iloc[-1])

        # For PE options (which are LONG option positions but bearish on the underlying index),
        # check underlying directional stops appropriately:
        if position.option_type == OptionType.PE:
            if position.stop_loss is not None and current_ref_price >= position.stop_loss:
                self.logger.info(
                    "BasketMomentum PE stop_loss hit on underlying %s: %.2f >= %.2f",
                    self.underlying,
                    current_ref_price,
                    position.stop_loss,
                )
                return True
            if position.take_profit is not None and current_ref_price <= position.take_profit:
                self.logger.info(
                    "BasketMomentum PE take_profit hit on underlying %s: %.2f <= %.2f",
                    self.underlying,
                    current_ref_price,
                    position.take_profit,
                )
                return True
        else:
            hit, reason = self.check_standard_stops(current_ref_price, position)
            if hit:
                self.logger.info("BasketMomentum exit stop triggered: %s", reason)
                return True

        # Check basket momentum reversal on last completed candle iloc[-2]
        metrics = self._compute_basket_metrics(market_data, end_bar_idx=-2)
        if metrics is None:
            return False

        curr_mom = metrics["basket_return_pct"]
        if position.option_type == OptionType.CE and curr_mom <= -self.reversal_exit_pct:
            self.logger.info(
                "BasketMomentum CE exit: basket momentum reversed negative (%.3f%% <= -%.3f%%)",
                curr_mom,
                self.reversal_exit_pct,
            )
            return True

        if position.option_type == OptionType.PE and curr_mom >= self.reversal_exit_pct:
            self.logger.info(
                "BasketMomentum PE exit: basket momentum reversed positive (%.3f%% >= +%.3f%%)",
                curr_mom,
                self.reversal_exit_pct,
            )
            return True

        return False

