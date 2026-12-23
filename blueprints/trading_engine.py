"""Trading Engine page API.

Serves the ``/trading-engine`` React page. Every route needs a signed-in
session (and, for writes, a CSRF token through the app-wide CSRFProtect) and
delegates to ``services/trading_engine_service.py``, which owns the call to the
external Trading Engine and turns each failure into a message a trader can act
on. The React page itself is served by ``blueprints/react_app.py``.

Responses are ``{"status": "success", "data": ...}`` or
``{"status": "error", "code": ..., "message": ...}``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import Blueprint, jsonify, request, session

from limiter import limiter
from services import trading_engine_process as proc_mgr
from services import trading_engine_service as engine
from utils.logging import get_logger
from utils.session import check_session_validity

logger = get_logger(__name__)

trading_engine_bp = Blueprint("trading_engine_bp", __name__, url_prefix="/trading-engine/api")

READ_LIMIT = "120/minute"
WRITE_LIMIT = "30/minute"


def _body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _respond(call: Callable[[], Any]):
    try:
        return jsonify({"status": "success", "data": call()})
    except (engine.TradingEngineError, proc_mgr.ProcessManagerError) as exc:
        return (
            jsonify({"status": "error", "code": exc.code, "message": exc.message}),
            exc.status_code,
        )
    except Exception:
        logger.exception("Trading Engine page request failed")
        return (
            jsonify(
                {
                    "status": "error",
                    "code": "internal_error",
                    "message": "OpenAlgo could not complete that request. Check log/errors.jsonl for details.",
                }
            ),
            500,
        )


def _session_api_key() -> str | None:
    """Resolve the signed-in trader's OpenAlgo API key for managed TradingEngine launches."""
    user = session.get("user")
    if not user:
        return None
    try:
        from database.auth_db import get_api_key_for_tradingview

        return get_api_key_for_tradingview(user) or None
    except Exception:
        logger.debug("Could not resolve OpenAlgo session API key for Trading Engine launch")
        return None


# ---------------------------------------------------------------------------
# Settings and reads
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/settings", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def settings():
    return jsonify({"status": "success", "data": engine.get_settings()})


@trading_engine_bp.route("/overview", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def overview():
    return _respond(engine.get_overview)


@trading_engine_bp.route("/status", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def status():
    return _respond(engine.get_status)


@trading_engine_bp.route("/positions", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def positions():
    limit = request.args.get("limit", 50)
    return _respond(lambda: engine.get_positions(limit))


@trading_engine_bp.route("/analyze", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def analyze():
    return _respond(engine.get_analysis)


@trading_engine_bp.route("/watchlist", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def watchlist():
    return _respond(engine.get_watchlist)


@trading_engine_bp.route("/scanner/pending", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def scanner_pending():
    return _respond(engine.get_pending_catalysts)


@trading_engine_bp.route("/config", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def engine_config():
    return _respond(engine.get_engine_config)


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/tasks/<symbol>/start", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def start_task(symbol: str):
    payload = _body()
    return _respond(lambda: engine.start_task(symbol, payload))


@trading_engine_bp.route("/tasks/<symbol>/takeover", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def takeover_task(symbol: str):
    payload = _body()
    return _respond(lambda: engine.takeover_task(symbol, payload))


@trading_engine_bp.route("/tasks/<symbol>/stop", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def stop_task(symbol: str):
    return _respond(lambda: engine.stop_task(symbol))


@trading_engine_bp.route("/tasks/<symbol>/exit", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def exit_task(symbol: str):
    return _respond(lambda: engine.exit_task(symbol))


@trading_engine_bp.route("/tasks/cleanup", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def cleanup_tasks():
    return _respond(engine.cleanup_tasks)


# ---------------------------------------------------------------------------
# Engine controls
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/cycle", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def run_cycle():
    return _respond(engine.run_cycle)


@trading_engine_bp.route("/reconcile", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def reconcile():
    return _respond(engine.reconcile)


@trading_engine_bp.route("/check-session", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def check_session():
    return _respond(engine.check_broker_session)


@trading_engine_bp.route("/command", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def command():
    payload = _body()
    return _respond(lambda: engine.run_command(payload.get("text")))


# ---------------------------------------------------------------------------
# Scanner and watchlist
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/scanner/run", methods=["POST"])
@check_session_validity
@limiter.limit("10/minute")
def scanner_run():
    payload = _body()
    return _respond(lambda: engine.run_scanner(payload))


@trading_engine_bp.route("/scanner/approve", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def scanner_approve():
    payload = _body()
    return _respond(lambda: engine.approve_pending(payload))


@trading_engine_bp.route("/scanner/reject", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def scanner_reject():
    return _respond(engine.reject_pending)


@trading_engine_bp.route("/scanner/catalysts/<symbol>/approve", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def catalyst_approve(symbol: str):
    payload = _body()
    return _respond(lambda: engine.approve_catalyst(symbol, payload))


@trading_engine_bp.route("/scanner/catalysts/<symbol>/ignore", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def catalyst_ignore(symbol: str):
    return _respond(lambda: engine.ignore_catalyst(symbol))


@trading_engine_bp.route("/watchlist", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def watchlist_add():
    payload = _body()
    return _respond(lambda: engine.add_watchlist(payload))


@trading_engine_bp.route("/watchlist/<symbol>", methods=["DELETE"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def watchlist_remove(symbol: str):
    return _respond(lambda: engine.remove_watchlist(symbol))


# ---------------------------------------------------------------------------
# Managed process lifecycle, logs, and local configuration
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/config/runtime", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def runtime_config_get():
    return _respond(proc_mgr.get_runtime_config)


@trading_engine_bp.route("/config/runtime", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def runtime_config_save():
    payload = _body()
    return _respond(lambda: proc_mgr.update_runtime_config(payload))


@trading_engine_bp.route("/config/yaml", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def yaml_config_get():
    return _respond(proc_mgr.get_engine_settings_yaml)


@trading_engine_bp.route("/config/yaml", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def yaml_config_save():
    payload = _body()
    raw_yaml = payload.get("raw_yaml")
    patch = payload.get("patch")
    return _respond(
        lambda: proc_mgr.save_engine_settings_yaml(
            raw_yaml=raw_yaml if isinstance(raw_yaml, str) else None,
            patch=patch if isinstance(patch, dict) else None,
        )
    )


@trading_engine_bp.route("/processes", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def processes_list():
    return _respond(lambda: {"processes": proc_mgr.list_processes()})


@trading_engine_bp.route("/processes/<process_id>/start", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def process_start(process_id: str):
    payload = _body()
    api_key = _session_api_key()
    return _respond(lambda: proc_mgr.start_process(process_id, payload, session_api_key=api_key))


@trading_engine_bp.route("/processes/<process_id>/stop", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def process_stop(process_id: str):
    return _respond(lambda: proc_mgr.stop_process(process_id))


@trading_engine_bp.route("/processes/<process_id>/restart", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def process_restart(process_id: str):
    payload = _body()
    api_key = _session_api_key()
    return _respond(lambda: proc_mgr.restart_process(process_id, payload, session_api_key=api_key))


@trading_engine_bp.route("/processes/<process_id>/logs", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def process_logs(process_id: str):
    try:
        lines = int(request.args.get("lines", 300))
    except (TypeError, ValueError):
        lines = 300
    return _respond(lambda: proc_mgr.get_process_logs(process_id, lines=lines))


@trading_engine_bp.route("/processes/<process_id>/logs/clear", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def process_logs_clear(process_id: str):
    return _respond(lambda: proc_mgr.clear_process_logs(process_id))


# ---------------------------------------------------------------------------
# Strategy library management (add, edit, validate, delete custom strategies)
# ---------------------------------------------------------------------------


@trading_engine_bp.route("/strategies", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def strategies_list():
    return _respond(lambda: {"strategies": proc_mgr.list_strategies()})


@trading_engine_bp.route("/strategies/templates", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def strategies_templates():
    return _respond(lambda: {"templates": proc_mgr.get_strategy_templates()})


@trading_engine_bp.route("/strategies/validate", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def strategies_validate():
    payload = _body()
    return _respond(
        lambda: proc_mgr.validate_strategy_source(
            str(payload.get("code") or ""),
            default_key=str(payload.get("name") or ""),
        )
    )


@trading_engine_bp.route("/strategies", methods=["POST"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def strategies_create():
    payload = _body()
    return _respond(lambda: proc_mgr.create_strategy(payload))


@trading_engine_bp.route("/strategies/<filename>", methods=["GET"])
@check_session_validity
@limiter.limit(READ_LIMIT)
def strategies_get(filename: str):
    return _respond(lambda: proc_mgr.get_strategy_source(filename))


@trading_engine_bp.route("/strategies/<filename>", methods=["PUT"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def strategies_update(filename: str):
    payload = _body()
    return _respond(lambda: proc_mgr.update_strategy(filename, payload))


@trading_engine_bp.route("/strategies/<filename>", methods=["DELETE"])
@check_session_validity
@limiter.limit(WRITE_LIMIT)
def strategies_delete(filename: str):
    return _respond(lambda: proc_mgr.delete_strategy(filename))
