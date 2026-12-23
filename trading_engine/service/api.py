from __future__ import annotations

from datetime import datetime
import os
import secrets
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from core.models import PositionSide, PositionState, ProductType, TaskStatus, TradingTask
from service.command_router import CommandRouter
from service.task_manager import VALID_INTERVALS, VALID_INTRADAY_INTERVALS, TaskManager
from strategies.registry import get_strategy_catalog


IST = ZoneInfo("Asia/Kolkata")

# Header OpenAlgo (or any other trusted controller) sends when `ENGINE_API_TOKEN` is configured.
ENGINE_TOKEN_HEADER = "X-Engine-Token"

# Leading status glyphs used by `TaskManager.evaluate_task_gates()` -> machine-readable gate state.
_GATE_STATE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("\u2705", "pass"),
    ("\u274c", "fail"),
    ("\u23f3", "wait"),
    ("\u26a0", "warn"),
)


class CommandRequest(BaseModel):
    text: str = Field(
        ...,
        min_length=1,
        examples=["START BHARTIARTL", "START BHARTIARTL SWING", "START BHARTIARTL MIS 15m", "STATUS ALL"],
    )
    chat_id: Optional[str] = Field(default="local-api", description="Optional caller/chat identifier")


class StartTaskRequest(BaseModel):
    strategy: str = Field(default="ema_crossover", description="ema_crossover or swing_momentum")
    product: ProductType = Field(default=ProductType.CNC, description="CNC (delivery) or MIS (intraday)")
    interval: Optional[str] = Field(
        default=None,
        description="Required for MIS (5m, 15m, 30m). Optional for CNC/SWING.",
        examples=["1h", "15m"],
    )
    auto_takeover: bool = Field(
        default=True,
        description="Automatically detect & take over an existing broker position/holding if found",
    )
    tolerance_pct: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Optional post-crossover catch-up entry price tolerance (%)",
    )
    chat_id: Optional[str] = Field(default="local-api")


class TakeoverRequest(BaseModel):
    strategy: str = Field(default="ema_crossover", description="ema_crossover or swing_momentum")
    product: Optional[ProductType] = Field(
        default=None,
        description="CNC or MIS. Leave null to auto-detect from broker positionbook/holdings.",
    )
    interval: Optional[str] = Field(
        default=None,
        description="Required when taking over an Intraday MIS position (5m, 15m, or 30m).",
        examples=["15m"],
    )
    quantity: Optional[int] = Field(default=None, gt=0, description="Optional manual override quantity")
    average_price: Optional[float] = Field(default=None, gt=0.0, description="Optional manual override avg entry price")
    side: PositionSide = Field(default=PositionSide.LONG, description="LONG or SHORT (for manual override)")
    chat_id: Optional[str] = Field(default="local-api")


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=40)
    strategy: str = Field(default="ema_crossover", description="ema_crossover or swing_momentum")
    product: ProductType = Field(default=ProductType.CNC)
    interval: Optional[str] = Field(default=None)
    chat_id: Optional[str] = Field(default="local-api")


class ScannerApproveRequest(BaseModel):
    symbols: Optional[list[str]] = Field(
        default=None,
        description="Subset of pending symbols to approve. Null approves every pending stock.",
    )
    product: Optional[ProductType] = Field(default=None)
    interval: Optional[str] = Field(default=None)
    chat_id: Optional[str] = Field(default="local-api")


class CatalystApproveRequest(BaseModel):
    bias: str = Field(default="LONG", description="LONG, SHORT or BOTH")
    category: Optional[str] = Field(default=None)
    chat_id: Optional[str] = Field(default="local-api")


def _structure_gate(text: str) -> dict[str, str]:
    """Splits an emoji-prefixed gate line into `{state, label}` for structured UIs."""
    raw = (text or "").strip()
    for prefix, state in _GATE_STATE_PREFIXES:
        if raw.startswith(prefix):
            label = raw[len(prefix):].lstrip("\ufe0f").strip()
            return {"state": state, "label": label}
    return {"state": "info", "label": raw}


def _position_payload(pos: PositionState) -> dict[str, Any]:
    payload = pos.model_dump(mode="json")
    payload["unrealized_pnl"] = round(pos.unrealized_pnl, 2)
    return payload


def _resolve_api_token(explicit: Optional[str]) -> str:
    if explicit is not None:
        return explicit.strip()
    return os.getenv("ENGINE_API_TOKEN", "").strip()


def create_api_app(
    task_manager: TaskManager,
    command_router: Optional[CommandRouter] = None,
    api_token: Optional[str] = None,
) -> FastAPI:
    """
    Creates the FastAPI Control & Debugging API wrapping `TaskManager` and `CommandRouter`.
    Interactive Swagger UI is automatically available at `/docs`.

    When `api_token` (or the `ENGINE_API_TOKEN` env var) is set, every endpoint except
    `GET /health` requires the `X-Engine-Token` header. This is how OpenAlgo's
    Trading Engine page authenticates its server-side calls.
    """
    router = command_router or CommandRouter(task_manager)
    token = _resolve_api_token(api_token)

    def require_token(
        x_engine_token: Optional[str] = Header(default=None, alias=ENGINE_TOKEN_HEADER),
    ) -> None:
        if not token:
            return
        if not x_engine_token or not secrets.compare_digest(x_engine_token.strip(), token):
            raise HTTPException(status_code=401, detail="Missing or invalid engine API token")

    app = FastAPI(
        title="Trading Engine Control API",
        description=(
            "Local debugging & production control interface for the OpenAlgo CNC/Intraday Trading Engine. "
            "Supports auto-takeover of manual broker CNC & MIS positions and pre-broker 15:10 IST MIS auto square-off."
        ),
        version="1.2.0",
    )
    secured = APIRouter(dependencies=[Depends(require_token)])

    @app.get("/health", tags=["System"])
    def health() -> dict[str, Any]:
        now_ist = datetime.now(IST)
        is_live, window_reason = task_manager.is_market_session_active(now_ist)
        runnable = task_manager.state_store.get_runnable_tasks()
        open_pos = task_manager.state_store.get_open_positions()
        return {
            "status": "ok",
            "timestamp_ist": now_ist.isoformat(),
            "mode": "DRY_RUN" if task_manager.router.dry_run else "LIVE",
            "market_active": is_live,
            "market_window": window_reason,
            "intraday_square_off_ist": task_manager.intraday_square_off_str,
            "broker_session_valid": task_manager.broker_session_valid,
            "broker_session_status": task_manager.broker_session_status,
            "broker_session_detail": task_manager.broker_session_detail,
            "last_token_check_ist": (
                task_manager.last_token_check_at.astimezone(IST).isoformat()
                if task_manager.last_token_check_at
                else None
            ),
            "runnable_tasks": [t.symbol for t in runnable],
            "open_positions_count": len(open_pos),
            "auth_required": bool(token),
        }

    @secured.post("/health/check-token", tags=["System"])
    def check_token() -> dict[str, Any]:
        """Probes OpenAlgo's underlying Angel One session immediately and triggers Telegram alert if expired."""
        return task_manager.check_and_alert_broker_session(force_alert=True)

    @secured.post("/reconcile", tags=["System"])
    def reconcile() -> dict[str, Any]:
        """Reconciles local positions with the OpenAlgo positionbook & holdings and resumes runnable tasks."""
        return task_manager.reconcile_and_sync_tasks()

    @secured.get("/config", tags=["System"])
    def get_config() -> dict[str, Any]:
        """Returns the non-secret engine configuration (session windows, risk caps, strategies, intervals)."""
        risk = task_manager.risk_manager.config
        return {
            "mode": "DRY_RUN" if task_manager.router.dry_run else "LIVE",
            "exchange": task_manager.exchange,
            "strategies": get_strategy_catalog(task_manager.config),
            "valid_intervals": sorted(VALID_INTERVALS),
            "valid_intraday_intervals": sorted(VALID_INTRADAY_INTERVALS),
            "default_cnc_interval": task_manager.default_cnc_interval,
            "cnc_interval_map": dict(sorted(task_manager.cnc_interval_map.items())),
            "session": {
                "active_start": task_manager.active_start_str,
                "active_end": task_manager.active_end_str,
                "order_start": task_manager.order_start_str,
                "order_end": task_manager.order_end_str,
                "intraday_entry_start": task_manager.intraday_entry_start_str,
                "intraday_entry_cutoff": task_manager.intraday_entry_cutoff_str,
                "intraday_square_off": task_manager.intraday_square_off_str,
                "token_check_time": task_manager.token_check_time_str,
            },
            "risk": risk.model_dump(mode="json"),
            "premarket_scanner": {
                "enabled": task_manager.premarket_scanner_enabled,
                "scan_time": task_manager.premarket_scan_time_str,
                "reset_time": task_manager.premarket_reset_time_str,
                "min_order_value_cr": task_manager.premarket_min_order_cr,
                "max_shortlisted": task_manager.premarket_max_shortlisted,
                "require_approval": task_manager.premarket_require_approval,
                "approved_product": task_manager.premarket_approved_product.value,
                "approved_interval": task_manager.premarket_approved_interval,
                "max_gap_up_pct": task_manager.news_max_gap_up_pct,
            },
        }

    @secured.get("/metrics", tags=["Status"])
    def metrics() -> dict[str, Any]:
        """Today's realized PnL & trade count, live unrealized PnL, and task counts against risk caps."""
        now_ist = datetime.now(IST)
        realized, trades = task_manager.state_store.get_daily_metrics()
        open_positions = task_manager.state_store.get_open_positions()
        tasks = task_manager.state_store.get_all_tasks()
        counts = {s.value: 0 for s in TaskStatus}
        for t in tasks:
            counts[t.status.value] = counts.get(t.status.value, 0) + 1
        risk = task_manager.risk_manager.config
        return {
            "timestamp_ist": now_ist.isoformat(),
            "realized_pnl_today": round(realized, 2),
            "trades_today": trades,
            "unrealized_pnl": round(sum(p.unrealized_pnl for p in open_positions), 2),
            "open_positions": len(open_positions),
            "task_counts": counts,
            "total_tasks": len(tasks),
            "limits": {
                "max_daily_loss": risk.max_daily_loss,
                "max_trades_per_day": risk.max_trades_per_day,
                "max_concurrent_positions": risk.max_concurrent_positions,
                "max_loss_per_trade": risk.max_loss_per_trade,
            },
        }

    @secured.post("/command", tags=["Commands"])
    def execute_command(req: CommandRequest) -> dict[str, Any]:
        """Executes any Telegram-format command (`START`, `TAKEOVER`, `STATUS ALL`, `STATUS <SYM>`, `STOP`, `EXIT`, `RUN`)."""
        reply = router.handle(req.text, chat_id=req.chat_id, allow_debug_commands=True)
        return {
            "command": req.text.strip(),
            "reply": reply,
        }

    @secured.post("/tasks/{symbol}/start", tags=["Tasks"])
    def start_task(symbol: str, body: Optional[StartTaskRequest] = None) -> dict[str, Any]:
        """Starts CNC EMA, CNC Swing Momentum (`strategy=swing_momentum`), or Intraday MIS monitoring."""
        req = body or StartTaskRequest()
        try:
            task, message = task_manager.start_task(
                symbol=symbol,
                chat_id=req.chat_id,
                interval=req.interval,
                product=req.product,
                strategy_name=req.strategy,
                auto_takeover=req.auto_takeover,
                tolerance_pct=req.tolerance_pct,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "message": message,
            "task": task.model_dump(mode="json"),
        }

    @secured.post("/tasks/{symbol}/takeover", tags=["Tasks"])
    def takeover_task(symbol: str, body: Optional[TakeoverRequest] = None) -> dict[str, Any]:
        """Takes over a manual broker CNC or MIS position (auto-detected from OpenAlgo or explicit qty/price)."""
        req = body or TakeoverRequest()
        try:
            task, message = task_manager.takeover_position(
                symbol=symbol,
                chat_id=req.chat_id,
                product=req.product,
                interval=req.interval,
                strategy_name=req.strategy,
                manual_qty=req.quantity,
                manual_price=req.average_price,
                manual_side=req.side,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "message": message,
            "task": task.model_dump(mode="json") if task else None,
        }

    @secured.post("/tasks/{symbol}/stop", tags=["Tasks"])
    def stop_task(symbol: str) -> dict[str, Any]:
        """Gracefully stops monitoring `symbol` (finishes managing open position without scale-ins, then stops)."""
        task, message = task_manager.stop_task(symbol)
        return {
            "message": message,
            "task": task.model_dump(mode="json") if task else None,
        }

    @secured.post("/tasks/{symbol}/exit", tags=["Tasks"])
    def exit_task(symbol: str) -> dict[str, Any]:
        """Immediately closes any open position for `symbol` at MARKET price (`position_size=0`) and stops the task."""
        task, message = task_manager.exit_task(symbol)
        return {
            "message": message,
            "task": task.model_dump(mode="json") if task else None,
        }

    @secured.post("/tasks/cleanup", tags=["Tasks"])
    def cleanup_tasks() -> dict[str, Any]:
        """Deletes every STOPPED task from the engine's task list (open positions are never touched)."""
        deleted = task_manager.state_store.delete_stopped_tasks()
        return {
            "deleted": deleted,
            "message": f"Removed {deleted} stopped task(s).",
        }

    @secured.get("/status", tags=["Status"])
    def status_all() -> dict[str, Any]:
        """Returns structured JSON + formatted text status for ALL tasks and open positions (`STATUS ALL`)."""
        now_ist = datetime.now(IST)
        task_manager.sync_open_positions_into_tasks()
        is_live, window_reason = task_manager.is_market_session_active(now_ist)
        tasks = [t.model_dump(mode="json") for t in task_manager.state_store.get_all_tasks()]
        open_positions = [_position_payload(p) for p in task_manager.state_store.get_open_positions()]
        return {
            "timestamp_ist": now_ist.isoformat(),
            "mode": "DRY_RUN" if task_manager.router.dry_run else "LIVE",
            "market_active": is_live,
            "market_window": window_reason,
            "intraday_square_off_ist": task_manager.intraday_square_off_str,
            "tasks": tasks,
            "open_positions": open_positions,
            "text": task_manager.format_status_all(now_ist),
        }

    @secured.get("/status/{symbol}", tags=["Status"])
    def status_symbol(symbol: str) -> dict[str, Any]:
        """Returns structured JSON + formatted text status for a specific `symbol` (`STATUS <SYMBOL>`)."""
        sym = symbol.strip().upper()
        now_ist = datetime.now(IST)
        task_manager.sync_open_positions_into_tasks()
        task = task_manager.state_store.get_task(sym)
        open_positions = [
            _position_payload(p)
            for p in task_manager.state_store.get_open_positions_by_symbol(sym)
        ]
        return {
            "symbol": sym,
            "timestamp_ist": now_ist.isoformat(),
            "calibrated_cnc_interval": task_manager.resolve_cnc_interval(sym),
            "task": task.model_dump(mode="json") if task else None,
            "open_positions": open_positions,
            "text": task_manager.format_status_symbol(sym, now_ist),
        }

    @secured.get("/positions", tags=["Status"])
    def positions(
        limit: int = Query(default=50, ge=1, le=500, description="Number of closed positions to return"),
    ) -> dict[str, Any]:
        """Open positions (with live unrealized PnL) and the most recently closed positions."""
        return {
            "open": [_position_payload(p) for p in task_manager.state_store.get_open_positions()],
            "closed": [
                _position_payload(p) for p in task_manager.state_store.get_recent_closed_positions(limit=limit)
            ],
        }

    def _analyze_task(task: TradingTask) -> dict[str, Any]:
        open_list = task_manager.state_store.get_open_positions_by_symbol(task.symbol)
        result = task_manager.evaluate_task_gates(task, open_list[0] if open_list else None)
        result["gate_items"] = [_structure_gate(g) for g in result.get("gates", [])]
        return result

    @secured.get("/analyze", tags=["Status"])
    def analyze_all() -> dict[str, Any]:
        """Gate-by-gate strategy readiness for every monitored task (structured `ANALYZE ALL`)."""
        task_manager.sync_open_positions_into_tasks()
        items = [_analyze_task(t) for t in task_manager.state_store.get_all_tasks()]
        return {
            "timestamp_ist": datetime.now(IST).isoformat(),
            "items": items,
        }

    @secured.get("/analyze/{symbol}", tags=["Status"])
    def analyze_symbol(symbol: str) -> dict[str, Any]:
        """Gate-by-gate strategy readiness for one monitored `symbol` (structured `ANALYZE <SYMBOL>`)."""
        sym = symbol.strip().upper()
        task_manager.sync_open_positions_into_tasks()
        task = task_manager.state_store.get_task(sym)
        if task is None:
            raise HTTPException(status_code=404, detail=f"{sym} is not currently monitored")
        return _analyze_task(task)

    @secured.post("/cycle", tags=["Debug"])
    def trigger_cycle(
        force: bool = Query(
            default=True,
            description="When true, runs a monitoring cycle immediately even outside 09:00–16:00 IST or on weekends/holidays.",
        ),
    ) -> dict[str, Any]:
        """Manually triggers one monitoring & execution cycle across all active tasks (ideal for local debugging)."""
        stats = task_manager.run_monitoring_cycle(force=force)
        return {
            "cycle_stats": stats,
            "status_text": task_manager.format_status_all(),
        }

    @secured.get("/mcp/context", tags=["MCP & RAG"])
    def mcp_context(
        q: str = Query(default="", description="Optional user query to scope symbol & rule retrieval"),
    ) -> dict[str, Any]:
        """Returns the live RAG telemetry & strategy gate diagnostics exposed to the SLM / MCP client."""
        if router.slm_router is not None and hasattr(router.slm_router, "get_mcp_context"):
            return router.slm_router.get_mcp_context(user_text=q)
        from service.slm_router import SLMCommandRouter

        temp_slm = SLMCommandRouter(command_router=router, enabled=False)
        return temp_slm.get_mcp_context(user_text=q)

    @secured.post("/mcp/chat", tags=["MCP & RAG"])
    def mcp_chat(req: CommandRequest) -> dict[str, Any]:
        """Routes a natural language message or command through the RAG + MCP SLM router."""
        active_handler = router.slm_router if router.slm_router is not None else router
        reply = active_handler.handle(req.text, chat_id=req.chat_id, allow_debug_commands=True)
        return {
            "query": req.text.strip(),
            "reply": reply,
        }

    @secured.post("/scanner/run", tags=["Pre-Market Scanner"])
    def run_scanner(
        notify: bool = Query(default=False, description="Broadcast pre-market briefing to Telegram"),
        auto_start: Optional[bool] = Query(default=None, description="Auto-start tasks for shortlisted news stocks"),
        demo: bool = Query(default=False, description="Generate two sample catalysts instead of scanning NSE/BSE"),
    ) -> dict[str, Any]:
        """Triggers the Pre-Market NSE/BSE Order Win & Tender Scanner on demand."""
        winners, briefing = task_manager.run_premarket_news_scan(
            notify=notify,
            auto_start=auto_start,
            demo=demo,
        )
        return {
            "count": len(winners),
            "winners": [w.to_dict() for w in winners],
            "briefing": briefing,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.get("/scanner/pending", tags=["Pre-Market Scanner"])
    def scanner_pending() -> dict[str, Any]:
        """Catalyst stocks shortlisted by the scanner and still awaiting approval."""
        state = task_manager.watchlist_store.load()
        return {
            "pending_symbols": state.get("pending_news_stocks") or [],
            "pending_details": state.get("pending_news_details") or [],
            "last_scan_winners": [w.to_dict() for w in task_manager.last_scan_winners],
            "approved_product": task_manager.premarket_approved_product.value,
            "approved_interval": task_manager.premarket_approved_interval,
        }

    @secured.post("/scanner/approve", tags=["Pre-Market Scanner"])
    def scanner_approve(body: Optional[ScannerApproveRequest] = None) -> dict[str, Any]:
        """Approves pending catalyst stocks (all, or `symbols`) and starts their intraday monitoring (`YES`)."""
        req = body or ScannerApproveRequest()
        symbols = [s.strip().upper() for s in (req.symbols or []) if s and s.strip()] or None
        message = task_manager.approve_premarket_news_stocks(
            symbols=symbols,
            interval=req.interval,
            product=req.product,
            chat_id=req.chat_id,
        )
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.post("/scanner/reject", tags=["Pre-Market Scanner"])
    def scanner_reject() -> dict[str, Any]:
        """Discards every pending catalyst stock (`NO`). The core watchlist is unchanged."""
        message = task_manager.reject_premarket_news_stocks()
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.post("/scanner/catalysts/{symbol}/approve", tags=["Pre-Market Scanner"])
    def catalyst_approve(symbol: str, body: Optional[CatalystApproveRequest] = None) -> dict[str, Any]:
        """Approves a single catalyst stock with a LONG/SHORT bias and starts its intraday monitoring."""
        req = body or CatalystApproveRequest()
        message = task_manager.approve_catalyst_callback(
            symbol=symbol,
            bias=req.bias,
            category=req.category,
            chat_id=req.chat_id,
        )
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.post("/scanner/catalysts/{symbol}/ignore", tags=["Pre-Market Scanner"])
    def catalyst_ignore(symbol: str) -> dict[str, Any]:
        """Ignores a single catalyst stock."""
        message = task_manager.ignore_catalyst_callback(symbol)
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.get("/watchlist", tags=["Pre-Market Scanner"])
    def get_watchlist() -> dict[str, Any]:
        """Returns the current `core_stocks` and `news_stocks` watchlist state."""
        return {
            "watchlist": task_manager.watchlist_store.load(),
            "active_symbols": task_manager.watchlist_store.get_active_watchlist(),
            "text": task_manager.format_watchlist(),
        }

    @secured.post("/watchlist", tags=["Pre-Market Scanner"])
    def add_watchlist(body: WatchlistAddRequest) -> dict[str, Any]:
        """Adds `symbol` to the core watchlist and starts monitoring it (`ADD <SYMBOL>`)."""
        try:
            message = task_manager.add_watchlist_stock(
                symbol=body.symbol,
                chat_id=body.chat_id,
                interval=body.interval,
                product=body.product,
                strategy_name=body.strategy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    @secured.delete("/watchlist/{symbol}", tags=["Pre-Market Scanner"])
    def remove_watchlist(symbol: str) -> dict[str, Any]:
        """Removes `symbol` from the core & news watchlists and stops its task (`REMOVE <SYMBOL>`)."""
        message = task_manager.remove_watchlist_stock(symbol)
        return {
            "message": message,
            "watchlist": task_manager.watchlist_store.load(),
        }

    app.include_router(secured)
    return app
