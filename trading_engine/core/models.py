from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class InstrumentType(str, Enum):
    EQUITY = "EQUITY"
    OPTION = "OPTION"


class OptionType(str, Enum):
    CE = "CE"
    PE = "PE"


class OptionOffset(str, Enum):
    ATM = "ATM"
    ITM1 = "ITM1"
    ITM2 = "ITM2"
    ITM3 = "ITM3"
    OTM1 = "OTM1"
    OTM2 = "OTM2"
    OTM3 = "OTM3"


class PriceType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"


class ProductType(str, Enum):
    MIS = "MIS"
    CNC = "CNC"
    NRML = "NRML"


class PositionSide(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"


class PositionStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    RECONCILED_CLOSED = "RECONCILED_CLOSED"


class TaskStatus(str, Enum):
    ACTIVE = "ACTIVE"
    IN_POSITION = "IN_POSITION"
    STOPPED = "STOPPED"


class TradingTask(BaseModel):
    """Persistent symbol monitoring task created via Telegram bot or restored from open positions."""

    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(..., min_length=1)
    exchange: str = Field(default="NSE", min_length=1)
    strategy_name: str = Field(default="ema_crossover", min_length=1)
    product: ProductType = ProductType.CNC
    interval: str = Field(default="1h", min_length=1)
    status: TaskStatus = TaskStatus.ACTIVE
    chat_id: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_checked_at: Optional[datetime] = None
    last_price: Optional[float] = None
    last_signal_summary: str = Field(default="Queued — awaiting market check")
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("symbol", "exchange")
    @classmethod
    def uppercase_identifiers(cls, v: str) -> str:
        return v.strip().upper()


class Signal(BaseModel):
    """Validated trading signal emitted by a strategy."""

    model_config = ConfigDict(extra="forbid")

    signal_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    strategy_name: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    exchange: str = Field(..., min_length=1)
    action: Action
    instrument_type: InstrumentType = InstrumentType.EQUITY
    quantity: int = Field(..., gt=0)
    price_type: PriceType = PriceType.MARKET
    product: ProductType = ProductType.MIS
    reference_price: float = Field(..., gt=0.0)
    stop_loss: Optional[float] = Field(default=None, gt=0.0)
    take_profit: Optional[float] = Field(default=None, gt=0.0)

    # Options-specific fields
    underlying: Optional[str] = None
    expiry_date: Optional[str] = None
    offset: Optional[OptionOffset] = None
    option_type: Optional[OptionType] = None

    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    reason: str = Field(default="")
    metadata: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("expiry_date")
    @classmethod
    def validate_expiry_format(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip().upper()
        if len(cleaned) != 7:
            raise ValueError(f"expiry_date must be in DDMMMYY format (e.g. '26NOV26'), got '{v}'")
        datetime.strptime(cleaned, "%d%b%y")
        return cleaned

    @model_validator(mode="after")
    def validate_option_fields(self) -> "Signal":
        if self.instrument_type == InstrumentType.OPTION:
            if not self.underlying:
                self.underlying = self.symbol
            if self.option_type is None:
                raise ValueError("option_type ('CE' or 'PE') is required when instrument_type is OPTION")
            if self.offset is None:
                self.offset = OptionOffset.ATM
        return self


class OrderIntent(BaseModel):
    """Risk-approved order instruction ready for routing to OpenAlgo."""

    model_config = ConfigDict(extra="forbid")

    intent_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    signal_id: str
    strategy_name: str
    symbol: str
    exchange: str
    action: Action
    instrument_type: InstrumentType
    quantity: int = Field(..., gt=0)
    position_size: int = Field(default=0)
    price_type: PriceType = PriceType.MARKET
    limit_price: Optional[float] = Field(default=None, gt=0.0)
    product: ProductType = ProductType.MIS
    is_exit: bool = False

    # Options-specific routing attributes
    underlying: Optional[str] = None
    expiry_date: Optional[str] = None
    offset: Optional[OptionOffset] = None
    option_type: Optional[OptionType] = None

    reference_price: float = Field(..., gt=0.0)
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ExecutionResult(BaseModel):
    """Normalized broker execution response from OpenAlgo."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    order_id: Optional[str] = None
    intent_id: str
    strategy_name: str
    symbol: str
    action: Action
    quantity: int
    executed_price: float
    status: str
    raw_response: dict[str, Any] = Field(default_factory=dict)
    error_message: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PositionState(BaseModel):
    """Active or historical position tracked in local persistence."""

    model_config = ConfigDict(extra="forbid")

    position_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    strategy_name: str
    symbol: str
    exchange: str
    instrument_type: InstrumentType = InstrumentType.EQUITY
    side: PositionSide
    quantity: int = Field(..., ge=0)
    entry_price: float = Field(..., gt=0.0)
    current_price: float = Field(..., gt=0.0)
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    trailing_stop: Optional[float] = None
    highest_price: float = Field(default=0.0)
    lowest_price: float = Field(default=0.0)
    product: ProductType = ProductType.MIS

    # Options-specific state
    underlying: Optional[str] = None
    expiry_date: Optional[str] = None
    offset: Optional[OptionOffset] = None
    option_type: Optional[OptionType] = None
    resolved_option_symbol: Optional[str] = None

    status: PositionStatus = PositionStatus.OPEN
    entry_order_id: Optional[str] = None
    exit_order_id: Optional[str] = None
    opened_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: Optional[datetime] = None
    exit_price: Optional[float] = None
    realized_pnl: float = 0.0
    exit_reason: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def init_price_extremes(self) -> "PositionState":
        if self.highest_price <= 0.0:
            self.highest_price = max(self.entry_price, self.current_price)
        if self.lowest_price <= 0.0:
            self.lowest_price = min(self.entry_price, self.current_price)
        return self

    @property
    def position_key(self) -> str:
        """Unique key identifying an active strategy position."""
        if self.instrument_type == InstrumentType.OPTION:
            opt_part = f"{self.underlying or self.symbol}:{self.expiry_date}:{self.option_type.value if self.option_type else 'OPT'}:{self.offset.value if self.offset else 'ATM'}"
            return f"{self.strategy_name}:{opt_part}"
        return f"{self.strategy_name}:{self.exchange}:{self.symbol}"

    @property
    def unrealized_pnl(self) -> float:
        if self.status != PositionStatus.OPEN or self.quantity == 0:
            return 0.0
        if self.side == PositionSide.LONG:
            return (self.current_price - self.entry_price) * self.quantity
        if self.side == PositionSide.SHORT:
            return (self.entry_price - self.current_price) * self.quantity
        return 0.0

    def update_market_price(self, price: float) -> None:
        if price <= 0:
            return
        self.current_price = price
        if price > self.highest_price:
            self.highest_price = price
        if self.lowest_price <= 0 or price < self.lowest_price:
            self.lowest_price = price


class RiskConfig(BaseModel):
    """Global risk parameters."""

    model_config = ConfigDict(extra="ignore")

    max_daily_loss: float = Field(default=15000.0, gt=0.0)
    max_trades_per_day: int = Field(default=12, gt=0)
    max_concurrent_positions: int = Field(default=3, gt=0)
    cooldown_seconds: int = Field(default=180, ge=0)
    max_loss_per_trade: float = Field(default=4000.0, gt=0.0)
    default_trailing_sl_pct: float = Field(default=0.005, gt=0.0)


class MarketHoursConfig(BaseModel):
    """Market session time filters (HH:MM in IST)."""

    model_config = ConfigDict(extra="ignore")

    market_open: str = "09:15"
    entry_start: str = "09:20"
    entry_cutoff: str = "15:00"
    auto_square_off: str = "15:15"
    market_close: str = "15:30"

