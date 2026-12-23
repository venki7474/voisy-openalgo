from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Optional

from core.models import (
    InstrumentType,
    OptionOffset,
    OptionType,
    PositionSide,
    PositionState,
    PositionStatus,
    ProductType,
    TaskStatus,
    TradingTask,
)


class StateStore:
    """
    Persistent state store backed by SQLite (with atomic JSON mirror) for:
      - Open and historical `PositionState` records
      - Intraday realized PnL and daily trade counts
      - Broker position book reconciliation on engine startup
    """

    def __init__(self, db_path: str = "state/trading_state.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.json_snapshot_path = self.db_path.with_suffix(".json")
        self.logger = logging.getLogger("Core.StateStore")
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    strategy_name TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    instrument_type TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    current_price REAL NOT NULL,
                    stop_loss REAL,
                    take_profit REAL,
                    trailing_stop REAL,
                    highest_price REAL NOT NULL,
                    lowest_price REAL NOT NULL,
                    product TEXT NOT NULL,
                    underlying TEXT,
                    expiry_date TEXT,
                    offset TEXT,
                    option_type TEXT,
                    resolved_option_symbol TEXT,
                    status TEXT NOT NULL,
                    entry_order_id TEXT,
                    exit_order_id TEXT,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    exit_price REAL,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    exit_reason TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    trading_date TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_positions_date ON positions(trading_date);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trading_tasks (
                    symbol TEXT PRIMARY KEY,
                    exchange TEXT NOT NULL,
                    strategy_name TEXT NOT NULL,
                    product TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    status TEXT NOT NULL,
                    chat_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_checked_at TEXT,
                    last_price REAL,
                    last_signal_summary TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON trading_tasks(status);"
            )
            conn.commit()

    def save_position(self, position: PositionState) -> None:
        """Inserts or updates a `PositionState` atomically in SQLite and updates the JSON snapshot."""
        trading_date = position.opened_at.strftime("%Y-%m-%d")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, strategy_name, symbol, exchange, instrument_type,
                    side, quantity, entry_price, current_price, stop_loss,
                    take_profit, trailing_stop, highest_price, lowest_price, product,
                    underlying, expiry_date, offset, option_type, resolved_option_symbol,
                    status, entry_order_id, exit_order_id, opened_at, closed_at,
                    exit_price, realized_pnl, exit_reason, metadata_json, trading_date
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                ON CONFLICT(position_id) DO UPDATE SET
                    side = excluded.side,
                    quantity = excluded.quantity,
                    current_price = excluded.current_price,
                    stop_loss = excluded.stop_loss,
                    take_profit = excluded.take_profit,
                    trailing_stop = excluded.trailing_stop,
                    highest_price = excluded.highest_price,
                    lowest_price = excluded.lowest_price,
                    resolved_option_symbol = excluded.resolved_option_symbol,
                    status = excluded.status,
                    exit_order_id = excluded.exit_order_id,
                    closed_at = excluded.closed_at,
                    exit_price = excluded.exit_price,
                    realized_pnl = excluded.realized_pnl,
                    exit_reason = excluded.exit_reason,
                    metadata_json = excluded.metadata_json
                """,
                (
                    position.position_id,
                    position.strategy_name,
                    position.symbol,
                    position.exchange,
                    position.instrument_type.value,
                    position.side.value,
                    position.quantity,
                    position.entry_price,
                    position.current_price,
                    position.stop_loss,
                    position.take_profit,
                    position.trailing_stop,
                    position.highest_price,
                    position.lowest_price,
                    position.product.value,
                    position.underlying,
                    position.expiry_date,
                    position.offset.value if position.offset else None,
                    position.option_type.value if position.option_type else None,
                    position.resolved_option_symbol,
                    position.status.value,
                    position.entry_order_id,
                    position.exit_order_id,
                    position.opened_at.isoformat(),
                    position.closed_at.isoformat() if position.closed_at else None,
                    position.exit_price,
                    position.realized_pnl,
                    position.exit_reason,
                    json.dumps(position.metadata),
                    trading_date,
                ),
            )
            conn.commit()
        self._write_atomic_json_snapshot()

    def close_position(
        self,
        position_id: str,
        exit_price: float,
        exit_order_id: Optional[str] = None,
        exit_reason: str = "Strategy Exit",
        status: PositionStatus = PositionStatus.CLOSED,
    ) -> Optional[PositionState]:
        """Marks an active position as closed and computes realized PnL."""
        pos = self.get_position(position_id)
        if pos is None:
            return None

        pos.exit_price = exit_price
        pos.current_price = exit_price
        pos.exit_order_id = exit_order_id
        pos.exit_reason = exit_reason
        pos.closed_at = datetime.now(timezone.utc)
        pos.status = status

        if pos.side == PositionSide.LONG:
            final_pnl = (exit_price - pos.entry_price) * pos.quantity
        elif pos.side == PositionSide.SHORT:
            final_pnl = (pos.entry_price - exit_price) * pos.quantity
        else:
            final_pnl = 0.0

        pos.realized_pnl = round(pos.realized_pnl + final_pnl, 4)
        self.save_position(pos)
        return pos

    def scale_in_position(
        self,
        position_id: str,
        added_quantity: int,
        execution_price: float,
        stop_loss: Optional[float] = None,
        metadata_updates: Optional[dict[str, Any]] = None,
    ) -> Optional[PositionState]:
        """
        Adds `added_quantity` shares at `execution_price` to an existing open position,
        recomputing the volume-weighted average `entry_price` and persisting metadata.
        """
        pos = self.get_position(position_id)
        if pos is None or pos.status != PositionStatus.OPEN or added_quantity <= 0:
            return None

        total_cost = (pos.entry_price * pos.quantity) + (execution_price * added_quantity)
        new_qty = pos.quantity + added_quantity
        pos.entry_price = round(total_cost / new_qty, 4)
        pos.quantity = new_qty
        pos.update_market_price(execution_price)
        if stop_loss is not None:
            pos.stop_loss = stop_loss
        if metadata_updates:
            pos.metadata.update(metadata_updates)

        self.save_position(pos)
        return pos

    def partial_close_position(
        self,
        position_id: str,
        exited_quantity: int,
        exit_price: float,
        trailing_stop: Optional[float] = None,
        metadata_updates: Optional[dict[str, Any]] = None,
    ) -> Optional[PositionState]:
        """
        Partially closes `exited_quantity` shares of an open position at `exit_price`,
        accumulating realized PnL on the closed tranche while keeping the remaining
        shares OPEN with an updated breakeven/trailing stop.
        """
        pos = self.get_position(position_id)
        if pos is None or pos.status != PositionStatus.OPEN or exited_quantity <= 0:
            return None

        if exited_quantity >= pos.quantity:
            return self.close_position(
                position_id=position_id,
                exit_price=exit_price,
                exit_reason="Full exit via partial_close_position",
            )

        if pos.side == PositionSide.LONG:
            tranche_pnl = (exit_price - pos.entry_price) * exited_quantity
        elif pos.side == PositionSide.SHORT:
            tranche_pnl = (pos.entry_price - exit_price) * exited_quantity
        else:
            tranche_pnl = 0.0

        pos.quantity -= exited_quantity
        pos.realized_pnl = round(pos.realized_pnl + tranche_pnl, 4)
        pos.update_market_price(exit_price)
        if trailing_stop is not None:
            pos.trailing_stop = trailing_stop
        if metadata_updates:
            pos.metadata.update(metadata_updates)

        self.save_position(pos)
        return pos

    def get_position(self, position_id: str) -> Optional[PositionState]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM positions WHERE position_id = ?",
                (position_id,),
            ).fetchone()
        return self._row_to_position(row) if row else None

    def get_open_positions(self, strategy_name: Optional[str] = None) -> list[PositionState]:
        """Returns all currently open positions, optionally filtered by strategy."""
        with self._connect() as conn:
            if strategy_name:
                rows = conn.execute(
                    "SELECT * FROM positions WHERE status = ? AND strategy_name = ? ORDER BY opened_at ASC",
                    (PositionStatus.OPEN.value, strategy_name),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM positions WHERE status = ? ORDER BY opened_at ASC",
                    (PositionStatus.OPEN.value,),
                ).fetchall()
        return [self._row_to_position(r) for r in rows]

    def get_recent_closed_positions(self, limit: int = 5) -> list[PositionState]:
        """Returns the most recently closed positions for RAG performance and exit-reason context."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status != ? ORDER BY COALESCE(closed_at, opened_at) DESC LIMIT ?",
                (PositionStatus.OPEN.value, int(limit)),
            ).fetchall()
        return [self._row_to_position(r) for r in rows]

    def get_daily_metrics(self, target_date: Optional[date] = None) -> tuple[float, int]:
        """
        Returns `(realized_pnl_today, total_trades_today)` for the specified date.
        """
        dt_str = (target_date or datetime.now(timezone.utc).date()).strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status != 'OPEN' THEN realized_pnl ELSE 0.0 END), 0.0) AS realized_pnl,
                    COUNT(*) AS trade_count
                FROM positions
                WHERE trading_date = ?
                """,
                (dt_str,),
            ).fetchone()
        if not row:
            return 0.0, 0
        return float(row["realized_pnl"]), int(row["trade_count"])

    def reconcile_with_broker(
        self,
        broker_positions: list[dict[str, Any]],
        broker_holdings: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """
        Reconciles locally persisted OPEN positions with OpenAlgo's live `positionbook`
        and Demat `holdings` (for overnight T+1 CNC delivery positions) on startup to prevent
        duplicate order firing or phantom exits after restarts.
        """
        open_local = self.get_open_positions()
        summary = {
            "local_open_count": len(open_local),
            "broker_open_count": 0,
            "verified": [],
            "reconciled_closed": [],
            "quantity_updated": [],
        }

        # Index broker net positions by normalized symbol (from positionbook + holdings)
        broker_net_by_symbol: dict[str, dict[str, Any]] = {}
        for item in broker_positions:
            if not isinstance(item, dict):
                continue
            raw_sym = str(item.get("symbol", item.get("tradingsymbol", ""))).strip().upper()
            sym = raw_sym[:-3] if raw_sym.endswith("-EQ") else raw_sym
            if not sym:
                continue
            raw_qty = item.get("quantity", item.get("netqty", item.get("net_quantity", 0)))
            try:
                net_qty = int(float(raw_qty))
            except (TypeError, ValueError):
                net_qty = 0
            if net_qty != 0:
                broker_net_by_symbol[sym] = {
                    "quantity": net_qty,
                    "ltp": float(item.get("ltp", item.get("average_price", 0.0)) or 0.0),
                    "raw": item,
                }

        for item in (broker_holdings or []):
            if not isinstance(item, dict):
                continue
            raw_sym = str(item.get("symbol", item.get("tradingsymbol", ""))).strip().upper()
            sym = raw_sym[:-3] if raw_sym.endswith("-EQ") else raw_sym
            if not sym or sym in broker_net_by_symbol:
                continue
            raw_qty = item.get("quantity", item.get("totalqty", item.get("realisedquantity", 0)))
            t1_qty = item.get("t1quantity", 0)
            try:
                qty = int(float(raw_qty or 0))
                if qty == 0 and t1_qty:
                    qty = int(float(t1_qty))
            except (TypeError, ValueError):
                qty = 0
            if qty > 0:
                broker_net_by_symbol[sym] = {
                    "quantity": qty,
                    "ltp": float(item.get("ltp", item.get("average_price", item.get("averageprice", 0.0))) or 0.0),
                    "raw": item,
                }

        summary["broker_open_count"] = len(broker_net_by_symbol)

        for pos in open_local:
            # Match either by exact symbol, resolved option symbol, or underlying prefix for options
            matched_broker = None
            candidate_symbols = [pos.symbol.upper()]
            if pos.resolved_option_symbol:
                candidate_symbols.insert(0, pos.resolved_option_symbol.upper())

            for sym in candidate_symbols:
                if sym in broker_net_by_symbol:
                    matched_broker = broker_net_by_symbol[sym]
                    break

            # For options without a resolved symbol, check if broker has an option on the same underlying & option_type
            if matched_broker is None and pos.instrument_type == InstrumentType.OPTION:
                underlying_prefix = (pos.underlying or pos.symbol).upper()
                opt_suffix = pos.option_type.value if pos.option_type else ""
                for b_sym, b_data in broker_net_by_symbol.items():
                    if b_sym.startswith(underlying_prefix) and b_sym.endswith(opt_suffix):
                        matched_broker = b_data
                        pos.resolved_option_symbol = b_sym
                        break

            if matched_broker is None:
                self.logger.warning(
                    "Reconciliation: Local position %s (%s %s qty=%d) not found in broker positionbook; marking RECONCILED_CLOSED.",
                    pos.position_id,
                    pos.strategy_name,
                    pos.symbol,
                    pos.quantity,
                )
                self.close_position(
                    position_id=pos.position_id,
                    exit_price=pos.current_price,
                    exit_reason="Reconciled flat on startup against broker positionbook",
                    status=PositionStatus.RECONCILED_CLOSED,
                )
                summary["reconciled_closed"].append(pos.position_id)
            else:
                broker_abs_qty = abs(matched_broker["quantity"])
                if broker_abs_qty != pos.quantity:
                    self.logger.info(
                        "Reconciliation: Updating local quantity for %s (%s) from %d to broker net %d",
                        pos.position_id,
                        pos.symbol,
                        pos.quantity,
                        broker_abs_qty,
                    )
                    pos.quantity = broker_abs_qty
                    summary["quantity_updated"].append(pos.position_id)
                if matched_broker["ltp"] > 0:
                    pos.update_market_price(matched_broker["ltp"])
                self.save_position(pos)
                summary["verified"].append(pos.position_id)

        return summary

    # ------------------------------------------------------------------
    # Persistent Trading Task CRUD (Telegram-driven CNC/MIS tasks)
    # ------------------------------------------------------------------

    def upsert_task(self, task: TradingTask) -> TradingTask:
        """Creates or updates a symbol monitoring task in SQLite."""
        now_utc = datetime.now(timezone.utc)
        task.updated_at = now_utc
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO trading_tasks (
                    symbol, exchange, strategy_name, product, interval, status,
                    chat_id, created_at, updated_at, last_checked_at,
                    last_price, last_signal_summary, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    exchange = excluded.exchange,
                    strategy_name = excluded.strategy_name,
                    product = excluded.product,
                    interval = excluded.interval,
                    status = excluded.status,
                    chat_id = COALESCE(excluded.chat_id, trading_tasks.chat_id),
                    updated_at = excluded.updated_at,
                    last_checked_at = COALESCE(excluded.last_checked_at, trading_tasks.last_checked_at),
                    last_price = COALESCE(excluded.last_price, trading_tasks.last_price),
                    last_signal_summary = excluded.last_signal_summary,
                    metadata_json = excluded.metadata_json
                """,
                (
                    task.symbol.upper(),
                    task.exchange.upper(),
                    task.strategy_name,
                    task.product.value,
                    task.interval,
                    task.status.value,
                    task.chat_id,
                    task.created_at.isoformat(),
                    task.updated_at.isoformat(),
                    task.last_checked_at.isoformat() if task.last_checked_at else None,
                    task.last_price,
                    task.last_signal_summary,
                    json.dumps(task.metadata),
                ),
            )
            conn.commit()
        self._write_atomic_json_snapshot()
        return self.get_task(task.symbol) or task

    def get_task(self, symbol: str) -> Optional[TradingTask]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM trading_tasks WHERE symbol = ?",
                (symbol.strip().upper(),),
            ).fetchone()
        return self._row_to_task(row) if row else None

    def get_all_tasks(self) -> list[TradingTask]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trading_tasks ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def get_runnable_tasks(self) -> list[TradingTask]:
        """Returns all tasks in ACTIVE or IN_POSITION state."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trading_tasks WHERE status IN (?, ?) ORDER BY created_at ASC",
                (TaskStatus.ACTIVE.value, TaskStatus.IN_POSITION.value),
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def update_task_check(
        self,
        symbol: str,
        last_price: Optional[float],
        summary: str,
        status: Optional[TaskStatus] = None,
        metadata_updates: Optional[dict[str, Any]] = None,
    ) -> Optional[TradingTask]:
        """Updates the latest check telemetry, price, and indicator snapshot for a task."""
        task = self.get_task(symbol)
        if task is None:
            return None
        now_utc = datetime.now(timezone.utc)
        task.last_checked_at = now_utc
        task.updated_at = now_utc
        if last_price is not None and last_price > 0:
            task.last_price = round(float(last_price), 2)
        task.last_signal_summary = summary
        if status is not None:
            task.status = status
        if metadata_updates:
            task.metadata.update(metadata_updates)
        return self.upsert_task(task)

    def set_task_status(
        self,
        symbol: str,
        status: TaskStatus,
        summary: Optional[str] = None,
    ) -> Optional[TradingTask]:
        task = self.get_task(symbol)
        if task is None:
            return None
        task.status = status
        if summary is not None:
            task.last_signal_summary = summary
        return self.upsert_task(task)

    def delete_stopped_tasks(self) -> int:
        """Removes all STOPPED tasks from SQLite and refreshes the JSON snapshot."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM trading_tasks WHERE status = ?",
                (TaskStatus.STOPPED.value,),
            )
            deleted = cur.rowcount or 0
            conn.commit()
        if deleted > 0:
            self._write_atomic_json_snapshot()
        return int(deleted)

    def get_open_positions_by_symbol(self, symbol: str) -> list[PositionState]:
        """Returns all OPEN positions for a given stock symbol."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status = ? AND UPPER(symbol) = ? ORDER BY opened_at ASC",
                (PositionStatus.OPEN.value, symbol.strip().upper()),
            ).fetchall()
        return [self._row_to_position(r) for r in rows]

    def _write_atomic_json_snapshot(self) -> None:
        """Writes an atomic JSON state file alongside SQLite for fast human inspection & backup."""
        try:
            open_positions = [p.model_dump(mode="json") for p in self.get_open_positions()]
            tasks = [t.model_dump(mode="json") for t in self.get_all_tasks()]
            realized_pnl, trade_count = self.get_daily_metrics()
            payload = {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "realized_pnl_today": realized_pnl,
                "trades_today": trade_count,
                "tasks": tasks,
                "open_positions": open_positions,
            }
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self.json_snapshot_path.parent),
                prefix=".state_tmp_",
                suffix=".json",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                os.replace(tmp_path, self.json_snapshot_path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
        except Exception as exc:
            self.logger.debug("Non-fatal error writing JSON state snapshot: %s", exc)

    @staticmethod
    def _row_to_position(row: sqlite3.Row) -> PositionState:
        return PositionState(
            position_id=row["position_id"],
            strategy_name=row["strategy_name"],
            symbol=row["symbol"],
            exchange=row["exchange"],
            instrument_type=InstrumentType(row["instrument_type"]),
            side=PositionSide(row["side"]),
            quantity=int(row["quantity"]),
            entry_price=float(row["entry_price"]),
            current_price=float(row["current_price"]),
            stop_loss=float(row["stop_loss"]) if row["stop_loss"] is not None else None,
            take_profit=float(row["take_profit"]) if row["take_profit"] is not None else None,
            trailing_stop=float(row["trailing_stop"]) if row["trailing_stop"] is not None else None,
            highest_price=float(row["highest_price"]),
            lowest_price=float(row["lowest_price"]),
            product=ProductType(row["product"]),
            underlying=row["underlying"],
            expiry_date=row["expiry_date"],
            offset=OptionOffset(row["offset"]) if row["offset"] else None,
            option_type=OptionType(row["option_type"]) if row["option_type"] else None,
            resolved_option_symbol=row["resolved_option_symbol"],
            status=PositionStatus(row["status"]),
            entry_order_id=row["entry_order_id"],
            exit_order_id=row["exit_order_id"],
            opened_at=datetime.fromisoformat(row["opened_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
            exit_price=float(row["exit_price"]) if row["exit_price"] is not None else None,
            realized_pnl=float(row["realized_pnl"]),
            exit_reason=row["exit_reason"],
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TradingTask:
        return TradingTask(
            symbol=row["symbol"],
            exchange=row["exchange"],
            strategy_name=row["strategy_name"],
            product=ProductType(row["product"]),
            interval=row["interval"],
            status=TaskStatus(row["status"]),
            chat_id=row["chat_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            last_checked_at=datetime.fromisoformat(row["last_checked_at"]) if row["last_checked_at"] else None,
            last_price=float(row["last_price"]) if row["last_price"] is not None else None,
            last_signal_summary=row["last_signal_summary"] or "",
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

