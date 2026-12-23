from __future__ import annotations

from abc import ABC, abstractmethod
import logging
from typing import Any, Optional

import pandas as pd

from core.models import PositionSide, PositionState, Signal


class StrategyBase(ABC):
    """
    Abstract Base Class for all quantitative strategies in `strategies/`.

    Every concrete strategy must implement:
      - `generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]`
      - `should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool`
    """

    def __init__(self, name: str, config: Optional[dict[str, Any]] = None) -> None:
        self.name: str = name
        self.config: dict[str, Any] = config or {}
        self.enabled: bool = bool(self.config.get("enabled", True))
        self.logger = logging.getLogger(f"Strategy.{self.name}")

    @abstractmethod
    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        """
        Evaluates incoming OHLCV market data and returns a `Signal` if entry criteria
        are satisfied on the confirmed bar (`iloc[-2]`), or `None` otherwise.
        """
        raise NotImplementedError

    @abstractmethod
    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        """
        Evaluates whether an active `PositionState` managed by this strategy
        should be exited immediately based on technical invalidation, stop-loss,
        take-profit, or trailing stop conditions.
        """
        raise NotImplementedError

    def get_required_subscriptions(self) -> list[tuple[str, str]]:
        """
        Returns a list of `(symbol, exchange)` tuples required by this strategy.
        Subclasses may override this to declare their symbol universe.
        """
        symbols = self.config.get("symbols", [])
        exchange = self.config.get("exchange", "NSE")
        return [(str(sym).upper(), str(exchange).upper()) for sym in symbols]

    @staticmethod
    def validate_dataframe(df: Optional[pd.DataFrame], min_rows: int = 3) -> bool:
        """Verifies that a normalized OHLCV DataFrame has sufficient rows and columns."""
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return False
        required = {"open", "high", "low", "close", "volume"}
        if not required.issubset(df.columns):
            return False
        return len(df) >= min_rows

    @staticmethod
    def check_standard_stops(current_price: float, position: PositionState) -> tuple[bool, Optional[str]]:
        """
        Evaluates hard stop-loss, take-profit, and trailing stop levels on a position.
        Returns `(should_exit, reason)`.
        """
        if current_price <= 0:
            return False, None

        if position.side == PositionSide.LONG:
            if position.stop_loss is not None and current_price <= position.stop_loss:
                return True, f"LONG stop_loss hit ({current_price:.2f} <= {position.stop_loss:.2f})"
            if position.trailing_stop is not None and current_price <= position.trailing_stop:
                return True, f"LONG trailing_stop hit ({current_price:.2f} <= {position.trailing_stop:.2f})"
            if position.take_profit is not None and current_price >= position.take_profit:
                return True, f"LONG take_profit hit ({current_price:.2f} >= {position.take_profit:.2f})"

        elif position.side == PositionSide.SHORT:
            if position.stop_loss is not None and current_price >= position.stop_loss:
                return True, f"SHORT stop_loss hit ({current_price:.2f} >= {position.stop_loss:.2f})"
            if position.trailing_stop is not None and current_price >= position.trailing_stop:
                return True, f"SHORT trailing_stop hit ({current_price:.2f} >= {position.trailing_stop:.2f})"
            if position.take_profit is not None and current_price <= position.take_profit:
                return True, f"SHORT take_profit hit ({current_price:.2f} <= {position.take_profit:.2f})"

        return False, None

