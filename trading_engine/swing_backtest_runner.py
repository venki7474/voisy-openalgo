from __future__ import annotations

import argparse
from datetime import date, timedelta
import os
from typing import Optional

from dotenv import load_dotenv
import pandas as pd

from core.swing_backtester import PortfolioSwingBacktester, SwingBacktestSummary
from data.feed_manager import FeedManager
from execution.openalgo_router import OpenAlgoRouter, create_openalgo_client
from main import load_yaml_config


def run_swing_backtest(
    weeks: int = 54,
    daily_lookback_days: int = 540,
    hourly_lookback_days: int = 440,
    custom_symbols: Optional[list[str]] = None,
) -> Optional[SwingBacktestSummary]:
    load_dotenv()
    config = load_yaml_config(os.getenv("CONFIG_PATH", "config/settings.yaml"))
    swing_cfg = dict(config.get("strategies", {}).get("swing_momentum", {}) or {})
    if custom_symbols:
        swing_cfg["symbols"] = [str(s).strip().upper() for s in custom_symbols if str(s).strip()]

    symbols: list[str] = [str(s).upper() for s in swing_cfg.get("symbols", [])]
    exchange: str = str(swing_cfg.get("exchange", "NSE")).upper()

    client = create_openalgo_client()
    probe_sym = symbols[0] if symbols else "RELIANCE"
    is_valid, status_code, detail = OpenAlgoRouter(client=client, dry_run=True).check_broker_session(
        probe_symbol=probe_sym,
        probe_exchange=exchange,
    )
    if not is_valid and status_code == "TOKEN_EXPIRED":
        oa_host = os.getenv("OPENALGO_HOST", "https://algo.voisy.in")
        print(
            f"\n[!] OpenAlgo Angel One broker session is expired (TOKEN_EXPIRED: {detail}).\n"
            f"    Please log in at {oa_host} with your Angel One MPIN + TOTP, then re-run this script.\n"
        )
        return None

    feed = FeedManager(client=client, lookback_days=hourly_lookback_days)

    end_dt = date.today()
    d_start_str = (end_dt - timedelta(days=daily_lookback_days)).strftime("%Y-%m-%d")
    h_start_str = (end_dt - timedelta(days=hourly_lookback_days)).strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    daily_data: dict[str, pd.DataFrame] = {}
    hourly_data: dict[str, pd.DataFrame] = {}

    nifty_d = feed.fetch_ohlcv("NIFTY", "NSE_INDEX", "D", d_start_str, end_str, force_refresh=True)
    if not nifty_d.empty:
        daily_data["NIFTY"] = nifty_d

    for sym in symbols:
        df_d = feed.fetch_ohlcv(sym, exchange, "D", d_start_str, end_str, force_refresh=True)
        df_h = feed.fetch_ohlcv(sym, exchange, "1h", h_start_str, end_str, force_refresh=True)
        if not df_d.empty and not df_h.empty:
            daily_data[sym] = df_d
            hourly_data[sym] = df_h

    if not hourly_data:
        print(
            "\n[!] Could not fetch live OHLCV history from OpenAlgo "
            "(ensure OpenAlgo is online and Angel One broker session is logged in).\n"
        )
        return None

    backtester = PortfolioSwingBacktester(
        strategy_config=swing_cfg,
        portfolio_capital=float(swing_cfg.get("portfolio_capital", 150000.0)),
        max_concurrent_positions=int(swing_cfg.get("max_concurrent_positions", 3)),
        evaluation_weeks=weeks,
    )
    summary = backtester.run(daily_data_by_symbol=daily_data, hourly_data_by_symbol=hourly_data)

    print("=" * 116)
    print(f"SWING MOMENTUM (BALANCED 5-15D D+1H CNC) — {weeks}-WEEK PORTFOLIO-CONSTRAINED BACKTEST")
    print(f"Window: {summary.window_start} .. {summary.window_end} | Pool: INR {summary.portfolio_capital:,.0f} | Max Slots: {summary.max_concurrent_positions}")
    print(f"Universe ({len(hourly_data)} Stocks): {', '.join(hourly_data.keys())}")
    print("=" * 116)

    print("\n[A] PORTFOLIO SUMMARY (AFTER ALL ANGEL ONE CNC DELIVERY STT, BROKERAGE, GST & DP CHARGES)")
    print("-" * 116)
    print(
        f"  Total Completed Trades : {summary.total_trades} (Wins={summary.winning_trades}, Losses={summary.losing_trades}, WinRate={summary.win_rate_pct:.1f}%)\n"
        f"  Profit Factor          : {summary.profit_factor:.2f} | Avg Holding Days: {summary.avg_holding_days:.1f}d\n"
        f"  Stage-1 Partial Books  : {summary.partial_bookings_count} | Strength Pyramids: {summary.pyramids_count} | Time Stops: {summary.time_stops_count}\n"
        f"  NIFTY Bear Cash Bars   : {summary.cash_protection_bars_skipped} bars safely skipped\n"
        f"  Gross Profit           : INR {summary.gross_pnl:+,.2f}\n"
        f"  Angel One CNC Charges  : INR {-summary.total_cnc_charges:,.2f}\n"
        f"  NET PROFIT (After Tax) : INR {summary.net_pnl_cnc:+,.2f} ({summary.net_roc_pct:+.2f}% Net ROC on INR {summary.portfolio_capital:,.0f} pool)\n"
        f"  Max Portfolio Drawdown : INR {summary.max_drawdown:,.2f} (-{summary.max_drawdown_pct:.2f}%)"
    )

    print("\n[B] PER-STOCK 54-WEEK SWING LEADERBOARD (CNC DELIVERY)")
    print("-" * 116)
    print(f"{'Symbol':<12} {'Trades':>6} {'WinRate':>8} {'Avg Cap':>11} {'AvgHold':>8} {'Gross PnL':>13} {'CNC Chgs':>11} {'Net PnL (CNC)':>15}")
    print("-" * 116)
    for sym, st in sorted(summary.per_symbol_stats.items(), key=lambda kv: kv[1]["net_pnl_cnc"], reverse=True):
        print(
            f"{sym:<12} {st['trades']:>6} {st['win_rate_pct']:>7.1f}% {st['avg_capital']:>11,.0f} "
            f"{st['avg_hold_days']:>7.1f}d {st['gross_pnl']:>+13,.2f} {-st['cnc_charges']:>11,.2f} {st['net_pnl_cnc']:>+15,.2f}"
        )

    print("\n[C] HEAD-TO-HEAD BENCHMARK vs. PREVIOUS 54-WEEK EMA 9/21 CNC RESULTS")
    print("-" * 116)
    print(f"{'Strategy Engine':<38} {'Trades':>7} {'WinRate':>8} {'Gross PnL':>14} {'CNC Chgs':>13} {'Net PnL (CNC)':>15} {'Net ROC%':>9}")
    print("-" * 116)
    print(f"{'Fixed 1h EMA 9/21 (Prior 54w Ref)':<38} {434:>7} {'51.4%':>8} {'+125,752.58':>14} {'-71,043.51':>13} {'+54,709.07':>15} {'+36.47%':>9}")
    print(f"{'Adaptive EMA 9/21 (Prior 54w Ref)':<38} {557:>7} {'55.5%':>8} {'+175,072.58':>14} {'-84,405.03':>13} {'+91,123.55':>15} {'+60.75%':>9}")
    print(
        f"{'Swing Momentum (1% Risk, 3-Slot)':<38} {summary.total_trades:>7} {summary.win_rate_pct:>7.1f}% "
        f"{summary.gross_pnl:>+14,.2f} {-summary.total_cnc_charges:>13,.2f} {summary.net_pnl_cnc:>+15,.2f} {summary.net_roc_pct:>+8.2f}%"
    )
    print("=" * 116)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="54-Week Portfolio-Constrained Swing Momentum CNC Backtester")
    parser.add_argument("--weeks", type=int, default=54, help="Weeks of history to evaluate (default: 54)")
    parser.add_argument("--symbols", nargs="*", default=None, help="Optional stock list override")
    args = parser.parse_args()
    run_swing_backtest(weeks=args.weeks, custom_symbols=args.symbols)
