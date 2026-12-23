from __future__ import annotations

import argparse
from datetime import datetime
import logging
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import yaml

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
)
from core.risk_manager import RiskManager
from core.state_store import StateStore
from core.strategy_base import StrategyBase
from data.feed_manager import FeedManager
from execution.openalgo_router import OpenAlgoRouter, create_openalgo_client
from strategies.basket_momentum import BasketMomentumStrategy
from strategies.ema_crossover import EMACrossoverStrategy
from strategies.liquidity_sweep import LiquiditySweepStrategy
from strategies.registry import discover_strategies, instantiate_strategy
from strategies.swing_momentum import SwingMomentumStrategy
from strategies.vwap_breakout import VWAPBreakoutStrategy


IST = ZoneInfo("Asia/Kolkata")


def setup_logging(level_name: str = "INFO") -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)-24s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Silence noisy per-request HTTP 200 OK logs from httpx/httpcore so strategy logs stay readable
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def load_yaml_config(config_path: str = "config/settings.yaml") -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path.resolve()}")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


class TradingEngineOrchestrator:
    """
    Production Orchestrator for the OpenAlgo Quantitative Trading Engine.
    Coordinates:
      - Startup state reconciliation against OpenAlgo `positionbook`
      - Market data polling and normalization via `FeedManager`
      - Active position monitoring, trailing stops, and `should_exit` checks
      - Intraday auto-square-off at `15:15` IST and daily loss circuit-breaker flattening
      - Strategy `generate_signal` execution, `RiskManager` gating, and `OpenAlgoRouter` order dispatch
    """

    def __init__(
        self,
        config: dict[str, Any],
        client: Optional[Any] = None,
        dry_run_override: Optional[bool] = None,
    ) -> None:
        self.config = config
        self.logger = logging.getLogger("Engine.Orchestrator")
        self._running = False

        engine_cfg = config.get("engine", {})
        self.poll_interval_seconds: float = float(engine_cfg.get("poll_interval_seconds", 5.0))

        env_dry_run = os.getenv("DRY_RUN")
        if dry_run_override is not None:
            self.dry_run = dry_run_override
        elif env_dry_run is not None:
            self.dry_run = env_dry_run.strip().lower() in {"1", "true", "yes", "on"}
        else:
            self.dry_run = bool(engine_cfg.get("dry_run", True))

        db_path = os.getenv("STATE_DB_PATH") or str(engine_cfg.get("state_db_path", "state/trading_state.db"))
        self.state_store = StateStore(db_path=db_path)
        self.expiry_calculator = ExpiryCalculator()

        self.risk_config = RiskConfig(**config.get("risk", {}))
        self.market_hours = MarketHoursConfig(**config.get("market_hours", {}))
        self.instruments_config = config.get("instruments", {})

        self.risk_manager = RiskManager(
            risk_config=self.risk_config,
            market_hours=self.market_hours,
            instruments_config=self.instruments_config,
            expiry_calculator=self.expiry_calculator,
        )

        if client is not None:
            self.client = client
        else:
            self.client = self._initialize_openalgo_client()

        self.feed_manager = FeedManager(
            client=self.client,
            default_interval=str(engine_cfg.get("default_interval", "1m")),
            lookback_days=int(engine_cfg.get("lookback_days", 5)),
        )

        self.router = OpenAlgoRouter(
            client=self.client,
            dry_run=self.dry_run,
        )

        self.strategies: dict[str, StrategyBase] = self._build_strategies(config.get("strategies", {}))

    def _initialize_openalgo_client(self) -> Any:
        api_key = os.getenv("OPENALGO_APIKEY", "")
        host = os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")
        try:
            client = create_openalgo_client(api_key=api_key, host=host)
            self.logger.info("Initialized OpenAlgo SDK client (host=%s, dry_run=%s)", host, self.dry_run)
            return client
        except Exception as exc:
            self.logger.warning(
                "Could not initialize live OpenAlgo client (%s); operating with client=None (dry_run=%s)",
                exc,
                self.dry_run,
            )
            return None

    def _build_strategies(self, strategies_cfg: dict[str, Any]) -> dict[str, StrategyBase]:
        registry: dict[str, StrategyBase] = {}

        ema_cfg = dict(strategies_cfg.get("ema_crossover", {}))
        ema_strat = EMACrossoverStrategy(config=ema_cfg)
        if ema_strat.enabled:
            registry[ema_strat.name] = ema_strat

        bm_cfg = dict(strategies_cfg.get("basket_momentum", {}))
        if "lot_size" not in bm_cfg:
            underlying = str(bm_cfg.get("underlying", "NIFTY")).upper()
            bm_cfg["lot_size"] = self.risk_manager.get_lot_size(underlying)
        bm = BasketMomentumStrategy(config=bm_cfg, expiry_calculator=self.expiry_calculator)
        if bm.enabled:
            registry[bm.name] = bm

        vwap_cfg = dict(strategies_cfg.get("vwap_breakout", {}))
        vwap = VWAPBreakoutStrategy(config=vwap_cfg)
        if vwap.enabled:
            registry[vwap.name] = vwap

        ls_cfg = dict(strategies_cfg.get("liquidity_sweep", {}))
        ls = LiquiditySweepStrategy(config=ls_cfg)
        if ls.enabled:
            registry[ls.name] = ls

        sw_cfg = dict(strategies_cfg.get("swing_momentum", {}))
        sw = SwingMomentumStrategy(config=sw_cfg)
        if sw.enabled:
            registry[sw.name] = sw

        # Dynamically load any custom user-authored strategies from strategies/*.py
        builtin_keys = {"ema_crossover", "basket_momentum", "vwap_breakout", "liquidity_sweep", "swing_momentum"}
        for key, item in discover_strategies().items():
            if key in builtin_keys or key in registry:
                continue
            custom_cfg = dict(strategies_cfg.get(key, {}) or {})
            try:
                strat = instantiate_strategy(key, config=custom_cfg, expiry_calculator=self.expiry_calculator)
                if strat.enabled:
                    registry[strat.name] = strat
            except Exception as exc:
                self.logger.warning("Failed to initialize custom strategy '%s' (%s): %s", key, item.filename, exc)

        self.logger.info("Loaded %d active strategies: %s", len(registry), list(registry.keys()))
        return registry

    def startup_reconciliation(self) -> dict[str, Any]:
        """
        Reconciles local SQLite open positions with OpenAlgo's live `positionbook`
        on startup to prevent duplicate order firing after script restarts.
        """
        broker_positions = self.router.fetch_positionbook()
        if broker_positions is None:
            open_local = self.state_store.get_open_positions()
            self.logger.info(
                "Startup check (DRY_RUN=%s): %d local open positions retained in state store.",
                self.dry_run,
                len(open_local),
            )
            return {
                "local_open_count": len(open_local),
                "broker_open_count": None,
                "verified": [p.position_id for p in open_local],
                "reconciled_closed": [],
                "quantity_updated": [],
            }

        summary = self.state_store.reconcile_with_broker(broker_positions)
        self.logger.info("Startup broker reconciliation complete: %s", summary)
        return summary

    def collect_all_subscriptions(self) -> list[tuple[str, str]]:
        """Aggregates `(symbol, exchange)` pairs across all enabled strategies and open positions."""
        subs: list[tuple[str, str]] = []
        for strategy in self.strategies.values():
            subs.extend(strategy.get_required_subscriptions())

        for pos in self.state_store.get_open_positions():
            subs.append((pos.symbol, pos.exchange))
            if pos.underlying:
                subs.append((pos.underlying, pos.exchange))

        # Deduplicate while preserving order
        unique_subs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for sym, exch in subs:
            key = (sym.upper(), exch.upper())
            if key not in seen:
                seen.add(key)
                unique_subs.append(key)
        return unique_subs

    def square_off_all_positions(
        self,
        reason: str = "Auto Square-Off",
        product_filter: Optional[ProductType] = None,
    ) -> list[PositionState]:
        """Immediately squares off open positions across strategies (optionally filtered by product)."""
        open_positions = self.state_store.get_open_positions()
        if product_filter is not None:
            open_positions = [p for p in open_positions if p.product == product_filter]
        closed_positions: list[PositionState] = []

        for pos in open_positions:
            intent = self.risk_manager.build_exit_intent(pos, reason=reason)
            res = self.router.execute_intent(intent)
            if res.success:
                closed = self.state_store.close_position(
                    position_id=pos.position_id,
                    exit_price=res.executed_price,
                    exit_order_id=res.order_id,
                    exit_reason=reason,
                    status=PositionStatus.CLOSED,
                )
                self.risk_manager.record_trade_event(pos.strategy_name, pos.underlying or pos.symbol)
                if closed is not None:
                    closed_positions.append(closed)
                self.logger.info(
                    "Squared off position %s (%s %s) at %.2f | reason=%s | realized_pnl=%.2f",
                    pos.position_id,
                    pos.strategy_name,
                    pos.symbol,
                    res.executed_price,
                    reason,
                    closed.realized_pnl if closed else 0.0,
                )
            else:
                self.logger.error(
                    "Failed to square off position %s (%s): %s",
                    pos.position_id,
                    pos.symbol,
                    res.error_message,
                )
        return closed_positions

    def run_cycle(
        self,
        now: Optional[datetime] = None,
        enforce_market_hours: bool = True,
    ) -> dict[str, Any]:
        """
        Executes a single deterministic engine cycle:
          1. Fetches normalized OHLCV data for all subscribed instruments.
          2. Marks open positions to market.
          3. Checks auto-square-off cutoff (`15:15` IST) and daily loss circuit breaker.
          4. Evaluates `should_exit` for all open positions.
          5. Evaluates `generate_signal` for all active strategies, gates via `RiskManager`,
             routes approved `OrderIntent`s, and persists resulting `PositionState`s.
        """
        current_dt = (now or datetime.now(IST)).astimezone(IST)
        cycle_stats: dict[str, Any] = {
            "timestamp": current_dt.isoformat(),
            "entries_executed": 0,
            "exits_executed": 0,
            "signals_generated": 0,
            "signals_rejected": 0,
        }

        # 1. Fetch market data (with per-stock adaptive intervals if calibrated)
        subscriptions = self.collect_all_subscriptions()
        ema_strat_obj = self.strategies.get("ema_crossover")
        sym_intervals = (
            ema_strat_obj.symbol_intervals
            if isinstance(ema_strat_obj, EMACrossoverStrategy) and ema_strat_obj.symbol_intervals
            else None
        )
        if sym_intervals:
            market_data = self.feed_manager.fetch_market_bundle(
                subscriptions,
                symbol_intervals=sym_intervals,
            )
        else:
            market_data = self.feed_manager.fetch_market_bundle(subscriptions)

        # 2. Mark open positions to market
        open_positions = self.state_store.get_open_positions()
        for pos in open_positions:
            lookup_sym = (pos.underlying or pos.symbol).upper()
            df = market_data.get(pos.symbol.upper())
            if df is None or df.empty:
                df = market_data.get(lookup_sym)
            if df is not None and not df.empty:
                latest_close = float(df["close"].iloc[-1])
                pos.update_market_price(latest_close)
                self.state_store.save_position(pos)

        # 3. Check mandatory EOD auto-square-off or daily loss limit breach
        realized_pnl_today, trades_today = self.state_store.get_daily_metrics(current_dt.date())
        unrealized_pnl = sum(p.unrealized_pnl for p in open_positions)
        mode_label = (
            f"INTRADAY ({ema_strat_obj.product.value}, {ema_strat_obj.default_interval})"
            if isinstance(ema_strat_obj, EMACrossoverStrategy) and ema_strat_obj.intraday
            else (
                f"SWING ({ema_strat_obj.product.value}, {ema_strat_obj.default_interval})"
                if isinstance(ema_strat_obj, EMACrossoverStrategy)
                else "ACTIVE"
            )
        )
        self.logger.info(
            "--- Cycle @ %s IST | Mode=%s | OpenPos=%d | Realized=%.2f | Unrealized=%.2f ---",
            current_dt.strftime("%H:%M:%S"),
            mode_label,
            len(open_positions),
            realized_pnl_today,
            unrealized_pnl,
        )
        if isinstance(ema_strat_obj, EMACrossoverStrategy):
            for status_line in ema_strat_obj.format_market_status(market_data, open_positions):
                self.logger.info("  %s", status_line)

        if enforce_market_hours and self.risk_manager.is_square_off_time(current_dt):
            mis_positions = [p for p in open_positions if p.product == ProductType.MIS]
            if mis_positions:
                self.logger.warning(
                    "Auto square-off time (%s IST) reached. Flattening %d intraday (MIS) open positions.",
                    self.market_hours.auto_square_off,
                    len(mis_positions),
                )
                closed = self.square_off_all_positions(
                    reason="EOD Auto Square-Off",
                    product_filter=ProductType.MIS,
                )
                cycle_stats["exits_executed"] += len(closed)
            return cycle_stats

        if self.risk_manager.is_daily_loss_breached(realized_pnl_today, unrealized_pnl):
            if open_positions:
                self.logger.error(
                    "Max daily loss breached (realized=%.2f, unrealized=%.2f, limit=-%.2f). Emergency square-off triggered.",
                    realized_pnl_today,
                    unrealized_pnl,
                    self.risk_config.max_daily_loss,
                )
                closed = self.square_off_all_positions(reason="Max Daily Loss Circuit Breaker")
                cycle_stats["exits_executed"] += len(closed)
            return cycle_stats

        # 4. Evaluate strategy-specific exits on remaining open positions
        for pos in list(open_positions):
            strategy = self.strategies.get(pos.strategy_name)
            if strategy is None:
                continue
            should_close = strategy.should_exit(market_data, pos)
            # Persist any trailing_stop updates made by should_exit
            self.state_store.save_position(pos)

            if should_close:
                exit_intent = self.risk_manager.build_exit_intent(pos, reason=f"{pos.strategy_name}.should_exit")
                exec_res = self.router.execute_intent(exit_intent)
                if exec_res.success:
                    self.state_store.close_position(
                        position_id=pos.position_id,
                        exit_price=exec_res.executed_price,
                        exit_order_id=exec_res.order_id,
                        exit_reason=f"{pos.strategy_name}.should_exit",
                        status=PositionStatus.CLOSED,
                    )
                    self.risk_manager.record_trade_event(pos.strategy_name, pos.underlying or pos.symbol, current_dt)
                    cycle_stats["exits_executed"] += 1

        # Refresh open positions & daily metrics after exits
        open_positions = self.state_store.get_open_positions()
        realized_pnl_today, trades_today = self.state_store.get_daily_metrics(current_dt.date())

        # 5. Evaluate strategy entry & scale-in signals
        for strategy_name, strategy in self.strategies.items():
            if isinstance(strategy, (EMACrossoverStrategy, SwingMomentumStrategy)):
                signal_obj = strategy.generate_signal(market_data, open_positions=open_positions)
                # Persist any metadata updates (e.g. rebased_quantity) on open positions
                for pos in open_positions:
                    if pos.strategy_name == strategy_name:
                        self.state_store.save_position(pos)
            else:
                signal_obj = strategy.generate_signal(market_data)

            if signal_obj is None:
                continue

            cycle_stats["signals_generated"] += 1
            self.logger.info(
                "Signal generated by %s: %s %s qty=%d ref=%.2f (%s)",
                strategy_name,
                signal_obj.action.value,
                signal_obj.symbol,
                signal_obj.quantity,
                signal_obj.reference_price,
                signal_obj.reason,
            )

            approved, order_intent, reason = self.risk_manager.evaluate_signal(
                signal=signal_obj,
                open_positions=open_positions,
                realized_pnl_today=realized_pnl_today,
                trades_today=trades_today,
                now=current_dt,
                enforce_market_hours=enforce_market_hours,
            )
            if not approved or order_intent is None:
                cycle_stats["signals_rejected"] += 1
                self.logger.info("Signal rejected by RiskManager [%s]: %s", strategy_name, reason)
                continue

            exec_result = self.router.execute_intent(order_intent)
            if exec_result.success:
                is_scale_in = bool(order_intent.metadata.get("is_scale_in", False))
                is_partial_exit = bool(order_intent.metadata.get("is_partial_exit", False))
                existing_pos_id = order_intent.metadata.get("position_id")

                if is_scale_in and existing_pos_id:
                    updated_pos = self.state_store.scale_in_position(
                        position_id=str(existing_pos_id),
                        added_quantity=order_intent.quantity,
                        execution_price=exec_result.executed_price,
                        stop_loss=order_intent.stop_loss,
                        metadata_updates=dict(order_intent.metadata),
                    )
                    if updated_pos is not None:
                        open_positions = self.state_store.get_open_positions()
                elif is_partial_exit and existing_pos_id:
                    updated_pos = self.state_store.partial_close_position(
                        position_id=str(existing_pos_id),
                        exited_quantity=order_intent.quantity,
                        exit_price=exec_result.executed_price,
                        trailing_stop=order_intent.stop_loss,
                        metadata_updates=dict(order_intent.metadata),
                    )
                    if updated_pos is not None:
                        open_positions = self.state_store.get_open_positions()
                else:
                    side = PositionSide.LONG if order_intent.action == Action.BUY else PositionSide.SHORT
                    new_pos = PositionState(
                        strategy_name=order_intent.strategy_name,
                        symbol=order_intent.symbol,
                        exchange=order_intent.exchange,
                        instrument_type=order_intent.instrument_type,
                        side=side,
                        quantity=order_intent.quantity,
                        entry_price=exec_result.executed_price,
                        current_price=exec_result.executed_price,
                        stop_loss=order_intent.stop_loss,
                        take_profit=order_intent.take_profit,
                        product=order_intent.product,
                        underlying=order_intent.underlying,
                        expiry_date=order_intent.expiry_date,
                        offset=order_intent.offset,
                        option_type=order_intent.option_type,
                        status=PositionStatus.OPEN,
                        entry_order_id=exec_result.order_id,
                        metadata=dict(order_intent.metadata),
                    )
                    self.state_store.save_position(new_pos)
                    open_positions.append(new_pos)

                self.risk_manager.record_trade_event(
                    order_intent.strategy_name,
                    order_intent.underlying or order_intent.symbol,
                    current_dt,
                )
                trades_today += 1
                cycle_stats["entries_executed"] += 1

        self.logger.info(
            "Cycle done | entries=%d | exits=%d | signals=%d | rejected=%d | next poll in %.1fs",
            cycle_stats["entries_executed"],
            cycle_stats["exits_executed"],
            cycle_stats["signals_generated"],
            cycle_stats["signals_rejected"],
            self.poll_interval_seconds,
        )
        return cycle_stats

    def calibrate_ema_intervals(
        self,
        weeks: int = 54,
        candidate_intervals: Optional[list[str]] = None,
        lookback_calendar_days: int = 435,
    ) -> dict[str, str]:
        """
        Runs a 54-week recency-weighted backtest across candidate intervals (`15m`, `30m`, `1h`)
        for all stocks in `EMACrossoverStrategy`, selects the best interval per stock, and
        wires `ema_strat.set_symbol_intervals(...)` for live/paper execution.
        """
        from datetime import date, timedelta
        import pandas as pd
        from core.backtester import IntervalBacktestSummary, MultiIntervalBacktester
        from core.interval_selector import AdaptiveIntervalSelector

        ema_strat = self.strategies.get("ema_crossover")
        if not isinstance(ema_strat, EMACrossoverStrategy):
            return {}

        intervals = candidate_intervals or ["15m", "30m", "1h"]
        symbols = list(ema_strat.symbols)
        exchange = ema_strat.exchange

        backtester = MultiIntervalBacktester(
            strategy_config=ema_strat.config,
            capital_per_symbol=100000.0,
            tranche_capital=65000.0,
            portfolio_capital_pool=150000.0,
            square_off_at_session_end=True,
        )

        end_dt = date.today()
        start_str = (end_dt - timedelta(days=lookback_calendar_days)).strftime("%Y-%m-%d")
        end_str = end_dt.strftime("%Y-%m-%d")

        rolling_week_results: dict[str, list[IntervalBacktestSummary]] = {tf: [] for tf in intervals}
        enriched_by_interval: dict[str, dict[str, pd.DataFrame]] = {}

        for tf in intervals:
            market_data: dict[str, pd.DataFrame] = {}
            nifty_df = self.feed_manager.fetch_ohlcv(
                symbol="NIFTY",
                exchange="NSE_INDEX",
                interval=tf,
                start_date=start_str,
                end_date=end_str,
                force_refresh=True,
            )
            if not nifty_df.empty:
                market_data["NIFTY"] = nifty_df

            for sym in symbols:
                df = self.feed_manager.fetch_ohlcv(
                    symbol=sym,
                    exchange=exchange,
                    interval=tf,
                    start_date=start_str,
                    end_date=end_str,
                    force_refresh=True,
                )
                if not df.empty:
                    enr = ema_strat.compute_indicators(df)
                    enr["_precomputed"] = True
                    market_data[sym] = enr

            enriched_by_interval[tf] = market_data
            sample_sym = next((s for s in market_data if s != "NIFTY"), None)
            if sample_sym is None:
                continue

            sample_df = market_data[sample_sym]
            all_dates = sorted(pd.to_datetime(sample_df["timestamp"]).dt.date.unique())
            usable_dates = all_dates[5:]
            num_complete_weeks = min(weeks, len(usable_dates) // 5)

            for w in range(num_complete_weeks):
                end_idx = len(usable_dates) - (w * 5)
                start_idx = end_idx - 5
                week_dates = usable_dates[start_idx:end_idx]
                week_start_cutoff = all_dates[max(0, all_dates.index(week_dates[0]) - 6)]
                sliced_data = {
                    s: d[
                        (pd.to_datetime(d["timestamp"]).dt.date >= week_start_cutoff)
                        & (pd.to_datetime(d["timestamp"]).dt.date <= week_dates[-1])
                    ].reset_index(drop=True)
                    for s, d in market_data.items()
                }
                wk_summary = backtester.run_ema_session_backtest(
                    market_data_by_symbol=sliced_data,
                    interval=tf,
                    session_days=5,
                    target_session_dates=week_dates,
                )
                rolling_week_results[tf].append(wk_summary)

        selector = AdaptiveIntervalSelector(
            strategy_config=ema_strat.config,
            candidate_intervals=intervals,
        )
        report = selector.evaluate_from_weekly_summaries(
            symbols=symbols,
            rolling_week_results=rolling_week_results,
            enriched_data_by_interval=enriched_by_interval,
        )
        ema_strat.set_symbol_intervals(report.symbol_interval_map)
        self.logger.info(
            "Auto-calibrated %d-week per-stock optimal intervals: %s",
            report.weeks_evaluated,
            report.symbol_interval_map,
        )
        return report.symbol_interval_map

    def run_forever(self) -> None:
        """Main blocking event loop with graceful SIGINT/SIGTERM shutdown."""
        self._running = True

        def _handle_stop_signal(signum: int, _frame: Any) -> None:
            sig_name = signal.Signals(signum).name
            self.logger.warning("Received %s — initiating graceful engine shutdown...", sig_name)
            self._running = False

        signal.signal(signal.SIGINT, _handle_stop_signal)
        signal.signal(signal.SIGTERM, _handle_stop_signal)

        self.logger.info("Starting OpenAlgo Quantitative Trading Engine (DRY_RUN=%s)", self.dry_run)
        self.startup_reconciliation()

        while self._running:
            loop_start = time.monotonic()
            try:
                self.run_cycle()
            except Exception as exc:
                self.logger.exception("Unhandled exception in engine cycle: %s", exc)

            elapsed = time.monotonic() - loop_start
            sleep_for = max(0.2, self.poll_interval_seconds - elapsed)
            # Responsive sleep slices for fast signal handling
            slept = 0.0
            while self._running and slept < sleep_for:
                step = min(0.25, sleep_for - slept)
                time.sleep(step)
                slept += step

        self.logger.info("OpenAlgo Quantitative Trading Engine stopped cleanly.")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="OpenAlgo Quantitative Trading Engine")
    parser.add_argument(
        "--config",
        type=str,
        default=os.getenv("CONFIG_PATH", "config/settings.yaml"),
        help="Path to YAML settings file (default: config/settings.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Force DRY_RUN paper-trading mode on",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable live order routing to OpenAlgo (overrides DRY_RUN=true)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run startup reconciliation and a single engine cycle, then exit",
    )
    parser.add_argument(
        "--square-off-all",
        action="store_true",
        help="Immediately square off all open positions and exit",
    )
    parser.add_argument(
        "--ignore-market-hours",
        action="store_true",
        help="Bypass market entry window checks (useful for off-market testing)",
    )
    parser.add_argument(
        "--auto-interval",
        action="store_true",
        help="Run 54-week recency-weighted backtest across 15m/30m/1h to pick the best interval per stock before starting",
    )
    parser.add_argument(
        "--weeks",
        type=int,
        default=54,
        help="Number of weeks for --auto-interval calibration (default: 54)",
    )
    parser.add_argument(
        "--symbols",
        nargs="*",
        default=None,
        help="Optional override list of stock symbols for EMA crossover strategy",
    )
    parser.add_argument(
        "--intraday",
        action="store_true",
        help="Run EMA crossover in Intraday (MIS) mode with tighter stops, faster trailing, and 15:15 EOD square-off",
    )
    parser.add_argument(
        "--strategy",
        nargs="*",
        default=None,
        help="Optional list of strategy names to run (e.g. --strategy ema_crossover). If --symbols is passed without --strategy, defaults to ema_crossover only.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv()
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))

    args = parse_args(argv)
    config = load_yaml_config(args.config)
    strategies_cfg = config.setdefault("strategies", {})

    if args.symbols:
        strategies_cfg.setdefault("ema_crossover", {})["symbols"] = [
            str(s).strip().upper() for s in args.symbols if str(s).strip()
        ]

    # Restrict active strategies when --strategy is given OR when --symbols is passed without --strategy
    selected_strategies: Optional[set[str]] = None
    if args.strategy:
        selected_strategies = {str(s).strip().lower() for s in args.strategy if str(s).strip()}
    elif args.symbols:
        selected_strategies = {"ema_crossover"}
        logging.getLogger("Main").info(
            "--symbols override provided without --strategy: restricting active strategy to ['ema_crossover'] only."
        )

    if selected_strategies is not None:
        for s_name, s_cfg in strategies_cfg.items():
            if isinstance(s_cfg, dict):
                s_cfg["enabled"] = s_name.lower() in selected_strategies
    if args.intraday:
        ema_section = config.setdefault("strategies", {}).setdefault("ema_crossover", {})
        ema_section["intraday"] = True
        ema_section["product"] = "MIS"
        ema_section["default_interval"] = "15m"
        config.setdefault("engine", {})["default_interval"] = "15m"

    dry_run_override: Optional[bool] = None
    if args.live:
        dry_run_override = False
    elif args.dry_run:
        dry_run_override = True

    engine = TradingEngineOrchestrator(
        config=config,
        dry_run_override=dry_run_override,
    )

    ema_cfg = config.get("strategies", {}).get("ema_crossover", {})
    if args.auto_interval or bool(ema_cfg.get("auto_select_interval", False)):
        is_intraday = bool(ema_cfg.get("intraday", False) or str(ema_cfg.get("product", "CNC")).upper() == "MIS")
        cands = ["5m", "15m", "30m"] if is_intraday else ["15m", "30m", "1h"]
        engine.calibrate_ema_intervals(weeks=args.weeks, candidate_intervals=cands)

    if args.square_off_all:
        engine.startup_reconciliation()
        engine.square_off_all_positions(reason="CLI Manual Square-Off")
        return 0

    if args.once:
        engine.startup_reconciliation()
        stats = engine.run_cycle(enforce_market_hours=not args.ignore_market_hours)
        logging.getLogger("Main").info("Single cycle completed: %s", stats)
        return 0

    engine.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

