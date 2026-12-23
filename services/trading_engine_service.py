"""Bridge from OpenAlgo to an external Trading Engine control API.

The Trading Engine (a separate service, see docs/trading-engine/README.md) runs
its own market-hours scheduler, strategies and SQLite state, and places orders
back through OpenAlgo's ``/api/v1/`` with an API key. This module is the only
place OpenAlgo talks to it: the ``/trading-engine`` page calls
``blueprints/trading_engine.py``, which calls the functions here, which make a
server-side HTTP request to the engine.

Design rules:

- **An allowlist, not a proxy.** Every engine operation has its own function
  with its own path, so a browser can never make OpenAlgo request an arbitrary
  URL or engine path.
- **Settings are read when called**, from ``TRADING_ENGINE_URL``,
  ``TRADING_ENGINE_API_TOKEN`` and ``TRADING_ENGINE_TIMEOUT``, so editing
  ``.env`` and restarting is all a trader has to do.
- **Errors are written for a trader.** A refused connection, a timeout and a
  token mismatch each name the cause and the next action. The technical detail
  goes to the log only.
- **Text from the engine is shown as plain text.** The engine decorates its
  replies with emoji for Telegram; those are stripped here so the page follows
  the platform's plain-text rule.
"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

from services import trading_engine_process as proc_mgr
from utils.httpx_client import get_httpx_client, request_may_have_been_sent
from utils.logging import get_logger

logger = get_logger(__name__)

URL_ENV = "TRADING_ENGINE_URL"
TOKEN_ENV = "TRADING_ENGINE_API_TOKEN"
TIMEOUT_ENV = "TRADING_ENGINE_TIMEOUT"
TOKEN_HEADER = "X-Engine-Token"

DEFAULT_TIMEOUT_SECONDS = 20.0
#: The scanner reads NSE and BSE filings, and a forced cycle fetches candles
#: for every task, so both are allowed longer than an ordinary read.
LONG_TIMEOUT_SECONDS = 90.0

VALID_PRODUCTS = frozenset({"CNC", "MIS"})
VALID_INTERVALS = frozenset({"5m", "15m", "30m", "1h", "D"})
VALID_SIDES = frozenset({"LONG", "SHORT"})
VALID_BIASES = frozenset({"LONG", "SHORT", "BOTH"})
MAX_COMMAND_LENGTH = 500
_SYMBOL_RE = re.compile(r"^[A-Z0-9&\-]{1,40}$")
_STRATEGY_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")

# Emoji and pictographs the engine uses in Telegram-style replies, plus the
# joiners and selectors that travel with them. One trailing space goes with
# each so "<emoji> Task STARTED" reads "Task STARTED". Escapes keep the source
# itself free of the characters.
_EMOJI_RE = re.compile(
    "(?:["
    "\U0001f000-\U0001faff"
    "\u2600-\u27bf"
    "\u2b00-\u2bff"
    "\u23e9-\u23fa"
    "\u2139"
    "\u231a\u231b"
    "\ufe0f\u200d\u20e3"
    "])+ ?"
)


class TradingEngineError(Exception):
    """A failed engine call, carrying a message a trader can act on."""

    def __init__(self, message: str, *, status_code: int = 502, code: str = "engine_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _engine_url() -> str:
    url, _ = proc_mgr.get_active_connection()
    return url


def _engine_token() -> str:
    _, token = proc_mgr.get_active_connection()
    return token


def _engine_timeout() -> float:
    raw = os.getenv(TIMEOUT_ENV, "").strip().strip("'\"")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def get_settings() -> dict[str, Any]:
    """What the page needs to know about the configured Trading Engine connection."""
    url, token = proc_mgr.get_active_connection()
    runtime = proc_mgr.get_runtime_config()
    return {
        "configured": bool(url),
        "url": url,
        "token_configured": bool(token),
        "timeout_seconds": _engine_timeout(),
        "connection_mode": runtime["connection_mode"],
        "engine_dir": runtime["engine_dir"],
        "engine_dir_valid": runtime["engine_dir_valid"],
    }


# ---------------------------------------------------------------------------
# Text clean-up
# ---------------------------------------------------------------------------


def clean_text(value: str) -> str:
    """Strip emoji and the engine's own wording for its dry-run mode."""
    text = _EMOJI_RE.sub("", value)
    return text.replace("DRY_RUN (Paper)", "DRY_RUN (no orders sent)")


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# Validation helpers (shared with the blueprint)
# ---------------------------------------------------------------------------


def normalize_symbol(symbol: Any) -> str:
    sym = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise TradingEngineError(
            "Enter a valid NSE symbol, for example RELIANCE or BHARTIARTL.",
            status_code=400,
            code="invalid_input",
        )
    return sym


def _choice(value: Any, allowed: frozenset[str], label: str, *, upper: bool = True) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    text = text.upper() if upper else text
    if text not in allowed:
        raise TradingEngineError(
            f"{label} must be one of: {', '.join(sorted(allowed))}.",
            status_code=400,
            code="invalid_input",
        )
    return text


def _strategy_name(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    if not _STRATEGY_RE.match(text):
        raise TradingEngineError(
            "Choose a valid strategy name (lowercase letters, digits, and underscores).",
            status_code=400,
            code="invalid_input",
        )
    return text


def _interval(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if text.upper() == "D":
        text = "D"
    if text not in VALID_INTERVALS:
        raise TradingEngineError(
            f"Interval must be one of: {', '.join(sorted(VALID_INTERVALS))}.",
            status_code=400,
            code="invalid_input",
        )
    return text


def _positive_number(value: Any, label: str, *, integer: bool) -> float | int | None:
    if value is None or value == "":
        return None
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError):
        number = 0
    if number <= 0:
        raise TradingEngineError(
            f"{label} must be a positive number.", status_code=400, code="invalid_input"
        )
    return number


def _drop_none(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if v is not None}


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _engine_detail(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return clean_text(detail) if isinstance(detail, str) else None


def _request(
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float | None = None,
    changes_positions: bool = False,
) -> Any:
    """Call the engine and return its JSON body, or raise TradingEngineError.

    Args:
        method: HTTP method.
        path: Engine path, always a constant or built from a validated symbol.
        json: Request body.
        params: Query parameters.
        timeout: Seconds to wait; defaults to ``TRADING_ENGINE_TIMEOUT``.
        changes_positions: True when the call can place or close an order, so a
            reply lost after sending is reported as possibly carried out.
    """
    base = _engine_url()
    if not base:
        raise TradingEngineError(
            "The Trading Engine is not connected yet. Set TRADING_ENGINE_URL in your .env file and restart OpenAlgo.",
            status_code=503,
            code="not_configured",
        )

    headers = {"Accept": "application/json"}
    token = _engine_token()
    if token:
        headers[TOKEN_HEADER] = token

    url = f"{base}{path}"
    wait = timeout if timeout is not None else _engine_timeout()
    try:
        response = get_httpx_client().request(
            method,
            url,
            json=json,
            params=params,
            headers=headers,
            timeout=httpx.Timeout(wait, connect=min(5.0, wait)),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        logger.warning("Trading Engine unreachable at %s: %s", base, exc)
        raise TradingEngineError(
            "The Trading Engine is not reachable. Check that its service is running and that "
            "TRADING_ENGINE_URL points to it.",
            status_code=503,
            code="unreachable",
        ) from exc
    except httpx.TransportError as exc:
        logger.warning("Trading Engine call %s %s failed: %s", method, path, exc)
        if changes_positions and request_may_have_been_sent(exc):
            raise TradingEngineError(
                "The Trading Engine did not answer in time, so the action may still have been carried out. "
                "Refresh the task list and the order book before trying again.",
                status_code=504,
                code="unanswered",
            ) from exc
        raise TradingEngineError(
            "The Trading Engine took too long to answer. Try again in a moment.",
            status_code=504,
            code="timeout",
        ) from exc

    if response.status_code == 401:
        logger.warning("Trading Engine refused OpenAlgo's token for %s %s", method, path)
        raise TradingEngineError(
            "The Trading Engine refused OpenAlgo's token. Make TRADING_ENGINE_API_TOKEN in OpenAlgo's .env "
            "match ENGINE_API_TOKEN in the engine's .env, then restart both.",
            status_code=502,
            code="token_mismatch",
        )
    if response.status_code in (400, 404):
        raise TradingEngineError(
            _engine_detail(response) or "The Trading Engine could not carry out that request.",
            status_code=400,
            code="rejected",
        )
    if response.status_code == 422:
        raise TradingEngineError(
            "The Trading Engine did not accept those values. Check the symbol, product and interval.",
            status_code=400,
            code="rejected",
        )
    if response.status_code >= 400:
        logger.error(
            "Trading Engine returned HTTP %s for %s %s: %s",
            response.status_code,
            method,
            path,
            response.text[:500],
        )
        raise TradingEngineError(
            "The Trading Engine ran into a problem with that request. Check the engine's logs.",
            status_code=502,
            code="engine_error",
        )

    try:
        body = response.json()
    except ValueError as exc:
        logger.error("Trading Engine sent a non-JSON reply for %s %s", method, path)
        raise TradingEngineError(
            "The Trading Engine sent a reply OpenAlgo could not read. Check that TRADING_ENGINE_URL points to "
            "the engine's control API.",
            status_code=502,
            code="engine_error",
        ) from exc
    return _clean(body)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def get_overview() -> dict[str, Any]:
    """Health and today's metrics in one round trip for the page header."""
    health = _request("GET", "/health")
    metrics = _request("GET", "/metrics")
    return {"health": health, "metrics": metrics}


def get_status() -> Any:
    return _request("GET", "/status")


def get_positions(limit: Any = 50) -> Any:
    try:
        lim = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        lim = 50
    return _request("GET", "/positions", params={"limit": lim})


def get_analysis() -> Any:
    return _request("GET", "/analyze")


def get_watchlist() -> Any:
    return _request("GET", "/watchlist")


def get_pending_catalysts() -> Any:
    return _request("GET", "/scanner/pending")


def get_engine_config() -> Any:
    return _request("GET", "/config")


# ---------------------------------------------------------------------------
# Task actions
# ---------------------------------------------------------------------------


def start_task(symbol: Any, payload: dict[str, Any]) -> Any:
    sym = normalize_symbol(symbol)
    body = _drop_none(
        {
            "strategy": _strategy_name(payload.get("strategy")),
            "product": _choice(payload.get("product"), VALID_PRODUCTS, "Product"),
            "interval": _interval(payload.get("interval")),
            "auto_takeover": bool(payload.get("auto_takeover", True)),
            "tolerance_pct": _positive_number(
                payload.get("tolerance_pct"), "Tolerance", integer=False
            ),
            "chat_id": "openalgo",
        }
    )
    return _request("POST", f"/tasks/{sym}/start", json=body, changes_positions=True)


def takeover_task(symbol: Any, payload: dict[str, Any]) -> Any:
    sym = normalize_symbol(symbol)
    quantity = _positive_number(payload.get("quantity"), "Quantity", integer=True)
    average_price = _positive_number(payload.get("average_price"), "Average price", integer=False)
    if (quantity is None) != (average_price is None):
        raise TradingEngineError(
            "Enter both quantity and average price, or leave both empty to read the position from your broker.",
            status_code=400,
            code="invalid_input",
        )
    body = _drop_none(
        {
            "strategy": _strategy_name(payload.get("strategy")),
            "product": _choice(payload.get("product"), VALID_PRODUCTS, "Product"),
            "interval": _interval(payload.get("interval")),
            "quantity": quantity,
            "average_price": average_price,
            "side": _choice(payload.get("side"), VALID_SIDES, "Side"),
            "chat_id": "openalgo",
        }
    )
    return _request("POST", f"/tasks/{sym}/takeover", json=body, changes_positions=True)


def stop_task(symbol: Any) -> Any:
    sym = normalize_symbol(symbol)
    return _request("POST", f"/tasks/{sym}/stop")


def exit_task(symbol: Any) -> Any:
    sym = normalize_symbol(symbol)
    return _request("POST", f"/tasks/{sym}/exit", changes_positions=True)


def cleanup_tasks() -> Any:
    return _request("POST", "/tasks/cleanup")


# ---------------------------------------------------------------------------
# Engine controls
# ---------------------------------------------------------------------------


def run_cycle() -> Any:
    return _request(
        "POST",
        "/cycle",
        params={"force": "true"},
        timeout=max(LONG_TIMEOUT_SECONDS, _engine_timeout()),
        changes_positions=True,
    )


def reconcile() -> Any:
    return _request("POST", "/reconcile", timeout=max(LONG_TIMEOUT_SECONDS, _engine_timeout()))


def check_broker_session() -> Any:
    return _request("POST", "/health/check-token")


def run_command(text: Any) -> Any:
    command = str(text or "").strip()
    if not command:
        raise TradingEngineError(
            "Type a command first, for example STATUS ALL.", status_code=400, code="invalid_input"
        )
    if len(command) > MAX_COMMAND_LENGTH:
        raise TradingEngineError(
            f"Commands are limited to {MAX_COMMAND_LENGTH} characters.",
            status_code=400,
            code="invalid_input",
        )
    return _request(
        "POST",
        "/command",
        json={"text": command, "chat_id": "openalgo"},
        timeout=max(LONG_TIMEOUT_SECONDS, _engine_timeout()),
        changes_positions=True,
    )


# ---------------------------------------------------------------------------
# Scanner and watchlist
# ---------------------------------------------------------------------------


def run_scanner(payload: dict[str, Any]) -> Any:
    params = {
        "notify": "true" if payload.get("notify") else "false",
        "demo": "true" if payload.get("demo") else "false",
    }
    return _request(
        "POST",
        "/scanner/run",
        params=params,
        timeout=max(LONG_TIMEOUT_SECONDS, _engine_timeout()),
    )


def approve_pending(payload: dict[str, Any]) -> Any:
    raw_symbols = payload.get("symbols")
    symbols = None
    if isinstance(raw_symbols, list) and raw_symbols:
        symbols = [normalize_symbol(s) for s in raw_symbols]
    body = _drop_none(
        {
            "symbols": symbols,
            "product": _choice(payload.get("product"), VALID_PRODUCTS, "Product"),
            "interval": _interval(payload.get("interval")),
            "chat_id": "openalgo",
        }
    )
    return _request("POST", "/scanner/approve", json=body, changes_positions=True)


def reject_pending() -> Any:
    return _request("POST", "/scanner/reject")


def approve_catalyst(symbol: Any, payload: dict[str, Any]) -> Any:
    sym = normalize_symbol(symbol)
    body = _drop_none(
        {
            "bias": _choice(payload.get("bias"), VALID_BIASES, "Bias") or "LONG",
            "category": (str(payload["category"])[:60] if payload.get("category") else None),
            "chat_id": "openalgo",
        }
    )
    return _request("POST", f"/scanner/catalysts/{sym}/approve", json=body, changes_positions=True)


def ignore_catalyst(symbol: Any) -> Any:
    sym = normalize_symbol(symbol)
    return _request("POST", f"/scanner/catalysts/{sym}/ignore")


def add_watchlist(payload: dict[str, Any]) -> Any:
    body = _drop_none(
        {
            "symbol": normalize_symbol(payload.get("symbol")),
            "strategy": _strategy_name(payload.get("strategy")),
            "product": _choice(payload.get("product"), VALID_PRODUCTS, "Product"),
            "interval": _interval(payload.get("interval")),
            "chat_id": "openalgo",
        }
    )
    return _request("POST", "/watchlist", json=body, changes_positions=True)


def remove_watchlist(symbol: Any) -> Any:
    sym = normalize_symbol(symbol)
    return _request("DELETE", f"/watchlist/{sym}")
