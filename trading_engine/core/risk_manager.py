from __future__ import annotations

from datetime import datetime, time, timedelta
import logging
from typing import Any, Optional
from zoneinfo import ZoneInfo

from core.expiry_calculator import ExpiryCalculator
from core.models import (
    Action,
    InstrumentType,
    MarketHoursConfig,
    OrderIntent,
    PositionSide,
    PositionState,
    PriceType,
    RiskConfig,
    Signal,
)


IST = ZoneInfo("Asia/Kolkata")


class RiskManager:
    """
    Centralized pre-trade and intraday risk gatekeeper.
    Enforces:
      - Market session time windows (entry window & auto square-off cutoff)
      - Daily realized + unrealized loss limits (`max_daily_loss`)
      - Daily trade count limits (`max_trades_per_day`)
      - Concurrent open position caps (`max_concurrent_positions`)
      - Per-symbol / per-strategy cooldown periods (`cooldown_seconds`)
      - Lot size validation for F&O option orders
    """

    def __init__(
        self,
        risk_config: Optional[RiskConfig] = None,
        market_hours: Optional[MarketHoursConfig] = None,
        instruments_config: Optional[dict[str, Any]] = None,
        expiry_calculator: Optional[ExpiryCalculator] = None,
    ) -> None:
        self.config = risk_config or RiskConfig()
        self.market_hours = market_hours or MarketHoursConfig()
        self.instruments = instruments_config or {}
        self.expiry_calculator = expiry_calculator or ExpiryCalculator()
        self.logger = logging.getLogger("Core.RiskManager")

        self._last_signal_timestamps: dict[str, datetime] = {}

    @staticmethod
    def _parse_hhmm(hhmm: str) -> time:
        parts = hhmm.strip().split(":")
        return time(hour=int(parts[0]), minute=int(parts[1]))

    def is_within_entry_window(self, now: Optional[datetime] = None) -> bool:
        """Checks whether current IST time falls within [entry_start, entry_cutoff]."""
        current_dt = (now or datetime.now(IST)).astimezone(IST)
        current_time = current_dt.time()
        start = self._parse_hhmm(self.market_hours.entry_start)
        cutoff = self._parse_hhmm(self.market_hours.entry_cutoff)
        return start <= current_time <= cutoff

    def is_square_off_time(self, now: Optional[datetime] = None) -> bool:
        """Returns True if current IST time is at or past `auto_square_off`."""
        current_dt = (now or datetime.now(IST)).astimezone(IST)
        current_time = current_dt.time()
        sq_time = self._parse_hhmm(self.market_hours.auto_square_off)
        return current_time >= sq_time

    def is_daily_loss_breached(self, realized_pnl: float, unrealized_pnl: float = 0.0) -> bool:
        """Returns True if net daily PnL breaches `-max_daily_loss`."""
        total_pnl = realized_pnl + unrealized_pnl
        return total_pnl <= -abs(self.config.max_daily_loss)

    def get_lot_size(self, symbol: str) -> int:
        """Looks up the configured lot size for an index or equity symbol."""
        sym = symbol.upper()
        indices = self.instruments.get("indices", {})
        if sym in indices:
            return int(indices[sym].get("lot_size", 1))
        equities = self.instruments.get("equities", {})
        if sym in equities:
            return int(equities[sym].get("lot_size", 1))
        # Default fallback lot sizes for major indices
        defaults = {"NIFTY": 65, "BANKNIFTY": 30, "FINNIFTY": 65, "MIDCPNIFTY": 120}
        return defaults.get(sym, 1)

    def normalize_option_quantity(self, underlying: str, requested_qty: int) -> int:
        """Ensures option order quantity is an exact positive multiple of the lot size."""
        lot_size = max(1, self.get_lot_size(underlying))
        if requested_qty < lot_size:
            return lot_size
        remainder = requested_qty % lot_size
        if remainder != 0:
            adjusted = (requested_qty // lot_size) * lot_size
            self.logger.warning(
                "Adjusted option quantity for %s from %d to nearest lot multiple %d (lot_size=%d)",
                underlying,
                requested_qty,
                adjusted,
                lot_size,
            )
            return max(lot_size, adjusted)
        return requested_qty

    def record_trade_event(self, strategy_name: str, symbol: str, when: Optional[datetime] = None) -> None:
        """Records timestamp of an entry or exit to enforce cooldowns."""
        ts = when or datetime.now(IST)
        key = f"{strategy_name}:{symbol.upper()}"
        self._last_signal_timestamps[key] = ts

    def is_on_cooldown(
        self,
        strategy_name: str,
        symbol: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Checks if `(strategy_name, symbol)` is within the cooldown window."""
        if self.config.cooldown_seconds <= 0:
            return False
        key = f"{strategy_name}:{symbol.upper()}"
        last_ts = self._last_signal_timestamps.get(key)
        if last_ts is None:
            return False
        current = now or datetime.now(IST)
        elapsed = (current - last_ts).total_seconds()
        return elapsed < self.config.cooldown_seconds

    def evaluate_signal(
        self,
        signal: Signal,
        open_positions: list[PositionState],
        realized_pnl_today: float,
        trades_today: int,
        now: Optional[datetime] = None,
        enforce_market_hours: bool = True,
    ) -> tuple[bool, Optional[OrderIntent], str]:
        """
        Validates a strategy `Signal` against all risk rules and returns
        `(approved, OrderIntent | None, reason)`.
        """
        current_dt = now or datetime.now(IST)
        is_scale_in = bool(signal.metadata.get("is_scale_in", False))
        is_partial_exit = bool(signal.metadata.get("is_partial_exit", False))

        # 1. Time filter check
        if enforce_market_hours and not self.is_within_entry_window(current_dt):
            return False, None, f"Outside allowed entry window ({self.market_hours.entry_start}-{self.market_hours.entry_cutoff} IST)"

        # 2. Daily loss circuit breaker (never block partial profit-taking exits)
        unrealized_pnl = sum(p.unrealized_pnl for p in open_positions)
        if not is_partial_exit and self.is_daily_loss_breached(realized_pnl_today, unrealized_pnl):
            total_pnl = realized_pnl_today + unrealized_pnl
            return (
                False,
                None,
                f"Daily loss limit breached (net PnL={total_pnl:.2f}, limit=-{self.config.max_daily_loss:.2f})",
            )

        # 3. Max daily trade count check (never block partial profit-taking exits)
        if not is_partial_exit and trades_today >= self.config.max_trades_per_day:
            return (
                False,
                None,
                f"Max trades per day reached ({trades_today}/{self.config.max_trades_per_day})",
            )

        # 4. Duplicate / Scale-In / Partial-Exit position check for same strategy & symbol/underlying
        target_symbol = (signal.underlying or signal.symbol).upper()
        existing_same_pos: Optional[PositionState] = None
        for pos in open_positions:
            pos_sym = (pos.underlying or pos.symbol).upper()
            if pos.strategy_name == signal.strategy_name and pos_sym == target_symbol:
                existing_same_pos = pos
                break

        if existing_same_pos is not None and not (is_scale_in or is_partial_exit):
            return (
                False,
                None,
                f"Active position already exists for {signal.strategy_name} on {target_symbol}",
            )

        if is_partial_exit and existing_same_pos is None:
            return (
                False,
                None,
                f"Cannot execute partial exit for {signal.strategy_name} on {target_symbol}: no open position",
            )

        # 5. Max concurrent positions check (only applies when opening a net-new position)
        if existing_same_pos is None and len(open_positions) >= self.config.max_concurrent_positions:
            return (
                False,
                None,
                f"Max concurrent positions reached ({len(open_positions)}/{self.config.max_concurrent_positions})",
            )

        # 6. Cooldown check (never block partial profit-taking exits)
        if not is_partial_exit and self.is_on_cooldown(signal.strategy_name, target_symbol, current_dt):
            return (
                False,
                None,
                f"Cooldown active for {signal.strategy_name}:{target_symbol} ({self.config.cooldown_seconds}s)",
            )

        # 7. Quantity & expiry normalization
        quantity = signal.quantity
        expiry_date = signal.expiry_date
        if signal.instrument_type == InstrumentType.OPTION:
            underlying = (signal.underlying or signal.symbol).upper()
            quantity = self.normalize_option_quantity(underlying, quantity)
            if not expiry_date:
                expiry_date = self.expiry_calculator.get_expiry(
                    underlying=underlying,
                    reference_date=current_dt.date(),
                )

        # 8. Risk-per-trade stop-loss distance check & quantity cap (skip for partial profit-taking exits)
        if not is_partial_exit and signal.stop_loss is not None and signal.instrument_type == InstrumentType.EQUITY:
            per_unit_risk = abs(signal.reference_price - signal.stop_loss)
            if per_unit_risk > 0:
                total_trade_risk = per_unit_risk * quantity
                if total_trade_risk > self.config.max_loss_per_trade:
                    capped_qty = max(1, int(self.config.max_loss_per_trade // per_unit_risk))
                    self.logger.info(
                        "Capping quantity for %s from %d to %d to respect max_loss_per_trade=%.2f",
                        signal.symbol,
                        quantity,
                        capped_qty,
                        self.config.max_loss_per_trade,
                    )
                    quantity = capped_qty

        # Target position_size for OpenAlgo placesmartorder
        if existing_same_pos is not None and is_scale_in:
            if signal.action == Action.BUY:
                target_position_size = existing_same_pos.quantity + quantity
            else:
                target_position_size = -(existing_same_pos.quantity + quantity)
        elif existing_same_pos is not None and is_partial_exit:
            remaining_qty = max(0, existing_same_pos.quantity - quantity)
            target_position_size = remaining_qty if existing_same_pos.side == PositionSide.LONG else -remaining_qty
        else:
            target_position_size = quantity if signal.action == Action.BUY else -quantity

        intent = OrderIntent(
            signal_id=signal.signal_id,
            strategy_name=signal.strategy_name,
            symbol=signal.symbol.upper(),
            exchange=signal.exchange.upper(),
            action=signal.action,
            instrument_type=signal.instrument_type,
            quantity=quantity,
            position_size=target_position_size,
            price_type=signal.price_type,
            product=signal.product,
            is_exit=False,
            underlying=signal.underlying.upper() if signal.underlying else None,
            expiry_date=expiry_date,
            offset=signal.offset,
            option_type=signal.option_type,
            reference_price=signal.reference_price,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            metadata=dict(signal.metadata),
        )
        return True, intent, "Approved"

    def build_exit_intent(self, position: PositionState, reason: str = "Strategy Exit") -> OrderIntent:
        """
        Creates an `OrderIntent` that flattens/squares off an open `PositionState`.
        For equities via `placesmartorder`, sets `position_size=0` and opposite `action`.
        For options via `optionsorder`, emits the opposite `action` with the exact open lot quantity.
        """
        exit_action = Action.SELL if position.side == PositionSide.LONG else Action.BUY

        return OrderIntent(
            signal_id=f"exit_{position.position_id}",
            strategy_name=position.strategy_name,
            symbol=position.symbol,
            exchange=position.exchange,
            action=exit_action,
            instrument_type=position.instrument_type,
            quantity=position.quantity,
            position_size=0,  # Net target position = 0 to square off in placesmartorder
            price_type=PriceType.MARKET,
            product=position.product,
            is_exit=True,
            underlying=position.underlying,
            expiry_date=position.expiry_date,
            offset=position.offset,
            option_type=position.option_type,
            reference_price=max(position.current_price, 0.01),
            metadata={"exit_reason": reason, "position_id": position.position_id},
        )

