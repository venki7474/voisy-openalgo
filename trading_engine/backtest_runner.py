from __future__ import annotations

import argparse
from datetime import date, timedelta
import os
from typing import Any, Optional

from dotenv import load_dotenv
import pandas as pd

from core.backtester import IntervalBacktestSummary, MultiIntervalBacktester
from core.interval_selector import AdaptiveIntervalSelector
from data.feed_manager import FeedManager
from execution.openalgo_router import create_openalgo_client
from main import load_yaml_config
from strategies.ema_crossover import EMACrossoverStrategy


def run_multi_interval_comparison(
    intervals: Optional[list[str]] = None,
    session_days: int = 5,
    rolling_weeks: int = 54,
    warmup_calendar_days: int = 435,
    custom_symbols: Optional[list[str]] = None,
    intraday: bool = False,
) -> dict[str, Any]:
    load_dotenv()
    config = load_yaml_config(os.getenv("CONFIG_PATH", "config/settings.yaml"))
    ema_cfg = dict(config.get("strategies", {}).get("ema_crossover", {}))
    if intraday:
        ema_cfg["intraday"] = True
        ema_cfg["product"] = "MIS"
    is_intraday = bool(ema_cfg.get("intraday", False) or str(ema_cfg.get("product", "CNC")).upper() == "MIS")
    if intervals is None:
        intervals = ["5m", "15m", "30m"] if is_intraday else ["15m", "30m", "1h"]

    if custom_symbols:
        symbols: list[str] = [str(s).strip().upper() for s in custom_symbols if str(s).strip()]
    else:
        symbols = [
            str(s).upper()
            for s in ema_cfg.get("symbols", ["RELIANCE", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "INFY"])
        ]
    exchange: str = str(ema_cfg.get("exchange", "NSE")).upper()

    client = create_openalgo_client()
    feed = FeedManager(client=client, lookback_days=warmup_calendar_days)
    portfolio_pool = 150000.0
    backtester = MultiIntervalBacktester(
        strategy_config=ema_cfg,
        capital_per_symbol=100000.0,
        tranche_capital=65000.0,
        portfolio_capital_pool=portfolio_pool,
        square_off_at_session_end=True,
        intraday_eod_square_off=is_intraday,
    )

    end_dt = date(2026, 11, 11)
    start_dt = end_dt - timedelta(days=warmup_calendar_days)
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    latest_week_results: dict[str, IntervalBacktestSummary] = {}
    rolling_week_results: dict[str, list[IntervalBacktestSummary]] = {tf: [] for tf in intervals}
    enriched_by_interval: dict[str, dict[str, pd.DataFrame]] = {}

    for tf in intervals:
        market_data: dict[str, pd.DataFrame] = {}
        nifty_df = feed.fetch_ohlcv(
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
            df = feed.fetch_ohlcv(
                symbol=sym,
                exchange=exchange,
                interval=tf,
                start_date=start_str,
                end_date=end_str,
                force_refresh=True,
            )
            if not df.empty:
                market_data[sym] = df

        # Precompute indicators once on each symbol's full DataFrame for fast multi-week slicing
        pre_strat = EMACrossoverStrategy(config=ema_cfg)
        enriched_market_data: dict[str, pd.DataFrame] = {}
        for sym, df in market_data.items():
            if sym == "NIFTY":
                enriched_market_data[sym] = df
            else:
                enr = pre_strat.compute_indicators(df)
                enr["_precomputed"] = True
                enriched_market_data[sym] = enr

        enriched_by_interval[tf] = enriched_market_data

        # 1. Latest 5-day trading session
        summary_latest = backtester.run_ema_session_backtest(
            market_data_by_symbol=enriched_market_data,
            interval=tf,
            session_days=session_days,
        )
        latest_week_results[tf] = summary_latest

        # 2. Rolling 5-day weekly sessions over the last `rolling_weeks` weeks
        sample_sym = next(s for s in enriched_market_data if s != "NIFTY")
        sample_df = enriched_market_data[sample_sym]
        all_dates = sorted(pd.to_datetime(sample_df["timestamp"]).dt.date.unique())
        # Leave at least 5 trading days at the start for EMA50/RVOL20 warmup
        usable_dates = all_dates[5:]
        num_complete_weeks = min(rolling_weeks, len(usable_dates) // session_days)

        for w in range(num_complete_weeks):
            end_idx = len(usable_dates) - (w * session_days)
            start_idx = end_idx - session_days
            week_dates = usable_dates[start_idx:end_idx]
            week_start_cutoff = all_dates[max(0, all_dates.index(week_dates[0]) - 6)]
            sliced_data: dict[str, pd.DataFrame] = {}
            for sym, df in enriched_market_data.items():
                dt_col = pd.to_datetime(df["timestamp"]).dt.date
                sliced_data[sym] = df[(dt_col >= week_start_cutoff) & (dt_col <= week_dates[-1])].reset_index(drop=True)

            wk_summary = backtester.run_ema_session_backtest(
                market_data_by_symbol=sliced_data,
                interval=tf,
                session_days=session_days,
                target_session_dates=week_dates,
            )
            rolling_week_results[tf].append(wk_summary)

    # 3. Run 54-Week Recency-Weighted Adaptive Interval Selector
    selector = AdaptiveIntervalSelector(
        strategy_config=ema_cfg,
        candidate_intervals=intervals,
        charge_mode="mis",
    )
    selection_report = selector.evaluate_from_weekly_summaries(
        symbols=symbols,
        rolling_week_results=rolling_week_results,
        enriched_data_by_interval=enriched_by_interval,
    )

    # Print formatted report
    print("=" * 122)
    print(f"EMA 9/21 BIDIRECTIONAL REGIME STRATEGY — {selection_report.weeks_evaluated}-WEEK ADAPTIVE INTERVAL BACKTEST")
    print(f"Universe ({len(symbols)} Stocks): {', '.join(symbols)}")
    print(f"Active Portfolio Capital Pool: INR {portfolio_pool:,.0f} (Initial Tranche: INR 65,000 / signal)")
    print("=" * 122)

    print(f"\n[A] {selection_report.weeks_evaluated}-WEEK RECENCY-WEIGHTED ADAPTIVE INTERVAL SELECTOR (PER-STOCK BEST INTERVAL)")
    print("    Weighting: 45% Recent 4 Weeks (News/Volatility) + 30% Medium 12 Weeks + 25% Full 54 Weeks + EWMA Decay")
    print("-" * 122)
    sel_hdr = (
        f"{'Symbol':<11} {'15m Net(MIS)':>13} {'30m Net(MIS)':>13} {'1h Net(MIS)':>13} "
        f"{'Recent 4w':>11} {'Med 12w':>11} {'ATR%':>6} {'Best(MIS)':>10} {'Best(CNC)':>10}  {'Selection Rationale'}"
    )
    print(sel_hdr)
    print("-" * 122)
    for sym in symbols:
        dec = selection_report.decisions[sym]
        p15 = dec.all_profiles.get("15m")
        p30 = dec.all_profiles.get("30m")
        p1h = dec.all_profiles.get("1h")
        bp = dec.best_profile
        n15 = p15.net_pnl_mis_54w if p15 else 0.0
        n30 = p30.net_pnl_mis_54w if p30 else 0.0
        n1h = p1h.net_pnl_mis_54w if p1h else 0.0
        print(
            f"{sym:<11} {n15:>+13,.2f} {n30:>+13,.2f} {n1h:>+13,.2f} "
            f"{bp.net_pnl_4w_mis:>+11,.2f} {bp.net_pnl_12w_mis:>+11,.2f} {bp.recent_atr_pct:>5.2f}% "
            f"{dec.selected_interval:>10} {dec.selected_interval_hybrid:>10}  {dec.selection_reason}"
        )
    print("-" * 122)
    print(f"Calibrated Per-Stock Interval Map (MIS/MTF): {selection_report.symbol_interval_map}")
    print(f"Calibrated Per-Stock Interval Map (CNC/Hyb): {selection_report.symbol_interval_map_hybrid}")

    print("\n" + "=" * 122)
    print(f"[B] {selection_report.weeks_evaluated}-WEEK PORTFOLIO COMPARISON: FIXED INTERVALS vs. PER-STOCK ADAPTIVE INTERVALS")
    print("-" * 122)
    header_b = (
        f"{'Execution Mode':<22} {'Trades':>6} {'WinRate':>7} {'ProfWks':>8} "
        f"{'Gross Profit':>14} {'MIS Charges':>13} {'Net PnL (MIS)':>15} {'MIS ROC%':>9} "
        f"{'Hybrid Chgs':>13} {'Net PnL (CNC/MIS)':>18} {'Net ROC%':>9}"
    )
    print(header_b)
    print("-" * 122)

    for tf in intervals:
        weeks = rolling_week_results[tf]
        if not weeks:
            continue
        tot_trades = sum(w.total_trades for w in weeks)
        all_t = [t for w in weeks for t in w.trades]
        overall_wr = (sum(1 for t in all_t if t.realized_pnl > 0) / len(all_t) * 100.0) if all_t else 0.0
        prof_wks = sum(1 for w in weeks if w.net_pnl > 0)
        cum_gross = sum(w.net_pnl for w in weeks)
        cum_mis_chg = sum(w.total_mis_charges for w in weeks)
        cum_hyb_chg = sum(w.total_hybrid_charges for w in weeks)
        net_mis = cum_gross - cum_mis_chg
        net_hyb = cum_gross - cum_hyb_chg
        roc_mis = (net_mis / portfolio_pool) * 100.0
        roc_hyb = (net_hyb / portfolio_pool) * 100.0
        label = f"Fixed {tf} (All Stocks)"
        print(
            f"{label:<22} {tot_trades:>6} {overall_wr:>6.1f}% {prof_wks:>4}/{len(weeks):<3} "
            f"{cum_gross:>+14,.2f} {-cum_mis_chg:>13,.2f} {net_mis:>+15,.2f} {roc_mis:>+8.2f}% "
            f"{-cum_hyb_chg:>13,.2f} {net_hyb:>+18,.2f} {roc_hyb:>+8.2f}%"
        )

    # Compute Adaptive Per-Stock Selected Interval row
    adapt_wks = selection_report.weeks_evaluated
    adapt_prof_wks = 0
    adapt_wins = 0
    for w in range(adapt_wks):
        wk_net = sum(
            selection_report.decisions[s].best_profile.weekly_net_mis_series[w]
            for s in selection_report.active_symbols
        )
        if wk_net > 0:
            adapt_prof_wks += 1
    for s in selection_report.active_symbols:
        bp = selection_report.decisions[s].best_profile
        adapt_wins += int(round((bp.win_rate_54w_pct / 100.0) * bp.total_trades_54w))
    adapt_wr = (adapt_wins / selection_report.optimal_static_trades * 100.0) if selection_report.optimal_static_trades else 0.0
    adapt_roc_mis = (selection_report.optimal_static_net_mis / portfolio_pool) * 100.0
    adapt_roc_hyb = (selection_report.optimal_static_net_hybrid / portfolio_pool) * 100.0

    print("-" * 122)
    print(
        f"{'ADAPTIVE PER-STOCK':<22} {selection_report.optimal_static_trades:>6} {adapt_wr:>6.1f}% {adapt_prof_wks:>4}/{adapt_wks:<3} "
        f"{selection_report.optimal_static_gross_pnl:>+14,.2f} {-selection_report.optimal_static_mis_charges:>13,.2f} "
        f"{selection_report.optimal_static_net_mis:>+15,.2f} {adapt_roc_mis:>+8.2f}% "
        f"{-selection_report.optimal_static_hybrid_charges:>13,.2f} "
        f"{selection_report.optimal_static_net_hybrid:>+18,.2f} {adapt_roc_hyb:>+8.2f}%"
    )
    roll_roc_mis = (selection_report.rolling_adaptive_net_mis / portfolio_pool) * 100.0
    roll_roc_hyb = (selection_report.rolling_adaptive_net_hybrid / portfolio_pool) * 100.0
    print(
        f"{'WALK-FORWARD DYNAMIC':<22} {'--':>6} {'--':>7} {selection_report.rolling_adaptive_profitable_weeks:>4}/{adapt_wks:<3} "
        f"{selection_report.rolling_adaptive_gross_pnl:>+14,.2f} {'(Included)':>13} "
        f"{selection_report.rolling_adaptive_net_mis:>+15,.2f} {roll_roc_mis:>+8.2f}% "
        f"{'(Included)':>13} "
        f"{selection_report.rolling_adaptive_net_hybrid:>+18,.2f} {roll_roc_hyb:>+8.2f}%"
    )
    print("=" * 122)

    # Per-stock 54-week leaderboard using each stock's selected best interval
    print(f"\n[C] PER-STOCK {selection_report.weeks_evaluated}-WEEK PERFORMANCE ON ITS SELECTED OPTIMAL INTERVAL")
    print("-" * 122)
    print(
        f"{'Symbol':<12} {'Best TF':>7} {'Trades':>6} {'WinRate':>7} {'Avg Init Cap':>13} {'Peak Cap Used':>14} "
        f"{'Gross PnL':>13} {'MIS Chgs':>10} {'Net (MIS)':>13} {'Best CNC TF':>11} {'Net (CNC/Hyb)':>15}"
    )
    print("-" * 122)

    sorted_decisions = sorted(
        selection_report.decisions.values(),
        key=lambda d: d.best_profile.net_pnl_mis_54w,
        reverse=True,
    )
    for dec in sorted_decisions:
        s = dec.symbol
        tf_mis = dec.selected_interval
        tf_hyb = dec.selected_interval_hybrid
        t_list_mis = [t for w in rolling_week_results[tf_mis] for t in w.trades if t.symbol == s]
        t_list_hyb = [t for w in rolling_week_results[tf_hyb] for t in w.trades if t.symbol == s]
        avg_init_cap = (sum(t.initial_capital_used for t in t_list_mis) / len(t_list_mis)) if t_list_mis else 0.0
        peak_cap = max((t.max_capital_used for t in t_list_mis), default=0.0)
        bp = dec.best_profile
        hyb_net = dec.all_profiles[tf_hyb].net_pnl_hybrid_54w
        print(
            f"{s:<12} {tf_mis:>7} {bp.total_trades_54w:>6} {bp.win_rate_54w_pct:>6.1f}% "
            f"{avg_init_cap:>13,.0f} {peak_cap:>14,.0f} "
            f"{bp.gross_pnl_54w:>+13,.2f} {-bp.mis_charges_54w:>10,.2f} {bp.net_pnl_mis_54w:>+13,.2f} "
            f"{tf_hyb:>11} {hyb_net:>+15,.2f}"
        )
    print("=" * 122)

    return {
        "latest_week": latest_week_results,
        "rolling_weeks": rolling_week_results,
        "selection_report": selection_report,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="54-Week Recency-Weighted Adaptive Interval Selector & Backtester")
    parser.add_argument("--days", type=int, default=5, help="Trading days per fixed session (default: 5)")
    parser.add_argument("--weeks", type=int, default=54, help="Number of rolling 5-day sessions to evaluate (default: 54)")
    parser.add_argument("--lookback", type=int, default=435, help="Calendar days of history to fetch (default: 435)")
    parser.add_argument("--symbols", nargs="*", default=None, help="Optional custom stock list (e.g. --symbols RELIANCE HAL TRENT)")
    parser.add_argument("--intraday", action="store_true", help="Run in Intraday (MIS) mode with 15:15 EOD square-off across 5m/15m/30m")
    args = parser.parse_args()
    run_multi_interval_comparison(
        session_days=args.days,
        rolling_weeks=args.weeks,
        warmup_calendar_days=args.lookback,
        custom_symbols=args.symbols,
        intraday=args.intraday,
    )
