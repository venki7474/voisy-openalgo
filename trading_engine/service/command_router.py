from __future__ import annotations

import logging
from typing import Optional

from core.models import PositionSide, ProductType
from service.task_manager import TaskManager, VALID_INTERVALS


class CommandRouter:
    """
    Shared command parser/dispatcher used identically across:
      - Telegram Bot (`TelegramBotService`)
      - Local / Docker FastAPI Control API (`POST /command`)
      - Local Interactive Terminal REPL (`--console`)
    """

    def __init__(self, task_manager: TaskManager) -> None:
        self.task_manager = task_manager
        self.slm_router: Optional[Any] = None
        self.logger = logging.getLogger("Service.CommandRouter")

    @staticmethod
    def help_text(include_debug: bool = False) -> str:
        base = (
            "🤖 Trading Engine Commands:\n"
            "• START <SYMBOL> [INTERVAL]\n"
            "  Starts CNC EMA 9/21 monitoring (auto-takes over existing broker CNC position)\n"
            "  Example: START BHARTIARTL\n"
            "• START <SYMBOL> SWING\n"
            "  Starts High-Probability CNC Swing (Daily trend/ADX/RS + 1h pullback + 50% partial @ +1.5R + Chandelier runner)\n"
            "  Example: START BHARTIARTL SWING\n"
            "• START <SYMBOL> MIS <5m|15m|30m>\n"
            "  Starts Intraday MIS monitoring/auto-takeover with pre-broker 15:10 IST square-off\n"
            "  Example: START BHARTIARTL MIS 15m\n"
            "• TAKEOVER <SYMBOL> [CNC|MIS|SWING] [INTERVAL] [QTY AVG_PRICE [LONG|SHORT]]\n"
            "  Takes over a manual broker position (auto-reads Angel One positionbook/holdings)\n"
            "  Examples: TAKEOVER BHARTIARTL SWING | TAKEOVER BHARTIARTL MIS 15m\n"
            "• STATUS ALL — View status & PnL of all tasks\n"
            "• STATUS <SYMBOL> — View detailed status of one stock\n"
            "• ANALYZE [ALL|<SYMBOL>] — Deep strategy gate-by-gate analysis & readiness score\n"
            "• SCAN (or NEWS) — Run Pre-Market NSE/BSE Order Win & Govt Tender Scanner\n"
            "• YES [SYMBOL...] / NO — Approve (auto-starts MIS 15m) or skip shortlisted news stocks\n"
            "• WATCHLIST — View permanent Core Stocks & today's shortlisted News Stocks\n"
            "• ADD <SYMBOL> [INTERVAL] — Add to Core Watchlist & start monitoring\n"
            "• REMOVE <SYMBOL> — Remove from Core & News Watchlists & stop monitoring\n"
            "• REFRESH (or RUN) — Force an immediate live candle & indicator check right now\n"
            "• HEALTH — Check OpenAlgo / Angel One session token status\n"
            "• STOP <SYMBOL> — Graceful stop (manages open trade until exit, no new scale-ins)\n"
            "• EXIT <SYMBOL> — Immediately market-exit open position & stop task\n"
            "• HELP — Show this menu"
        )
        if include_debug:
            base += (
                "\n\n🛠️ Local Debug Commands:\n"
                "• RUN — Force one monitoring cycle immediately (ignores 09:00–16:00 gate)\n"
                "• QUIT — Stop the local console & service"
            )
        return base

    INTERVAL_ALIASES: dict[str, str] = {
        "5m": "5m",
        "5min": "5m",
        "5mins": "5m",
        "15m": "15m",
        "15min": "15m",
        "15mins": "15m",
        "30m": "30m",
        "30min": "30m",
        "30mins": "30m",
        "1h": "1h",
        "1hr": "1h",
        "1hour": "1h",
        "60m": "1h",
        "60min": "1h",
        "d": "D",
        "1d": "D",
        "day": "D",
        "daily": "D",
    }

    @staticmethod
    def _parse_task_options(
        tokens: list[str],
    ) -> tuple[Optional[ProductType], Optional[str], str, list[str]]:
        """
        Extracts optional product (`CNC`/`MIS`), interval (`5m`/`15m`/`30m`/`1h`/`D`),
        and strategy (`ema_crossover` vs `swing_momentum` when `SWING` is passed).
        """
        product: Optional[ProductType] = None
        interval: Optional[str] = None
        strategy_name = "ema_crossover"
        remaining: list[str] = []

        for tok in tokens:
            cleaned_tok = tok.strip()
            up = cleaned_tok.upper()
            low = cleaned_tok.lower()
            if up in {"SWING", "SWING_MOMENTUM"}:
                strategy_name = "swing_momentum"
                if product is None:
                    product = ProductType.CNC
            elif up in {"MIS", "INTRADAY", "INTRA"} and product is None:
                product = ProductType.MIS
            elif up in {"CNC", "DELIVERY"} and product is None:
                product = ProductType.CNC
            elif (cleaned_tok in VALID_INTERVALS or low in CommandRouter.INTERVAL_ALIASES) and interval is None:
                interval = CommandRouter.INTERVAL_ALIASES.get(low, cleaned_tok)
            else:
                remaining.append(cleaned_tok)

        return product, interval, strategy_name, remaining

    @staticmethod
    def _extract_tolerance_pct(remaining: list[str]) -> Optional[float]:
        """Extracts an optional price tolerance percentage (e.g. `1.5%` or `TOL 1.5`) from remaining tokens."""
        for i, tok in enumerate(remaining):
            cleaned = tok.strip().upper()
            if cleaned.endswith("%"):
                try:
                    val = float(cleaned[:-1].strip())
                    if val > 0:
                        return val
                except ValueError:
                    pass
            elif cleaned in {"TOL", "TOLERANCE", "DIFF"} and i + 1 < len(remaining):
                nxt = remaining[i + 1].strip().rstrip("%")
                try:
                    val = float(nxt)
                    if val > 0:
                        return val
                except ValueError:
                    pass
        return None

    def handle(
        self,
        raw_text: str,
        chat_id: Optional[str] = None,
        allow_debug_commands: bool = False,
    ) -> str:
        """Parses and executes a text command and returns the human-readable reply."""
        cleaned = (raw_text or "").strip()
        if not cleaned:
            return self.help_text(include_debug=allow_debug_commands)

        parts = cleaned.split()
        cmd = parts[0].lstrip("/").split("@")[0].upper()
        args = parts[1:]

        if cmd in {"HELP", "MENU"} or (cmd in {"START", "ENTER", "BUY"} and not args):
            return self.help_text(include_debug=allow_debug_commands)

        if cmd in {"START", "ENTER", "BUY"}:
            symbol = args[0].strip().upper()
            parsed_prod, parsed_tf, strat_name, rest = self._parse_task_options(args[1:])
            resolved_prod = parsed_prod or ProductType.CNC
            tol_pct = self._extract_tolerance_pct(rest)
            try:
                _, reply = self.task_manager.start_task(
                    symbol=symbol,
                    chat_id=str(chat_id) if chat_id else None,
                    interval=parsed_tf,
                    product=resolved_prod,
                    strategy_name=strat_name,
                    auto_takeover=True,
                    tolerance_pct=tol_pct,
                )
                is_live, _ = self.task_manager.is_market_session_active()
                if is_live:
                    try:
                        self.task_manager.run_monitoring_cycle()
                    except Exception as exc:
                        self.logger.warning("Immediate check after START %s failed: %s", symbol, exc)
                return reply
            except ValueError as exc:
                return f"⚠️ {exc}"

        if cmd in {"TAKEOVER", "SYNC"}:
            if not args:
                return "Usage: TAKEOVER <SYMBOL> [CNC|MIS|SWING] [5m|15m|30m|1h] [QTY AVG_PRICE [LONG|SHORT]]"
            symbol = args[0].strip().upper()
            parsed_prod, parsed_tf, strat_name, rest = self._parse_task_options(args[1:])
            manual_qty: Optional[int] = None
            manual_price: Optional[float] = None
            manual_side = PositionSide.LONG

            if len(rest) >= 2:
                try:
                    manual_qty = int(float(rest[0]))
                    manual_price = float(rest[1])
                except ValueError:
                    return f"⚠️ Could not parse quantity/price from `{' '.join(rest)}`. Example: TAKEOVER {symbol} MIS 15m 25 2085.50"
                if len(rest) >= 3 and rest[2].upper() in {"SHORT", "SELL"}:
                    manual_side = PositionSide.SHORT

            try:
                _, reply = self.task_manager.takeover_position(
                    symbol=symbol,
                    chat_id=str(chat_id) if chat_id else None,
                    product=parsed_prod,
                    interval=parsed_tf,
                    strategy_name=strat_name,
                    manual_qty=manual_qty,
                    manual_price=manual_price,
                    manual_side=manual_side,
                )
                return reply
            except ValueError as exc:
                return f"⚠️ {exc}"

        if cmd == "STATUS":
            if not args or args[0].strip().upper() == "ALL":
                return self.task_manager.format_status_all()
            return self.task_manager.format_status_symbol(args[0])

        if cmd in {"ANALYZE", "INSIGHTS", "GATES", "WHY"}:
            if not args or args[0].strip().upper() == "ALL":
                return self.task_manager.format_analyze_all()
            return self.task_manager.format_analyze_symbol(args[0])

        if cmd == "STOP":
            if not args:
                return "Usage: STOP <SYMBOL> (e.g. STOP BHARTIARTL)"
            if args[0].strip().upper() == "ALL":
                runnable = self.task_manager.state_store.get_runnable_tasks()
                if not runnable:
                    return "ℹ️ No active tasks to stop."
                replies = []
                for t in runnable:
                    _, rep = self.task_manager.stop_task(t.symbol)
                    replies.append(rep)
                return "\n\n".join(replies)
            _, reply = self.task_manager.stop_task(args[0])
            return reply

        if cmd in {"EXIT", "SQUAREOFF"}:
            if not args:
                return "Usage: EXIT <SYMBOL> (immediately closes open position at MARKET price)"
            if args[0].strip().upper() == "ALL":
                open_pos = self.task_manager.state_store.get_open_positions()
                if not open_pos:
                    return "ℹ️ No open positions to exit."
                replies = []
                for p in open_pos:
                    _, rep = self.task_manager.exit_task(p.symbol)
                    replies.append(rep)
                return "\n\n".join(replies)
            _, reply = self.task_manager.exit_task(args[0])
            return reply

        if cmd in {"TOKEN", "HEALTH"}:
            res = self.task_manager.check_and_alert_broker_session(force_alert=False, notify=False)
            badge = "🟢 ACTIVE" if res["valid"] else f"🔑 {res['status']}"
            action_line = (
                "Live market data feed is connected and healthy."
                if res["valid"]
                else f"Please log in at {self.task_manager.openalgo_host} with your Angel One MPIN + TOTP."
            )
            out = (
                f"🩺 BROKER SESSION HEALTH: {badge}\n"
                f"• Probe: {self.task_manager.token_probe_symbol} ({res['detail']})\n"
                f"• Status: {action_line}"
            )
            if self.slm_router is not None and hasattr(self.slm_router, "check_health"):
                _, slm_badge = self.slm_router.check_health()
                out += f"\n• SLM Assistant: {slm_badge}"
            return out

        if cmd in {"SCAN", "NEWSSCAN", "NEWS", "PREMARKET"}:
            is_demo = bool(args and args[0].strip().upper() in {"DEMO", "TEST", "SAMPLE"})
            _, briefing = self.task_manager.run_premarket_news_scan(
                notify=False,
                chat_id=str(chat_id) if chat_id else None,
                demo=is_demo,
            )
            return briefing

        if cmd in {"YES", "APPROVE", "CONFIRM"}:
            parsed_prod, parsed_tf, _, rest = self._parse_task_options(args)
            selected_syms = [s.strip().upper() for s in rest if s.strip() and s.strip().upper() != "ALL"]
            return self.task_manager.approve_premarket_news_stocks(
                symbols=selected_syms or None,
                interval=parsed_tf,
                product=parsed_prod,
                chat_id=str(chat_id) if chat_id else None,
            )

        if cmd in {"NO", "SKIP", "REJECT"}:
            return self.task_manager.reject_premarket_news_stocks()

        if cmd in {"WATCHLIST", "FOCUS"}:
            return self.task_manager.format_watchlist()

        if cmd == "ADD":
            if not args:
                return "Usage: ADD <SYMBOL> [INTERVAL] (adds to Core Watchlist & starts monitoring)"
            symbol = args[0].strip().upper()
            parsed_prod, parsed_tf, strat_name, _ = self._parse_task_options(args[1:])
            try:
                return self.task_manager.add_watchlist_stock(
                    symbol=symbol,
                    chat_id=str(chat_id) if chat_id else None,
                    interval=parsed_tf,
                    product=parsed_prod or ProductType.CNC,
                    strategy_name=strat_name,
                )
            except ValueError as exc:
                return f"⚠️ {exc}"

        if cmd in {"REMOVE", "DEL", "RM"}:
            if not args:
                return "Usage: REMOVE <SYMBOL> (removes from Core & News Watchlists & stops task)"
            return self.task_manager.remove_watchlist_stock(args[0])

        if cmd in {"RUN", "REFRESH"}:
            stats = self.task_manager.run_monitoring_cycle(force=True)
            return (
                f"⚡ Live Monitoring Cycle Complete ({stats['timestamp']})\n"
                f"• Tasks Checked: {stats['tasks_checked']}\n"
                f"• Entries: {stats['entries_executed']} | Scale-Ins: {stats['scale_ins_executed']} | "
                f"Exits: {stats['exits_executed']} | MIS Square-Offs: {stats['intraday_square_offs']} | Rejected: {stats['signals_rejected']}\n\n"
                + self.task_manager.format_status_all()
            )

        return (
            f"❓ Unknown command: `{cleaned}`\n\n"
            + self.help_text(include_debug=allow_debug_commands)
        )
