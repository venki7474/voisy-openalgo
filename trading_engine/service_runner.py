from __future__ import annotations

import argparse
from datetime import date, datetime
import logging
import os
import signal
import sys
import threading
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import uvicorn

from core.expiry_calculator import ExpiryCalculator
from core.state_store import StateStore
from data.feed_manager import FeedManager
from execution.openalgo_router import OpenAlgoRouter, create_openalgo_client
from main import load_yaml_config, setup_logging
from service.api import create_api_app
from service.command_router import CommandRouter
from service.slm_router import SLMCommandRouter
from service.task_manager import TaskManager
from service.telegram_bot import TelegramBotService


IST = ZoneInfo("Asia/Kolkata")


def _parse_bool_env(val: Optional[str], default: bool) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def build_production_service(
    config: dict[str, Any],
    dry_run_override: Optional[bool] = None,
) -> tuple[TaskManager, CommandRouter, Optional[TelegramBotService], float]:
    logger = logging.getLogger("Service.Runner")
    engine_cfg = config.get("engine", {}) or {}
    service_cfg = config.get("service", {}) or {}

    if dry_run_override is not None:
        dry_run = dry_run_override
    else:
        dry_run = _parse_bool_env(os.getenv("DRY_RUN"), bool(engine_cfg.get("dry_run", True)))

    db_path = os.getenv("STATE_DB_PATH") or str(engine_cfg.get("state_db_path", "state/trading_state.db"))
    state_store = StateStore(db_path=db_path)
    expiry_calc = ExpiryCalculator()

    api_key = os.getenv("OPENALGO_APIKEY", "")
    host = os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")
    try:
        client = create_openalgo_client(api_key=api_key, host=host)
        logger.info("Initialized OpenAlgo SDK client (host=%s, dry_run=%s)", host, dry_run)
    except Exception as exc:
        logger.warning("Could not initialize OpenAlgo client (%s); running with client=None", exc)
        client = None

    lookback_days = int(service_cfg.get("lookback_days", engine_cfg.get("lookback_days", 45)))
    feed_manager = FeedManager(
        client=client,
        default_interval=str(config.get("strategies", {}).get("ema_crossover", {}).get("default_interval", "1h")),
        lookback_days=lookback_days,
        cache_ttl_seconds=float(service_cfg.get("feed_cache_ttl_seconds", 10.0)),
    )
    router = OpenAlgoRouter(client=client, dry_run=dry_run)

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_raw = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    allowed_ids = [c.strip() for c in allowed_raw.split(",") if c.strip()] if allowed_raw else []
    default_chat_id = os.getenv("TELEGRAM_DEFAULT_CHAT_ID", "").strip() or (allowed_ids[0] if allowed_ids else None)

    telegram_bot: Optional[TelegramBotService] = None

    def _notify(chat_id: Optional[str], message: str) -> None:
        if telegram_bot is not None and chat_id:
            telegram_bot.send_message(chat_id, message)

    task_manager = TaskManager(
        config=config,
        state_store=state_store,
        feed_manager=feed_manager,
        router=router,
        expiry_calculator=expiry_calc,
        on_notify=_notify,
        default_chat_id=default_chat_id,
    )
    command_router = CommandRouter(task_manager)

    # Initialize Local SLM Natural Language Assistant if enabled (default Ollama qwen2.5:0.5b)
    slm_cfg = dict(service_cfg.get("slm", {}) or {})
    slm_enabled = _parse_bool_env(os.getenv("SLM_ENABLED"), bool(slm_cfg.get("enabled", True)))
    slm_router: Optional[SLMCommandRouter] = None
    if slm_enabled:
        ollama_url = os.getenv("OLLAMA_HOST") or os.getenv("OLLAMA_URL") or str(slm_cfg.get("api_url", "http://localhost:11434"))
        slm_model = os.getenv("SLM_MODEL") or str(slm_cfg.get("model", "qwen2.5:0.5b"))
        slm_router = SLMCommandRouter(
            command_router=command_router,
            ollama_url=ollama_url,
            model=slm_model,
            enabled=True,
            timeout_seconds=float(slm_cfg.get("timeout_seconds", 6.0)),
            temperature=float(slm_cfg.get("temperature", 0.1)),
        )
        logger.info("Local SLM Natural Language Assistant active (model=%s, url=%s)", slm_model, ollama_url)

    if bot_token:
        telegram_bot = TelegramBotService(
            bot_token=bot_token,
            task_manager=task_manager,
            allowed_chat_ids=allowed_ids,
            command_router=command_router,
            slm_router=slm_router,
        )
    else:
        logger.info("TELEGRAM_BOT_TOKEN not configured — Telegram bot listener disabled (FastAPI / Console active).")

    poll_interval = float(service_cfg.get("poll_interval_seconds", 30.0))
    return task_manager, command_router, telegram_bot, poll_interval


def _start_api_server_thread(
    task_manager: TaskManager,
    command_router: CommandRouter,
    host: str,
    port: int,
) -> tuple[uvicorn.Server, threading.Thread]:
    """Starts FastAPI/Uvicorn inside a daemon thread without hijacking process signal handlers."""
    app = create_api_app(task_manager=task_manager, command_router=command_router)
    uv_config = uvicorn.Config(
        app=app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    # Prevent Uvicorn from overwriting the main thread's SIGINT/SIGTERM handlers
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    thread = threading.Thread(
        target=server.run,
        name="FastAPIServerThread",
        daemon=True,
    )
    thread.start()
    return server, thread


def _run_console_repl(command_router: CommandRouter, stop_event: threading.Event) -> None:
    """Interactive local terminal REPL sharing the exact same `CommandRouter` as Telegram & FastAPI."""
    print("\n" + "=" * 68)
    print("🛠️  LOCAL DEBUG CONSOLE READY (Type HELP, START BHARTIARTL, STATUS ALL, RUN, QUIT)")
    print("=" * 68)
    while not stop_event.is_set():
        try:
            raw = input("engine> ").strip()
        except (EOFError, KeyboardInterrupt):
            stop_event.set()
            break
        if not raw:
            continue
        if raw.upper() in {"QUIT", "EXIT"}:
            print("Stopping service...")
            stop_event.set()
            break
        reply = command_router.handle(raw, chat_id="local-console", allow_debug_commands=True)
        print(f"\n{reply}\n")


def run_service(
    config_path: str = "config/settings.yaml",
    dry_run_override: Optional[bool] = None,
    enable_api: bool = True,
    api_host: Optional[str] = None,
    api_port: Optional[int] = None,
    enable_console: bool = False,
) -> int:
    load_dotenv()
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    logger = logging.getLogger("Service.Runner")

    config = load_yaml_config(config_path)
    service_cfg = config.get("service", {}) or {}
    task_manager, command_router, telegram_bot, poll_interval = build_production_service(
        config=config,
        dry_run_override=dry_run_override,
    )

    stop_event = threading.Event()
    api_server: Optional[uvicorn.Server] = None
    api_thread: Optional[threading.Thread] = None

    def _handle_signal(signum: int, _frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        logger.warning("Received %s — shutting down Trading Engine service gracefully...", sig_name)
        stop_event.set()
        if api_server is not None:
            api_server.should_exit = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # 1. Startup broker reconciliation & auto-resume of previously active tasks / unexited positions
    rec_summary = task_manager.reconcile_and_sync_tasks()
    logger.info("Startup reconciliation & task resume complete: %s", rec_summary)

    # 2. Start FastAPI Control & Swagger UI server
    if enable_api:
        resolved_host = api_host or os.getenv("API_HOST") or str(service_cfg.get("api_host", "0.0.0.0"))
        resolved_port = int(api_port or os.getenv("API_PORT") or service_cfg.get("api_port", 8787))
        api_server, api_thread = _start_api_server_thread(
            task_manager=task_manager,
            command_router=command_router,
            host=resolved_host,
            port=resolved_port,
        )
        display_host = "127.0.0.1" if resolved_host == "0.0.0.0" else resolved_host
        logger.info(
            "FastAPI Control API ONLINE -> http://%s:%d (Swagger UI: http://%s:%d/docs)",
            display_host,
            resolved_port,
            display_host,
            resolved_port,
        )

    # 3. Start Telegram command listener thread (24/7)
    bot_thread: Optional[threading.Thread] = None
    if telegram_bot is not None:
        bot_thread = threading.Thread(
            target=telegram_bot.run_forever,
            args=(stop_event,),
            name="TelegramBotThread",
            daemon=True,
        )
        bot_thread.start()

    # 4. Optional local interactive console thread
    console_thread: Optional[threading.Thread] = None
    if enable_console:
        console_thread = threading.Thread(
            target=_run_console_repl,
            args=(command_router, stop_event),
            name="ConsoleREPLThread",
            daemon=True,
        )
        console_thread.start()

    logger.info(
        "Trading Engine Service ONLINE (Market Window: %s–%s IST Mon–Fri excl. NSE holidays | Poll=%ss)",
        task_manager.active_start_str,
        task_manager.active_end_str,
        poll_interval,
    )

    last_reconciled_date: Optional[date] = None
    last_morning_token_check_date: Optional[date] = None
    last_premarket_scan_date: Optional[date] = None
    last_preopen_check_date: Optional[date] = None
    last_premarket_reset_date: Optional[date] = None
    last_intraday_catalyst_poll_mono: float = 0.0
    was_market_active: Optional[bool] = None

    while not stop_event.is_set():
        loop_start = time.monotonic()
        now_ist = datetime.now(IST)

        # 1. Pre-Market Order Win & Catalyst Scan (08:45 IST on live NSE trading days)
        if (
            task_manager.is_premarket_scan_due(now_ist)
            and last_premarket_scan_date != now_ist.date()
        ):
            try:
                winners, _ = task_manager.run_premarket_news_scan(now=now_ist, notify=True)
                if telegram_bot is not None and winners:
                    for ev in winners:
                        telegram_bot.send_catalyst_card(ev)
                last_premarket_scan_date = now_ist.date()
                logger.info(
                    "08:45 IST Pre-Market News Scan complete: %d shortlisted stocks %s",
                    len(winners),
                    [w.symbol for w in winners],
                )
            except Exception as exc:
                logger.warning("08:45 IST Pre-Market News Scan failed: %s", exc)

        # 1b. 09:09 AM IST Pre-Open Equilibrium Validation via OpenAlgo multiquotes
        if (
            task_manager.is_preopen_validation_due(now_ist)
            and last_preopen_check_date != now_ist.date()
        ):
            try:
                val_res = task_manager.validate_preopen_news_stocks(now=now_ist, notify=True)
                last_preopen_check_date = now_ist.date()
                logger.info("09:09 IST Pre-Open Validation complete: %s", val_res)
            except Exception as exc:
                logger.warning("09:09 IST Pre-Open Validation failed: %s", exc)

        # 1c. Intraday Real-Time Catalyst Polling (every 60s between 09:15 and 15:00 IST)
        if (
            task_manager.premarket_scanner_enabled
            and task_manager.expiry_calculator.is_trading_day(now_ist.date())
            and task_manager._parse_hhmm("09:15") <= now_ist.time() <= task_manager._parse_hhmm("15:00")
            and (loop_start - last_intraday_catalyst_poll_mono) >= task_manager.intraday_poll_interval_seconds
        ):
            last_intraday_catalyst_poll_mono = loop_start
            try:
                new_catalysts = task_manager.poll_intraday_catalysts(now=now_ist, notify=False)
                if telegram_bot is not None and new_catalysts:
                    for ev in new_catalysts:
                        telegram_bot.send_catalyst_card(ev)
            except Exception as exc:
                logger.debug("Intraday 60s catalyst poll warning: %s", exc)

        # 2. Morning pre-market Angel One broker session check (08:50 IST on live NSE trading days)
        if (
            task_manager.is_morning_token_check_due(now_ist)
            and last_morning_token_check_date != now_ist.date()
        ):
            try:
                tok_res = task_manager.check_and_alert_broker_session(now=now_ist, force_alert=True)
                last_morning_token_check_date = now_ist.date()
                logger.info(
                    "Morning broker session check (%s IST): valid=%s status=%s detail=%s",
                    now_ist.strftime("%H:%M:%S"),
                    tok_res["valid"],
                    tok_res["status"],
                    tok_res["detail"],
                )
            except Exception as exc:
                logger.warning("Morning broker session probe failed: %s", exc)

        # 3. Post-Market 15:35 IST Watchlist Reset (clears temporary news_stocks after 15:10/15:15 MIS square-off)
        if (
            task_manager.is_premarket_reset_due(now_ist)
            and last_premarket_reset_date != now_ist.date()
        ):
            try:
                reset_res = task_manager.reset_news_watchlist(now=now_ist, notify=False)
                last_premarket_reset_date = now_ist.date()
                logger.info("15:35 IST Pre-Market Watchlist Reset complete: %s", reset_res)
            except Exception as exc:
                logger.warning("15:35 IST Pre-Market Watchlist Reset failed: %s", exc)

        is_active, reason = task_manager.is_market_session_active(now_ist)

        if is_active != was_market_active:
            logger.info("Market scheduler state -> active=%s (%s)", is_active, reason)
            was_market_active = is_active

        if is_active:
            if last_reconciled_date != now_ist.date():
                try:
                    morning_summary = task_manager.reconcile_and_sync_tasks()
                    last_reconciled_date = now_ist.date()
                    resumed_syms = morning_summary.get("runnable_tasks", [])
                    logger.info(
                        "Morning 09:00 IST task resume (%s): %d runnable tasks %s",
                        now_ist.strftime("%Y-%m-%d"),
                        len(resumed_syms),
                        resumed_syms,
                    )
                    if telegram_bot is not None and task_manager.default_chat_id and resumed_syms:
                        telegram_bot.send_message(
                            task_manager.default_chat_id,
                            f"🌅 Market Day Started ({now_ist.strftime('%d %b %Y, %H:%M IST')})\n"
                            f"Auto-resumed {len(resumed_syms)} CNC task(s): {', '.join(resumed_syms)}\n"
                            f"Active window: {task_manager.active_start_str}–{task_manager.active_end_str} IST.",
                        )
                except Exception as exc:
                    logger.exception("Morning reconciliation error: %s", exc)

            try:
                stats = task_manager.run_monitoring_cycle(now=now_ist)
                if task_manager.broker_session_valid is False and not task_manager.state_store.get_runnable_tasks():
                    task_manager.check_and_alert_broker_session(now=now_ist)
                if stats["tasks_checked"] > 0 or stats["entries_executed"] > 0 or stats["exits_executed"] > 0:
                    logger.info(
                        "Cycle @ %s IST | checked=%d | entries=%d | scale_ins=%d | exits=%d | rejected=%d",
                        now_ist.strftime("%H:%M:%S"),
                        stats["tasks_checked"],
                        stats["entries_executed"],
                        stats["scale_ins_executed"],
                        stats["exits_executed"],
                        stats["signals_rejected"],
                    )
            except Exception as exc:
                logger.exception("Unhandled error during monitoring cycle: %s", exc)

            elapsed = time.monotonic() - loop_start
            sleep_for = max(1.0, poll_interval - elapsed)
        else:
            sleep_for = 15.0

        stop_event.wait(timeout=sleep_for)

    if api_server is not None:
        api_server.should_exit = True
    if bot_thread is not None:
        bot_thread.join(timeout=5.0)
    if api_thread is not None:
        api_thread.join(timeout=5.0)
    logger.info("Trading Engine Service stopped cleanly.")
    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Continuous Docker/Telegram + FastAPI Trading Engine Service")
    parser.add_argument(
        "--config",
        type=str,
        default=os.getenv("CONFIG_PATH", "config/settings.yaml"),
        help="Path to YAML settings file",
    )
    parser.add_argument("--live", action="store_true", help="Force live OpenAlgo order routing")
    parser.add_argument("--dry-run", action="store_true", help="Force DRY_RUN paper-trading mode")
    parser.add_argument("--host", type=str, default=None, help="FastAPI bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="FastAPI bind port (default: 8787)")
    parser.add_argument("--no-api", action="store_true", help="Disable FastAPI HTTP control server")
    parser.add_argument("--console", action="store_true", help="Enable interactive local terminal REPL")
    return parser.parse_args(argv)


if __name__ == "__main__":
    cli_args = parse_args()
    override: Optional[bool] = None
    if cli_args.live:
        override = False
    elif cli_args.dry_run:
        override = True
    sys.exit(
        run_service(
            config_path=cli_args.config,
            dry_run_override=override,
            enable_api=not cli_args.no_api,
            api_host=cli_args.host,
            api_port=cli_args.port,
            enable_console=cli_args.console,
        )
    )
