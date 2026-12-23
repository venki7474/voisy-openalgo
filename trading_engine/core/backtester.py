from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import logging
from typing import Any, Optional

import numpy as np
import pandas as pd

from core.charges import AngelOneChargesCalculator, TradeChargesBreakdown
from core.models import (
    Action,
    PositionSide,
    PositionState,
    PositionStatus,
    ProductType,
)
from strategies.ema_crossover import EMACrossoverStrategy


@dataclass
class BacktestTradeRecord:
    symbol: str
    strategy: str
    interval: str
    entry_time: str
    exit_time: str
    side: str
    initial_qty: int
    max_qty: int
    scale_ins: int
    rebases: int
    held_dips: int
    avg_entry_price: float
    exit_price: float
    initial_capital_used: float
    max_capital_used: float
    gross_pnl: float
    mis_charges: float
    cnc_charges: float
    hybrid_charges: float
    net_pnl_mis: float
    net_pnl_hybrid: float
    realized_pnl: float
    pnl_pct: float
    exit_reason: str


@dataclass
class IntervalBacktestSummary:
    interval: str
    session_dates: list[str]
    total_bars_in_session: int
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    scale_in_events: int
    rebase_events: int
    held_through_dip_events: int
    gross_profit: float
    gross_loss: float
    net_pnl: float
    total_mis_charges: float
    total_cnc_charges: float
    total_hybrid_charges: float
    net_pnl_after_mis_charges: float
    net_pnl_after_hybrid_charges: float
    return_on_capital_pct: float
    max_drawdown: float
    per_symbol_pnl: dict[str, float] = field(default_factory=dict)
    trades: list[BacktestTradeRecord] = field(default_factory=list)


class MultiIntervalBacktester:
    """
    Walk-forward bar-by-bar backtesting engine for evaluating strategy performance
    across multiple candle intervals (`15m`, `30m`, `1h`) over fixed N-day
    (default 5 trading days = 1 week) sessions with prior indicator warm-up.
    """

    def __init__(
        self,
        strategy_config: Optional[dict[str, Any]] = None,
        capital_per_symbol: float = 100000.0,
        tranche_capital: float = 50000.0,
        portfolio_capital_pool: float = 250000.0,
        square_off_at_session_end: bool = True,
        intraday_eod_square_off: Optional[bool] = None,
    ) -> None:
        self.base_strategy_config = dict(strategy_config or {})
        self.capital_per_symbol = capital_per_symbol
        self.tranche_capital = tranche_capital
        self.portfolio_capital_pool = portfolio_capital_pool
        self.square_off_at_session_end = square_off_at_session_end
        self.intraday_eod_square_off = (
            bool(intraday_eod_square_off)
            if intraday_eod_square_off is not None
            else bool(
                self.base_strategy_config.get("intraday", False)
                or str(self.base_strategy_config.get("product", "CNC")).upper() == "MIS"
            )
        )
        self.logger = logging.getLogger("Core.Backtester")

    def run_ema_session_backtest(
        self,
        market_data_by_symbol: dict[str, pd.DataFrame],
        interval: str,
        session_days: int = 5,
        target_session_dates: Optional[list[date]] = None,
    ) -> IntervalBacktestSummary:
        """
        Runs the intelligent `EMACrossoverStrategy` bar-by-bar across a fixed
        `session_days` (default 5 trading days) window using all preceding bars in
        `market_data_by_symbol` as the indicator warm-up period.
        """
        all_trades: list[BacktestTradeRecord] = []
        per_symbol_pnl: dict[str, float] = {}
        total_scale_ins = 0
        total_rebases = 0
        total_held_dips = 0
        total_bars_evaluated = 0
        resolved_session_dates: set[str] = set()

        nifty_raw_df = market_data_by_symbol.get("NIFTY")
        nifty_df_sorted: Optional[pd.DataFrame] = None
        if nifty_raw_df is not None and not nifty_raw_df.empty and "timestamp" in nifty_raw_df.columns:
            nifty_df_sorted = nifty_raw_df.copy()
            nifty_df_sorted["_dt"] = pd.to_datetime(nifty_df_sorted["timestamp"], errors="coerce")
            nifty_df_sorted = nifty_df_sorted.dropna(subset=["_dt", "close"]).sort_values("_dt").reset_index(drop=True)
            nifty_df_sorted["_ema_f"] = nifty_df_sorted["close"].ewm(span=9, adjust=False).mean()
            nifty_df_sorted["_ema_s"] = nifty_df_sorted["close"].ewm(span=21, adjust=False).mean()

        for symbol, raw_df in market_data_by_symbol.items():
            if symbol == "NIFTY":
                continue
            if raw_df is None or raw_df.empty or "timestamp" not in raw_df.columns:
                continue

            df = raw_df.copy()
            df["_dt"] = pd.to_datetime(df["timestamp"], errors="coerce")
            df = df.dropna(subset=["_dt", "close"]).sort_values("_dt").reset_index(drop=True)
            df["_date"] = df["_dt"].dt.date

            unique_dates = sorted(df["_date"].unique())
            if len(unique_dates) < session_days:
                eval_dates = unique_dates
            elif target_session_dates is not None:
                eval_dates = [d for d in unique_dates if d in set(target_session_dates)]
            else:
                eval_dates = unique_dates[-session_days:]

            if not eval_dates:
                continue

            for d in eval_dates:
                resolved_session_dates.add(str(d))

            eval_date_set = set(eval_dates)
            eval_indices = df.index[df["_date"].isin(eval_date_set)].tolist()
            if not eval_indices:
                continue

            first_eval_idx = eval_indices[0]
            last_eval_idx = eval_indices[-1]
            total_bars_evaluated = max(total_bars_evaluated, len(eval_indices))

            # Configure a dedicated single-symbol EMACrossoverStrategy instance
            sym_cfg = dict(self.base_strategy_config)
            sym_cfg["symbols"] = [symbol]
            # Dynamically size base_quantity to deploy `tranche_capital` (default 50,000 INR) per position
            first_price = float(df["close"].iloc[first_eval_idx])
            if sym_cfg.get("auto_capital_sizing", True) and first_price > 0:
                base_qty = max(1, int(round(self.tranche_capital / first_price)))
                sym_cfg["base_quantity"] = base_qty
                sym_cfg["add_quantity"] = max(1, int(round(base_qty * 0.75)))

            strategy = EMACrossoverStrategy(config=sym_cfg)

            # Precompute indicators once on the full series for speed and exact equivalence
            if "_precomputed" in df.columns:
                enriched_full = df
            else:
                enriched_full = strategy.compute_indicators(df)
                enriched_full["_precomputed"] = True

            open_pos: Optional[PositionState] = None
            sym_realized_pnl = 0.0
            pos_entry_time = ""
            pos_initial_qty = 0
            pos_max_qty = 0
            pos_scale_ins = 0
            pos_rebases = 0
            pos_held_dips = 0
            min_warmup_bars = max(strategy.slow_ema_period + 5, strategy.volume_lookback + 3)

            # Walk bar-by-bar through the 5-day evaluation window
            for idx in range(first_eval_idx, last_eval_idx + 1):
                if idx < min_warmup_bars:
                    continue

                # Slice a compact window ending at `idx + 1` (where `iloc[-2]` is bar `idx`)
                start_slice = max(0, idx - min_warmup_bars)
                end_slice = min(len(enriched_full), idx + 2)
                if end_slice - 2 != idx:
                    window_df = pd.concat(
                        [enriched_full.iloc[start_slice : idx + 1], enriched_full.iloc[[idx]]],
                        ignore_index=True,
                    )
                else:
                    window_df = enriched_full.iloc[start_slice:end_slice]

                bar_time_str = str(enriched_full["timestamp"].iloc[idx])
                bar_close = float(enriched_full["close"].iloc[idx])
                bar_date = enriched_full["_date"].iloc[idx]
                bar_hhmm = pd.to_datetime(enriched_full["timestamp"].iloc[idx]).strftime("%H:%M")
                is_intraday_eod = self.intraday_eod_square_off and (
                    idx == last_eval_idx
                    or enriched_full["_date"].iloc[idx + 1] != bar_date
                    or bar_hhmm >= strategy.intraday_square_off_time
                )

                step_bundle: dict[str, pd.DataFrame] = {symbol: window_df}
                if nifty_df_sorted is not None and end_slice <= len(nifty_df_sorted):
                    step_bundle["NIFTY"] = nifty_df_sorted.iloc[max(0, end_slice - 30) : end_slice]

                # 1. If a position is open, update price & check `should_exit`
                if open_pos is not None:
                    open_pos.update_market_price(bar_close)
                    prev_held = bool(open_pos.metadata.get("held_through_sell_cross", False))
                    should_close = is_intraday_eod or strategy.should_exit(step_bundle, open_pos)
                    now_held = bool(open_pos.metadata.get("held_through_sell_cross", False))
                    if now_held and not prev_held:
                        pos_held_dips += 1
                        total_held_dips += 1

                    if should_close:
                        if open_pos.side == PositionSide.SHORT:
                            pnl = (open_pos.entry_price - bar_close) * open_pos.quantity
                            pnl_pct = ((open_pos.entry_price - bar_close) / open_pos.entry_price) * 100.0
                            buy_p, sell_p = bar_close, open_pos.entry_price
                        else:
                            pnl = (bar_close - open_pos.entry_price) * open_pos.quantity
                            pnl_pct = ((bar_close - open_pos.entry_price) / open_pos.entry_price) * 100.0
                            buy_p, sell_p = open_pos.entry_price, bar_close

                        same_day = pos_entry_time[:10] == bar_time_str[:10]
                        mis_bd = AngelOneChargesCalculator.calculate_equity_charges(
                            buy_price=buy_p,
                            sell_price=sell_p,
                            quantity=open_pos.quantity,
                            num_entry_orders=1 + pos_scale_ins,
                            num_exit_orders=1,
                            is_intraday=True,
                        )
                        cnc_bd = AngelOneChargesCalculator.calculate_equity_charges(
                            buy_price=buy_p,
                            sell_price=sell_p,
                            quantity=open_pos.quantity,
                            num_entry_orders=1 + pos_scale_ins,
                            num_exit_orders=1,
                            is_intraday=False,
                        )
                        hyb_charges = mis_bd.total_charges if (same_day or open_pos.side == PositionSide.SHORT) else cnc_bd.total_charges
                        init_cap = round(pos_initial_qty * open_pos.entry_price, 2)
                        max_cap = round(pos_max_qty * open_pos.entry_price, 2)

                        sym_realized_pnl += pnl
                        all_trades.append(
                            BacktestTradeRecord(
                                symbol=symbol,
                                strategy=strategy.name,
                                interval=interval,
                                entry_time=pos_entry_time,
                                exit_time=bar_time_str,
                                side=open_pos.side.value,
                                initial_qty=pos_initial_qty,
                                max_qty=pos_max_qty,
                                scale_ins=pos_scale_ins,
                                rebases=pos_rebases,
                                held_dips=pos_held_dips,
                                avg_entry_price=round(open_pos.entry_price, 2),
                                exit_price=round(bar_close, 2),
                                initial_capital_used=init_cap,
                                max_capital_used=max_cap,
                                gross_pnl=round(pnl, 2),
                                mis_charges=mis_bd.total_charges,
                                cnc_charges=cnc_bd.total_charges,
                                hybrid_charges=hyb_charges,
                                net_pnl_mis=round(pnl - mis_bd.total_charges, 2),
                                net_pnl_hybrid=round(pnl - hyb_charges, 2),
                                realized_pnl=round(pnl, 2),
                                pnl_pct=round(pnl_pct, 3),
                                exit_reason="Intraday EOD Square-Off" if is_intraday_eod else "EMA Cross / Trail Stop",
                            )
                        )
                        open_pos = None

                # 2. Check `generate_signal` (for either initial entry or scale-in / rebase)
                prev_rebased_qty = (
                    int(open_pos.metadata.get("rebased_quantity", strategy.add_quantity))
                    if open_pos is not None
                    else strategy.add_quantity
                )
                active_list = [open_pos] if open_pos is not None else []
                sig = strategy.generate_signal(step_bundle, open_positions=active_list)

                if open_pos is not None:
                    new_rebased_qty = int(open_pos.metadata.get("rebased_quantity", strategy.add_quantity))
                    if new_rebased_qty != prev_rebased_qty and sig is None:
                        pos_rebases += 1
                        total_rebases += 1

                if sig is not None and not is_intraday_eod and (not self.square_off_at_session_end or idx < last_eval_idx):
                    is_scale_in = bool(sig.metadata.get("is_scale_in", False))
                    if open_pos is None and not is_scale_in:
                        side = PositionSide.SHORT if sig.action == Action.SELL else PositionSide.LONG
                        open_pos = PositionState(
                            strategy_name=strategy.name,
                            symbol=symbol,
                            exchange=strategy.exchange,
                            side=side,
                            quantity=sig.quantity,
                            entry_price=bar_close,
                            current_price=bar_close,
                            stop_loss=sig.stop_loss,
                            product=strategy.product,
                            metadata=dict(sig.metadata),
                        )
                        pos_entry_time = bar_time_str
                        pos_initial_qty = sig.quantity
                        pos_max_qty = sig.quantity
                        pos_scale_ins = 0
                        pos_rebases = 0
                        pos_held_dips = 0
                    elif open_pos is not None and is_scale_in:
                        total_cost = (open_pos.entry_price * open_pos.quantity) + (bar_close * sig.quantity)
                        new_qty = open_pos.quantity + sig.quantity
                        open_pos.entry_price = total_cost / new_qty
                        open_pos.quantity = new_qty
                        open_pos.update_market_price(bar_close)
                        open_pos.metadata.update(sig.metadata)
                        pos_scale_ins += 1
                        total_scale_ins += 1
                        pos_max_qty = max(pos_max_qty, new_qty)

            # End of 5-day session mark-to-market / square-off
            if open_pos is not None and self.square_off_at_session_end:
                final_close = float(df["close"].iloc[last_eval_idx])
                final_time_str = str(df["timestamp"].iloc[last_eval_idx])
                if open_pos.side == PositionSide.SHORT:
                    pnl = (open_pos.entry_price - final_close) * open_pos.quantity
                    pnl_pct = ((open_pos.entry_price - final_close) / open_pos.entry_price) * 100.0
                    buy_p, sell_p = final_close, open_pos.entry_price
                else:
                    pnl = (final_close - open_pos.entry_price) * open_pos.quantity
                    pnl_pct = ((final_close - open_pos.entry_price) / open_pos.entry_price) * 100.0
                    buy_p, sell_p = open_pos.entry_price, final_close

                same_day = pos_entry_time[:10] == final_time_str[:10]
                mis_bd = AngelOneChargesCalculator.calculate_equity_charges(
                    buy_price=buy_p,
                    sell_price=sell_p,
                    quantity=open_pos.quantity,
                    num_entry_orders=1 + pos_scale_ins,
                    num_exit_orders=1,
                    is_intraday=True,
                )
                cnc_bd = AngelOneChargesCalculator.calculate_equity_charges(
                    buy_price=buy_p,
                    sell_price=sell_p,
                    quantity=open_pos.quantity,
                    num_entry_orders=1 + pos_scale_ins,
                    num_exit_orders=1,
                    is_intraday=False,
                )
                hyb_charges = mis_bd.total_charges if (same_day or open_pos.side == PositionSide.SHORT) else cnc_bd.total_charges
                init_cap = round(pos_initial_qty * open_pos.entry_price, 2)
                max_cap = round(pos_max_qty * open_pos.entry_price, 2)

                sym_realized_pnl += pnl
                all_trades.append(
                    BacktestTradeRecord(
                        symbol=symbol,
                        strategy=strategy.name,
                        interval=interval,
                        entry_time=pos_entry_time,
                        exit_time=final_time_str,
                        side=open_pos.side.value,
                        initial_qty=pos_initial_qty,
                        max_qty=pos_max_qty,
                        scale_ins=pos_scale_ins,
                        rebases=pos_rebases,
                        held_dips=pos_held_dips,
                        avg_entry_price=round(open_pos.entry_price, 2),
                        exit_price=round(final_close, 2),
                        initial_capital_used=init_cap,
                        max_capital_used=max_cap,
                        gross_pnl=round(pnl, 2),
                        mis_charges=mis_bd.total_charges,
                        cnc_charges=cnc_bd.total_charges,
                        hybrid_charges=hyb_charges,
                        net_pnl_mis=round(pnl - mis_bd.total_charges, 2),
                        net_pnl_hybrid=round(pnl - hyb_charges, 2),
                        realized_pnl=round(pnl, 2),
                        pnl_pct=round(pnl_pct, 3),
                        exit_reason="End of 5-Day Session MTM",
                    )
                )
                open_pos = None

            per_symbol_pnl[symbol] = round(sym_realized_pnl, 2)

        # Aggregate metrics across all symbols for this interval
        winning = [t for t in all_trades if t.realized_pnl > 0]
        losing = [t for t in all_trades if t.realized_pnl <= 0]
        gross_profit = sum(t.realized_pnl for t in winning)
        gross_loss = sum(t.realized_pnl for t in losing)
        net_pnl = gross_profit + gross_loss
        tot_mis_chg = sum(t.mis_charges for t in all_trades)
        tot_cnc_chg = sum(t.cnc_charges for t in all_trades)
        tot_hyb_chg = sum(t.hybrid_charges for t in all_trades)
        win_rate = (len(winning) / len(all_trades) * 100.0) if all_trades else 0.0

        # Compute cumulative PnL curve & max drawdown
        cum_pnl = 0.0
        peak_pnl = 0.0
        max_dd = 0.0
        for t in sorted(all_trades, key=lambda x: x.exit_time):
            cum_pnl += t.realized_pnl
            if cum_pnl > peak_pnl:
                peak_pnl = cum_pnl
            dd = peak_pnl - cum_pnl
            if dd > max_dd:
                max_dd = dd

        total_allocated_capital = max(1.0, self.portfolio_capital_pool)
        roc_pct = (net_pnl / total_allocated_capital) * 100.0

        return IntervalBacktestSummary(
            interval=interval,
            session_dates=sorted(resolved_session_dates),
            total_bars_in_session=total_bars_evaluated,
            total_trades=len(all_trades),
            winning_trades=len(winning),
            losing_trades=len(losing),
            win_rate_pct=round(win_rate, 2),
            scale_in_events=total_scale_ins,
            rebase_events=total_rebases,
            held_through_dip_events=total_held_dips,
            gross_profit=round(gross_profit, 2),
            gross_loss=round(gross_loss, 2),
            net_pnl=round(net_pnl, 2),
            total_mis_charges=round(tot_mis_chg, 2),
            total_cnc_charges=round(tot_cnc_chg, 2),
            total_hybrid_charges=round(tot_hyb_chg, 2),
            net_pnl_after_mis_charges=round(net_pnl - tot_mis_chg, 2),
            net_pnl_after_hybrid_charges=round(net_pnl - tot_hyb_chg, 2),
            return_on_capital_pct=round(roc_pct, 3),
            max_drawdown=round(max_dd, 2),
            per_symbol_pnl=per_symbol_pnl,
            trades=all_trades,
        )

