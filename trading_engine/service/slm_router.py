from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Optional

import httpx

from service.command_router import CommandRouter


SYMBOL_ALIASES: dict[str, str] = {
    "reliance": "RELIANCE",
    "ril": "RELIANCE",
    "hdfc": "HDFCBANK",
    "hdfcbank": "HDFCBANK",
    "hdfc bank": "HDFCBANK",
    "icici": "ICICIBANK",
    "icicibank": "ICICIBANK",
    "icici bank": "ICICIBANK",
    "sbi": "SBIN",
    "sbin": "SBIN",
    "state bank": "SBIN",
    "bharti": "BHARTIARTL",
    "airtel": "BHARTIARTL",
    "bharti airtel": "BHARTIARTL",
    "bhartiartl": "BHARTIARTL",
    "kotak": "KOTAKBANK",
    "kotak bank": "KOTAKBANK",
    "kotakbank": "KOTAKBANK",
    "infy": "INFY",
    "infosys": "INFY",
    "trent": "TRENT",
    "hal": "HAL",
    "hindustan aeronautics": "HAL",
    "bajaj": "BAJFINANCE",
    "bajaj finance": "BAJFINANCE",
    "bajfinance": "BAJFINANCE",
    "adani": "ADANIPORTS",
    "adani ports": "ADANIPORTS",
    "adaniports": "ADANIPORTS",
    "axis": "AXISBANK",
    "axis bank": "AXISBANK",
    "axisbank": "AXISBANK",
    "tcs": "TCS",
    "itc": "ITC",
    "lt": "LT",
    "larsen": "LT",
    "maruti": "MARUTI",
    "tatamotors": "TATAMOTORS",
    "tata motors": "TATAMOTORS",
}


STRATEGY_RAG_KNOWLEDGE = """
STRATEGY RULES & GATE THRESHOLDS (RAG KNOWLEDGE BASE):
1. SWING MOMENTUM (`START <SYMBOL> SWING`, CNC Daily + 1h):
   - Gate 1 (Daily Trend): Daily Close > Daily EMA50.
   - Gate 2 (Daily ADX): Daily ADX(14) >= 14.0 (confirms non-choppy trend).
   - Gate 3 (Relative Strength): 20-day stock return vs NIFTY >= -2.0%.
   - Gate 4 (1h EMA Alignment): 1h EMA9 > 1h EMA21 (pullback reclaim).
   - Gate 5 (1h RSI Window): 1h RSI(14) between 30 and 64 (not overbought).
   - Gate 6 (1h Volume): 1h RVOL >= 1.00x.
   - Exit Rules: Books 50% partial profit at +1.5R (min +2.2% gain) and moves Stop Loss to Breakeven (+0.35% fee buffer); trails remaining 50% runner with 2.2x ATR Chandelier Stop or 15-day time stop.
2. EMA 9/21 CROSSOVER (`START <SYMBOL>` for CNC delivery, or `START <SYMBOL> MIS <5m|15m|30m>` for Intraday):
   - Entry Gates: EMA9 crosses above EMA21, Macro Regime not in Bear Downtrend (EMA50 slope), RSI(14) <= 78, extension from EMA21 <= 2.5%, RVOL >= 1.0x (1.05x for MIS).
   - Position Management: Scales in up to 3 times on bullish pullbacks; holds through minor bearish EMA crosses if loss < 3.2% (1.4% in Bear Regime); hard max loss stop at 4.5% (1.5% in MIS); activates trailing stop after +1.8% gain (+0.75% in MIS).
   - Intraday MIS Safeguard: Entry window 09:25–14:45 IST; mandatory pre-broker auto square-off at 15:10 IST (5 minutes before Angel One 15:15 RMS penalty).
"""


SLM_SYSTEM_PROMPT = """You are an Indian stock trading engine assistant. Map user messages to exact engine commands using LIVE ENGINE CONTEXT, and output ONLY a single valid JSON object.

COMMANDS:
- START <SYMBOL> [SWING | MIS <5m|15m|30m> | CNC] [5m|15m|30m|1h] [TOL%] (enter/monitor stock; e.g. "START TRENT SWING", "START RELIANCE 15m", "START HDFCBANK MIS 5m 1.0%")
- ANALYZE <SYMBOL> or ANALYZE ALL (why a stock hasn't entered, strategy gates, strongest stocks)
- REFRESH (force live market check now)
- SCAN or SCAN DEMO (scan NSE/BSE order win & catalyst news)
- YES [SYMBOL...] or NO (approve pending news stocks for MIS 15m or skip)
- WATCHLIST or ADD <SYMBOL> or REMOVE <SYMBOL>
- STOP <SYMBOL> or STOP ALL (graceful stop)
- EXIT <SYMBOL> or EXIT ALL (immediate market square-off)
- TAKEOVER <SYMBOL> [SWING | MIS <5m|15m|30m> | CNC]
- STATUS ALL or STATUS <SYMBOL>
- HEALTH (check broker login)
- HELP

Aliases: RELIANCE, HDFCBANK (HDFC), ICICIBANK (ICICI), SBIN (SBI), BHARTIARTL (Bharti/Airtel), KOTAKBANK (Kotak), INFY (Infosys), TRENT, HAL, BAJFINANCE (Bajaj), ADANIPORTS (Adani), AXISBANK (Axis), BEL, LUPIN, LT.

JSON Schema:
{"command": "<COMMAND or null>", "commands": ["<CMD1>"], "reply": "<Short 1-2 sentence reply citing context numbers>"}
"""


class SLMCommandRouter:
    """
    RAG + MCP Local Small Language Model (SLM) conversational router for CommandRouter.

    Bridges the gap between live stock monitoring outputs (`StateStore` & `TaskManager` indicators,
    gate pass/fail diagnostics, open position risk buffers, and closed trade history) and
    natural language Telegram commands using a local Ollama instance (`qwen2.5:1.5b`).
    """

    KNOWN_COMMAND_PREFIXES = {
        "START",
        "ENTER",
        "BUY",
        "STOP",
        "EXIT",
        "SQUAREOFF",
        "STATUS",
        "ANALYZE",
        "INSIGHTS",
        "GATES",
        "WHY",
        "SCAN",
        "NEWSSCAN",
        "NEWS",
        "PREMARKET",
        "YES",
        "APPROVE",
        "CONFIRM",
        "NO",
        "SKIP",
        "REJECT",
        "WATCHLIST",
        "FOCUS",
        "ADD",
        "REMOVE",
        "DEL",
        "RM",
        "HEALTH",
        "TOKEN",
        "HELP",
        "MENU",
        "TAKEOVER",
        "SYNC",
        "RUN",
        "REFRESH",
        "QUIT",
    }

    SINGLE_WORD_COMMANDS = {
        "STATUS",
        "ANALYZE",
        "INSIGHTS",
        "GATES",
        "SCAN",
        "NEWSSCAN",
        "NEWS",
        "PREMARKET",
        "YES",
        "APPROVE",
        "CONFIRM",
        "NO",
        "SKIP",
        "REJECT",
        "WATCHLIST",
        "FOCUS",
        "HEALTH",
        "TOKEN",
        "HELP",
        "MENU",
        "RUN",
        "REFRESH",
        "QUIT",
    }

    CONVERSATIONAL_STOPWORDS = {
        "PLEASE",
        "CAN",
        "COULD",
        "WOULD",
        "YOU",
        "MY",
        "ON",
        "FOR",
        "IN",
        "TO",
        "THE",
        "A",
        "AN",
        "AND",
        "OR",
        "WITH",
        "OF",
        "IS",
        "ARE",
        "WAS",
        "WHY",
        "HOW",
        "WHAT",
        "WHICH",
        "WHEN",
        "TRADING",
        "MONITORING",
        "MONITOR",
        "TRADE",
        "TRADES",
        "POSITION",
        "POSITIONS",
        "STOCK",
        "STOCKS",
        "NOW",
        "RIGHT",
        "TODAY",
        "LOSING",
        "WINNING",
        "PROFIT",
        "LOSS",
    }

    RAG_RULE_TRIGGER_KEYWORDS = {
        "why",
        "how",
        "gate",
        "gates",
        "rule",
        "rules",
        "criteria",
        "condition",
        "when",
        "enter",
        "entry",
        "exit",
        "buy",
        "sell",
        "trigger",
        "waiting",
        "blocked",
        "strongest",
        "best",
        "ready",
        "analyze",
        "analysis",
        "adx",
        "rsi",
        "ema",
        "rvol",
        "swing",
        "chandelier",
        "target",
        "stop",
        "breakeven",
        "runner",
    }

    def __init__(
        self,
        command_router: CommandRouter,
        ollama_url: Optional[str] = None,
        model: Optional[str] = None,
        enabled: bool = True,
        timeout_seconds: float = 6.0,
        temperature: float = 0.1,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.router = command_router
        self.enabled = enabled
        url = ollama_url or os.getenv("OLLAMA_HOST") or os.getenv("OLLAMA_URL") or "http://localhost:11434"
        self.ollama_url = url.rstrip("/")
        self.model = model or os.getenv("SLM_MODEL") or "qwen2.5:1.5b"
        self.timeout = float(timeout_seconds)
        self.temperature = float(temperature)
        self.logger = logging.getLogger("Service.SLMRouter")
        self._http = http_client or httpx.Client(timeout=httpx.Timeout(self.timeout, connect=2.0))
        self.last_error: Optional[str] = None
        if hasattr(self.router, "slm_router"):
            self.router.slm_router = self

    @staticmethod
    def extract_mentioned_symbols(user_text: str, extra_symbols: Optional[list[str]] = None) -> list[str]:
        """Extracts canonical NSE stock tickers mentioned by name, alias, or ticker in `user_text`."""
        if not user_text:
            return []
        lowered = user_text.lower()
        found: list[str] = []

        # 1. Check multi-word and single-word aliases
        for alias, canonical in SYMBOL_ALIASES.items():
            pattern = r"\b" + re.escape(alias) + r"\b"
            if re.search(pattern, lowered) and canonical not in found:
                found.append(canonical)

        # 2. Check dynamic symbols from active tasks / open positions
        if extra_symbols:
            for sym in extra_symbols:
                clean_sym = sym.strip().upper()
                if clean_sym and clean_sym not in found:
                    if re.search(r"\b" + re.escape(clean_sym.lower()) + r"\b", lowered):
                        found.append(clean_sym)

        return found

    def get_mcp_context(self, user_text: str = "") -> dict[str, Any]:
        """
        Builds a structured MCP & RAG state payload combining:
          - Market & broker session state
          - Portfolio PnL & daily trade counters
          - Open positions with stop-loss/target buffers
          - Monitored stock indicator outputs & strategy gate pass/fail diagnostics
          - Recent closed positions & exit reasons
        """
        context: dict[str, Any] = {
            "market_session": "UNKNOWN",
            "market_reason": "",
            "broker_status": "ACTIVE",
            "realized_pnl_today": 0.0,
            "trades_today": 0,
            "open_positions": [],
            "monitored_tasks": [],
            "recent_closed_positions": [],
            "mentioned_symbols": [],
            "available_mcp_tools": [
                "START <SYMBOL> [SWING | MIS <5m|15m|30m> | CNC]",
                "ANALYZE [ALL | <SYMBOL>]",
                "REFRESH",
                "STATUS [ALL | <SYMBOL>]",
                "STOP [ALL | <SYMBOL>]",
                "EXIT [ALL | <SYMBOL>]",
                "TAKEOVER <SYMBOL> [SWING | MIS <interval> | CNC]",
                "HEALTH",
            ],
        }
        if not hasattr(self.router, "task_manager") or not self.router.task_manager:
            return context

        tm = self.router.task_manager
        known_syms: list[str] = []

        try:
            is_live, win_reason = tm.is_market_session_active()
            context["market_session"] = "LIVE" if is_live else "CLOSED"
            context["market_reason"] = str(win_reason)
            context["broker_status"] = str(tm.broker_session_status or "ACTIVE")
        except Exception:
            pass

        try:
            realized_pnl, trade_cnt = tm.state_store.get_daily_metrics()
            if isinstance(realized_pnl, (int, float)) and isinstance(trade_cnt, int):
                context["realized_pnl_today"] = round(float(realized_pnl), 2)
                context["trades_today"] = int(trade_cnt)
        except Exception:
            pass

        pos_by_sym: dict[str, Any] = {}
        try:
            open_pos = tm.state_store.get_open_positions()
            if isinstance(open_pos, list):
                for p in open_pos:
                    sym = str(p.symbol).upper()
                    known_syms.append(sym)
                    pos_by_sym[sym] = p
                    entry_p = float(p.entry_price)
                    curr_p = float(getattr(p, "current_price", entry_p) or entry_p)
                    upnl = float(p.unrealized_pnl)
                    pnl_pct = ((curr_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
                    meta = getattr(p, "metadata", {}) or {}
                    if not isinstance(meta, dict):
                        meta = {}
                    context["open_positions"].append(
                        {
                            "symbol": sym,
                            "side": str(p.side.value),
                            "quantity": int(p.quantity),
                            "entry_price": round(entry_p, 2),
                            "current_price": round(curr_p, 2),
                            "unrealized_pnl": round(upnl, 2),
                            "pnl_pct": round(pnl_pct, 2),
                            "stop_loss": round(float(p.stop_loss), 2) if getattr(p, "stop_loss", None) else None,
                            "trailing_stop": (
                                round(float(p.trailing_stop), 2) if getattr(p, "trailing_stop", None) else None
                            ),
                            "stage1_target": meta.get("stage1_target"),
                            "partial_booked": bool(meta.get("partial_booked", False)),
                            "scale_in_count": int(meta.get("scale_in_count", 0)),
                        }
                    )
        except Exception:
            pass

        try:
            all_tasks = tm.state_store.get_all_tasks()
            if not isinstance(all_tasks, list) or not all_tasks:
                runnable = tm.state_store.get_runnable_tasks()
                all_tasks = runnable if isinstance(runnable, list) else []

            for t in all_tasks:
                sym = str(t.symbol).upper()
                if sym not in known_syms:
                    known_syms.append(sym)
                p = pos_by_sym.get(sym)
                diag = None
                if hasattr(tm, "evaluate_task_gates"):
                    try:
                        raw_diag = tm.evaluate_task_gates(t, p)
                        if isinstance(raw_diag, dict):
                            diag = raw_diag
                    except Exception:
                        diag = None

                t_meta = getattr(t, "metadata", {}) or {}
                if not isinstance(t_meta, dict):
                    t_meta = {}

                context["monitored_tasks"].append(
                    {
                        "symbol": sym,
                        "product": str(t.product.value),
                        "strategy": str(getattr(t, "strategy_name", "ema_crossover")),
                        "interval": str(t.interval),
                        "status": str(t.status.value),
                        "last_price": float(t.last_price) if getattr(t, "last_price", None) else None,
                        "last_signal_summary": str(getattr(t, "last_signal_summary", "") or ""),
                        "indicators": t_meta,
                        "gate_diagnostics": diag,
                    }
                )
        except Exception:
            pass

        try:
            if hasattr(tm.state_store, "get_recent_closed_positions"):
                closed_list = tm.state_store.get_recent_closed_positions(limit=3)
                if isinstance(closed_list, list):
                    for c in closed_list:
                        context["recent_closed_positions"].append(
                            {
                                "symbol": str(c.symbol).upper(),
                                "side": str(c.side.value),
                                "quantity": int(c.quantity),
                                "entry_price": round(float(c.entry_price), 2),
                                "exit_price": round(float(c.exit_price or c.current_price), 2),
                                "realized_pnl": round(float(c.realized_pnl), 2),
                                "exit_reason": str(c.exit_reason or "Strategy Exit"),
                            }
                        )
        except Exception:
            pass

        context["mentioned_symbols"] = self.extract_mentioned_symbols(user_text, extra_symbols=known_syms)
        return context

    def _build_engine_context(self, user_text: str = "") -> str:
        """
        Constructs a real-time RAG snapshot of active tasks, open positions, live indicators,
        strategy gate diagnostics, and domain rules for grounding the SLM.
        """
        if not hasattr(self.router, "task_manager") or not self.router.task_manager:
            return ""

        tm = self.router.task_manager
        lines: list[str] = []
        try:
            open_pos = tm.state_store.get_open_positions()
            if open_pos:
                pos_summaries = []
                for p in open_pos:
                    base = f"{p.symbol} ({p.side.value} {p.quantity} @ ₹{p.entry_price:.1f}, uPnL ₹{p.unrealized_pnl:+.1f})"
                    extras = []
                    if getattr(p, "stop_loss", None) and isinstance(p.stop_loss, (int, float)):
                        extras.append(f"SL=₹{p.stop_loss:.1f}")
                    if getattr(p, "trailing_stop", None) and isinstance(p.trailing_stop, (int, float)):
                        extras.append(f"TrailSL=₹{p.trailing_stop:.1f}")
                    p_meta = getattr(p, "metadata", None)
                    if isinstance(p_meta, dict) and p_meta.get("stage1_target"):
                        extras.append(f"Target1=₹{p_meta['stage1_target']}")
                    if extras:
                        base += f" [{', '.join(extras)}]"
                    pos_summaries.append(base)
                lines.append(f"- Open Positions: {', '.join(pos_summaries)}")
            else:
                lines.append("- Open Positions: None (Currently 100% Cash)")

            runnable = tm.state_store.get_runnable_tasks()
            if runnable:
                task_summaries = [f"{t.symbol} ({t.product.value} {t.interval}, {t.status.value})" for t in runnable]
                lines.append(f"- Running Tasks: {', '.join(task_summaries)}")
            else:
                lines.append("- Running Tasks: None")

            is_live, win_reason = tm.is_market_session_active()
            lines.append(
                f"- Market Session: {'LIVE' if is_live else 'CLOSED'} ({win_reason}) | Broker: {tm.broker_session_status or 'ACTIVE'}"
            )
        except Exception:
            return ""

        # Enrich with RAG Telemetry (Portfolio metrics, Stock Indicators, Gate Verdict, Recent Closed Trades)
        mcp_ctx = self.get_mcp_context(user_text=user_text)
        mentioned = set(mcp_ctx.get("mentioned_symbols") or [])

        if mcp_ctx.get("trades_today", 0) > 0 or mcp_ctx.get("realized_pnl_today", 0.0) != 0.0:
            lines.append(
                f"- Today's Realized PnL: ₹{mcp_ctx['realized_pnl_today']:+,.2f} ({mcp_ctx['trades_today']} trades)"
            )

        monitored_tasks = mcp_ctx.get("monitored_tasks") or []
        if monitored_tasks:
            lines.append("\nLIVE STOCK MONITORING TELEMETRY & STRATEGY GATES (RAG):")
            for t_info in monitored_tasks:
                sym = t_info["symbol"]
                strat_tag = "SWING" if t_info["strategy"] == "swing_momentum" else f"{t_info['product']} {t_info['interval']}"
                ltp_str = f"₹{t_info['last_price']:.2f}" if isinstance(t_info.get("last_price"), (int, float)) else "N/A"
                ind = t_info.get("indicators") or {}
                diag = t_info.get("gate_diagnostics")

                ind_parts = []
                if ind.get("ema_fast") is not None:
                    ind_parts.append(
                        f"EMA9={ind.get('ema_fast')}/EMA21={ind.get('ema_slow')}/EMA50={ind.get('ema_trend')} ({ind.get('trend', '-')})"
                    )
                    ind_parts.append(f"RSI={ind.get('rsi', '-')}")
                    ind_parts.append(f"RVOL={ind.get('rvol', '-')}x")
                    if ind.get("daily_adx") is not None:
                        ind_parts.append(f"D-ADX={ind.get('daily_adx')}")
                    if ind.get("rs_vs_nifty") is not None:
                        ind_parts.append(f"RS={ind.get('rs_vs_nifty')}%")

                ind_str = f" | Indicators: {', '.join(ind_parts)}" if ind_parts else ""
                if isinstance(diag, dict) and diag.get("total_gates", 0) > 0:
                    gate_str = f" | Gates: {diag['passed_gates']}/{diag['total_gates']} ({diag['score_pct']:.0f}%) -> {diag['verdict']}"
                else:
                    gate_str = f" | Note: {t_info.get('last_signal_summary') or 'Awaiting check'}"

                lines.append(f"  * {sym} [{strat_tag}, {t_info['status']}] LTP={ltp_str}{ind_str}{gate_str}")

                # If user specifically asked about this symbol (or there are <= 3 tasks), include individual gates
                if isinstance(diag, dict) and diag.get("gates") and (sym in mentioned or len(monitored_tasks) <= 3):
                    lines.append(f"    Gates Breakdown for {sym}: {'; '.join(diag['gates'])}")

        closed_trades = mcp_ctx.get("recent_closed_positions") or []
        if closed_trades:
            closed_strs = [
                f"{c['symbol']} ({c['side']} {c['quantity']} @ ₹{c['entry_price']} -> ₹{c['exit_price']}, PnL ₹{c['realized_pnl']:+.1f}, Reason: {c['exit_reason']})"
                for c in closed_trades
            ]
            lines.append(f"- Recent Closed Trades: {' | '.join(closed_strs)}")

        try:
            if hasattr(tm, "watchlist_store") and tm.watchlist_store is not None:
                wl_state = tm.watchlist_store.load()
                if isinstance(wl_state, dict):
                    news_details = wl_state.get("news_details") or []
                    if news_details:
                        news_strs = [
                            f"{d.get('symbol')} (₹{d.get('deal_value_cr', 0)} Cr [{d.get('source', 'NSE')}]: {d.get('headline', '')})"
                            for d in news_details
                        ]
                        lines.append(f"- Approved Pre-Market News Stocks: {' | '.join(news_strs)}")
                    pending_details = wl_state.get("pending_news_details") or []
                    if pending_details:
                        pend_strs = [
                            f"{d.get('symbol')} (₹{d.get('deal_value_cr', 0)} Cr [{d.get('source', 'NSE')}]: {d.get('headline', '')})"
                            for d in pending_details
                        ]
                        lines.append(
                            f"- Pending News Stocks Awaiting Telegram YES/NO Approval (MIS 15m): {' | '.join(pend_strs)}"
                        )
        except Exception:
            pass

        # Query-triggered Strategy Rules RAG injection
        lowered_query = (user_text or "").lower()
        words = set(re.findall(r"[a-z0-9]+", lowered_query))
        if words.intersection(self.RAG_RULE_TRIGGER_KEYWORDS):
            lines.append(STRATEGY_RAG_KNOWLEDGE.strip())

        return "\n\nCURRENT LIVE ENGINE CONTEXT:\n" + "\n".join(lines)

    def check_health(self) -> tuple[bool, str]:
        """Checks if local Ollama daemon is reachable and whether the configured model is installed."""
        if not self.enabled:
            return False, "⚪ Disabled in configuration"
        try:
            resp = self._http.get(f"{self.ollama_url}/api/tags", timeout=2.5)
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("name", "") for m in data.get("models", [])]
                clean_target = self.model.split(":")[0]
                has_model = any(self.model in m or clean_target in m for m in models)
                if has_model:
                    return True, f"🟢 ONLINE ({self.model} ready @ {self.ollama_url})"
                avail = ", ".join(models) if models else "none"
                return False, f"🟡 MODEL MISSING (Available: [{avail}]. Run: docker compose exec ollama ollama pull {self.model})"
            return False, f"🔴 HTTP {resp.status_code} from {self.ollama_url}"
        except httpx.ConnectError:
            return False, f"🔴 OFFLINE (Cannot connect to {self.ollama_url})"
        except Exception as exc:
            return False, f"🔴 OFFLINE ({exc})"

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    @staticmethod
    def _clean_json_response(raw_text: str) -> str:
        """Strips markdown code fences (```json ... ```) or prefix text if present."""
        text = raw_text.strip()
        if "```" in text:
            match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
            if match:
                return match.group(1).strip()
        match = re.search(r"(\{.*\})", text, re.DOTALL)
        if match:
            return match.group(1).strip()
        return text

    def _is_fast_path_command(self, cleaned: str) -> bool:
        """
        Determines whether `cleaned` is a strict CLI/slash command (0ms fast-path)
        versus a natural language sentence that happens to start with a command word
        (e.g. 'start swing trading on trent and hal' or 'why hasn't bharti entered yet?').
        """
        if not cleaned:
            return False

        # Explicit Telegram slash commands (e.g. /STATUS ALL, /HEALTH, /ANALYZE TRENT) always use fast-path
        if cleaned.startswith("/"):
            first_tok = cleaned.split()[0].lstrip("/").split("@")[0].upper()
            return first_tok in self.KNOWN_COMMAND_PREFIXES

        # Natural language punctuation (question mark, comma, semicolon) -> route through SLM
        if any(ch in cleaned for ch in ("?", ",", ";")):
            return False

        tokens = cleaned.split()
        first_up = tokens[0].upper()
        if first_up not in self.KNOWN_COMMAND_PREFIXES:
            return False

        # Single-word command (e.g. "HEALTH", "STATUS", "HELP", "REFRESH", "ANALYZE")
        if len(tokens) == 1:
            return first_up in self.SINGLE_WORD_COMMANDS or first_up == "START"

        # "WHY ..." without slash is almost always a natural language question unless 2 tokens "WHY <SYMBOL>"
        if first_up == "WHY" and len(tokens) > 2:
            return False

        # If any subsequent token is a conversational filler word (e.g. "trading", "on", "and", "my", "please"),
        # route through the RAG + MCP SLM router instead of strict CLI parser.
        upper_rest = [t.upper().strip(".,!?") for t in tokens[1:]]
        if any(t in self.CONVERSATIONAL_STOPWORDS for t in upper_rest):
            return False

        # Strict CLI commands have at most 6 tokens (e.g. TAKEOVER SYM MIS 15m 25 2085.5 LONG)
        if len(tokens) > 7:
            return False

        return True

    @staticmethod
    def _extract_command_list(slm_result: dict[str, Any]) -> list[str]:
        """Extracts and deduplicates single or multi-tool commands from SLM JSON response."""
        raw_list: list[str] = []
        cmds_field = slm_result.get("commands")
        if isinstance(cmds_field, list):
            for item in cmds_field:
                if isinstance(item, str) and item.strip() and item.strip().lower() != "null":
                    raw_list.append(item.strip())

        cmd_single = slm_result.get("command")
        if isinstance(cmd_single, str) and cmd_single.strip() and cmd_single.strip().lower() != "null":
            if not raw_list:
                raw_list.append(cmd_single.strip())
            elif cmd_single.strip() not in raw_list:
                raw_list.insert(0, cmd_single.strip())

        # Split any semicolon-chained or newline-chained commands and deduplicate preserving order
        expanded: list[str] = []
        for raw_cmd in raw_list:
            for part in re.split(r"[;\n]+", raw_cmd):
                clean_part = part.strip().lstrip("/")
                if clean_part and clean_part.lower() != "null" and clean_part not in expanded:
                    expanded.append(clean_part)
        return expanded

    def query_slm(self, user_text: str) -> Optional[dict[str, Any]]:
        """Queries the local Ollama instance with live RAG telemetry for structured JSON intent & analysis."""
        if not self.enabled:
            return None

        system_content = SLM_SYSTEM_PROMPT + self._build_engine_context(user_text=user_text)
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_content},
                {"role": "user", "content": user_text},
            ],
            "stream": False,
            "format": "json",
            "keep_alive": "24h",
            "options": {
                "temperature": self.temperature,
                "num_ctx": 1024,
                "num_predict": 110,
            },
        }

        try:
            resp = self._http.post(f"{self.ollama_url}/api/chat", json=payload)
            if resp.status_code == 200:
                data = resp.json()
                raw_content = data.get("message", {}).get("content", "").strip()
                cleaned_content = self._clean_json_response(raw_content)
                parsed = json.loads(cleaned_content)
                if isinstance(parsed, dict):
                    self.last_error = None
                    return parsed
            else:
                self.last_error = f"HTTP {resp.status_code}: {resp.text[:120]}"
                self.logger.warning(
                    "Ollama API returned HTTP %d: %s", resp.status_code, resp.text[:200]
                )
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            self.last_error = f"Connection failed to {self.ollama_url}: {exc}"
            self.logger.debug("Ollama is unreachable at %s (%s); falling back to direct router", self.ollama_url, exc)
        except Exception as exc:
            self.last_error = f"Processing error: {exc}"
            self.logger.warning("SLM query processing error (%s); falling back to direct router", exc)

        return None

    def handle(
        self,
        raw_text: str,
        chat_id: Optional[str] = None,
        allow_debug_commands: bool = False,
    ) -> str:
        """
        Processes an incoming user message through:
          1. Fast-path exact CLI/slash command execution (0ms, bypasses SLM).
          2. RAG-grounded SLM query + MCP single/multi-tool execution loop.
          3. Standard CommandRouter fallback if SLM is disabled or unavailable.
        """
        cleaned = (raw_text or "").strip()
        if not cleaned:
            return self.router.help_text(include_debug=allow_debug_commands)

        # 1. Fast-Path: Strict CLI or slash command
        if self._is_fast_path_command(cleaned):
            return self.router.handle(
                cleaned,
                chat_id=chat_id,
                allow_debug_commands=allow_debug_commands,
            )

        # 2. Query Local SLM with live RAG context & execute MCP commands
        slm_result = self.query_slm(cleaned)
        if slm_result:
            commands = self._extract_command_list(slm_result)
            reply = str(slm_result.get("reply", "")).strip()

            if commands:
                self.logger.info("SLM MCP mapped '%s' -> %s", cleaned, commands)
                engine_outputs: list[str] = []
                for clean_cmd in commands:
                    out = self.router.handle(
                        clean_cmd,
                        chat_id=chat_id,
                        allow_debug_commands=allow_debug_commands,
                    )
                    if not out.startswith("❓ Unknown command"):
                        engine_outputs.append(out)

                if engine_outputs:
                    combined_engine = "\n\n".join(engine_outputs)
                    if reply:
                        return f"💬 *{reply}*\n\n{combined_engine}"
                    return combined_engine

            if reply:
                return reply

        # 3. Fallback: pass raw text to standard CommandRouter
        return self.router.handle(
            cleaned,
            chat_id=chat_id,
            allow_debug_commands=allow_debug_commands,
        )
