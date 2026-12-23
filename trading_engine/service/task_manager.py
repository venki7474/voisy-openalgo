from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import logging
import os
import threading
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from core.expiry_calculator import ExpiryCalculator
from core.models import (
    Action,
    InstrumentType,
    MarketHoursConfig,
    PositionSide,
    PositionState,
    PositionStatus,
    ProductType,
    RiskConfig,
    TaskStatus,
    TradingTask,
)
from core.risk_manager import RiskManager
from core.state_store import StateStore
from data.feed_manager import FeedManager
from data.news_scanner import (
    CatalystEvent,
    OrderAnnouncement,
    OrderWinScanner,
    SeenFilingsStore,
    WatchlistStore,
    format_premarket_briefing,
)
from execution.openalgo_router import OpenAlgoRouter
from strategies.ema_crossover import EMACrossoverStrategy
from strategies.registry import call_generate_signal, discover_strategies, instantiate_strategy
from strategies.swing_momentum import SwingMomentumStrategy


IST = ZoneInfo("Asia/Kolkata")
VALID_INTERVALS = {"5m", "15m", "30m", "1h", "D"}
VALID_INTRADAY_INTERVALS = {"5m", "15m", "30m"}


class TaskManager:
    """
    Production task manager and market-hours execution coordinator supporting BOTH:
      - Multi-day CNC equity delivery tasks (calibrated interval per stock, overnight carry)
      - Intraday MIS tasks (user-specified interval 5m/15m/30m, tighter intraday stops/trailing,
        and automatic pre-broker square-off at 15:10 IST — 5 minutes before Angel One's 15:15 RMS penalty)

    Key Capabilities:
      - Auto-detects and takes over manual broker positions from OpenAlgo `positionbook()`
        (same-day MIS / CNC) and `holdings()` (settled T+1 Demat CNC) on `START` or `TAKEOVER`.
      - Persists all tasks and positions in SQLite so they survive Docker restarts and resume
        automatically at 09:00 IST on live NSE market days.
      - Supports `START`, `TAKEOVER`, `STATUS ALL`, `STATUS <SYMBOL>`, `STOP`, and immediate `EXIT`.
    """

    def __init__(
        self,
        config: dict[str, Any],
        state_store: StateStore,
        feed_manager: FeedManager,
        router: OpenAlgoRouter,
        risk_manager: Optional[RiskManager] = None,
        expiry_calculator: Optional[ExpiryCalculator] = None,
        on_notify: Optional[Callable[[Optional[str], str], None]] = None,
        default_chat_id: Optional[str] = None,
        news_scanner: Optional[OrderWinScanner] = None,
        watchlist_store: Optional[WatchlistStore] = None,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.feed_manager = feed_manager
        self.router = router
        self.expiry_calculator = expiry_calculator or ExpiryCalculator()
        self.on_notify = on_notify
        self.default_chat_id = default_chat_id
        self.logger = logging.getLogger("Service.TaskManager")
        self._lock = threading.RLock()

        service_cfg = config.get("service", {}) or {}
        self.active_start_str: str = str(service_cfg.get("active_start", "09:00"))
        self.active_end_str: str = str(service_cfg.get("active_end", "16:00"))
        self.order_start_str: str = str(service_cfg.get("order_start", "09:15"))
        self.order_end_str: str = str(service_cfg.get("order_end", "15:25"))
        self.enforce_order_hours: bool = bool(service_cfg.get("enforce_order_hours", True))
        self.cnc_allow_short: bool = bool(service_cfg.get("cnc_allow_short", False))

        # Pre-broker intraday square-off (default 15:10 IST — 5 mins BEFORE Angel One's 15:15 RMS trigger)
        self.intraday_entry_start_str: str = str(service_cfg.get("intraday_entry_start", "09:25"))
        self.intraday_entry_cutoff_str: str = str(service_cfg.get("intraday_entry_cutoff", "14:45"))
        self.intraday_square_off_str: str = str(service_cfg.get("intraday_square_off_time", "15:10"))
        ema_cfg = (config.get("strategies", {}) or {}).get("ema_crossover", {}) or {}
        self.intraday_sl_cooldown_minutes: int = int(
            ema_cfg.get("intraday_sl_cooldown_minutes", service_cfg.get("intraday_sl_cooldown_minutes", 30))
        )
        self.intraday_max_sl_hits_per_day: int = int(
            ema_cfg.get("intraday_max_sl_hits_per_day", service_cfg.get("intraday_max_sl_hits_per_day", 2))
        )

        # Broker session (Angel One SmartAPI token) health check & alerting
        self.token_check_time_str: str = str(service_cfg.get("token_check_time", "08:50"))
        self.token_alert_cooldown_minutes: int = int(service_cfg.get("token_alert_cooldown_minutes", 30))
        self.token_probe_symbol: str = str(service_cfg.get("token_probe_symbol", "BHARTIARTL")).strip().upper()
        self.openalgo_host: str = os.getenv("OPENALGO_HOST", "https://algo.voisy.in").strip().rstrip("/")
        self.broker_session_valid: Optional[bool] = None
        self.broker_session_status: str = "UNCHECKED"
        self.broker_session_detail: str = "Not checked yet"
        self.last_token_check_at: Optional[datetime] = None
        self._last_token_alert_at: Optional[datetime] = None

        self.ema_base_config: dict[str, Any] = dict(
            config.get("strategies", {}).get("ema_crossover", {}) or {}
        )
        self.swing_base_config: dict[str, Any] = dict(
            config.get("strategies", {}).get("swing_momentum", {}) or {}
        )

        # Build calibrated CNC interval map (`cnc_symbol_intervals` takes precedence over `symbol_intervals`)
        raw_sym_tf = self.ema_base_config.get("symbol_intervals", {}) or {}
        raw_cnc_tf = self.ema_base_config.get("cnc_symbol_intervals", {}) or {}
        self.cnc_interval_map: dict[str, str] = {
            str(k).strip().upper(): str(v).strip() for k, v in raw_sym_tf.items()
        }
        for k, v in raw_cnc_tf.items():
            self.cnc_interval_map[str(k).strip().upper()] = str(v).strip()

        self.default_cnc_interval: str = str(
            self.ema_base_config.get("default_interval", "1h")
        ).strip()
        self.exchange: str = str(self.ema_base_config.get("exchange", "NSE")).strip().upper()

        # Pre-Market Order Win & Government Tender Scanner configuration
        scanner_cfg = config.get("premarket_scanner", {}) or {}
        self.premarket_scanner_enabled: bool = bool(scanner_cfg.get("enabled", True))
        self.premarket_scan_time_str: str = str(scanner_cfg.get("scan_time_ist", "08:45"))
        self.premarket_reset_time_str: str = str(scanner_cfg.get("reset_time_ist", "15:35"))
        self.premarket_min_order_cr: float = float(scanner_cfg.get("min_order_value_cr", 25.0))
        self.premarket_max_shortlisted: int = int(scanner_cfg.get("max_shortlisted_stocks", 5))
        self.news_min_opening_wait_minutes: int = int(scanner_cfg.get("min_opening_wait_minutes", 10))
        self.news_max_gap_up_pct: float = float(scanner_cfg.get("max_gap_up_pct", 6.5))
        self.premarket_require_approval: bool = bool(scanner_cfg.get("require_telegram_approval", True))
        raw_app_prod = str(scanner_cfg.get("approved_product", "MIS")).strip().upper()
        self.premarket_approved_product: ProductType = (
            ProductType.MIS if raw_app_prod == "MIS" else ProductType.CNC
        )
        self.premarket_approved_interval: str = str(scanner_cfg.get("approved_interval", "15m")).strip()
        self.premarket_auto_start_tasks: bool = bool(scanner_cfg.get("auto_start_tasks", False))

        db_path_norm = str(self.state_store.db_path).replace("\\", "/")
        state_fallback_wl = self.state_store.db_path.parent / "watchlist.json"
        self.watchlist_store = (
            watchlist_store
            if watchlist_store is not None
            else WatchlistStore(
                path=(
                    state_fallback_wl
                    if not db_path_norm.endswith("state/trading_state.db")
                    else self.state_store.db_path.parent.parent
                    / str(scanner_cfg.get("watchlist_path", "config/watchlist.json"))
                ),
                fallback_path=state_fallback_wl,
            )
        )
        self.seen_filings_store = SeenFilingsStore(
            path=self.state_store.db_path.parent / "seen_filings.json",
            fallback_path=self.state_store.db_path.parent / "seen_filings.json",
        )
        self.preopen_check_time_str: str = str(scanner_cfg.get("preopen_check_time_ist", "09:09"))
        self.intraday_poll_interval_seconds: float = float(scanner_cfg.get("intraday_poll_interval_seconds", 60.0))
        self.last_scan_winners: list[CatalystEvent] = []

        slm_cfg = dict(service_cfg.get("slm", {}) or {})
        scanner_use_slm = bool(scanner_cfg.get("use_slm", False))
        ollama_url = (
            os.getenv("OLLAMA_HOST")
            or os.getenv("OLLAMA_URL")
            or str(slm_cfg.get("api_url", "http://localhost:11434"))
        )
        slm_model = os.getenv("SLM_MODEL") or str(slm_cfg.get("model", "qwen2.5:1.5b"))

        self.news_scanner: OrderWinScanner = news_scanner or OrderWinScanner(
            min_order_value_cr=self.premarket_min_order_cr,
            max_shortlisted_stocks=self.premarket_max_shortlisted,
            seen_store=self.seen_filings_store,
            use_slm=scanner_use_slm,
            ollama_url=ollama_url,
            slm_model=slm_model,
        )

        if risk_manager is not None:
            self.risk_manager = risk_manager
        else:
            risk_cfg = RiskConfig(**(config.get("risk", {}) or {}))
            cnc_hours = MarketHoursConfig(
                market_open="09:15",
                entry_start=self.order_start_str,
                entry_cutoff=self.order_end_str,
                auto_square_off="15:30",
                market_close="15:30",
            )
            self.risk_manager = RiskManager(
                risk_config=risk_cfg,
                market_hours=cnc_hours,
                instruments_config=config.get("instruments", {}) or {},
                expiry_calculator=self.expiry_calculator,
            )

    @staticmethod
    def _parse_hhmm(hhmm: str) -> time:
        parts = hhmm.strip().split(":")
        return time(hour=int(parts[0]), minute=int(parts[1]))

    def is_market_session_active(self, now: Optional[datetime] = None) -> tuple[bool, str]:
        """Checks whether current IST date/time is a live NSE trading day within `09:00 - 16:00 IST`."""
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if not self.expiry_calculator.is_trading_day(now_ist.date()):
            day_name = now_ist.strftime("%A")
            reason = (
                f"Weekend ({day_name})"
                if now_ist.weekday() >= 5
                else f"NSE Market Holiday ({now_ist.strftime('%Y-%m-%d')})"
            )
            return False, f"CLOSED — {reason}"

        curr_t = now_ist.time()
        start_t = self._parse_hhmm(self.active_start_str)
        end_t = self._parse_hhmm(self.active_end_str)
        if curr_t < start_t:
            return False, f"PRE-MARKET — starts at {self.active_start_str} IST"
        if curr_t > end_t:
            return False, f"POST-MARKET — resumes next trading day at {self.active_start_str} IST"
        return True, f"LIVE WINDOW ({self.active_start_str}–{self.active_end_str} IST)"

    def is_order_window_open(self, now: Optional[datetime] = None) -> bool:
        """Returns True if within NSE cash order hours (`09:15 - 15:25 IST`) on a live trading day."""
        active, _ = self.is_market_session_active(now)
        if not active:
            return False
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        return self._parse_hhmm(self.order_start_str) <= now_ist.time() <= self._parse_hhmm(self.order_end_str)

    def is_intraday_square_off_due(self, now: Optional[datetime] = None) -> bool:
        """Returns True if current IST time is >= `intraday_square_off_str` (15:10 IST, pre-broker RMS)."""
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        return now_ist.time() >= self._parse_hhmm(self.intraday_square_off_str)

    def is_intraday_entry_window_open(self, now: Optional[datetime] = None) -> bool:
        """Returns True if within allowed MIS intraday entry hours (`09:25 - 14:45 IST`)."""
        active, _ = self.is_market_session_active(now)
        if not active:
            return False
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        return (
            self._parse_hhmm(self.intraday_entry_start_str)
            <= now_ist.time()
            <= self._parse_hhmm(self.intraday_entry_cutoff_str)
        )

    def resolve_cnc_interval(
        self,
        symbol: str,
        requested_interval: Optional[str] = None,
    ) -> str:
        """Resolves the calibrated CNC interval for `symbol` (or validates an explicit override)."""
        if requested_interval:
            cleaned = requested_interval.strip()
            if cleaned in VALID_INTERVALS:
                return cleaned
            if cleaned.upper() == "D":
                return "D"
        sym = symbol.strip().upper()
        return self.cnc_interval_map.get(sym, self.default_cnc_interval)

    def _compute_stop_loss_for_position(
        self,
        entry_price: float,
        side: PositionSide,
        product: ProductType,
        strategy_name: str = "ema_crossover",
    ) -> float:
        if strategy_name == "swing_momentum":
            stop_pct = float(self.swing_base_config.get("max_stop_pct", 5.5)) / 100.0
        else:
            is_mis = product == ProductType.MIS
            dummy_cfg = dict(self.ema_base_config)
            dummy_cfg["intraday"] = is_mis
            dummy_cfg["product"] = product.value
            strat = EMACrossoverStrategy(config=dummy_cfg)
            stop_pct = strat.max_loss_stop_pct / 100.0
        if side == PositionSide.SHORT:
            return round(entry_price * (1.0 + stop_pct), 2)
        return round(entry_price * (1.0 - stop_pct), 2)

    def _import_position_into_store(
        self,
        symbol: str,
        exchange: str,
        product: ProductType,
        side: PositionSide,
        quantity: int,
        average_price: float,
        ltp: float,
        source: str,
        strategy_name: str = "ema_crossover",
    ) -> PositionState:
        sl = self._compute_stop_loss_for_position(
            average_price,
            side,
            product,
            strategy_name=strategy_name,
        )
        init_r = round(abs(average_price - sl), 4)
        meta: dict[str, Any] = {
            "taken_over": True,
            "broker_source": source,
            "scale_in_count": 0,
            "held_through_sell_cross": False,
            "rebased_quantity": int(self.ema_base_config.get("add_quantity", 10)),
        }
        if strategy_name == "swing_momentum":
            meta["partial_booked"] = False
            meta["initial_risk_per_share"] = init_r
            meta["entry_date"] = datetime.now(IST).date().isoformat()

        pos = PositionState(
            strategy_name=strategy_name,
            symbol=symbol.upper(),
            exchange=exchange.upper(),
            instrument_type=InstrumentType.EQUITY,
            side=side,
            quantity=int(quantity),
            entry_price=round(float(average_price), 4),
            current_price=round(float(ltp if ltp > 0 else average_price), 4),
            stop_loss=sl,
            product=product,
            status=PositionStatus.OPEN,
            entry_order_id=f"TAKEOVER_{source.upper()}",
            metadata=meta,
        )
        self.state_store.save_position(pos)
        return pos

    @staticmethod
    def _normalize_strategy_name(strategy_name: Optional[str]) -> str:
        val = (strategy_name or "ema_crossover").strip().lower()
        if val in {"swing", "swing_momentum"}:
            return "swing_momentum"
        if val in {"ema", "ema_crossover"}:
            return "ema_crossover"
        discovered = discover_strategies()
        if val in discovered:
            return val
        raise ValueError(
            f"Unknown strategy '{strategy_name}'. Available strategies: {', '.join(sorted(discovered.keys()))}"
        )

    def start_task(
        self,
        symbol: str,
        chat_id: Optional[str] = None,
        interval: Optional[str] = None,
        product: ProductType = ProductType.CNC,
        strategy_name: str = "ema_crossover",
        auto_takeover: bool = True,
        tolerance_pct: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> tuple[TradingTask, str]:
        """
        Registers or resumes monitoring for `symbol` (CNC EMA, SWING_MOMENTUM, or MIS Intraday).
        Automatically checks OpenAlgo `positionbook()` / `holdings()` to take over any
        existing manual broker position so the engine manages it instead of opening a duplicate.
        """
        with self._lock:
            sym = symbol.strip().upper()
            if not sym or not sym.replace("-", "").replace("&", "").isalnum():
                raise ValueError(f"Invalid stock symbol: '{symbol}'")

            resolved_strategy = self._normalize_strategy_name(strategy_name)
            if resolved_strategy == "swing_momentum":
                product = ProductType.CNC
                resolved_tf = str(self.swing_base_config.get("entry_interval", "1h"))
                if interval and interval.strip() in VALID_INTERVALS:
                    resolved_tf = interval.strip()
            elif product == ProductType.MIS:
                cleaned_tf = (interval or "").strip()
                if cleaned_tf not in VALID_INTRADAY_INTERVALS:
                    raise ValueError(
                        f"For Intraday (MIS), please specify a valid interval ({', '.join(sorted(VALID_INTRADAY_INTERVALS))}). "
                        f"Example: START {sym} MIS 15m"
                    )
                resolved_tf = cleaned_tf
            else:
                resolved_tf = self.resolve_cnc_interval(sym, requested_interval=interval)

            existing_open = self.state_store.get_open_positions_by_symbol(sym)
            auto_taken_over: Optional[PositionState] = None

            # Auto-detect manual broker position if local store has no open position yet
            if not existing_open and auto_takeover:
                broker_pos = self.router.find_broker_position(
                    symbol=sym,
                    product=product,
                    allow_in_dry_run=True,
                )
                if broker_pos is not None:
                    auto_taken_over = self._import_position_into_store(
                        symbol=sym,
                        exchange=broker_pos["exchange"],
                        product=broker_pos["product"],
                        side=broker_pos["side"],
                        quantity=broker_pos["quantity"],
                        average_price=broker_pos["average_price"],
                        ltp=broker_pos["ltp"],
                        source=broker_pos["source"],
                        strategy_name=resolved_strategy,
                    )
                    existing_open = [auto_taken_over]
                    self.logger.info(
                        "AUTO-TAKEOVER: Imported existing %s %s (%s) position on %s (%d qty @ %.2f from %s)",
                        auto_taken_over.product.value,
                        auto_taken_over.side.value,
                        resolved_strategy,
                        sym,
                        auto_taken_over.quantity,
                        auto_taken_over.entry_price,
                        broker_pos["source"],
                    )

            existing_task = self.state_store.get_task(sym)
            target_status = TaskStatus.IN_POSITION if existing_open else TaskStatus.ACTIVE
            metadata = dict(existing_task.metadata) if existing_task else {}
            metadata.pop("stop_after_exit", None)
            metadata.pop("intraday_squared_off_date", None)
            metadata["requested_interval"] = resolved_tf
            if not existing_open:
                metadata["catchup_entry_armed"] = True
                if tolerance_pct is not None and tolerance_pct > 0:
                    metadata["post_crossover_tolerance_pct"] = float(tolerance_pct)
            else:
                metadata["catchup_entry_armed"] = False
                for open_p in existing_open:
                    if open_p.metadata.get("interval") != resolved_tf:
                        open_p.metadata["interval"] = resolved_tf
                        self.state_store.save_position(open_p)

            if resolved_strategy == "swing_momentum":
                strat_display = "Swing Momentum D+1h (Conservative 1% Risk, 3-Slot)"
            elif resolved_strategy == "ema_crossover":
                strat_display = "EMA 9/21"
            else:
                strat_display = resolved_strategy
            interval_display = (
                f"D + {resolved_tf}"
                if resolved_strategy == "swing_momentum"
                else resolved_tf
            )

            if auto_taken_over is not None:
                summary_text = (
                    f"Auto-took over broker {auto_taken_over.product.value} {auto_taken_over.side.value} "
                    f"({auto_taken_over.quantity} qty @ ₹{auto_taken_over.entry_price:.2f})"
                )
            elif existing_open:
                p0 = existing_open[0]
                summary_text = f"Managing open {p0.product.value} {p0.side.value} ({p0.quantity} qty @ ₹{p0.entry_price:.2f})"
            else:
                summary_text = f"Monitoring started — waiting for {strat_display} {product.value} signal"

            task = TradingTask(
                symbol=sym,
                exchange=self.exchange,
                strategy_name=resolved_strategy,
                product=product,
                interval=resolved_tf,
                status=target_status,
                chat_id=chat_id or (existing_task.chat_id if existing_task else self.default_chat_id),
                created_at=existing_task.created_at if existing_task else datetime.now(timezone.utc),
                last_checked_at=existing_task.last_checked_at if existing_task else None,
                last_price=(existing_open[0].current_price if existing_open else (existing_task.last_price if existing_task else None)),
                last_signal_summary=summary_text,
                metadata=metadata,
            )
            saved = self.state_store.upsert_task(task)
            is_live, window_msg = self.is_market_session_active(now)
            mode_str = "DRY_RUN (Paper)" if self.router.dry_run else "LIVE (OpenAlgo)"

            lines = [
                f"{'🔄 AUTO-TAKEOVER & STARTED' if auto_taken_over else '✅ Task STARTED'}: {saved.symbol}",
                f"• Strategy: {strat_display} ({saved.product.value})",
                f"• Interval: {interval_display}",
                f"• Status: {saved.status.value}",
                f"• Execution Mode: {mode_str}",
                f"• Market Window: {window_msg}",
            ]
            if auto_taken_over is not None:
                lines.append(
                    f"• Imported Broker Position: {auto_taken_over.side.value} {auto_taken_over.quantity} qty "
                    f"@ ₹{auto_taken_over.entry_price:.2f} (SL: ₹{auto_taken_over.stop_loss:.2f}, source: {auto_taken_over.metadata.get('broker_source')})"
                )
            if saved.product == ProductType.MIS:
                lines.append(
                    f"• Intraday Safeguard: Entry window {self.intraday_entry_start_str}–{self.intraday_entry_cutoff_str} IST | "
                    f"Pre-broker auto square-off at {self.intraday_square_off_str} IST (avoids 15:15 broker RMS penalty)"
                )
            lines.append(
                "• Action: Monitoring live feed continuously now."
                if is_live
                else f"• Action: Saved in DB; will auto-start at {self.active_start_str} IST on next live market day."
            )
            return saved, "\n".join(lines)

    def takeover_position(
        self,
        symbol: str,
        chat_id: Optional[str] = None,
        product: Optional[ProductType] = None,
        interval: Optional[str] = None,
        strategy_name: str = "ema_crossover",
        manual_qty: Optional[int] = None,
        manual_price: Optional[float] = None,
        manual_side: PositionSide = PositionSide.LONG,
        now: Optional[datetime] = None,
    ) -> tuple[Optional[TradingTask], str]:
        """
        Explicitly takes over a manual broker position (CNC, SWING, or MIS Intraday) either by:
          1. Auto-detecting it from OpenAlgo `positionbook()` / `holdings()`, OR
          2. Using explicit `manual_qty` & `manual_price` (handy for DRY_RUN or partial handover).
        """
        with self._lock:
            sym = symbol.strip().upper()
            if not sym or not sym.replace("-", "").replace("&", "").isalnum():
                raise ValueError(f"Invalid stock symbol: '{symbol}'")

            resolved_strategy = self._normalize_strategy_name(strategy_name)
            existing_open = self.state_store.get_open_positions_by_symbol(sym)
            if existing_open:
                p = existing_open[0]
                return self.start_task(
                    symbol=sym,
                    chat_id=chat_id,
                    interval=interval,
                    product=product or p.product,
                    strategy_name=resolved_strategy,
                    auto_takeover=False,
                    now=now,
                )

            if manual_qty is not None and manual_price is not None:
                if manual_qty <= 0 or manual_price <= 0:
                    raise ValueError("Quantity and average entry price must be positive numbers.")
                resolved_product = ProductType.CNC if resolved_strategy == "swing_momentum" else (product or ProductType.CNC)
                if resolved_product == ProductType.MIS and (interval or "").strip() not in VALID_INTRADAY_INTERVALS:
                    raise ValueError(
                        f"For Intraday (MIS) takeover, please specify interval (5m, 15m, or 30m). "
                        f"Example: TAKEOVER {sym} MIS 15m {manual_qty} {manual_price}"
                    )
                self._import_position_into_store(
                    symbol=sym,
                    exchange=self.exchange,
                    product=resolved_product,
                    side=manual_side,
                    quantity=manual_qty,
                    average_price=manual_price,
                    ltp=manual_price,
                    source="manual_command",
                    strategy_name=resolved_strategy,
                )
                return self.start_task(
                    symbol=sym,
                    chat_id=chat_id,
                    interval=interval,
                    product=resolved_product,
                    strategy_name=resolved_strategy,
                    auto_takeover=False,
                    now=now,
                )

            # Auto-detect from broker positionbook / holdings
            search_prod = ProductType.CNC if resolved_strategy == "swing_momentum" else product
            broker_pos = self.router.find_broker_position(
                symbol=sym,
                product=search_prod,
                allow_in_dry_run=True,
            )
            if broker_pos is None:
                prod_hint = f" ({search_prod.value})" if search_prod else ""
                return None, (
                    f"⚠️ No open broker position/holding found for {sym}{prod_hint} on OpenAlgo.\n"
                    f"• To start scanning from flat: START {sym}"
                    + (" SWING" if resolved_strategy == "swing_momentum" else (f" MIS {interval}" if product == ProductType.MIS and interval else ""))
                    + f"\n• Or manual handover: TAKEOVER {sym} [CNC|MIS|SWING] [15m] <QTY> <AVG_PRICE>"
                )

            detected_product: ProductType = broker_pos["product"]
            if detected_product == ProductType.MIS and (interval or "").strip() not in VALID_INTRADAY_INTERVALS:
                return None, (
                    f"🔎 Found open INTRADAY (MIS) position on broker for {sym}:\n"
                    f"• {broker_pos['side'].value} {broker_pos['quantity']} qty @ ₹{broker_pos['average_price']:.2f}\n"
                    f"⚠️ Please specify the intraday interval to continue (5m, 15m, or 30m):\n"
                    f"Example: TAKEOVER {sym} MIS 15m"
                )

            self._import_position_into_store(
                symbol=sym,
                exchange=broker_pos["exchange"],
                product=detected_product,
                side=broker_pos["side"],
                quantity=broker_pos["quantity"],
                average_price=broker_pos["average_price"],
                ltp=broker_pos["ltp"],
                source=broker_pos["source"],
                strategy_name=resolved_strategy,
            )
            return self.start_task(
                symbol=sym,
                chat_id=chat_id,
                interval=interval,
                product=detected_product,
                strategy_name=resolved_strategy,
                auto_takeover=False,
                now=now,
            )

    def stop_task(self, symbol: str) -> tuple[Optional[TradingTask], str]:
        """
        Gracefully stops monitoring `symbol`. If an open position still exists, blocks new
        entries/scale-ins and continues managing exits (including 15:10 MIS square-off) until closed.
        """
        with self._lock:
            sym = symbol.strip().upper()
            task = self.state_store.get_task(sym)
            if task is None:
                return None, f"ℹ️ No task found for {sym}."

            open_pos = self.state_store.get_open_positions_by_symbol(sym)
            if open_pos:
                p = open_pos[0]
                task.metadata["stop_after_exit"] = True
                task.status = TaskStatus.IN_POSITION
                task.last_signal_summary = (
                    f"Stop requested — managing open {p.product.value} position until exit (no new scale-ins)"
                )
                saved = self.state_store.upsert_task(task)
                return saved, (
                    f"⚠️ {sym} currently has an OPEN {p.product.value} {p.side.value} position "
                    f"({p.quantity} qty @ ₹{p.entry_price:.2f}).\n"
                    f"• No new scale-ins will be placed; will continue managing exit until closed, then stop.\n"
                    f"• To close immediately at MARKET price, send: EXIT {sym}"
                )

            saved = self.state_store.set_task_status(
                sym,
                TaskStatus.STOPPED,
                summary="Stopped by user",
            )
            self.logger.info("Task STOPPED via command: symbol=%s", sym)
            return saved, f"🛑 Task STOPPED for {sym}."

    def exit_task(self, symbol: str, now: Optional[datetime] = None) -> tuple[Optional[TradingTask], str]:
        """
        Immediately closes any open position for `symbol` at MARKET price (`position_size=0`)
        and marks the task `STOPPED`.
        """
        with self._lock:
            sym = symbol.strip().upper()
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            open_pos = self.state_store.get_open_positions_by_symbol(sym)
            if not open_pos:
                task = self.state_store.set_task_status(sym, TaskStatus.STOPPED, summary="Stopped via EXIT (already flat)")
                return task, f"ℹ️ No open position for {sym}. Task marked STOPPED."

            pos = open_pos[0]
            exit_intent = self.risk_manager.build_exit_intent(pos, reason="Manual EXIT command")
            exec_res = self.router.execute_intent(exit_intent)
            if not exec_res.success:
                return self.state_store.get_task(sym), (
                    f"❌ Failed to execute EXIT order for {sym}: {exec_res.error_message}"
                )

            closed = self.state_store.close_position(
                position_id=pos.position_id,
                exit_price=exec_res.executed_price,
                exit_order_id=exec_res.order_id,
                exit_reason="Manual EXIT command",
                status=PositionStatus.CLOSED,
            )
            self.risk_manager.record_trade_event(pos.strategy_name, sym, now_ist)
            pnl_val = closed.realized_pnl if closed else 0.0
            task = self.state_store.set_task_status(
                sym,
                TaskStatus.STOPPED,
                summary=f"Manual EXIT {pos.quantity} qty @ ₹{exec_res.executed_price:.2f} | PnL ₹{pnl_val:+,.2f}",
            )
            return task, (
                f"🔴 MANUAL EXIT EXECUTED: {sym} ({pos.product.value})\n"
                f"• Closed: {pos.side.value} {pos.quantity} qty | Entry ₹{pos.entry_price:.2f} -> Exit ₹{exec_res.executed_price:.2f}\n"
                f"• Realized PnL: ₹{pnl_val:+,.2f}\n"
                f"• Order ID: {exec_res.order_id}\n"
                f"• Task Status: STOPPED"
            )

    def reconcile_and_sync_tasks(self) -> dict[str, Any]:
        """
        Reconciles local open positions with OpenAlgo's `positionbook()` AND `holdings()`
        (preserving settled T+1 overnight CNC shares!) and ensures every unexited position has a runnable task.
        """
        with self._lock:
            broker_positions = self.router.fetch_positionbook()
            broker_holdings = self.router.fetch_holdings()
            rec_summary: dict[str, Any]
            if broker_positions is not None:
                rec_summary = self.state_store.reconcile_with_broker(
                    broker_positions,
                    broker_holdings=broker_holdings or [],
                )
            else:
                open_local = self.state_store.get_open_positions()
                rec_summary = {
                    "local_open_count": len(open_local),
                    "broker_open_count": None,
                    "verified": [p.position_id for p in open_local],
                    "reconciled_closed": [],
                    "quantity_updated": [],
                }

            resumed = self.sync_open_positions_into_tasks()
            rec_summary["runnable_tasks"] = [t.symbol for t in resumed]
            return rec_summary

    def sync_open_positions_into_tasks(self) -> list[TradingTask]:
        """
        Guarantees every unexited OPEN position has an `IN_POSITION` runnable task, and transitions
        closed `IN_POSITION` tasks back to `ACTIVE` (or `STOPPED` if `stop_after_exit` was requested).
        """
        with self._lock:
            open_positions = self.state_store.get_open_positions()
            open_by_sym: dict[str, PositionState] = {p.symbol.upper(): p for p in open_positions}

            for sym, pos in open_by_sym.items():
                existing = self.state_store.get_task(sym)
                if existing is None:
                    saved_tf = str(pos.metadata.get("interval") or "").strip()
                    if saved_tf in VALID_INTERVALS:
                        tf = saved_tf
                    elif pos.strategy_name == "swing_momentum":
                        tf = str(self.swing_base_config.get("entry_interval", "1h"))
                    elif pos.product == ProductType.MIS:
                        tf = "15m"
                    else:
                        tf = self.resolve_cnc_interval(sym)
                    new_task = TradingTask(
                        symbol=sym,
                        exchange=pos.exchange,
                        strategy_name=pos.strategy_name,
                        product=pos.product,
                        interval=tf,
                        status=TaskStatus.IN_POSITION,
                        chat_id=self.default_chat_id,
                        last_price=pos.current_price,
                        last_signal_summary=(
                            f"Auto-resumed open {pos.product.value} {pos.side.value} "
                            f"({pos.quantity} qty @ ₹{pos.entry_price:.2f})"
                        ),
                    )
                    self.state_store.upsert_task(new_task)
                elif existing.status != TaskStatus.IN_POSITION:
                    existing.status = TaskStatus.IN_POSITION
                    self.state_store.upsert_task(existing)

            for task in self.state_store.get_all_tasks():
                if task.status == TaskStatus.IN_POSITION and task.symbol not in open_by_sym:
                    if task.metadata.get("stop_after_exit"):
                        task.metadata.pop("stop_after_exit", None)
                        task.status = TaskStatus.STOPPED
                        task.last_signal_summary = "Position exited — task stopped as requested"
                    else:
                        task.status = TaskStatus.ACTIVE
                        task.last_signal_summary = "Position exited — resumed monitoring for next signal"
                    self.state_store.upsert_task(task)

            return self.state_store.get_runnable_tasks()

    def _build_strategy_for_task(self, task: TradingTask) -> Any:
        is_news = bool(task.metadata.get("is_news_stock", False)) or self.watchlist_store.is_news_only_stock(
            task.symbol
        )
        if task.strategy_name == "swing_momentum":
            cfg = dict(self.swing_base_config)
            cfg["enabled"] = True
            cfg["symbols"] = [task.symbol]
            cfg["entry_interval"] = task.interval
            if is_news:
                cfg["max_gap_up_pct"] = min(float(cfg.get("max_gap_up_pct", 2.5)), self.news_max_gap_up_pct)
            return SwingMomentumStrategy(config=cfg)

        if task.strategy_name != "ema_crossover":
            all_strat_cfg = self.config.get("strategies", {}) or {}
            cfg = dict(all_strat_cfg.get(task.strategy_name, {}) or {})
            cfg["enabled"] = True
            cfg["symbols"] = [task.symbol]
            cfg["exchange"] = task.exchange
            cfg["product"] = task.product.value
            cfg["interval"] = task.interval
            cfg["intraday"] = task.product == ProductType.MIS
            return instantiate_strategy(
                task.strategy_name,
                config=cfg,
                expiry_calculator=self.expiry_calculator,
            )

        cfg = dict(self.ema_base_config)
        cfg["enabled"] = True
        is_mis = task.product == ProductType.MIS
        cfg["intraday"] = is_mis
        cfg["product"] = task.product.value
        cfg["allow_short"] = True if is_mis else self.cnc_allow_short
        cfg["intraday_entry_start"] = self.intraday_entry_start_str
        cfg["intraday_entry_cutoff"] = self.intraday_entry_cutoff_str
        cfg["intraday_square_off_time"] = self.intraday_square_off_str
        cfg["symbols"] = [task.symbol]
        cfg["is_news_stock"] = is_news
        cfg["news_min_opening_wait_minutes"] = self.news_min_opening_wait_minutes
        cfg["news_max_gap_up_pct"] = self.news_max_gap_up_pct
        task_bias = str(
            task.metadata.get("direction_bias")
            or (self.watchlist_store.get_stock_bias(task.symbol) if is_news else "BOTH")
            or "BOTH"
        ).upper()
        cfg["direction_bias"] = task_bias
        cfg["symbol_biases"] = {task.symbol: task_bias}
        if task_bias == "SHORT":
            cfg["allow_short"] = True
        cfg["allow_recent_crossover"] = bool(task.metadata.get("catchup_entry_armed", False))
        custom_tol = task.metadata.get("post_crossover_tolerance_pct")
        if isinstance(custom_tol, (int, float)) and custom_tol > 0:
            cfg["post_crossover_tolerance_pct"] = float(custom_tol)
            cfg["intraday_post_crossover_tolerance_pct"] = float(custom_tol)
        if is_mis:
            cfg["intraday_symbol_intervals"] = {task.symbol: task.interval}
        else:
            cfg["symbol_intervals"] = {task.symbol: task.interval}
        return EMACrossoverStrategy(config=cfg)

    def _notify(self, chat_id: Optional[str], message: str) -> None:
        target = chat_id or self.default_chat_id
        if self.on_notify and target:
            try:
                self.on_notify(target, message)
            except Exception as exc:
                self.logger.warning("Failed to send Telegram notification: %s", exc)

    def _get_alert_chat_ids(self) -> list[str]:
        """Returns deduplicated chat IDs across default_chat_id and runnable tasks."""
        seen: list[str] = []
        if self.default_chat_id and str(self.default_chat_id).strip():
            seen.append(str(self.default_chat_id).strip())
        for task in self.state_store.get_runnable_tasks():
            cid = str(task.chat_id).strip() if task.chat_id else ""
            if cid and cid not in seen:
                seen.append(cid)
        return seen

    def _broadcast_alert(self, message: str) -> int:
        """Broadcasts an operational alert across all unique alert chat IDs and returns count sent."""
        sent = 0
        for cid in self._get_alert_chat_ids():
            if self.on_notify:
                try:
                    self.on_notify(cid, message)
                    sent += 1
                except Exception as exc:
                    self.logger.warning("Failed to broadcast alert to chat_id=%s: %s", cid, exc)
        return sent

    def is_morning_token_check_due(self, now: Optional[datetime] = None) -> bool:
        """
        Returns True on live trading days between `token_check_time_str` (08:50 IST)
        and `active_end_str` (16:00 IST).
        """
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if not self.expiry_calculator.is_trading_day(now_ist.date()):
            return False
        start_t = self._parse_hhmm(self.token_check_time_str)
        end_t = self._parse_hhmm(self.active_end_str)
        return start_t <= now_ist.time() <= end_t

    def check_and_alert_broker_session(
        self,
        now: Optional[datetime] = None,
        force_alert: bool = False,
        notify: bool = True,
    ) -> dict[str, Any]:
        """
        Probes OpenAlgo's underlying broker session via `router.check_broker_session(...)`,
        tracks state, and sends cooldown-throttled Telegram expiry/recovery alerts when `notify=True`.
        """
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            is_valid, status_code, detail = self.router.check_broker_session(
                probe_symbol=self.token_probe_symbol,
                probe_exchange=self.exchange,
            )
            prev_valid = self.broker_session_valid
            self.broker_session_valid = is_valid
            self.broker_session_status = status_code
            self.broker_session_detail = detail
            self.last_token_check_at = now_ist

            alert_sent = False
            recovered = False

            if status_code == "TOKEN_EXPIRED":
                cooldown_elapsed = (
                    self._last_token_alert_at is None
                    or (now_ist - self._last_token_alert_at) >= timedelta(minutes=self.token_alert_cooldown_minutes)
                )
                if notify and (force_alert or cooldown_elapsed):
                    msg = (
                        f"🔑 ANGEL ONE SESSION EXPIRED\n"
                        f"• OpenAlgo cannot fetch live market data until today's broker login is completed.\n"
                        f"• Broker Error: {detail}\n"
                        f"• Action: Log in at {self.openalgo_host} with your Angel One MPIN + TOTP.\n"
                        f"• Auto-Resume: No container restart needed — monitoring resumes automatically once logged in."
                    )
                    if self._broadcast_alert(msg) > 0:
                        self._last_token_alert_at = now_ist
                        alert_sent = True
                    else:
                        self.logger.warning("Broker token expired (%s), no Telegram chat ID configured for alerts.", detail)
            elif is_valid and prev_valid is False:
                msg = (
                    f"✅ ANGEL ONE SESSION RESTORED\n"
                    f"• Live market data feed is active again ({detail}).\n"
                    f"• Trading Engine has resumed monitoring automatically."
                )
                self._last_token_alert_at = None
                recovered = True
                if notify and self._broadcast_alert(msg) > 0:
                    alert_sent = True

            return {
                "valid": is_valid,
                "status": status_code,
                "detail": detail,
                "alert_sent": alert_sent,
                "recovered": recovered,
                "checked_at": now_ist.isoformat(),
            }

    def run_monitoring_cycle(
        self,
        now: Optional[datetime] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """
        Runs one full monitoring & execution cycle across all ACTIVE / IN_POSITION tasks
        (both CNC and MIS Intraday simultaneously), enforcing pre-broker 15:10 IST square-off
        exclusively on MIS intraday positions while carrying CNC positions overnight.
        """
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            today_str = now_ist.strftime("%Y-%m-%d")
            is_active, window_reason = self.is_market_session_active(now_ist)
            stats: dict[str, Any] = {
                "timestamp": now_ist.isoformat(),
                "market_active": is_active,
                "window_reason": window_reason,
                "tasks_checked": 0,
                "entries_executed": 0,
                "scale_ins_executed": 0,
                "partial_exits_executed": 0,
                "exits_executed": 0,
                "intraday_square_offs": 0,
                "signals_rejected": 0,
            }
            if not is_active and not force:
                return stats

            runnable_tasks = self.sync_open_positions_into_tasks()
            if not runnable_tasks:
                return stats

            # Collect multi-interval OHLCV bundle for all active tasks + NIFTY breadth
            subscriptions: list[tuple[str, str]] = [(t.symbol, t.exchange) for t in runnable_tasks]
            subscriptions.append(("NIFTY", "NSE_INDEX"))
            sym_intervals = {t.symbol: t.interval for t in runnable_tasks}
            market_data = self.feed_manager.fetch_market_bundle(
                subscriptions,
                symbol_intervals=sym_intervals,
            )

            # For SwingMomentumStrategy tasks, also fetch 150-day Daily ('D') bars + NIFTY:D
            has_swing_tasks = any(t.strategy_name == "swing_momentum" for t in runnable_tasks)
            if has_swing_tasks:
                d_start = (now_ist.date() - timedelta(days=150)).strftime("%Y-%m-%d")
                nifty_d = self.feed_manager.fetch_ohlcv(
                    symbol="NIFTY",
                    exchange="NSE_INDEX",
                    interval="D",
                    start_date=d_start,
                    end_date=today_str,
                )
                if not nifty_d.empty:
                    market_data["NIFTY:D"] = nifty_d
                for t in runnable_tasks:
                    if t.strategy_name == "swing_momentum":
                        d_df = self.feed_manager.fetch_ohlcv(
                            symbol=t.symbol,
                            exchange=t.exchange,
                            interval="D",
                            start_date=d_start,
                            end_date=today_str,
                        )
                        if not d_df.empty:
                            market_data[f"{t.symbol}:D"] = d_df

            open_positions = self.state_store.get_open_positions()
            pos_by_sym: dict[str, PositionState] = {p.symbol.upper(): p for p in open_positions}
            realized_pnl_today, trades_today = self.state_store.get_daily_metrics(now_ist.date())
            order_hours_ok = (not self.enforce_order_hours) or self.is_order_window_open(now_ist)
            mis_sqoff_due = self.is_intraday_square_off_due(now_ist)

            for task in runnable_tasks:
                sym = task.symbol
                is_mis = task.product == ProductType.MIS
                strategy = self._build_strategy_for_task(task)
                is_swing = isinstance(strategy, SwingMomentumStrategy)
                is_ema = isinstance(strategy, EMACrossoverStrategy)
                if is_swing:
                    daily_df, df = strategy._resolve_dataframes(market_data, sym)
                elif is_ema:
                    daily_df = None
                    df = strategy._get_symbol_dataframe(market_data, sym)
                else:
                    daily_df = None
                    df = market_data.get(f"{sym}:{task.interval}")
                    if df is None:
                        df = market_data.get(sym)
                pos = pos_by_sym.get(sym)

                # --- CRITICAL PRE-BROKER INTRADAY SQUARE-OFF (15:10 IST, BEFORE ANGEL ONE 15:15 RMS) ---
                if is_mis and pos is not None and mis_sqoff_due:
                    if df is not None and not df.empty and "close" in df.columns:
                        pos.update_market_price(float(df["close"].iloc[-1]))
                        self.state_store.save_position(pos)

                    exit_intent = self.risk_manager.build_exit_intent(
                        pos,
                        reason=f"Pre-Broker Intraday Auto Square-Off ({self.intraday_square_off_str} IST)",
                    )
                    exec_res = self.router.execute_intent(exit_intent)
                    if exec_res.success:
                        closed = self.state_store.close_position(
                            position_id=pos.position_id,
                            exit_price=exec_res.executed_price,
                            exit_order_id=exec_res.order_id,
                            exit_reason=f"Pre-Broker Intraday Auto Square-Off ({self.intraday_square_off_str} IST)",
                            status=PositionStatus.CLOSED,
                        )
                        self.risk_manager.record_trade_event(pos.strategy_name, sym, now_ist)
                        stats["exits_executed"] += 1
                        stats["intraday_square_offs"] += 1
                        pnl_val = closed.realized_pnl if closed else 0.0
                        note = (
                            f"PRE-BROKER MIS SQUARE-OFF @ {self.intraday_square_off_str} IST: "
                            f"{pos.side.value} {pos.quantity} qty @ ₹{exec_res.executed_price:.2f} | PnL ₹{pnl_val:+,.2f}"
                        )
                        self._notify(
                            task.chat_id,
                            f"⏰ INTRADAY PRE-BROKER SQUARE-OFF: {sym} (MIS | {task.interval})\n"
                            f"• Squared off at {now_ist.strftime('%H:%M IST')} (before 15:15 broker RMS cutoff)\n"
                            f"• Closed: {pos.side.value} {pos.quantity} qty | Entry ₹{pos.entry_price:.2f} -> Exit ₹{exec_res.executed_price:.2f}\n"
                            f"• Realized PnL: ₹{pnl_val:+,.2f}\n"
                            f"• Order ID: {exec_res.order_id}",
                        )
                        next_status = TaskStatus.STOPPED if task.metadata.get("stop_after_exit") else TaskStatus.ACTIVE
                        self.state_store.update_task_check(
                            symbol=sym,
                            last_price=exec_res.executed_price,
                            summary=note,
                            status=next_status,
                            metadata_updates={"intraday_squared_off_date": today_str},
                        )
                        pos = None
                        pos_by_sym.pop(sym, None)
                        open_positions = self.state_store.get_open_positions()
                    else:
                        self.logger.error(
                            "URGENT: Pre-broker MIS square-off failed for %s: %s",
                            sym,
                            exec_res.error_message,
                        )
                        self._notify(
                            task.chat_id,
                            f"🚨 URGENT: Intraday MIS auto square-off FAILED for {sym}: {exec_res.error_message}. Please check broker portal!",
                        )
                    continue

                if is_swing or is_ema:
                    min_h_rows = max(strategy.slow_ema_period + 5, strategy.volume_lookback + 3)
                else:
                    min_h_rows = int(getattr(strategy, "min_bars", 5))
                if not strategy.validate_dataframe(df, min_rows=min_h_rows):
                    rows_cnt = 0 if df is None else len(df)
                    self.state_store.update_task_check(
                        symbol=sym,
                        last_price=pos.current_price if pos else task.last_price,
                        summary=f"Waiting for OHLCV data ({rows_cnt}/{min_h_rows} bars on {task.interval})",
                        status=TaskStatus.IN_POSITION if pos else TaskStatus.ACTIVE,
                    )
                    continue

                if is_swing:
                    min_d_rows = max(strategy.daily_slow_ema + 5, strategy.rs_lookback_days + 5)
                    if not strategy.validate_dataframe(daily_df, min_rows=min_d_rows):
                        d_cnt = 0 if daily_df is None else len(daily_df)
                        self.state_store.update_task_check(
                            symbol=sym,
                            last_price=pos.current_price if pos else task.last_price,
                            summary=f"Waiting for Daily OHLCV data ({d_cnt}/{min_d_rows} bars on D)",
                            status=TaskStatus.IN_POSITION if pos else TaskStatus.ACTIVE,
                        )
                        continue
                    stats["tasks_checked"] += 1
                    d_enr = strategy.compute_daily_indicators(daily_df)
                    enriched = strategy.compute_hourly_indicators(df)
                    d_row = strategy._latest_completed_daily_row(d_enr, enriched)
                    confirmed = enriched.iloc[-2]
                    live_ltp = float(enriched.iloc[-1]["close"])
                    ema_f = float(confirmed["ema_fast"])
                    ema_s = float(confirmed["ema_slow"])
                    ema_t = float(d_row["d_ema50"])
                    rsi_val = float(confirmed["rsi"])
                    rvol_val = float(confirmed["rvol"])
                    nifty_regime, _, nifty_ret20 = strategy.evaluate_nifty_regime(market_data)
                    rs_spread = float(d_row["d_ret20"]) - nifty_ret20
                    d_adx = float(d_row["d_adx14"])
                    trend_lbl = "BULL" if float(d_row["close"]) > float(d_row["d_ema50"]) else "BEAR"
                    regime_lbl = nifty_regime
                    bar_time = str(confirmed["timestamp"]) if "timestamp" in confirmed.index else ""
                    ind_meta = {
                        "ema_fast": round(ema_f, 2),
                        "ema_slow": round(ema_s, 2),
                        "ema_trend": round(ema_t, 2),
                        "rsi": round(rsi_val, 1),
                        "rvol": round(rvol_val, 2),
                        "trend": trend_lbl,
                        "regime": regime_lbl,
                        "daily_adx": round(d_adx, 1),
                        "rs_vs_nifty": round(rs_spread, 1),
                        "bar_time": bar_time,
                    }
                    action_note = (
                        f"Swing Monitor (D-ADX={d_adx:.1f}, RS={rs_spread:+.1f}%, "
                        f"1h-RSI={rsi_val:.1f}, RVOL={rvol_val:.2f}x, NIFTY={nifty_regime})"
                    )
                elif is_ema:
                    stats["tasks_checked"] += 1
                    enriched = strategy.compute_indicators(df)
                    confirmed = enriched.iloc[-2]
                    live_ltp = float(enriched.iloc[-1]["close"])
                    ema_f = float(confirmed["ema_fast"])
                    ema_s = float(confirmed["ema_slow"])
                    ema_t = float(confirmed["ema_trend"])
                    rsi_val = float(confirmed["rsi"])
                    rvol_val = float(confirmed["rvol"])
                    regime_lbl = "BEAR" if strategy._is_bear_downtrend_regime(confirmed) else "BULL/NORMAL"
                    trend_lbl = "BULL" if ema_f > ema_s else "BEAR"
                    bar_time = str(confirmed["timestamp"]) if "timestamp" in confirmed.index else ""

                    ind_meta = {
                        "ema_fast": round(ema_f, 2),
                        "ema_slow": round(ema_s, 2),
                        "ema_trend": round(ema_t, 2),
                        "rsi": round(rsi_val, 1),
                        "rvol": round(rvol_val, 2),
                        "trend": trend_lbl,
                        "regime": regime_lbl,
                        "bar_time": bar_time,
                    }
                    action_note = f"Monitoring ({trend_lbl} EMA9={ema_f:.2f} vs EMA21={ema_s:.2f}, RSI={rsi_val:.1f}, RVOL={rvol_val:.2f}x)"
                else:
                    stats["tasks_checked"] += 1
                    confirmed = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
                    live_ltp = float(df.iloc[-1]["close"])
                    bar_time = str(confirmed["timestamp"]) if "timestamp" in confirmed.index else ""
                    ind_meta = {"bar_time": bar_time, "custom_strategy": task.strategy_name}
                    action_note = f"Monitoring {task.strategy_name} ({task.product.value} {task.interval}, LTP ₹{live_ltp:.2f})"

                # 1. Mark open position to market & evaluate strategy exit
                if pos is not None:
                    pos.update_market_price(live_ltp)
                    self.state_store.save_position(pos)

                    if order_hours_ok and strategy.should_exit(market_data, pos):
                        self.state_store.save_position(pos)
                        exit_reason_detail = str(
                            pos.metadata.get("last_exit_reason")
                            or f"{task.strategy_name}.should_exit ({task.product.value} {task.interval})"
                        )
                        exit_intent = self.risk_manager.build_exit_intent(pos, reason=exit_reason_detail)
                        exec_res = self.router.execute_intent(exit_intent)
                        if exec_res.success:
                            closed = self.state_store.close_position(
                                position_id=pos.position_id,
                                exit_price=exec_res.executed_price,
                                exit_order_id=exec_res.order_id,
                                exit_reason=exit_reason_detail,
                                status=PositionStatus.CLOSED,
                            )
                            self.risk_manager.record_trade_event(pos.strategy_name, sym, now_ist)
                            stats["exits_executed"] += 1
                            pnl_val = closed.realized_pnl if closed else 0.0
                            if bar_time:
                                ind_meta["last_exit_bar_time"] = bar_time
                            ind_meta["catchup_entry_armed"] = False
                            is_sl_exit = (pnl_val < 0) or ("stop" in exit_reason_detail.lower())
                            if is_mis and is_sl_exit:
                                prev_hits = (
                                    int(task.metadata.get("daily_sl_hits", 0))
                                    if task.metadata.get("sl_hits_date") == today_str
                                    else 0
                                )
                                ind_meta["sl_hits_date"] = today_str
                                ind_meta["daily_sl_hits"] = prev_hits + 1
                                if self.intraday_sl_cooldown_minutes > 0:
                                    ind_meta["sl_cooldown_until"] = (
                                        now_ist + timedelta(minutes=self.intraday_sl_cooldown_minutes)
                                    ).isoformat()
                            action_note = f"EXITED ({exit_reason_detail}) {pos.side.value} {pos.quantity} qty @ ₹{exec_res.executed_price:.2f} | Realized PnL: ₹{pnl_val:+,.2f}"
                            self._notify(
                                task.chat_id,
                                f"🔴 EXIT EXECUTED: {sym} ({task.product.value} | {task.strategy_name} | {task.interval})\n"
                                f"• Reason: {exit_reason_detail}\n"
                                f"• {pos.side.value} {pos.quantity} qty | Entry: ₹{pos.entry_price:.2f} -> Exit: ₹{exec_res.executed_price:.2f}\n"
                                f"• Total Realized PnL: ₹{pnl_val:+,.2f}\n"
                                f"• Order ID: {exec_res.order_id}",
                            )
                            pos = None
                            pos_by_sym.pop(sym, None)
                            open_positions = self.state_store.get_open_positions()
                        else:
                            action_note = f"Exit order failed: {exec_res.error_message}"
                    else:
                        self.state_store.save_position(pos)
                        if pos.side == PositionSide.SHORT:
                            pnl_pct = ((pos.entry_price - live_ltp) / pos.entry_price * 100.0) if pos.entry_price > 0 else 0.0
                        else:
                            pnl_pct = ((live_ltp - pos.entry_price) / pos.entry_price * 100.0) if pos.entry_price > 0 else 0.0
                        if pos.metadata.get("partial_booked"):
                            action_note = (
                                f"RUNNER (50% Remaining: {pos.quantity} qty @ ₹{pos.entry_price:.2f}, "
                                f"TrailSL=₹{pos.trailing_stop or pos.stop_loss:.2f}, uPnL={pnl_pct:+.2f}%)"
                            )
                        elif pos.metadata.get("held_through_sell_cross"):
                            action_note = f"HOLDING dip ({pnl_pct:+.2f}%, awaiting next rebase/scale-in)"
                        else:
                            action_note = (
                                f"IN POSITION ({pos.side.value} {pos.quantity} qty @ ₹{pos.entry_price:.2f}, "
                                f"uPnL ₹{pos.unrealized_pnl:+,.2f} / {pnl_pct:+.2f}%)"
                            )

                # 2. Evaluate new entry or scale-in signal (blocked if stop_after_exit, post-cutoff MIS, or SL cooldown/cap)
                can_open_or_scale = not bool(task.metadata.get("stop_after_exit", False))
                if is_mis and (mis_sqoff_due or task.metadata.get("intraday_squared_off_date") == today_str):
                    can_open_or_scale = False
                    if pos is None:
                        action_note = f"Intraday MIS paused for today (past {self.intraday_square_off_str} IST square-off cutoff)"
                elif is_mis and self.enforce_order_hours and not self.is_intraday_entry_window_open(now_ist):
                    can_open_or_scale = False
                    if pos is None:
                        action_note = (
                            f"Outside MIS entry window ({self.intraday_entry_start_str}–{self.intraday_entry_cutoff_str} IST)"
                        )
                elif pos is None and bar_time and bar_time == (ind_meta.get("last_exit_bar_time") or task.metadata.get("last_exit_bar_time")):
                    can_open_or_scale = False
                    action_note = f"Cooldown: awaiting next candle after exit on {bar_time}"
                elif pos is None and is_mis and (ind_meta.get("sl_hits_date") or task.metadata.get("sl_hits_date")) == today_str:
                    sl_hits_today = int(ind_meta.get("daily_sl_hits", task.metadata.get("daily_sl_hits", 0)))
                    if self.intraday_max_sl_hits_per_day > 0 and sl_hits_today >= self.intraday_max_sl_hits_per_day:
                        can_open_or_scale = False
                        action_note = f"Paused for today ({sl_hits_today} intraday SL hits — avoiding chop)"
                    else:
                        cd_str = ind_meta.get("sl_cooldown_until") or task.metadata.get("sl_cooldown_until")
                        if cd_str:
                            try:
                                cd_dt = datetime.fromisoformat(str(cd_str))
                                if now_ist < cd_dt:
                                    can_open_or_scale = False
                                    action_note = f"Post-SL cooldown active until {cd_dt.astimezone(IST).strftime('%H:%M IST')}"
                            except ValueError:
                                pass

                sig = None
                if can_open_or_scale:
                    sym_open_list = [pos] if pos is not None else []
                    task_market_data = market_data if (is_swing or is_ema) else {**market_data, sym: df}
                    sig = call_generate_signal(strategy, task_market_data, open_positions=sym_open_list)
                    if pos is not None:
                        self.state_store.save_position(pos)

                if sig is not None and order_hours_ok:
                    approved, order_intent, reject_reason = self.risk_manager.evaluate_signal(
                        signal=sig,
                        open_positions=open_positions,
                        realized_pnl_today=realized_pnl_today,
                        trades_today=trades_today,
                        now=now_ist,
                        enforce_market_hours=self.enforce_order_hours,
                    )
                    if not approved or order_intent is None:
                        stats["signals_rejected"] += 1
                        action_note = f"Signal gated by RiskManager: {reject_reason}"
                    else:
                        exec_result = self.router.execute_intent(order_intent)
                        if exec_result.success:
                            is_scale_in = bool(order_intent.metadata.get("is_scale_in", False))
                            is_partial_exit = bool(order_intent.metadata.get("is_partial_exit", False))
                            existing_pos_id = order_intent.metadata.get("position_id")
                            if is_partial_exit and existing_pos_id:
                                updated_pos = self.state_store.partial_close_position(
                                    position_id=str(existing_pos_id),
                                    exited_quantity=order_intent.quantity,
                                    exit_price=exec_result.executed_price,
                                    trailing_stop=order_intent.stop_loss,
                                    metadata_updates=dict(order_intent.metadata),
                                )
                                pos = updated_pos
                                stats["partial_exits_executed"] += 1
                                rem_qty = pos.quantity if pos else 0
                                part_pnl = pos.realized_pnl if pos else 0.0
                                action_note = (
                                    f"PARTIAL BOOKED {order_intent.quantity} qty @ ₹{exec_result.executed_price:.2f} "
                                    f"(Remaining Runner={rem_qty}, Breakeven SL=₹{order_intent.stop_loss:.2f})"
                                )
                                self._notify(
                                    task.chat_id,
                                    f"💰 PARTIAL PROFIT BOOKED (50%): {sym} ({task.product.value} | SWING)\n"
                                    f"• Sold: {order_intent.quantity} qty @ ₹{exec_result.executed_price:.2f}\n"
                                    f"• Locked PnL: ₹{part_pnl:+,.2f} | Remaining Runner: {rem_qty} qty\n"
                                    f"• SL Moved to Breakeven (+0.35% fees): ₹{order_intent.stop_loss:.2f}\n"
                                    f"• Order ID: {exec_result.order_id}",
                                )
                            elif is_scale_in and existing_pos_id:
                                updated_pos = self.state_store.scale_in_position(
                                    position_id=str(existing_pos_id),
                                    added_quantity=order_intent.quantity,
                                    execution_price=exec_result.executed_price,
                                    stop_loss=order_intent.stop_loss,
                                    metadata_updates=dict(order_intent.metadata),
                                )
                                pos = updated_pos
                                stats["scale_ins_executed"] += 1
                                action_note = (
                                    f"SCALED IN +{order_intent.quantity} qty @ ₹{exec_result.executed_price:.2f} "
                                    f"(Total={pos.quantity if pos else 0}, Avg=₹{pos.entry_price if pos else 0:.2f})"
                                )
                                self._notify(
                                    task.chat_id,
                                    f"🟢 SCALE-IN EXECUTED: {sym} ({task.product.value} | {task.interval})\n"
                                    f"• Added: +{order_intent.quantity} @ ₹{exec_result.executed_price:.2f}\n"
                                    f"• New Position: {pos.side.value if pos else ''} {pos.quantity if pos else 0} qty @ Avg ₹{pos.entry_price if pos else 0:.2f}\n"
                                    f"• Order ID: {exec_result.order_id}",
                                )
                            else:
                                side = PositionSide.LONG if order_intent.action == Action.BUY else PositionSide.SHORT
                                new_pos = PositionState(
                                    strategy_name=order_intent.strategy_name,
                                    symbol=sym,
                                    exchange=order_intent.exchange,
                                    instrument_type=order_intent.instrument_type,
                                    side=side,
                                    quantity=order_intent.quantity,
                                    entry_price=exec_result.executed_price,
                                    current_price=exec_result.executed_price,
                                    stop_loss=order_intent.stop_loss,
                                    take_profit=order_intent.take_profit,
                                    product=order_intent.product,
                                    status=PositionStatus.OPEN,
                                    entry_order_id=exec_result.order_id,
                                    metadata=dict(order_intent.metadata),
                                )
                                self.state_store.save_position(new_pos)
                                pos = new_pos
                                stats["entries_executed"] += 1
                                action_note = (
                                    f"{order_intent.action.value} {new_pos.quantity} qty @ ₹{exec_result.executed_price:.2f} "
                                    f"(SL=₹{new_pos.stop_loss:.2f})"
                                )
                                self._notify(
                                    task.chat_id,
                                    f"🟢 ENTRY EXECUTED: {sym} ({task.product.value} | {task.strategy_name} | {task.interval})\n"
                                    f"• Action: {order_intent.action.value} {new_pos.quantity} qty @ ₹{exec_result.executed_price:.2f}\n"
                                    f"• Stop Loss: ₹{new_pos.stop_loss:.2f}\n"
                                    + (
                                        f"• Stage-1 Partial Target (+1.5R): ₹{new_pos.metadata.get('stage1_target')}\n"
                                        if is_swing and new_pos.metadata.get("stage1_target")
                                        else ""
                                    )
                                    + (
                                        f"• Auto Square-Off: {self.intraday_square_off_str} IST (pre-broker)\n"
                                        if is_mis
                                        else ""
                                    )
                                    + f"• Reason: {sig.reason}\n"
                                    f"• Order ID: {exec_result.order_id}",
                                )

                            self.risk_manager.record_trade_event(order_intent.strategy_name, sym, now_ist)
                            trades_today += 1
                            open_positions = self.state_store.get_open_positions()
                            pos_by_sym = {p.symbol.upper(): p for p in open_positions}
                        else:
                            action_note = f"Entry order failed: {exec_result.error_message}"

                # 3. Persist updated telemetry & task state
                if pos is not None:
                    next_status = TaskStatus.IN_POSITION
                    ind_meta["catchup_entry_armed"] = False
                elif task.metadata.get("stop_after_exit"):
                    next_status = TaskStatus.STOPPED
                else:
                    next_status = TaskStatus.ACTIVE

                self.state_store.update_task_check(
                    symbol=sym,
                    last_price=live_ltp,
                    summary=action_note,
                    status=next_status,
                    metadata_updates=ind_meta,
                )

            if len(runnable_tasks) > 0 and stats["tasks_checked"] == 0:
                token_res = self.check_and_alert_broker_session(now=now_ist)
                stats["broker_session_valid"] = token_res["valid"]
            elif stats["tasks_checked"] > 0:
                if self.broker_session_valid is False:
                    token_res = self.check_and_alert_broker_session(now=now_ist)
                    stats["broker_session_valid"] = token_res["valid"]
                else:
                    self.broker_session_valid = True
                    self.broker_session_status = "OK"
                    self.last_token_check_at = now_ist
                    stats["broker_session_valid"] = True

            return stats

    def format_status_all(self, now: Optional[datetime] = None) -> str:
        """Builds the Telegram / API response for `STATUS ALL` (active & in-position tasks only)."""
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            self.sync_open_positions_into_tasks()
            all_tasks = self.state_store.get_all_tasks()
            tasks = [t for t in all_tasks if t.status != TaskStatus.STOPPED]
            is_live, window_msg = self.is_market_session_active(now_ist)
            mode_str = "DRY_RUN" if self.router.dry_run else "LIVE"

            token_warning = (
                f"• Broker Session: 🔑 EXPIRED — please log in at {self.openalgo_host}\n"
                if self.broker_session_valid is False
                else ""
            )
            header = (
                f"📊 TRADING ENGINE STATUS ({now_ist.strftime('%d %b %Y, %H:%M IST')})\n"
                f"• Mode: {mode_str} | Market: {'🟢 ' if is_live else '🔴 '}{window_msg}\n"
                f"{token_warning}"
                f"• MIS Auto Square-Off: {self.intraday_square_off_str} IST | Active Tasks: {len(tasks)}\n"
            )
            if not tasks:
                return header + "\nNo active tasks right now. Send: START BHARTIARTL"

            lines = [header]
            for t in tasks:
                open_pos = self.state_store.get_open_positions_by_symbol(t.symbol)
                badge = {
                    TaskStatus.IN_POSITION: "🟢 IN_POSITION",
                    TaskStatus.ACTIVE: "🔵 MONITORING",
                    TaskStatus.STOPPED: "⚪ STOPPED",
                }.get(t.status, t.status.value)

                price_str = f"₹{t.last_price:.2f}" if t.last_price else "N/A"
                checked_str = (
                    t.last_checked_at.astimezone(IST).strftime("%d %b %H:%M IST")
                    if t.last_checked_at
                    else "Not checked yet"
                )
                strat_tag = "SWING" if t.strategy_name == "swing_momentum" else "EMA"
                tf_tag = f"D+{t.interval}" if t.strategy_name == "swing_momentum" else t.interval
                block = f"\n{t.symbol} [{t.product.value} {strat_tag} | {tf_tag}] — {badge}\n"
                block += f"  LTP: {price_str} | Checked: {checked_str}\n"
                if open_pos:
                    p = open_pos[0]
                    if p.side == PositionSide.SHORT:
                        pnl_pct = ((p.entry_price - p.current_price) / p.entry_price * 100.0) if p.entry_price > 0 else 0.0
                    else:
                        pnl_pct = ((p.current_price - p.entry_price) / p.entry_price * 100.0) if p.entry_price > 0 else 0.0
                    takeover_tag = " [TAKEOVER]" if p.metadata.get("taken_over") else ""
                    runner_tag = " [50% RUNNER]" if p.metadata.get("partial_booked") else ""
                    block += (
                        f"  Position{takeover_tag}{runner_tag}: {p.side.value} {p.quantity} qty @ ₹{p.entry_price:.2f} | "
                        f"uPnL: ₹{p.unrealized_pnl:+,.2f} ({pnl_pct:+.2f}%)\n"
                    )
                if t.metadata.get("ema_fast") is not None:
                    extra = (
                        f" | D-ADX: {t.metadata['daily_adx']} | RS: {t.metadata.get('rs_vs_nifty', '-')}%"
                        if t.metadata.get("daily_adx") is not None
                        else ""
                    )
                    block += (
                        f"  EMA9/21: {t.metadata['ema_fast']} / {t.metadata['ema_slow']} ({t.metadata.get('trend', '-')}) | "
                        f"RSI: {t.metadata.get('rsi', '-')} | RVOL: {t.metadata.get('rvol', '-')}x{extra}\n"
                    )
                block += f"  Note: {t.last_signal_summary}"
                lines.append(block)

            return "\n".join(lines)

    def format_status_symbol(self, symbol: str, now: Optional[datetime] = None) -> str:
        """Builds the Telegram / API response for `STATUS <SYMBOL>`."""
        with self._lock:
            sym = symbol.strip().upper()
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            self.sync_open_positions_into_tasks()
            task = self.state_store.get_task(sym)
            open_pos = self.state_store.get_open_positions_by_symbol(sym)
            is_live, window_msg = self.is_market_session_active(now_ist)

            if task is None and not open_pos:
                cal_tf = self.resolve_cnc_interval(sym)
                return (
                    f"ℹ️ No active task found for {sym}.\n"
                    f"• Calibrated CNC Interval: {cal_tf}\n"
                    f"• Send `START {sym}` (CNC) or `START {sym} MIS 15m` (Intraday) to begin."
                )

            checked_str = (
                task.last_checked_at.astimezone(IST).strftime("%d %b %Y, %H:%M:%S IST")
                if (task and task.last_checked_at)
                else "Not checked yet"
            )
            price_str = f"₹{task.last_price:.2f}" if (task and task.last_price) else "N/A"
            prod = task.product if task else (open_pos[0].product if open_pos else ProductType.CNC)
            strat_name = task.strategy_name if task else (open_pos[0].strategy_name if open_pos else "ema_crossover")
            strat_lbl = "Swing Momentum (D+1h CNC)" if strat_name == "swing_momentum" else "EMA 9/21"
            lines = [
                f"📈 STATUS: {sym}",
                f"• Strategy / Task Status: {strat_lbl} / {task.status.value if task else 'IN_POSITION'}",
                f"• Product / Interval: {prod.value} / {task.interval if task else self.resolve_cnc_interval(sym)}",
                f"• Market Window: {'🟢 ' if is_live else '🔴 '}{window_msg}",
                f"• Last Price (LTP): {price_str}",
                f"• Last Checked: {checked_str}",
            ]
            if prod == ProductType.MIS:
                lines.append(f"• Pre-Broker Auto Square-Off: {self.intraday_square_off_str} IST")

            if open_pos:
                p = open_pos[0]
                if p.side == PositionSide.SHORT:
                    pnl_pct = ((p.entry_price - p.current_price) / p.entry_price * 100.0) if p.entry_price > 0 else 0.0
                else:
                    pnl_pct = ((p.current_price - p.entry_price) / p.entry_price * 100.0) if p.entry_price > 0 else 0.0
                src_tag = f" (Taken over from {p.metadata.get('broker_source')})" if p.metadata.get("taken_over") else ""
                lines.extend(
                    [
                        "",
                        f"💼 Open Position{src_tag}:",
                        f"• Side / Qty: {p.side.value} {p.quantity} shares",
                        f"• Avg Entry: ₹{p.entry_price:.2f} | Current: ₹{p.current_price:.2f}",
                        f"• Unrealized PnL: ₹{p.unrealized_pnl:+,.2f} ({pnl_pct:+.2f}%)",
                        f"• Stop Loss: {f'₹{p.stop_loss:.2f}' if p.stop_loss else 'N/A'} | Trailing SL: {f'₹{p.trailing_stop:.2f}' if p.trailing_stop else 'Inactive'}",
                        f"• Scale-Ins: {p.metadata.get('scale_in_count', 0)} | Held Through Dip: {bool(p.metadata.get('held_through_sell_cross', False))}",
                    ]
                )
            else:
                lines.append("• Position: FLAT (no open holdings)")

            if task and task.metadata.get("ema_fast") is not None:
                extra_lines = []
                if task.metadata.get("daily_adx") is not None:
                    extra_lines.append(
                        f"• Daily ADX: {task.metadata.get('daily_adx')} | RS vs NIFTY: {task.metadata.get('rs_vs_nifty')}%"
                    )
                lines.extend(
                    [
                        "",
                        "🔎 Latest Indicators:",
                        f"• EMA 9 / 21 / 50: {task.metadata.get('ema_fast')} / {task.metadata.get('ema_slow')} / {task.metadata.get('ema_trend')}",
                        f"• Trend / Regime: {task.metadata.get('trend')} / {task.metadata.get('regime')}",
                        f"• RSI(14): {task.metadata.get('rsi')} | RVOL: {task.metadata.get('rvol')}x",
                        *extra_lines,
                    ]
                )

            if task and task.last_signal_summary:
                lines.append(f"\n📝 Latest Note: {task.last_signal_summary}")

            return "\n".join(lines)

    def evaluate_task_gates(
        self,
        task: TradingTask,
        open_pos: Optional[PositionState] = None,
    ) -> dict[str, Any]:
        """
        Evaluates a monitored stock's live indicators against strategy entry/exit gates.
        Bridges raw engine indicator outputs with human/SLM-interpretable decision diagnostics.
        """
        meta = task.metadata or {}
        ltp = float(task.last_price or (open_pos.current_price if open_pos else 0.0) or 0.0)
        is_swing = task.strategy_name == "swing_momentum"

        if task.strategy_name not in {"ema_crossover", "swing_momentum"}:
            has_bar = bool(meta.get("bar_time") or ltp > 0)
            gates = (
                [f"✅ Custom strategy '{task.strategy_name}' active on {task.product.value} {task.interval} (LTP ₹{ltp:.2f})"]
                if has_bar
                else ["⏳ Waiting for live market candles (click Refresh Candles Now to force a check)"]
            )
            return {
                "symbol": task.symbol,
                "strategy": task.strategy_name,
                "product": task.product.value,
                "interval": task.interval,
                "status": task.status.value,
                "ltp": ltp,
                "has_telemetry": has_bar,
                "indicators": meta,
                "passed_gates": 1 if has_bar else 0,
                "total_gates": 1,
                "score_pct": 100.0 if has_bar else 0.0,
                "gates": gates,
                "blockers": [],
                "position_insight": None,
                "verdict": task.last_signal_summary or f"Running custom strategy {task.strategy_name}.",
            }

        if meta.get("ema_fast") is None:
            return {
                "symbol": task.symbol,
                "strategy": task.strategy_name,
                "product": task.product.value,
                "interval": task.interval,
                "status": task.status.value,
                "ltp": ltp,
                "has_telemetry": False,
                "passed_gates": 0,
                "total_gates": 0,
                "score_pct": 0.0,
                "gates": ["⏳ Waiting for live market candles (send RUN / REFRESH to force a check)"],
                "position_insight": None,
                "verdict": task.last_signal_summary or "Awaiting first monitoring cycle.",
            }

        ema_f = float(meta.get("ema_fast") or 0.0)
        ema_s = float(meta.get("ema_slow") or 0.0)
        ema_t = float(meta.get("ema_trend") or 0.0)
        rsi = float(meta.get("rsi") or 50.0)
        rvol = float(meta.get("rvol") or 0.0)
        trend = str(meta.get("trend") or "-")
        regime = str(meta.get("regime") or "-")

        gates: list[str] = []
        passed = 0
        total = 0
        blockers: list[str] = []

        if is_swing:
            min_adx = float(self.swing_base_config.get("min_daily_adx", 14.0))
            min_rs = float(self.swing_base_config.get("min_rs_spread_pct", -2.0))
            min_rsi = float(self.swing_base_config.get("min_entry_rsi", 30.0))
            max_rsi = float(self.swing_base_config.get("max_entry_rsi", 64.0))
            min_rvol = float(self.swing_base_config.get("min_entry_rvol", 1.0))
            d_adx = float(meta.get("daily_adx") or 0.0)
            rs_val = float(meta.get("rs_vs_nifty") or 0.0)

            # Gate 1: Daily Trend > EMA50
            total += 1
            if trend == "BULL":
                passed += 1
                gates.append(f"✅ Daily Trend: BULL (above Daily EMA50 ₹{ema_t:.2f})")
            else:
                gates.append(f"❌ Daily Trend: BEAR (below Daily EMA50 ₹{ema_t:.2f})")
                blockers.append("Daily trend below EMA50")

            # Gate 2: Daily ADX
            total += 1
            if d_adx >= min_adx:
                passed += 1
                gates.append(f"✅ Daily ADX: {d_adx:.1f} (>= {min_adx:.1f} threshold)")
            else:
                gates.append(f"⏳ Daily ADX: {d_adx:.1f} (< {min_adx:.1f} minimum trend strength)")
                blockers.append(f"Low Daily ADX ({d_adx:.1f})")

            # Gate 3: Relative Strength vs NIFTY
            total += 1
            if rs_val >= min_rs:
                passed += 1
                gates.append(f"✅ 20d RS vs NIFTY: {rs_val:+.1f}% (>= {min_rs:+.1f}%)")
            else:
                gates.append(f"❌ 20d RS vs NIFTY: {rs_val:+.1f}% (< {min_rs:+.1f}% lagging index)")
                blockers.append(f"Lagging NIFTY RS ({rs_val:+.1f}%)")

            # Gate 4: 1h EMA 9/21 Alignment
            total += 1
            if ema_f > ema_s:
                passed += 1
                gates.append(f"✅ 1h EMA Alignment: EMA9 (₹{ema_f:.2f}) > EMA21 (₹{ema_s:.2f})")
            else:
                gates.append(f"⏳ 1h EMA Pullback: EMA9 (₹{ema_f:.2f}) <= EMA21 (₹{ema_s:.2f}) — awaiting reclaim")
                blockers.append("1h EMA9 below EMA21")

            # Gate 5: 1h RSI window
            total += 1
            if min_rsi <= rsi <= max_rsi:
                passed += 1
                gates.append(f"✅ 1h RSI(14): {rsi:.1f} (within {min_rsi:.0f}–{max_rsi:.0f} entry zone)")
            elif rsi > max_rsi:
                gates.append(f"⚠️ 1h RSI(14): {rsi:.1f} (> {max_rsi:.0f} overbought ceiling)")
                blockers.append(f"1h RSI overbought ({rsi:.1f})")
            else:
                gates.append(f"⏳ 1h RSI(14): {rsi:.1f} (< {min_rsi:.0f} oversold)")
                blockers.append(f"1h RSI too low ({rsi:.1f})")

            # Gate 6: 1h RVOL
            total += 1
            if rvol >= min_rvol:
                passed += 1
                gates.append(f"✅ 1h RVOL: {rvol:.2f}x (>= {min_rvol:.2f}x participation)")
            else:
                gates.append(f"⏳ 1h RVOL: {rvol:.2f}x (< {min_rvol:.2f}x quiet volume)")
                blockers.append(f"Low 1h RVOL ({rvol:.2f}x)")
        else:
            max_rsi = float(self.ema_base_config.get("max_entry_rsi", 78.0))
            max_ext = float(self.ema_base_config.get("max_extension_pct", 2.5))
            min_rvol = (
                float(self.ema_base_config.get("intraday_min_entry_rvol", 1.05))
                if task.product == ProductType.MIS
                else 1.0
            )
            ext_pct = ((ltp - ema_s) / ema_s * 100.0) if (ema_s > 0 and ltp > 0) else 0.0

            # Gate 1: EMA 9/21 Crossover State
            total += 1
            if ema_f > ema_s:
                passed += 1
                gates.append(f"✅ EMA 9/21 Trend: BULL (EMA9 ₹{ema_f:.2f} > EMA21 ₹{ema_s:.2f})")
            else:
                gates.append(f"⏳ EMA 9/21 Trend: BEAR (EMA9 ₹{ema_f:.2f} <= EMA21 ₹{ema_s:.2f}) — awaiting bullish cross")
                blockers.append("EMA9 below EMA21")

            # Gate 2: Macro Regime (EMA 50)
            total += 1
            if "BEAR" not in regime.upper():
                passed += 1
                gates.append(f"✅ Macro Regime: {regime} (EMA50 ₹{ema_t:.2f})")
            else:
                gates.append(f"❌ Macro Regime: BEAR DOWNTREND (EMA50 ₹{ema_t:.2f} falling — new long entries gated)")
                blockers.append("Bear downtrend regime")

            # Gate 3: RSI Ceiling
            total += 1
            if rsi <= max_rsi:
                passed += 1
                gates.append(f"✅ RSI(14): {rsi:.1f} (<= {max_rsi:.0f} ceiling)")
            else:
                gates.append(f"⚠️ RSI(14): {rsi:.1f} (> {max_rsi:.0f} overbought)")
                blockers.append(f"RSI overbought ({rsi:.1f})")

            # Gate 4: Price Extension from EMA21
            total += 1
            if abs(ext_pct) <= max_ext:
                passed += 1
                gates.append(f"✅ Extension vs EMA21: {ext_pct:+.2f}% (within ±{max_ext:.1f}%)")
            else:
                gates.append(f"⚠️ Extension vs EMA21: {ext_pct:+.2f}% (exceeds ±{max_ext:.1f}% chase limit)")
                blockers.append(f"Overextended from EMA21 ({ext_pct:+.2f}%)")

            # Gate 5: Relative Volume
            total += 1
            if rvol >= min_rvol:
                passed += 1
                gates.append(f"✅ Relative Volume: {rvol:.2f}x (>= {min_rvol:.2f}x)")
            else:
                gates.append(f"⏳ Relative Volume: {rvol:.2f}x (< {min_rvol:.2f}x)")
                blockers.append(f"Quiet volume ({rvol:.2f}x)")

        pos_insight: Optional[str] = None
        if open_pos is not None:
            curr = ltp if ltp > 0 else open_pos.current_price
            pnl_pct = (
                ((curr - open_pos.entry_price) / open_pos.entry_price * 100.0)
                if open_pos.side != PositionSide.SHORT and open_pos.entry_price > 0
                else (
                    ((open_pos.entry_price - curr) / open_pos.entry_price * 100.0)
                    if open_pos.entry_price > 0
                    else 0.0
                )
            )
            eff_sl = open_pos.trailing_stop or open_pos.stop_loss
            sl_dist_str = (
                f"{((curr - eff_sl) / curr * 100.0):.2f}% buffer above SL ₹{eff_sl:.2f}"
                if eff_sl and curr > 0
                else "No hard SL set"
            )
            stage1 = open_pos.metadata.get("stage1_target")
            target_str = (
                f" | Stage-1 (+1.5R) Target: ₹{float(stage1):.2f}"
                if stage1 and not open_pos.metadata.get("partial_booked")
                else (" | 50% Partial Booked (Chandelier Runner active)" if open_pos.metadata.get("partial_booked") else "")
            )
            pos_insight = (
                f"{open_pos.side.value} {open_pos.quantity} qty @ ₹{open_pos.entry_price:.2f} "
                f"(uPnL ₹{open_pos.unrealized_pnl:+,.2f} / {pnl_pct:+.2f}%) — {sl_dist_str}{target_str}"
            )
            verdict = f"IN POSITION: {pos_insight}"
        elif task.status == TaskStatus.STOPPED:
            verdict = "Task is STOPPED (send START to resume monitoring)."
        elif not blockers:
            verdict = (
                f"READY ({passed}/{total} gates aligned) — waiting for fresh candle trigger / crossover confirmation."
            )
        else:
            verdict = f"WAITING ({passed}/{total} gates aligned) — held back by: {', '.join(blockers)}."

        score_pct = round((passed / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "symbol": task.symbol,
            "strategy": task.strategy_name,
            "product": task.product.value,
            "interval": task.interval,
            "status": task.status.value,
            "ltp": ltp,
            "has_telemetry": True,
            "indicators": meta,
            "passed_gates": passed,
            "total_gates": total,
            "score_pct": score_pct,
            "gates": gates,
            "blockers": blockers,
            "position_insight": pos_insight,
            "verdict": verdict,
            "last_note": task.last_signal_summary,
        }

    def format_analyze_symbol(self, symbol: str, now: Optional[datetime] = None) -> str:
        """Builds a detailed technical gate-by-gate diagnostic for `ANALYZE <SYMBOL>`."""
        with self._lock:
            sym = symbol.strip().upper()
            self.sync_open_positions_into_tasks()
            task = self.state_store.get_task(sym)
            open_pos = self.state_store.get_open_positions_by_symbol(sym)
            if task is None and not open_pos:
                cal_tf = self.resolve_cnc_interval(sym)
                return (
                    f"ℹ️ {sym} is not currently monitored.\n"
                    f"• Calibrated CNC Interval: {cal_tf}\n"
                    f"• Send `START {sym}` or `START {sym} SWING` to begin monitoring and analyze live gates."
                )

            if task is None and open_pos:
                p = open_pos[0]
                task = TradingTask(
                    symbol=sym,
                    exchange=p.exchange,
                    strategy_name=p.strategy_name,
                    product=p.product,
                    interval=self.resolve_cnc_interval(sym),
                    status=TaskStatus.IN_POSITION,
                    last_price=p.current_price,
                )

            assert task is not None
            diag = self.evaluate_task_gates(task, open_pos[0] if open_pos else None)
            strat_lbl = "Swing Momentum (D+1h CNC)" if task.strategy_name == "swing_momentum" else f"EMA 9/21 ({task.product.value} {task.interval})"
            price_str = f"₹{diag['ltp']:.2f}" if diag["ltp"] > 0 else "N/A"
            lines = [
                f"🧠 STRATEGY GATE ANALYSIS: {sym}",
                f"• Strategy: {strat_lbl} | Status: {task.status.value}",
                f"• LTP: {price_str} | Readiness Score: {diag['passed_gates']}/{diag['total_gates']} gates ({diag['score_pct']:.0f}%)",
                "",
                "🔬 Gate-by-Gate Evaluation:",
                *[f"  {g}" for g in diag["gates"]],
            ]
            if diag["position_insight"]:
                lines.extend(["", f"💼 Active Trade Health:\n  • {diag['position_insight']}"])
            lines.extend(
                [
                    "",
                    f"🎯 Verdict: {diag['verdict']}",
                    f"📝 Engine Note: {task.last_signal_summary}",
                ]
            )
            return "\n".join(lines)

    def format_analyze_all(self, now: Optional[datetime] = None) -> str:
        """Builds a portfolio-wide technical ranking & gate readiness summary for `ANALYZE ALL`."""
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            self.sync_open_positions_into_tasks()
            tasks = [t for t in self.state_store.get_all_tasks() if t.status != TaskStatus.STOPPED]
            if not tasks:
                return "ℹ️ No active monitored stocks to analyze. Send `START <SYMBOL> SWING` or `START <SYMBOL>` first."

            diags = []
            for t in tasks:
                open_pos = self.state_store.get_open_positions_by_symbol(t.symbol)
                diags.append(self.evaluate_task_gates(t, open_pos[0] if open_pos else None))

            # Sort by open position first, then highest gate readiness score
            diags.sort(
                key=lambda d: (1 if d["position_insight"] else 0, d["score_pct"], d["ltp"]),
                reverse=True,
            )

            realized_today, trades_today = self.state_store.get_daily_metrics(now_ist.date())
            lines = [
                f"🧠 PORTFOLIO MONITORING & GATE ANALYSIS ({now_ist.strftime('%d %b %H:%M IST')})",
                f"• Today's Realized PnL: ₹{realized_today:+,.2f} ({trades_today} trades) | Monitored Stocks: {len(diags)}",
            ]
            for d in diags:
                strat_tag = "SWING" if d["strategy"] == "swing_momentum" else f"{d['product']} {d['interval']}"
                price_str = f"₹{d['ltp']:.2f}" if d["ltp"] > 0 else "N/A"
                lines.append(
                    f"\n🔹 {d['symbol']} [{strat_tag}] — LTP {price_str} | Gates: {d['passed_gates']}/{d['total_gates']} ({d['score_pct']:.0f}%)"
                )
                lines.append(f"   🎯 {d['verdict']}")
            return "\n".join(lines)

    # ------------------------------------------------------------------
    # Pre-Market Order Win & Government Tender Scanner + Watchlist CRUD
    # ------------------------------------------------------------------

    def is_premarket_scan_due(self, now: Optional[datetime] = None) -> bool:
        """Returns True on live NSE trading days between `premarket_scan_time_str` (08:45 IST) and `premarket_reset_time_str` (15:35 IST)."""
        if not self.premarket_scanner_enabled:
            return False
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if not self.expiry_calculator.is_trading_day(now_ist.date()):
            return False
        scan_t = self._parse_hhmm(self.premarket_scan_time_str)
        reset_t = self._parse_hhmm(self.premarket_reset_time_str)
        return scan_t <= now_ist.time() < reset_t

    def is_premarket_reset_due(self, now: Optional[datetime] = None) -> bool:
        """Returns True on live NSE trading days at or after `premarket_reset_time_str` (15:35 IST)."""
        if not self.premarket_scanner_enabled:
            return False
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if not self.expiry_calculator.is_trading_day(now_ist.date()):
            return False
        reset_t = self._parse_hhmm(self.premarket_reset_time_str)
        return now_ist.time() >= reset_t

    def _start_approved_news_item(
        self,
        item: dict[str, Any],
        product: ProductType,
        interval: str,
        chat_id: Optional[str],
        now_ist: datetime,
    ) -> str:
        """Starts or updates a monitored task for an approved pre-market news stock."""
        sym = str(item.get("symbol", "")).strip().upper()
        deal_cr = float(item.get("deal_value_cr") or 0.0)
        headline = str(item.get("headline") or "Pre-market order win")
        source = str(item.get("source") or "NSE")
        direction = str(item.get("direction") or "BULLISH").upper()
        default_bias = "SHORT" if direction == "BEARISH" else "LONG"
        bias = str(item.get("bias") or default_bias).strip().upper()
        category = str(item.get("category") or "ORDER_WIN").strip().upper()

        task, _ = self.start_task(
            symbol=sym,
            chat_id=chat_id or self.default_chat_id,
            interval=interval,
            product=product,
            strategy_name="ema_crossover",
            auto_takeover=True,
            now=now_ist,
        )
        task.metadata["is_news_stock"] = True
        task.metadata["catchup_entry_armed"] = False
        task.metadata["direction_bias"] = bias
        task.metadata["catalyst_category"] = category
        task.metadata["deal_value_cr"] = deal_cr
        task.metadata["news_headline"] = headline
        task.metadata["news_source"] = source
        task.last_signal_summary = (
            f"Catalyst Focus ({category} | Bias={bias} | {product.value} {interval}) — "
            f"09:25 IST wait & {self.news_max_gap_up_pct:.1f}% gap guard active"
        )
        self.state_store.upsert_task(task)
        return sym

    def run_premarket_news_scan(
        self,
        now: Optional[datetime] = None,
        notify: bool = True,
        auto_start: Optional[bool] = None,
        chat_id: Optional[str] = None,
        demo: bool = False,
    ) -> tuple[list[OrderAnnouncement], str]:
        """
        Scans NSE & BSE corporate filings for order/tender wins (or generates 2 realistic demo catalysts
        when `demo=True` for weekend/off-hours testing).
        Runs network I/O outside `self._lock` so Telegram commands are never blocked during a scan.
        """
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if demo:
            winners = [
                CatalystEvent(
                    symbol="BEL",
                    company_name="Bharat Electronics Ltd",
                    category="ORDER_WIN",
                    direction="BULLISH",
                    deal_value_cr=480.0,
                    mcap_ratio_pct=2.18,
                    is_fno=True,
                    headline="Received LoA worth ₹480 Cr for defense radar subsystems from Ministry of Defence.",
                    timestamp=now_ist.strftime("%Y-%m-%d %H:%M IST"),
                    source="NSE",
                ),
                CatalystEvent(
                    symbol="LUPIN",
                    company_name="Lupin Ltd",
                    category="REGULATORY_NEGATIVE",
                    direction="BEARISH",
                    deal_value_cr=0.0,
                    mcap_ratio_pct=0.0,
                    is_fno=True,
                    headline="USFDA inspection concluded with Form 483 observations and Import Alert.",
                    timestamp=now_ist.strftime("%Y-%m-%d %H:%M IST"),
                    source="NSE",
                ),
            ]
        else:
            winners = self.news_scanner.scan(reference_dt=now_ist)

        with self._lock:
            if auto_start is not None:
                should_start_immediately = bool(auto_start)
            else:
                should_start_immediately = self.premarket_auto_start_tasks and not self.premarket_require_approval

            # Check which shortlisted symbols are already approved & active so we don't re-prompt buttons for them
            already_approved_map: dict[str, str] = {}
            approved_news_syms = set(self.watchlist_store.get_news_symbols())
            for w in winners:
                sym = w.symbol.upper()
                existing_task = self.state_store.get_task(sym)
                if sym in approved_news_syms and existing_task is not None and existing_task.status != TaskStatus.STOPPED:
                    bias = str(
                        existing_task.metadata.get("direction_bias")
                        or self.watchlist_store.get_stock_bias(sym)
                        or "LONG"
                    ).upper()
                    already_approved_map[sym] = bias

            unapproved_winners = [w for w in winners if w.symbol.upper() not in already_approved_map]
            self.last_scan_winners = list(unapproved_winners)

            started_syms: list[str] = []
            if should_start_immediately:
                self.watchlist_store.update_news_stocks(winners)
                for w in winners:
                    sym = self._start_approved_news_item(
                        item=w.to_dict(),
                        product=self.premarket_approved_product,
                        interval=self.premarket_approved_interval,
                        chat_id=chat_id,
                        now_ist=now_ist,
                    )
                    started_syms.append(sym)
                self.last_scan_winners = []
            else:
                self.watchlist_store.stage_pending_news_stocks(unapproved_winners)

            briefing = format_premarket_briefing(
                winners,
                min_order_value_cr=self.premarket_min_order_cr,
                now=now_ist,
                require_approval=not should_start_immediately,
                approved_product=self.premarket_approved_product.value,
                approved_interval=self.premarket_approved_interval,
                already_approved=already_approved_map,
            )
            if started_syms:
                briefing += (
                    f"\n• Auto-Started Tasks ({self.premarket_approved_product.value} "
                    f"{self.premarket_approved_interval}): {', '.join(started_syms)}"
                )

            if notify:
                if chat_id:
                    self._notify(chat_id, briefing)
                else:
                    self._broadcast_alert(briefing)

            return winners, briefing

    def approve_premarket_news_stocks(
        self,
        symbols: Optional[list[str]] = None,
        interval: Optional[str] = None,
        product: Optional[ProductType] = None,
        chat_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """
        Called when the user replies `YES` (or `YES <SYMBOL...>`) in Telegram.
        Moves pending news stocks into active `news_stocks` and auto-starts 15m Intraday (`MIS 15m`) monitoring.
        """
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            resolved_prod = product or self.premarket_approved_product
            resolved_tf = (interval or self.premarket_approved_interval).strip()

            approved_items = self.watchlist_store.approve_pending_news_stocks(symbols=symbols)
            if not approved_items:
                return (
                    "ℹ️ No pending pre-market news stocks awaiting approval.\n"
                    "• Send `/SCAN` to scan NSE/BSE order filings first, or `START <SYMBOL> MIS 15m` directly."
                )

            started_syms: list[str] = []
            for item in approved_items:
                sym = self._start_approved_news_item(
                    item=item,
                    product=resolved_prod,
                    interval=resolved_tf,
                    chat_id=chat_id,
                    now_ist=now_ist,
                )
                started_syms.append(sym)

            return (
                f"✅ APPROVED & AUTO-STARTED ({resolved_prod.value} {resolved_tf}): {', '.join(started_syms)}\n"
                f"• Session Mode: Intraday {resolved_prod.value} ({resolved_tf} candles)\n"
                f"• Opening Stabilization: Waits until 09:25 IST before first entry\n"
                f"• Gap-Up Protection: Skips if opening gap > {self.news_max_gap_up_pct:.1f}%\n"
                f"• Pre-Broker Auto Square-Off: {self.intraday_square_off_str} IST (EOD reset at {self.premarket_reset_time_str} IST)"
            )

    def reject_premarket_news_stocks(self) -> str:
        """Called when the user replies `NO` (or `SKIP`) in Telegram to discard pending news stocks."""
        with self._lock:
            rejected = self.watchlist_store.reject_pending_news_stocks()
            if not rejected:
                return "ℹ️ No pending pre-market news stocks to skip."
            return f"⏭️ Skipped today's pending pre-market news stocks ({', '.join(rejected)}). Core watchlist unchanged."

    def approve_catalyst_callback(
        self,
        symbol: str,
        bias: str = "LONG",
        category: Optional[str] = None,
        chat_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """
        Handles 1-tap Telegram Inline Keyboard `approve:<SYMBOL>:<LONG|SHORT>` callbacks.
        Immediately writes the symbol and chosen bias (`LONG` or `SHORT`) to `news_stocks`
        in `config/watchlist.json` and auto-starts `MIS 15m` monitoring with `direction_bias`.
        """
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            sym = symbol.strip().upper()
            clean_bias = bias.strip().upper() if bias.strip().upper() in {"LONG", "SHORT", "BOTH"} else "LONG"
            self.watchlist_store.approve_catalyst_stock(
                symbol=sym,
                bias=clean_bias,
                category=category or "",
            )
            state = self.watchlist_store.load()
            matched_detail: dict[str, Any] = {"symbol": sym, "bias": clean_bias, "category": category or "ORDER_WIN"}
            for d in state.get("news_details") or []:
                if str(d.get("symbol", "")).strip().upper() == sym:
                    matched_detail = dict(d)
                    matched_detail["bias"] = clean_bias
                    break

            self._start_approved_news_item(
                item=matched_detail,
                product=self.premarket_approved_product,
                interval=self.premarket_approved_interval,
                chat_id=chat_id,
                now_ist=now_ist,
            )
            return f"✅ Approved {sym} ({clean_bias}) — Active in engine"

    def ignore_catalyst_callback(self, symbol: str) -> str:
        """Handles 1-tap Telegram Inline Keyboard `ignore:<SYMBOL>` callbacks."""
        with self._lock:
            sym = symbol.strip().upper()
            self.watchlist_store.ignore_catalyst_stock(sym)
            return f"❌ Ignored {sym}"

    def is_preopen_validation_due(self, now: Optional[datetime] = None) -> bool:
        """Returns True on live NSE trading days between `09:09:00 IST` and `09:15:00 IST`."""
        if not self.premarket_scanner_enabled:
            return False
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        if not self.expiry_calculator.is_trading_day(now_ist.date()):
            return False
        preopen_t = self._parse_hhmm(self.preopen_check_time_str)
        open_t = self._parse_hhmm("09:15")
        return preopen_t <= now_ist.time() < open_t

    def validate_preopen_news_stocks(
        self,
        now: Optional[datetime] = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        """
        09:09 AM IST Pre-Open Validation via OpenAlgo `client.multiquotes(symbols=[...])`.
        Auto-removes any approved `news_stocks` whose pre-open equilibrium gap exceeds
        `news_max_gap_up_pct` (6.5%) or whose pre-open volume is zero.
        """
        with self._lock:
            now_ist = (now or datetime.now(IST)).astimezone(IST)
            news_syms = self.watchlist_store.get_news_symbols()
            result: dict[str, Any] = {
                "checked": news_syms,
                "passed": [],
                "removed_gap": [],
                "removed_zero_volume": [],
            }
            if not news_syms:
                return result

            quotes_map = self.router.fetch_multiquotes(news_syms, exchange=self.exchange)
            for sym in news_syms:
                q = quotes_map.get(sym)
                if not q:
                    result["passed"].append(sym)
                    continue
                vol = float(q.get("volume", 0.0) or 0.0)
                open_p = float(q.get("open", 0.0) or q.get("ltp", 0.0) or 0.0)
                prev_c = float(q.get("prev_close", 0.0) or 0.0)
                gap_pct = ((open_p - prev_c) / prev_c * 100.0) if (prev_c > 0 and open_p > 0) else 0.0

                if vol <= 0:
                    result["removed_zero_volume"].append(sym)
                    self.watchlist_store.remove_stock(sym)
                    self.stop_task(sym)
                elif abs(gap_pct) > self.news_max_gap_up_pct:
                    result["removed_gap"].append({"symbol": sym, "gap_pct": round(gap_pct, 2)})
                    self.watchlist_store.remove_stock(sym)
                    self.stop_task(sym)
                else:
                    result["passed"].append(sym)

            if notify:
                passed_str = ", ".join(result["passed"]) if result["passed"] else "None"
                rem_gap_str = (
                    ", ".join(f"{r['symbol']} ({r['gap_pct']:+.1f}%)" for r in result["removed_gap"])
                    if result["removed_gap"]
                    else "None"
                )
                rem_vol_str = ", ".join(result["removed_zero_volume"]) if result["removed_zero_volume"] else "None"
                msg = (
                    f"🔔 09:09 AM PRE-OPEN EQUILIBRIUM VALIDATION ({now_ist.strftime('%H:%M IST')})\n"
                    f"• Passed for 09:15 Bell ({len(result['passed'])}): {passed_str}\n"
                    f"• Removed (Gap > {self.news_max_gap_up_pct:.1f}%): {rem_gap_str}\n"
                    f"• Removed (Zero Volume): {rem_vol_str}"
                )
                self._broadcast_alert(msg)

            return result

    def poll_intraday_catalysts(
        self,
        now: Optional[datetime] = None,
        notify: bool = True,
    ) -> list[CatalystEvent]:
        """
        Polls NSE/BSE corporate announcements during market hours (`09:15–15:00 IST`),
        deduplicating via `SeenFilingsStore` (`seen_filings.json`), and stages new catalysts.
        Runs network I/O outside `self._lock` so Telegram commands never wait on exchange polling.
        """
        now_ist = (now or datetime.now(IST)).astimezone(IST)
        new_events = self.news_scanner.scan(reference_dt=now_ist, lookback_days=0, skip_seen=True)
        if new_events:
            with self._lock:
                self.last_scan_winners = list(new_events)
                self.watchlist_store.stage_pending_news_stocks(new_events)
                if notify:
                    brief = format_premarket_briefing(
                        new_events,
                        min_order_value_cr=self.premarket_min_order_cr,
                        now=now_ist,
                        require_approval=True,
                        approved_product=self.premarket_approved_product.value,
                        approved_interval=self.premarket_approved_interval,
                    )
                    self._broadcast_alert(brief)
        return new_events

    def reset_news_watchlist(
        self,
        now: Optional[datetime] = None,
        notify: bool = False,
    ) -> dict[str, Any]:
        """
        Clears temporary `news_stocks` in `config/watchlist.json` and `seen_filings.json` at 15:35 IST
        (after MIS auto square-off) and stops any unentered temporary news tasks.
        """
        with self._lock:
            before_state = self.watchlist_store.load()
            prev_news = [
                str(e["symbol"] if isinstance(e, dict) else e).upper()
                for e in (before_state.get("news_stocks") or [])
            ]
            core_set = {
                str(e["symbol"] if isinstance(e, dict) else e).upper()
                for e in (before_state.get("core_stocks") or [])
            }
            after_state = self.watchlist_store.reset_news_stocks()
            self.seen_filings_store.clear()

            stopped_tasks: list[str] = []
            for task in self.state_store.get_all_tasks():
                sym = task.symbol.upper()
                is_temp_news = bool(task.metadata.get("is_news_stock", False)) or (sym in prev_news)
                if is_temp_news and sym not in core_set:
                    open_pos = self.state_store.get_open_positions_by_symbol(sym)
                    if not open_pos and task.status != TaskStatus.STOPPED:
                        task.status = TaskStatus.STOPPED
                        task.metadata.pop("is_news_stock", None)
                        task.last_signal_summary = "15:35 IST EOD reset — temporary news stock cleared"
                        self.state_store.upsert_task(task)
                        stopped_tasks.append(sym)

            summary = {
                "cleared_news_stocks": prev_news,
                "stopped_temporary_tasks": stopped_tasks,
                "remaining_core_stocks": after_state["core_stocks"],
            }
            if notify and prev_news:
                self._broadcast_alert(
                    f"🧹 15:35 IST Watchlist Reset: Cleared temporary news stocks ({', '.join(prev_news)}). "
                    f"Core stocks preserved ({len(after_state['core_stocks'])})."
                )
            return summary

    def add_watchlist_stock(
        self,
        symbol: str,
        chat_id: Optional[str] = None,
        interval: Optional[str] = None,
        product: ProductType = ProductType.CNC,
        strategy_name: str = "ema_crossover",
    ) -> str:
        """Appends `symbol` to `core_stocks` in `config/watchlist.json` and starts monitoring."""
        with self._lock:
            sym = symbol.strip().upper()
            if not sym or not sym.replace("-", "").replace("&", "").isalnum():
                raise ValueError(f"Invalid stock symbol: '{symbol}'")
            state = self.watchlist_store.add_core_stock(sym)
            _, start_reply = self.start_task(
                symbol=sym,
                chat_id=chat_id,
                interval=interval,
                product=product,
                strategy_name=strategy_name,
            )
            return (
                f"📌 Added {sym} to Core Watchlist (Total Core: {len(state['core_stocks'])})\n\n"
                f"{start_reply}"
            )

    def remove_watchlist_stock(self, symbol: str) -> str:
        """Removes `symbol` from both `core_stocks` and `news_stocks` in `config/watchlist.json` and stops its task."""
        with self._lock:
            sym = symbol.strip().upper()
            self.watchlist_store.remove_stock(sym)
            _, stop_reply = self.stop_task(sym)
            return f"🗑️ Removed {sym} from Core & News Watchlists.\n\n{stop_reply}"

    def format_watchlist(self) -> str:
        """Formats the combined `core_stocks` + `news_stocks` + `pending_news_stocks` summary for Telegram."""
        with self._lock:
            state = self.watchlist_store.load()
            core = state.get("core_stocks") or []
            news = state.get("news_stocks") or []
            details = state.get("news_details") or []
            pending = state.get("pending_news_stocks") or []
            pending_details = state.get("pending_news_details") or []
            active_union = self.watchlist_store.get_active_watchlist()

            core_syms = [str(e["symbol"] if isinstance(e, dict) else e) for e in core]
            news_syms = [
                f"{e['symbol']}({e.get('bias', 'LONG')})" if isinstance(e, dict) else str(e)
                for e in news
            ]
            lines = [
                f"📋 DYNAMIC WATCHLIST (Active Total: {len(active_union)})",
                f"• Core Stocks ({len(core_syms)}): {', '.join(core_syms) if core_syms else 'None'}",
                f"• Approved News Stocks ({len(news_syms)}): {', '.join(news_syms) if news_syms else 'None'}",
            ]
            if pending:
                lines.append(
                    f"• Pending Approval ({len(pending)}): {', '.join(pending)} (Reply `YES` to start {self.premarket_approved_product.value} {self.premarket_approved_interval})"
                )
            if details:
                lines.append("\n📰 Active News Catalysts:")
                for d in details:
                    val = float(d.get("deal_value_cr") or 0.0)
                    val_str = f"₹{val:,.1f} Cr" if val > 0 else "LoA / L1"
                    lines.append(f"  • {d.get('symbol')} ({val_str}): {d.get('headline')}")
            if pending_details:
                lines.append("\n⏳ Pending News Catalysts (Awaiting `YES` / `NO`):")
                for d in pending_details:
                    val = float(d.get("deal_value_cr") or 0.0)
                    val_str = f"₹{val:,.1f} Cr" if val > 0 else "LoA / L1"
                    lines.append(f"  • {d.get('symbol')} ({val_str}): {d.get('headline')}")
            lines.append(
                "\n💡 Commands: `/SCAN` | `YES` (approve MIS 15m) | `NO` (skip) | `/ADD <SYMBOL>` | `/REMOVE <SYMBOL>`"
            )
            return "\n".join(lines)
