from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Optional
import uuid

from core.models import (
    ExecutionResult,
    InstrumentType,
    OptionOffset,
    OrderIntent,
    PositionSide,
    ProductType,
)


def create_openalgo_client(
    api_key: Optional[str] = None,
    host: Optional[str] = None,
) -> Any:
    """
    Initializes the official OpenAlgo SDK client using verified Section 3.1 pattern.
    """
    from openalgo import api

    resolved_key = api_key if api_key is not None else os.getenv("OPENALGO_APIKEY", "")
    resolved_host = (host if host is not None else os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")).rstrip("/")
    return api(
        api_key=resolved_key,
        host=resolved_host,
    )


class OpenAlgoRouter:
    """
    Unified order execution wrapper around the OpenAlgo Python SDK (`openalgo`).
    Supports:
      - Equity Smart Order routing via `client.placesmartorder`
      - Index & Stock Options order routing via `client.optionsorder`
      - Exponential backoff retries on transient network/broker errors
      - Full `DRY_RUN` paper-trading mode
      - Broker position book retrieval for startup state reconciliation
    """

    def __init__(
        self,
        client: Optional[Any] = None,
        dry_run: bool = True,
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
    ) -> None:
        self.client = client
        self.dry_run = dry_run
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.logger = logging.getLogger("Execution.OpenAlgoRouter")

    def execute_intent(self, intent: OrderIntent) -> ExecutionResult:
        """
        Routes an approved `OrderIntent` to either `placesmartorder` (EQUITY)
        or `optionsorder` (OPTION), or simulates execution when `dry_run=True`.
        """
        if self.dry_run:
            return self._simulate_execution(intent)

        if self.client is None:
            return ExecutionResult(
                success=False,
                intent_id=intent.intent_id,
                strategy_name=intent.strategy_name,
                symbol=intent.symbol,
                action=intent.action,
                quantity=intent.quantity,
                executed_price=intent.reference_price,
                status="REJECTED",
                error_message="OpenAlgo client is not initialized and DRY_RUN is False",
            )

        if intent.instrument_type == InstrumentType.OPTION:
            return self._route_options_order(intent)
        return self._route_equity_smart_order(intent)

    def _route_equity_smart_order(self, intent: OrderIntent) -> ExecutionResult:
        """
        Executes an equity order using `client.placesmartorder` (Section 3.3).
        """
        def _call() -> Any:
            return self.client.placesmartorder(
                strategy=intent.strategy_name,
                symbol=intent.symbol,
                action=intent.action.value,
                exchange=intent.exchange,
                price_type=intent.price_type.value,
                product=intent.product.value,
                quantity=int(intent.quantity),
                position_size=int(intent.position_size),
            )

        return self._execute_with_retry(_call, intent)

    def _route_options_order(self, intent: OrderIntent) -> ExecutionResult:
        """
        Executes an index or stock option order using `client.optionsorder` (Section 3.4).
        """
        underlying = (intent.underlying or intent.symbol).upper()
        offset_val = intent.offset.value if intent.offset else OptionOffset.ATM.value
        if intent.option_type is None or not intent.expiry_date:
            return ExecutionResult(
                success=False,
                intent_id=intent.intent_id,
                strategy_name=intent.strategy_name,
                symbol=intent.symbol,
                action=intent.action,
                quantity=intent.quantity,
                executed_price=intent.reference_price,
                status="INVALID_INTENT",
                error_message="Missing option_type or expiry_date for OPTION order intent",
            )

        def _call() -> Any:
            return self.client.optionsorder(
                strategy=intent.strategy_name,
                underlying=underlying,
                exchange=intent.exchange,
                expiry_date=intent.expiry_date.upper(),
                offset=offset_val,
                option_type=intent.option_type.value,
                action=intent.action.value,
                quantity=int(intent.quantity),
                pricetype=intent.price_type.value,
                product=intent.product.value,
            )

        return self._execute_with_retry(_call, intent)

    def _execute_with_retry(
        self,
        api_callable: Callable[[], Any],
        intent: OrderIntent,
    ) -> ExecutionResult:
        last_exc: Optional[Exception] = None
        last_resp: dict[str, Any] = {}

        for attempt in range(1, self.max_retries + 1):
            try:
                raw = api_callable()
                resp_dict = raw if isinstance(raw, dict) else {"raw": str(raw)}
                last_resp = resp_dict

                status_str = str(resp_dict.get("status", "")).strip().lower()
                if status_str == "success":
                    order_id = str(resp_dict.get("orderid", resp_dict.get("order_id", uuid.uuid4().hex[:10])))
                    exec_price = float(resp_dict.get("price", resp_dict.get("average_price", intent.reference_price)) or intent.reference_price)
                    self.logger.info(
                        "Order executed: strategy=%s symbol=%s action=%s qty=%d order_id=%s",
                        intent.strategy_name,
                        intent.symbol,
                        intent.action.value,
                        intent.quantity,
                        order_id,
                    )
                    return ExecutionResult(
                        success=True,
                        order_id=order_id,
                        intent_id=intent.intent_id,
                        strategy_name=intent.strategy_name,
                        symbol=intent.symbol,
                        action=intent.action,
                        quantity=intent.quantity,
                        executed_price=exec_price,
                        status="FILLED",
                        raw_response=resp_dict,
                    )

                self.logger.warning(
                    "Broker returned non-success status for %s (%s) [attempt %d/%d]: %s",
                    intent.symbol,
                    intent.action.value,
                    attempt,
                    self.max_retries,
                    resp_dict,
                )
            except Exception as exc:
                last_exc = exc
                self.logger.warning(
                    "Exception routing order for %s (%s) [attempt %d/%d]: %s",
                    intent.symbol,
                    intent.action.value,
                    attempt,
                    self.max_retries,
                    exc,
                )

            if attempt < self.max_retries:
                sleep_seconds = self.base_backoff_seconds * (2 ** (attempt - 1))
                time.sleep(sleep_seconds)

        err_msg = (
            str(last_exc)
            if last_exc is not None
            else str(last_resp.get("message", "Broker rejected or failed order after retries"))
        )
        self.logger.error(
            "Order execution failed after %d attempts for %s (%s): %s",
            self.max_retries,
            intent.symbol,
            intent.action.value,
            err_msg,
        )
        return ExecutionResult(
            success=False,
            intent_id=intent.intent_id,
            strategy_name=intent.strategy_name,
            symbol=intent.symbol,
            action=intent.action,
            quantity=intent.quantity,
            executed_price=intent.reference_price,
            status="FAILED",
            raw_response=last_resp,
            error_message=err_msg,
        )

    def _simulate_execution(self, intent: OrderIntent) -> ExecutionResult:
        """Simulates an immediate fill in DRY_RUN paper-trading mode."""
        sim_order_id = f"DRY_{uuid.uuid4().hex[:10].upper()}"
        opt_desc = ""
        if intent.instrument_type == InstrumentType.OPTION and intent.option_type and intent.offset:
            opt_desc = f" [{intent.underlying} {intent.expiry_date} {intent.offset.value} {intent.option_type.value}]"

        self.logger.info(
            "[DRY_RUN] Simulated %s order: strategy=%s symbol=%s%s action=%s qty=%d pos_size=%d ref_price=%.2f order_id=%s",
            "EXIT" if intent.is_exit else "ENTRY",
            intent.strategy_name,
            intent.symbol,
            opt_desc,
            intent.action.value,
            intent.quantity,
            intent.position_size,
            intent.reference_price,
            sim_order_id,
        )
        return ExecutionResult(
            success=True,
            order_id=sim_order_id,
            intent_id=intent.intent_id,
            strategy_name=intent.strategy_name,
            symbol=intent.symbol,
            action=intent.action,
            quantity=intent.quantity,
            executed_price=intent.reference_price,
            status="DRY_RUN_FILLED",
            raw_response={
                "status": "success",
                "orderid": sim_order_id,
                "mode": "DRY_RUN",
                "symbol": intent.symbol,
            },
        )

    def fetch_positionbook(self, allow_in_dry_run: bool = False) -> Optional[list[dict[str, Any]]]:
        """
        Queries OpenAlgo's `positionbook()` to reconcile or auto-detect open positions.
        Returns `None` if in `dry_run` mode (unless `allow_in_dry_run=True`) or if the broker call fails.
        """
        if (self.dry_run and not allow_in_dry_run) or self.client is None:
            return None

        if not hasattr(self.client, "positionbook"):
            return None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.client.positionbook()
                if isinstance(response, dict):
                    if response.get("status") == "success":
                        data = response.get("data", [])
                        return data if isinstance(data, list) else []
                elif isinstance(response, list):
                    return response
            except Exception as exc:
                self.logger.warning(
                    "Failed to fetch positionbook [attempt %d/%d]: %s",
                    attempt,
                    self.max_retries,
                    exc,
                )
            if attempt < self.max_retries:
                time.sleep(self.base_backoff_seconds * (2 ** (attempt - 1)))

        return None

    def fetch_holdings(self, allow_in_dry_run: bool = False) -> Optional[list[dict[str, Any]]]:
        """
        Queries OpenAlgo's `holdings()` to reconcile or auto-detect settled T+1 Demat CNC holdings.
        Handles both `{"data": {"holdings": [...]}}` and `{"data": [...]}` response shapes.
        """
        if (self.dry_run and not allow_in_dry_run) or self.client is None:
            return None

        if not hasattr(self.client, "holdings"):
            return None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.client.holdings()
                if isinstance(response, dict):
                    if response.get("status") == "success":
                        data = response.get("data", [])
                        if isinstance(data, dict):
                            nested = data.get("holdings", [])
                            return nested if isinstance(nested, list) else []
                        return data if isinstance(data, list) else []
                elif isinstance(response, list):
                    return response
            except Exception as exc:
                self.logger.warning(
                    "Failed to fetch holdings [attempt %d/%d]: %s",
                    attempt,
                    self.max_retries,
                    exc,
                )
            if attempt < self.max_retries:
                time.sleep(self.base_backoff_seconds * (2 ** (attempt - 1)))

        return None

    @staticmethod
    def _normalize_broker_product(raw_product: Any, default: ProductType = ProductType.CNC) -> ProductType:
        val = str(raw_product or "").strip().upper()
        if val in {"MIS", "INTRADAY", "INTRA"}:
            return ProductType.MIS
        if val in {"CNC", "DELIVERY", "CASH"}:
            return ProductType.CNC
        if val in {"NRML", "CARRYFORWARD", "NORMAL"}:
            return ProductType.NRML
        return default

    @staticmethod
    def _safe_float(item: dict[str, Any], *keys: str) -> float:
        for k in keys:
            val = item.get(k)
            if val is not None and val != "":
                try:
                    num = float(val)
                    if num > 0:
                        return num
                except (TypeError, ValueError):
                    continue
        return 0.0

    def find_broker_position(
        self,
        symbol: str,
        product: Optional[ProductType] = None,
        allow_in_dry_run: bool = True,
    ) -> Optional[dict[str, Any]]:
        """
        Auto-detects an existing manual/broker position for `symbol` from OpenAlgo's:
          1. `positionbook()` (same-day MIS intraday or same-day CNC buys/sells)
          2. `holdings()` (settled T+1 Demat CNC delivery holdings, when `product` is CNC or None)

        Returns a normalized dict:
          `{"symbol", "exchange", "product", "side", "quantity", "average_price", "ltp", "source"}`
        or `None` if no matching non-zero position exists on the broker.
        """
        target = symbol.strip().upper()
        matches: list[dict[str, Any]] = []

        # 1. Check same-day positionbook (covers both MIS intraday & same-day CNC)
        pos_book = self.fetch_positionbook(allow_in_dry_run=allow_in_dry_run) or []
        for item in pos_book:
            if not isinstance(item, dict):
                continue
            raw_sym = str(item.get("symbol", item.get("tradingsymbol", ""))).strip().upper()
            base_sym = raw_sym[:-3] if raw_sym.endswith("-EQ") else raw_sym
            if raw_sym != target and base_sym != target:
                continue

            raw_qty = item.get("quantity", item.get("netqty", item.get("net_quantity", 0)))
            try:
                net_qty = int(float(raw_qty))
            except (TypeError, ValueError):
                net_qty = 0
            if net_qty == 0:
                continue

            item_prod = self._normalize_broker_product(
                item.get("product", item.get("producttype")),
                default=ProductType.MIS,
            )
            if product is not None and item_prod != product:
                continue

            side = PositionSide.LONG if net_qty > 0 else PositionSide.SHORT
            avg_price = self._safe_float(
                item,
                "average_price",
                "avgprice",
                "buyavgprice" if side == PositionSide.LONG else "sellavgprice",
                "ltp",
            )
            ltp = self._safe_float(item, "ltp", "last_price", "average_price", "avgprice")
            if avg_price <= 0:
                avg_price = ltp
            if avg_price <= 0:
                continue

            matches.append(
                {
                    "symbol": target,
                    "exchange": str(item.get("exchange", "NSE")).strip().upper() or "NSE",
                    "product": item_prod,
                    "side": side,
                    "quantity": abs(net_qty),
                    "average_price": round(avg_price, 4),
                    "ltp": round(ltp if ltp > 0 else avg_price, 4),
                    "source": "positionbook",
                }
            )

        if matches:
            # Prefer exact product match if multiple exist
            if product is not None:
                for m in matches:
                    if m["product"] == product:
                        return m
            return matches[0]

        # 2. Check settled Demat CNC holdings (only relevant for CNC or unspecified product)
        if product in (None, ProductType.CNC):
            holdings = self.fetch_holdings(allow_in_dry_run=allow_in_dry_run) or []
            for item in holdings:
                if not isinstance(item, dict):
                    continue
                raw_sym = str(item.get("symbol", item.get("tradingsymbol", ""))).strip().upper()
                base_sym = raw_sym[:-3] if raw_sym.endswith("-EQ") else raw_sym
                if raw_sym != target and base_sym != target:
                    continue

                raw_qty = item.get("quantity", item.get("totalqty", item.get("realisedquantity", 0)))
                t1_qty = item.get("t1quantity", 0)
                try:
                    qty = int(float(raw_qty or 0))
                    if qty == 0 and t1_qty:
                        qty = int(float(t1_qty))
                except (TypeError, ValueError):
                    qty = 0
                if qty <= 0:
                    continue

                avg_price = self._safe_float(item, "average_price", "averageprice", "avgprice", "ltp")
                ltp = self._safe_float(item, "ltp", "close", "average_price", "averageprice")
                if avg_price <= 0:
                    avg_price = ltp
                if avg_price <= 0:
                    continue

                return {
                    "symbol": target,
                    "exchange": str(item.get("exchange", "NSE")).strip().upper() or "NSE",
                    "product": ProductType.CNC,
                    "side": PositionSide.LONG,
                    "quantity": qty,
                    "average_price": round(avg_price, 4),
                    "ltp": round(ltp if ltp > 0 else avg_price, 4),
                    "source": "holdings",
                }

        return None

    def check_broker_session(
        self,
        probe_symbol: str = "BHARTIARTL",
        probe_exchange: str = "NSE",
    ) -> tuple[bool, str, str]:
        """
        Read-only health probe verifying whether OpenAlgo's underlying broker session
        (Angel One SmartAPI token) is currently authenticated for live market data.
        Returns `(is_valid, status_code, detail_message)`.
        """
        if self.client is None or not hasattr(self.client, "quotes"):
            return False, "NO_CLIENT", "OpenAlgo client not initialized"

        sym = probe_symbol.strip().upper()
        exch = probe_exchange.strip().upper()
        token_error_markers = (
            "invalid token",
            "token expired",
            "session expired",
            "unauthorized",
            "ag8001",
            "ab1010",
            "invalid session",
            "token is invalid",
            "login required",
        )

        try:
            resp = self.client.quotes(symbol=sym, exchange=exch)
            if isinstance(resp, dict):
                if resp.get("status") == "success":
                    data = resp.get("data") or {}
                    ltp = data.get("ltp") if isinstance(data, dict) else None
                    detail = f"{sym} LTP={ltp}" if ltp else "Session active"
                    return True, "OK", detail

                err_msg = str(resp.get("message", resp))
                lowered = err_msg.lower()
                if any(marker in lowered for marker in token_error_markers):
                    return False, "TOKEN_EXPIRED", err_msg
                return False, "BROKER_ERROR", err_msg

            return False, "BROKER_ERROR", f"Unexpected quotes response: {resp}"
        except Exception as exc:
            err_msg = str(exc)
            lowered = err_msg.lower()
            if any(marker in lowered for marker in token_error_markers):
                return False, "TOKEN_EXPIRED", err_msg
            return False, "BROKER_ERROR", err_msg

    def fetch_multiquotes(
        self,
        symbols: list[str],
        exchange: str = "NSE",
    ) -> dict[str, dict[str, float]]:
        """
        Queries OpenAlgo's `client.multiquotes(symbols=[...])` (with fallback to `client.quotes`)
        for 09:09 AM IST pre-open equilibrium gap and volume validation.
        Returns `{SYMBOL: {"open": float, "prev_close": float, "ltp": float, "volume": float}}`.
        """
        clean_syms = [s.strip().upper() for s in symbols if s.strip()]
        if not clean_syms or self.client is None:
            return {}

        exch = exchange.strip().upper() or "NSE"
        out: dict[str, dict[str, float]] = {}

        if hasattr(self.client, "multiquotes"):
            try:
                payload_syms = [{"symbol": s, "exchange": exch} for s in clean_syms]
                resp = self.client.multiquotes(symbols=payload_syms)
                items: list[dict[str, Any]] = []
                if isinstance(resp, dict):
                    raw_data = resp.get("data", resp.get("results", []))
                    if isinstance(raw_data, list):
                        items = [x for x in raw_data if isinstance(x, dict)]
                    elif isinstance(raw_data, dict):
                        for k, v in raw_data.items():
                            if isinstance(v, dict):
                                v_copy = dict(v)
                                v_copy.setdefault("symbol", k)
                                items.append(v_copy)
                elif isinstance(resp, list):
                    items = [x for x in resp if isinstance(x, dict)]

                for item in items:
                    sym = str(item.get("symbol", item.get("tradingsymbol", ""))).strip().upper()
                    if sym.endswith("-EQ"):
                        sym = sym[:-3]
                    data_obj = item.get("data") if isinstance(item.get("data"), dict) else item
                    if not sym or not isinstance(data_obj, dict):
                        continue
                    ltp = self._safe_float(data_obj, "ltp", "last_price", "open")
                    open_p = self._safe_float(data_obj, "open", "open_price", "ltp")
                    prev_c = self._safe_float(data_obj, "prev_close", "previous_close", "close")
                    vol = float(data_obj.get("volume", data_obj.get("vol", 0.0)) or 0.0)
                    out[sym] = {
                        "open": open_p,
                        "prev_close": prev_c,
                        "ltp": ltp,
                        "volume": vol,
                    }
            except Exception as exc:
                self.logger.warning("OpenAlgo multiquotes call failed (%s); falling back to single quotes", exc)

        # Fallback to individual quotes for any missing symbol
        if hasattr(self.client, "quotes"):
            for sym in clean_syms:
                if sym in out:
                    continue
                try:
                    resp = self.client.quotes(symbol=sym, exchange=exch)
                    if isinstance(resp, dict) and resp.get("status") == "success":
                        d = resp.get("data") or {}
                        if isinstance(d, dict):
                            out[sym] = {
                                "open": self._safe_float(d, "open", "open_price", "ltp"),
                                "prev_close": self._safe_float(d, "prev_close", "previous_close", "close"),
                                "ltp": self._safe_float(d, "ltp", "last_price", "open"),
                                "volume": float(d.get("volume", d.get("vol", 0.0)) or 0.0),
                            }
                except Exception:
                    continue

        return out

