from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Optional

import numpy as np
import pandas as pd

from core.backtester import IntervalBacktestSummary


@dataclass
class StockIntervalProfile:
    """
    54-week and recency-weighted performance profile of a single stock on a specific interval.
    """

    symbol: str
    interval: str
    weeks_evaluated: int
    total_trades_54w: int
    win_rate_54w_pct: float
    gross_pnl_54w: float
    mis_charges_54w: float
    hybrid_charges_54w: float
    net_pnl_mis_54w: float
    net_pnl_hybrid_54w: float
    net_pnl_12w_mis: float
    net_pnl_12w_hybrid: float
    net_pnl_4w_mis: float
    net_pnl_4w_hybrid: float
    ewma_weekly_net_mis: float
    ewma_weekly_net_hybrid: float
    recent_atr_pct: float
    recency_score_mis: float
    recency_score_hybrid: float
    weekly_net_mis_series: list[float] = field(default_factory=list)
    weekly_net_hybrid_series: list[float] = field(default_factory=list)
    weekly_gross_series: list[float] = field(default_factory=list)
    weekly_trades_series: list[int] = field(default_factory=list)


@dataclass
class SymbolSelectionDecision:
    """
    Optimal interval decision for a single stock based on 54-week recency-weighted backtesting.
    """

    symbol: str
    selected_interval: str
    selected_interval_hybrid: str
    selection_reason: str
    best_profile: StockIntervalProfile
    all_profiles: dict[str, StockIntervalProfile]
    active_recommended: bool = True


@dataclass
class AdaptiveIntervalSelectionReport:
    """
    Complete output of the 54-week multi-interval selector across a stock universe.
    """

    symbols: list[str]
    candidate_intervals: list[str]
    weeks_evaluated: int
    charge_mode: str
    symbol_interval_map: dict[str, str]
    symbol_interval_map_hybrid: dict[str, str]
    active_symbols: list[str]
    skipped_symbols: list[str]
    decisions: dict[str, SymbolSelectionDecision]
    # Portfolio totals when every recommended stock uses its selected optimal interval
    optimal_static_gross_pnl: float = 0.0
    optimal_static_mis_charges: float = 0.0
    optimal_static_net_mis: float = 0.0
    optimal_static_hybrid_charges: float = 0.0
    optimal_static_net_hybrid: float = 0.0
    optimal_static_trades: int = 0
    # Rolling walk-forward adaptive totals (where each week selects based on trailing history)
    rolling_adaptive_gross_pnl: float = 0.0
    rolling_adaptive_net_mis: float = 0.0
    rolling_adaptive_net_hybrid: float = 0.0
    rolling_adaptive_profitable_weeks: int = 0


class AdaptiveIntervalSelector:
    """
    Evaluates a list of stocks over the last 54 weeks across candidate intervals (`15m`, `30m`, `1h`)
    and selects the optimal interval for each stock using a Recency-Weighted Decay Score
    combined with a 54-Week Structural Profitability Gate.

    How the Recency-Weighted Score Works:
      - Every week in the 54-week history contributes to the score, but recent weeks carry
        higher weight to capture news-driven volatility and current earnings/sector regimes:
          * Recent 4 Weeks (`W-1..W-4`): 2.5x weight per week
          * Medium 5..16 Weeks (`W-5..W-16`): 1.5x weight per week
          * Baseline 17..54 Weeks (`W-17..W-54`): 1.0x weight per week
      - Structural Profitability Gate:
          * If an interval has a negative full-horizon Net PnL (`net_54w < 0`), it receives a
            structural drawdown penalty (`-1.25 * abs(net_54w)`) so a brief 1-week noise spike on
            a high-churn timeframe (`15m`) never overrides a consistent 54-week winner (`1h` or `30m`),
            unless the recent regime breakout is overwhelming.
      - Auto-Filter for All-Interval Losers:
          * If a stock loses money after Angel One charges across ALL candidate intervals (`15m`, `30m`, `1h`),
            it is flagged with `active_recommended = False` (`SKIP`) to protect capital.
    """

    def __init__(
        self,
        strategy_config: dict[str, Any],
        candidate_intervals: Optional[list[str]] = None,
        recent_4w_multiplier: float = 2.5,
        medium_12w_multiplier: float = 1.5,
        baseline_54w_multiplier: float = 1.0,
        ewma_alpha: float = 0.12,
        charge_mode: str = "mis",
    ) -> None:
        self.strategy_config = dict(strategy_config)
        self.candidate_intervals = candidate_intervals or ["15m", "30m", "1h"]
        self.recent_4w_multiplier = recent_4w_multiplier
        self.medium_12w_multiplier = medium_12w_multiplier
        self.baseline_54w_multiplier = baseline_54w_multiplier
        self.ewma_alpha = ewma_alpha
        self.charge_mode = charge_mode.lower()
        self.logger = logging.getLogger("Core.AdaptiveIntervalSelector")

    @staticmethod
    def _compute_ewma(chronological_series: list[float], alpha: float = 0.12) -> float:
        """
        Computes EWMA from oldest week to newest week (`chronological_series[-1]` is most recent).
        """
        if not chronological_series:
            return 0.0
        ewma = float(chronological_series[0])
        for val in chronological_series[1:]:
            ewma = alpha * float(val) + (1.0 - alpha) * ewma
        return ewma

    def _compute_recency_score(
        self,
        newest_first_series: list[float],
    ) -> tuple[float, float, float, float]:
        """
        Given a weekly Net PnL series ordered from newest (`W-1` at index 0) to oldest (`W-54`),
        returns `(net_4w, net_12w, ewma_weekly, composite_score)`.
        """
        if not newest_first_series:
            return 0.0, 0.0, 0.0, 0.0

        n_total = len(newest_first_series)
        net_4w = float(sum(newest_first_series[: min(4, n_total)]))
        net_12w = float(sum(newest_first_series[: min(12, n_total)]))
        net_54w = float(sum(newest_first_series))

        # Tiered recency-weighted sum across all available weeks
        weighted_sum = 0.0
        total_weight = 0.0
        for idx, wk_pnl in enumerate(newest_first_series):
            if idx < 4:
                w = self.recent_4w_multiplier
            elif idx < 16:
                w = self.medium_12w_multiplier
            else:
                w = self.baseline_54w_multiplier
            weighted_sum += w * float(wk_pnl)
            total_weight += w

        # Structural drawdown penalty if cumulative Net PnL over the full window is negative
        if net_54w < 0:
            weighted_sum -= 1.25 * abs(net_54w)

        chronological = list(reversed(newest_first_series))
        ewma_weekly = self._compute_ewma(chronological, alpha=self.ewma_alpha)

        # Normalize to a weekly-equivalent composite score
        composite_score = (weighted_sum / max(1.0, total_weight)) * 0.80 + (ewma_weekly * 0.20)
        return round(net_4w, 2), round(net_12w, 2), round(ewma_weekly, 2), round(composite_score, 2)

    def evaluate_from_weekly_summaries(
        self,
        symbols: list[str],
        rolling_week_results: dict[str, list[IntervalBacktestSummary]],
        enriched_data_by_interval: Optional[dict[str, dict[str, pd.DataFrame]]] = None,
    ) -> AdaptiveIntervalSelectionReport:
        """
        Analyzes 54-week `IntervalBacktestSummary` lists (ordered newest week `W-1` to oldest `W-54`)
        for each interval in `self.candidate_intervals` and selects the best interval per stock.
        """
        intervals = [tf for tf in self.candidate_intervals if tf in rolling_week_results]
        weeks_evaluated = max((len(rolling_week_results[tf]) for tf in intervals), default=0)

        decisions: dict[str, SymbolSelectionDecision] = {}
        symbol_interval_map: dict[str, str] = {}
        symbol_interval_map_hybrid: dict[str, str] = {}
        active_symbols: list[str] = []
        skipped_symbols: list[str] = []

        opt_gross = 0.0
        opt_mis_chgs = 0.0
        opt_net_mis = 0.0
        opt_hyb_chgs = 0.0
        opt_net_hyb = 0.0
        opt_trades = 0

        for sym in symbols:
            profiles: dict[str, StockIntervalProfile] = {}

            for tf in intervals:
                wk_list = rolling_week_results[tf]
                weekly_net_mis: list[float] = []
                weekly_net_hyb: list[float] = []
                weekly_gross: list[float] = []
                weekly_trades: list[int] = []

                total_trades = 0
                wins = 0
                gross_54w = 0.0
                mis_chgs_54w = 0.0
                hyb_chgs_54w = 0.0
                net_mis_54w = 0.0
                net_hyb_54w = 0.0

                for wk_summary in wk_list:
                    sym_trades = [t for t in wk_summary.trades if t.symbol == sym]
                    wk_g = sum(t.gross_pnl for t in sym_trades)
                    wk_m_chg = sum(t.mis_charges for t in sym_trades)
                    wk_h_chg = sum(t.hybrid_charges for t in sym_trades)
                    wk_n_mis = sum(t.net_pnl_mis for t in sym_trades)
                    wk_n_hyb = sum(t.net_pnl_hybrid for t in sym_trades)

                    weekly_gross.append(round(wk_g, 2))
                    weekly_net_mis.append(round(wk_n_mis, 2))
                    weekly_net_hyb.append(round(wk_n_hyb, 2))
                    weekly_trades.append(len(sym_trades))

                    total_trades += len(sym_trades)
                    wins += sum(1 for t in sym_trades if t.gross_pnl > 0)
                    gross_54w += wk_g
                    mis_chgs_54w += wk_m_chg
                    hyb_chgs_54w += wk_h_chg
                    net_mis_54w += wk_n_mis
                    net_hyb_54w += wk_n_hyb

                win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
                net_4w_mis, net_12w_mis, ewma_mis, score_mis = self._compute_recency_score(weekly_net_mis)
                net_4w_hyb, net_12w_hyb, ewma_hyb, score_hyb = self._compute_recency_score(weekly_net_hyb)

                recent_atr_pct = 0.0
                if enriched_data_by_interval and tf in enriched_data_by_interval:
                    sym_df = enriched_data_by_interval[tf].get(sym)
                    if sym_df is not None and not sym_df.empty and "atr" in sym_df.columns:
                        tail_df = sym_df.tail(120)
                        valid_close = tail_df["close"].replace(0, np.nan).dropna()
                        if not valid_close.empty:
                            recent_atr_pct = float(((tail_df["atr"] / tail_df["close"]) * 100.0).tail(80).mean())

                profiles[tf] = StockIntervalProfile(
                    symbol=sym,
                    interval=tf,
                    weeks_evaluated=len(wk_list),
                    total_trades_54w=total_trades,
                    win_rate_54w_pct=round(win_rate, 1),
                    gross_pnl_54w=round(gross_54w, 2),
                    mis_charges_54w=round(mis_chgs_54w, 2),
                    hybrid_charges_54w=round(hyb_chgs_54w, 2),
                    net_pnl_mis_54w=round(net_mis_54w, 2),
                    net_pnl_hybrid_54w=round(net_hyb_54w, 2),
                    net_pnl_12w_mis=net_12w_mis,
                    net_pnl_12w_hybrid=net_12w_hyb,
                    net_pnl_4w_mis=net_4w_mis,
                    net_pnl_4w_hybrid=net_4w_hyb,
                    ewma_weekly_net_mis=ewma_mis,
                    ewma_weekly_net_hybrid=ewma_hyb,
                    recent_atr_pct=round(recent_atr_pct, 3),
                    recency_score_mis=score_mis,
                    recency_score_hybrid=score_hyb,
                    weekly_net_mis_series=weekly_net_mis,
                    weekly_net_hybrid_series=weekly_net_hyb,
                    weekly_gross_series=weekly_gross,
                    weekly_trades_series=weekly_trades,
                )

            best_tf_mis = max(
                intervals,
                key=lambda tf: (
                    profiles[tf].recency_score_mis,
                    profiles[tf].net_pnl_mis_54w,
                ),
            )
            best_tf_hyb = max(
                intervals,
                key=lambda tf: (
                    profiles[tf].recency_score_hybrid,
                    profiles[tf].net_pnl_hybrid_54w,
                ),
            )

            chosen_tf = best_tf_hyb if self.charge_mode == "hybrid" else best_tf_mis
            best_prof = profiles[chosen_tf]
            is_recommended = bool(best_prof.net_pnl_mis_54w > 0 or best_prof.recency_score_mis > 0)

            symbol_interval_map[sym] = best_tf_mis
            symbol_interval_map_hybrid[sym] = best_tf_hyb

            if is_recommended:
                active_symbols.append(sym)
                opt_gross += best_prof.gross_pnl_54w
                opt_mis_chgs += best_prof.mis_charges_54w
                opt_net_mis += best_prof.net_pnl_mis_54w
                opt_hyb_chgs += profiles[best_tf_hyb].hybrid_charges_54w
                opt_net_hyb += profiles[best_tf_hyb].net_pnl_hybrid_54w
                opt_trades += best_prof.total_trades_54w
            else:
                skipped_symbols.append(sym)

            if not is_recommended:
                reason = (
                    f"SKIP recommended: negative 54w net across all intervals "
                    f"(best={chosen_tf} 54w={best_prof.net_pnl_mis_54w:+,.0f}, Score={best_prof.recency_score_mis:+.1f})"
                )
            elif best_prof.net_pnl_4w_mis > 0 and best_prof.net_pnl_12w_mis > 0:
                reason = (
                    f"Strong recent & 54w momentum on {chosen_tf} "
                    f"(4w={best_prof.net_pnl_4w_mis:+,.0f}, 12w={best_prof.net_pnl_12w_mis:+,.0f}, "
                    f"54w={best_prof.net_pnl_mis_54w:+,.0f}, Score={best_prof.recency_score_mis:+.1f})"
                )
            elif best_prof.net_pnl_4w_mis > 0:
                reason = (
                    f"Recent volatility/news breakout on {chosen_tf} "
                    f"(4w={best_prof.net_pnl_4w_mis:+,.0f}, 54w={best_prof.net_pnl_mis_54w:+,.0f}, "
                    f"ATR={best_prof.recent_atr_pct:.2f}%, Score={best_prof.recency_score_mis:+.1f})"
                )
            else:
                reason = (
                    f"Structural 54w & 12w leader on {chosen_tf} "
                    f"(54w={best_prof.net_pnl_mis_54w:+,.0f}, 12w={best_prof.net_pnl_12w_mis:+,.0f}, "
                    f"Score={best_prof.recency_score_mis:+.1f})"
                )

            decisions[sym] = SymbolSelectionDecision(
                symbol=sym,
                selected_interval=best_tf_mis,
                selected_interval_hybrid=best_tf_hyb,
                selection_reason=reason,
                best_profile=best_prof,
                all_profiles=profiles,
                active_recommended=is_recommended,
            )

        # Rolling Walk-Forward Adaptive Simulation (re-evaluates interval every 4 weeks using prior trailing window)
        rolling_gross = 0.0
        rolling_net_mis = 0.0
        rolling_net_hyb = 0.0
        rolling_prof_weeks = 0

        for w in range(weeks_evaluated):
            wk_net_mis_sum = 0.0
            for sym in symbols:
                sym_profs = decisions[sym].all_profiles
                if w + 8 < weeks_evaluated:
                    trailing_scores_mis = {
                        tf: self._compute_recency_score(sym_profs[tf].weekly_net_mis_series[w + 1 :])[3]
                        for tf in intervals
                    }
                    best_trailing_tf = max(intervals, key=lambda tf: trailing_scores_mis[tf])
                    if trailing_scores_mis[best_trailing_tf] <= -50.0:
                        continue  # Auto-pause stock during persistent multi-timeframe drawdown
                    trailing_scores_hyb = {
                        tf: self._compute_recency_score(sym_profs[tf].weekly_net_hybrid_series[w + 1 :])[3]
                        for tf in intervals
                    }
                    best_trailing_tf_hyb = max(intervals, key=lambda tf: trailing_scores_hyb[tf])
                else:
                    best_trailing_tf = "1h" if "1h" in intervals else intervals[0]
                    best_trailing_tf_hyb = best_trailing_tf

                rolling_gross += sym_profs[best_trailing_tf].weekly_gross_series[w]
                wk_net_mis_sum += sym_profs[best_trailing_tf].weekly_net_mis_series[w]
                rolling_net_mis += sym_profs[best_trailing_tf].weekly_net_mis_series[w]
                rolling_net_hyb += sym_profs[best_trailing_tf_hyb].weekly_net_hybrid_series[w]

            if wk_net_mis_sum > 0:
                rolling_prof_weeks += 1

        return AdaptiveIntervalSelectionReport(
            symbols=symbols,
            candidate_intervals=intervals,
            weeks_evaluated=weeks_evaluated,
            charge_mode=self.charge_mode,
            symbol_interval_map=symbol_interval_map,
            symbol_interval_map_hybrid=symbol_interval_map_hybrid,
            active_symbols=active_symbols,
            skipped_symbols=skipped_symbols,
            decisions=decisions,
            optimal_static_gross_pnl=round(opt_gross, 2),
            optimal_static_mis_charges=round(opt_mis_chgs, 2),
            optimal_static_net_mis=round(opt_net_mis, 2),
            optimal_static_hybrid_charges=round(opt_hyb_chgs, 2),
            optimal_static_net_hybrid=round(opt_net_hyb, 2),
            optimal_static_trades=opt_trades,
            rolling_adaptive_gross_pnl=round(rolling_gross, 2),
            rolling_adaptive_net_mis=round(rolling_net_mis, 2),
            rolling_adaptive_net_hybrid=round(rolling_net_hyb, 2),
            rolling_adaptive_profitable_weeks=rolling_prof_weeks,
        )
