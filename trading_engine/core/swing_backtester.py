from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import logging
from typing import Any, Optional

import numpy as np
import pandas as pd

from core.charges import AngelOneChargesCalculator
from core.models import Action, PositionSide, PositionState, ProductType
from strategies.swing_momentum import SwingMomentumStrategy


@dataclass
class SwingTradeRecord:
    symbol: str
    entry_time: str
    exit_time: str
    holding_days: int
    initial_qty: int
    max_qty: int
    avg_entry: float
    partial_exit_price: Optional[float]
    partial_exit_qty: int
    final_exit_price: float
    capital_deployed: float
    gross_pnl: float
    cnc_charges: float
    net_pnl_cnc: float
    r_multiple: float
    exit_reason: str
    partial_booked: bool
    pyramided: bool


@dataclass
class SwingBacktestSummary:
    portfolio_capital: float
    max_concurrent_positions: int
    window_start: str
    window_end: str
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: float
    avg_holding_days: float
    partial_bookings_count: int
    pyramids_count: int
    time_stops_count: int
    cash_protection_bars_skipped: int
    gross_pnl: float
    total_cnc_charges: float
    net_pnl_cnc: float
    net_roc_pct: float
    max_drawdown: float
    max_drawdown_pct: float
    per_symbol_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    trades: list[SwingTradeRecord] = field(default_factory=list)


class PortfolioSwingBacktester:
    """
    Zero-lookahead portfolio-constrained backtester for `SwingMomentumStrategy`.

    Key Realism Guarantees:
      - Unified chronological `1h` bar timeline across all stocks in the universe.
      - Strictly slices Daily (`D`) bars with `date < current_1h_bar_date` so the strategy
        never peeks at today's incomplete Daily high/low/close/ADX during intraday evaluation.
      - Enforces exact portfolio constraints (`portfolio_capital = ₹1,50,000`,
        `max_concurrent_positions = 3`, and available cash budget).
      - Accounts for full **Angel One CNC Delivery charges** on every leg (0.10% Buy & Sell STT,
        0.015% Stamp Duty, NSE Txn, SEBI, 18% GST, Brokerage, and ₹23.60 CDSL DP fee per sell day).
    """

    def __init__(
        self,
        strategy_config: Optional[dict[str, Any]] = None,
        portfolio_capital: float = 150000.0,
        max_concurrent_positions: int = 3,
        evaluation_weeks: int = 54,
        mark_to_market_open_at_end: bool = True,
    ) -> None:
        cfg = dict(strategy_config or {})
        cfg["enabled"] = True
        cfg["portfolio_capital"] = portfolio_capital
        cfg["max_concurrent_positions"] = max_concurrent_positions
        self.strategy = SwingMomentumStrategy(config=cfg)
        self.portfolio_capital = float(portfolio_capital)
        self.max_concurrent_positions = int(max_concurrent_positions)
        self.evaluation_weeks = int(evaluation_weeks)
        self.mark_to_market_open_at_end = mark_to_market_open_at_end
        self.logger = logging.getLogger("Core.SwingBacktester")

    @staticmethod
    def _prepare_df(df: pd.DataFrame) -> pd.DataFrame:
        work = df.copy()
        work["_ts"] = pd.to_datetime(work["timestamp"])
        work = work.sort_values("_ts").drop_duplicates(subset=["_ts"]).reset_index(drop=True)
        work["_date"] = work["_ts"].dt.date
        return work

    @staticmethod
    def _compute_cnc_charges_for_swing(
        avg_entry: float,
        max_qty: int,
        scale_ins: int,
        partial_qty: int,
        partial_price: float,
        partial_date: str,
        final_qty: int,
        final_price: float,
        final_date: str,
    ) -> float:
        if max_qty <= 0:
            return 0.0
        if partial_qty > 0 and final_qty > 0:
            total_sell_val = (partial_price * partial_qty) + (final_price * final_qty)
            weighted_sell = total_sell_val / max_qty
            bd = AngelOneChargesCalculator.calculate_equity_charges(
                buy_price=avg_entry,
                sell_price=weighted_sell,
                quantity=max_qty,
                num_entry_orders=1 + scale_ins,
                num_exit_orders=2,
                is_intraday=False,
            )
            extra_dp = AngelOneChargesCalculator.CNC_DP_CHARGE_WITH_GST if partial_date != final_date else 0.0
            return round(bd.total_charges + extra_dp, 2)

        bd = AngelOneChargesCalculator.calculate_equity_charges(
            buy_price=avg_entry,
            sell_price=final_price,
            quantity=final_qty if final_qty > 0 else max_qty,
            num_entry_orders=1 + scale_ins,
            num_exit_orders=1,
            is_intraday=False,
        )
        return round(bd.total_charges, 2)

    def run(
        self,
        daily_data_by_symbol: dict[str, pd.DataFrame],
        hourly_data_by_symbol: dict[str, pd.DataFrame],
    ) -> SwingBacktestSummary:
        symbols = [s for s in self.strategy.symbols if s in daily_data_by_symbol and s in hourly_data_by_symbol]

        # Precompute Daily & 1h indicators once for speed
        d_pre: dict[str, pd.DataFrame] = {}
        d_dates_arr: dict[str, np.ndarray] = {}
        h_pre: dict[str, pd.DataFrame] = {}
        h_ts_map: dict[str, dict[Any, int]] = {}

        nifty_d_pre: Optional[pd.DataFrame] = None
        nifty_d_dates: Optional[np.ndarray] = None
        if "NIFTY" in daily_data_by_symbol and not daily_data_by_symbol["NIFTY"].empty:
            n_df = self._prepare_df(daily_data_by_symbol["NIFTY"])
            nifty_d_pre = self.strategy.compute_daily_indicators(n_df)
            nifty_d_dates = nifty_d_pre["_date"].to_numpy()

        all_timestamps: set[Any] = set()
        for sym in symbols:
            ddf = self._prepare_df(daily_data_by_symbol[sym])
            hdf = self._prepare_df(hourly_data_by_symbol[sym])
            if ddf.empty or hdf.empty:
                continue
            d_enr = self.strategy.compute_daily_indicators(ddf)
            h_enr = self.strategy.compute_hourly_indicators(hdf)
            d_pre[sym] = d_enr
            d_dates_arr[sym] = d_enr["_date"].to_numpy()
            h_pre[sym] = h_enr
            h_ts_map[sym] = {ts: i for i, ts in enumerate(h_enr["_ts"].tolist())}
            all_timestamps.update(h_enr["_ts"].tolist())

        sorted_ts = sorted(all_timestamps)
        if not sorted_ts:
            return SwingBacktestSummary(
                portfolio_capital=self.portfolio_capital,
                max_concurrent_positions=self.max_concurrent_positions,
                window_start="",
                window_end="",
                total_trades=0,
                winning_trades=0,
                losing_trades=0,
                win_rate_pct=0.0,
                profit_factor=0.0,
                avg_holding_days=0.0,
                partial_bookings_count=0,
                pyramids_count=0,
                time_stops_count=0,
                cash_protection_bars_skipped=0,
                gross_pnl=0.0,
                total_cnc_charges=0.0,
                net_pnl_cnc=0.0,
                net_roc_pct=0.0,
                max_drawdown=0.0,
                max_drawdown_pct=0.0,
            )

        # Determine exact last `evaluation_weeks * 5` trading dates from hourly history
        all_h_dates = sorted({ts.date() for ts in sorted_ts})
        eval_days = min(len(all_h_dates), self.evaluation_weeks * 5)
        start_eval_date = all_h_dates[-eval_days]
        end_eval_date = all_h_dates[-1]
        eval_ts = [ts for ts in sorted_ts if ts.date() >= start_eval_date]

        open_positions: dict[str, PositionState] = {}
        trade_trackers: dict[str, dict[str, Any]] = {}
        completed_trades: list[SwingTradeRecord] = []

        realized_net_equity = self.portfolio_capital
        peak_equity = self.portfolio_capital
        max_drawdown = 0.0
        partial_bookings_count = 0
        pyramids_count = 0
        time_stops_count = 0
        cash_protection_bars = 0

        min_d_rows = max(self.strategy.daily_slow_ema + 5, self.strategy.rs_lookback_days + 5)
        min_h_rows = max(self.strategy.slow_ema_period + 5, self.strategy.volume_lookback + 3)

        # Temporarily reuse single-symbol slices inside loop cleanly
        for ts in eval_ts:
            curr_date = ts.date()
            # Build NIFTY zero-lookahead Daily slice strictly `< curr_date`
            nifty_bundle: dict[str, pd.DataFrame] = {}
            if nifty_d_pre is not None and nifty_d_dates is not None:
                n_end = int(np.searchsorted(nifty_d_dates, curr_date, side="left"))
                if n_end >= min_d_rows:
                    nifty_bundle["NIFTY:D"] = nifty_d_pre.iloc[max(0, n_end - 80) : n_end]

            # 1. Monitor & manage OPEN positions first (freeing slots cleanly before scanning new entries)
            for sym in list(open_positions.keys()):
                idx = h_ts_map[sym].get(ts)
                if idx is None or idx < min_h_rows:
                    continue

                d_end = int(np.searchsorted(d_dates_arr[sym], curr_date, side="left"))
                if d_end < min_d_rows:
                    continue

                h_enr = h_pre[sym]
                # Construct compact window where `iloc[-2]` and `iloc[-1]` are both bar `idx` (strict zero lookahead)
                start_h = max(0, idx - 60)
                h_win = pd.concat([h_enr.iloc[start_h : idx + 1], h_enr.iloc[[idx]]], ignore_index=True)
                d_win = d_pre[sym].iloc[max(0, d_end - 80) : d_end]

                bar_close = float(h_enr["close"].iloc[idx])
                pos = open_positions[sym]
                tr = trade_trackers[sym]
                pos.update_market_price(bar_close)

                step_bundle = {f"{sym}:D": d_win, f"{sym}:1h": h_win, **nifty_bundle}

                # A. Check `should_exit`
                if self.strategy.should_exit(step_bundle, pos):
                    final_pnl = (bar_close - pos.entry_price) * pos.quantity
                    total_gross = float(tr["partial_gross"]) + final_pnl
                    cnc_chgs = self._compute_cnc_charges_for_swing(
                        avg_entry=tr["avg_entry"],
                        max_qty=tr["max_qty"],
                        scale_ins=tr["scale_ins"],
                        partial_qty=tr["partial_qty"],
                        partial_price=tr["partial_price"],
                        partial_date=tr["partial_date"],
                        final_qty=pos.quantity,
                        final_price=bar_close,
                        final_date=str(curr_date),
                    )
                    net_pnl = total_gross - cnc_chgs
                    hold_days = max(1, int(np.busday_count(tr["entry_date"].isoformat(), curr_date.isoformat())) + 1)
                    reason = str(pos.metadata.get("last_exit_reason", "Strategy Exit"))
                    if "Time Stop" in reason:
                        time_stops_count += 1
                    r_denom = tr["init_r"] * tr["initial_qty"]
                    r_mult = (net_pnl / r_denom) if r_denom > 0 else 0.0

                    completed_trades.append(
                        SwingTradeRecord(
                            symbol=sym,
                            entry_time=tr["entry_time"],
                            exit_time=str(ts),
                            holding_days=hold_days,
                            initial_qty=tr["initial_qty"],
                            max_qty=tr["max_qty"],
                            avg_entry=round(tr["avg_entry"], 2),
                            partial_exit_price=round(tr["partial_price"], 2) if tr["partial_qty"] > 0 else None,
                            partial_exit_qty=tr["partial_qty"],
                            final_exit_price=round(bar_close, 2),
                            capital_deployed=round(tr["avg_entry"] * tr["max_qty"], 2),
                            gross_pnl=round(total_gross, 2),
                            cnc_charges=cnc_chgs,
                            net_pnl_cnc=round(net_pnl, 2),
                            r_multiple=round(r_mult, 2),
                            exit_reason=reason,
                            partial_booked=tr["partial_qty"] > 0,
                            pyramided=tr["scale_ins"] > 0,
                        )
                    )
                    realized_net_equity += net_pnl
                    peak_equity = max(peak_equity, realized_net_equity)
                    max_drawdown = max(max_drawdown, peak_equity - realized_net_equity)
                    open_positions.pop(sym)
                    trade_trackers.pop(sym)
                    continue

                # B. Check Stage-1 Partial Exit or Strength Pyramid via `generate_signal`
                orig_syms = self.strategy.symbols
                self.strategy.symbols = [sym]
                sig = self.strategy.generate_signal(step_bundle, open_positions=[pos])
                self.strategy.symbols = orig_syms

                if sig is not None:
                    if sig.metadata.get("is_partial_exit"):
                        exit_qty = min(sig.quantity, pos.quantity - 1)
                        if exit_qty >= 1:
                            part_gross = (bar_close - pos.entry_price) * exit_qty
                            tr["partial_qty"] = exit_qty
                            tr["partial_price"] = bar_close
                            tr["partial_date"] = str(curr_date)
                            tr["partial_gross"] += part_gross
                            pos.quantity -= exit_qty
                            pos.realized_pnl += part_gross
                            pos.trailing_stop = sig.stop_loss
                            pos.metadata.update(sig.metadata)
                            partial_bookings_count += 1
                    elif sig.metadata.get("is_scale_in"):
                        deployed_cap = sum(p.entry_price * p.quantity for p in open_positions.values())
                        needed = sig.quantity * bar_close
                        if deployed_cap + needed <= self.portfolio_capital * 1.05:
                            tot_cost = (pos.entry_price * pos.quantity) + (bar_close * sig.quantity)
                            pos.quantity += sig.quantity
                            pos.entry_price = tot_cost / pos.quantity
                            if sig.stop_loss:
                                pos.stop_loss = max(pos.stop_loss or 0.0, sig.stop_loss)
                            pos.metadata.update(sig.metadata)
                            tr["scale_ins"] += 1
                            tr["max_qty"] = max(tr["max_qty"], pos.quantity)
                            tr["avg_entry"] = pos.entry_price
                            pyramids_count += 1

            # 2. Scan FLAT symbols for new entries if portfolio has free slots & cash
            if len(open_positions) >= self.max_concurrent_positions:
                continue

            if nifty_bundle:
                regime, _, _ = self.strategy.evaluate_nifty_regime(nifty_bundle)
                if regime == "BEAR_CASH":
                    cash_protection_bars += 1
                    continue

            candidates: list[tuple[float, str, Any, float]] = []
            for sym in symbols:
                if sym in open_positions:
                    continue

                idx = h_ts_map[sym].get(ts)
                if idx is None or idx < min_h_rows:
                    continue
                d_end = int(np.searchsorted(d_dates_arr[sym], curr_date, side="left"))
                if d_end < min_d_rows:
                    continue

                h_enr = h_pre[sym]
                start_h = max(0, idx - 60)
                h_win = pd.concat([h_enr.iloc[start_h : idx + 1], h_enr.iloc[[idx]]], ignore_index=True)
                d_win = d_pre[sym].iloc[max(0, d_end - 80) : d_end]
                step_bundle = {f"{sym}:D": d_win, f"{sym}:1h": h_win, **nifty_bundle}

                orig_syms = self.strategy.symbols
                self.strategy.symbols = [sym]
                sig = self.strategy.generate_signal(step_bundle, open_positions=[])
                self.strategy.symbols = orig_syms

                if sig is None or sig.action != Action.BUY:
                    continue

                bar_close = float(h_enr["close"].iloc[idx])
                candidates.append((float(sig.confidence), sym, sig, bar_close))

            candidates.sort(key=lambda item: item[0], reverse=True)
            for _, sym, sig, bar_close in candidates:
                if len(open_positions) >= self.max_concurrent_positions:
                    break

                deployed_cap = sum(p.entry_price * p.quantity for p in open_positions.values())
                avail_cash = max(0.0, self.portfolio_capital - deployed_cap)
                max_affordable = int(avail_cash // bar_close)
                qty = min(sig.quantity, max_affordable)
                if qty <= 0:
                    continue

                new_pos = PositionState(
                    strategy_name=self.strategy.name,
                    symbol=sym,
                    exchange=self.strategy.exchange,
                    side=PositionSide.LONG,
                    quantity=qty,
                    entry_price=bar_close,
                    current_price=bar_close,
                    stop_loss=sig.stop_loss,
                    product=ProductType.CNC,
                    metadata=dict(sig.metadata),
                )
                new_pos.metadata["entry_date"] = str(curr_date)
                open_positions[sym] = new_pos
                trade_trackers[sym] = {
                    "entry_time": str(ts),
                    "entry_date": curr_date,
                    "initial_qty": qty,
                    "max_qty": qty,
                    "avg_entry": bar_close,
                    "scale_ins": 0,
                    "partial_qty": 0,
                    "partial_price": 0.0,
                    "partial_date": "",
                    "partial_gross": 0.0,
                    "init_r": float(sig.metadata.get("initial_risk_per_share") or (bar_close * 0.03)),
                }

        # Mark remaining open positions to market at end of 54-week window
        if self.mark_to_market_open_at_end and open_positions:
            for sym, pos in list(open_positions.items()):
                last_close = float(h_pre[sym]["close"].iloc[-1])
                last_ts = h_pre[sym]["_ts"].iloc[-1]
                tr = trade_trackers[sym]
                final_pnl = (last_close - pos.entry_price) * pos.quantity
                total_gross = float(tr["partial_gross"]) + final_pnl
                cnc_chgs = self._compute_cnc_charges_for_swing(
                    avg_entry=tr["avg_entry"],
                    max_qty=tr["max_qty"],
                    scale_ins=tr["scale_ins"],
                    partial_qty=tr["partial_qty"],
                    partial_price=tr["partial_price"],
                    partial_date=tr["partial_date"],
                    final_qty=pos.quantity,
                    final_price=last_close,
                    final_date=str(last_ts.date()),
                )
                net_pnl = total_gross - cnc_chgs
                hold_days = max(1, int(np.busday_count(tr["entry_date"].isoformat(), last_ts.date().isoformat())) + 1)
                r_denom = tr["init_r"] * tr["initial_qty"]
                r_mult = (net_pnl / r_denom) if r_denom > 0 else 0.0
                completed_trades.append(
                    SwingTradeRecord(
                        symbol=sym,
                        entry_time=tr["entry_time"],
                        exit_time=str(last_ts),
                        holding_days=hold_days,
                        initial_qty=tr["initial_qty"],
                        max_qty=tr["max_qty"],
                        avg_entry=round(tr["avg_entry"], 2),
                        partial_exit_price=round(tr["partial_price"], 2) if tr["partial_qty"] > 0 else None,
                        partial_exit_qty=tr["partial_qty"],
                        final_exit_price=round(last_close, 2),
                        capital_deployed=round(tr["avg_entry"] * tr["max_qty"], 2),
                        gross_pnl=round(total_gross, 2),
                        cnc_charges=cnc_chgs,
                        net_pnl_cnc=round(net_pnl, 2),
                        r_multiple=round(r_mult, 2),
                        exit_reason="End of Backtest MTM",
                        partial_booked=tr["partial_qty"] > 0,
                        pyramided=tr["scale_ins"] > 0,
                    )
                )

        wins = [t for t in completed_trades if t.net_pnl_cnc > 0]
        losses = [t for t in completed_trades if t.net_pnl_cnc <= 0]
        tot_gross = sum(t.gross_pnl for t in completed_trades)
        tot_chgs = sum(t.cnc_charges for t in completed_trades)
        tot_net = sum(t.net_pnl_cnc for t in completed_trades)
        win_sum = sum(t.net_pnl_cnc for t in wins)
        loss_sum = abs(sum(t.net_pnl_cnc for t in losses))
        profit_factor = (win_sum / loss_sum) if loss_sum > 0 else (float("inf") if win_sum > 0 else 0.0)
        avg_hold = (sum(t.holding_days for t in completed_trades) / len(completed_trades)) if completed_trades else 0.0
        wr = (len(wins) / len(completed_trades) * 100.0) if completed_trades else 0.0

        per_sym: dict[str, dict[str, Any]] = {}
        for sym in symbols:
            st = [t for t in completed_trades if t.symbol == sym]
            if not st:
                continue
            s_wins = sum(1 for t in st if t.net_pnl_cnc > 0)
            per_sym[sym] = {
                "trades": len(st),
                "win_rate_pct": round(s_wins / len(st) * 100.0, 1),
                "avg_capital": round(sum(t.capital_deployed for t in st) / len(st), 0),
                "avg_hold_days": round(sum(t.holding_days for t in st) / len(st), 1),
                "gross_pnl": round(sum(t.gross_pnl for t in st), 2),
                "cnc_charges": round(sum(t.cnc_charges for t in st), 2),
                "net_pnl_cnc": round(sum(t.net_pnl_cnc for t in st), 2),
            }

        return SwingBacktestSummary(
            portfolio_capital=self.portfolio_capital,
            max_concurrent_positions=self.max_concurrent_positions,
            window_start=str(start_eval_date),
            window_end=str(end_eval_date),
            total_trades=len(completed_trades),
            winning_trades=len(wins),
            losing_trades=len(losses),
            win_rate_pct=round(wr, 1),
            profit_factor=round(profit_factor, 2),
            avg_holding_days=round(avg_hold, 1),
            partial_bookings_count=partial_bookings_count,
            pyramids_count=pyramids_count,
            time_stops_count=time_stops_count,
            cash_protection_bars_skipped=cash_protection_bars,
            gross_pnl=round(tot_gross, 2),
            total_cnc_charges=round(tot_chgs, 2),
            net_pnl_cnc=round(tot_net, 2),
            net_roc_pct=round((tot_net / self.portfolio_capital) * 100.0, 2),
            max_drawdown=round(max_drawdown, 2),
            max_drawdown_pct=round((max_drawdown / self.portfolio_capital) * 100.0, 2),
            per_symbol_stats=per_sym,
            trades=completed_trades,
        )
