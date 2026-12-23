from __future__ import annotations

import logging
import threading
import time
from typing import Iterable, Optional

import httpx

from service.command_router import CommandRouter
from service.task_manager import TaskManager


class TelegramBotService:
    """
    Lightweight, resilient Telegram Bot API poller & command router backed by `httpx`.

    Supported commands (case-insensitive, with or without leading '/'):
      - START <SYMBOL> [INTERVAL]  -> Start continuous CNC monitoring for SYMBOL
      - STATUS ALL                 -> Show status of all tasks and open positions
      - STATUS <SYMBOL>            -> Show detailed status for a specific SYMBOL
      - STOP <SYMBOL>              -> Stop monitoring SYMBOL (or finish open position first)
      - HELP                       -> Show command usage
    """

    def __init__(
        self,
        bot_token: str,
        task_manager: TaskManager,
        allowed_chat_ids: Optional[Iterable[str]] = None,
        poll_timeout_seconds: int = 25,
        command_router: Optional[CommandRouter] = None,
        slm_router: Optional[Any] = None,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.task_manager = task_manager
        self.command_router = command_router or CommandRouter(task_manager)
        self.slm_router = slm_router
        self.allowed_chat_ids: set[str] = {
            str(cid).strip() for cid in (allowed_chat_ids or []) if str(cid).strip()
        }
        self.poll_timeout_seconds = poll_timeout_seconds
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self.logger = logging.getLogger("Service.TelegramBot")
        self._last_update_id: int = 0
        self._http = httpx.Client(timeout=httpx.Timeout(poll_timeout_seconds + 10.0, connect=10.0))

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def is_chat_authorized(self, chat_id: str) -> bool:
        if not self.allowed_chat_ids:
            return True
        return str(chat_id).strip() in self.allowed_chat_ids

    def send_message(
        self,
        chat_id: str,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Sends a text message (with optional inline keyboard `reply_markup`) to a Telegram chat."""
        if not self.bot_token or not chat_id:
            return False

        # Automatically attach 1-tap inline approval buttons if this is a pre-market/catalyst scan briefing
        if reply_markup is None and "PRE-MARKET ORDER WIN & TENDER SCAN" in (text or ""):
            try:
                from data.news_scanner import build_briefing_inline_keyboard

                winners = getattr(self.task_manager, "last_scan_winners", None) or []
                if winners:
                    reply_markup = build_briefing_inline_keyboard(winners)
            except Exception:
                pass

        # Telegram limit is 4096 characters per message
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [""]
        all_ok = True
        for idx, chunk in enumerate(chunks):
            try:
                payload: dict[str, Any] = {"chat_id": str(chat_id), "text": chunk}
                if reply_markup is not None and idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup
                resp = self._http.post(
                    f"{self.base_url}/sendMessage",
                    json=payload,
                )
                if resp.status_code != 200:
                    self.logger.warning(
                        "Telegram sendMessage HTTP %d: %s",
                        resp.status_code,
                        resp.text[:300],
                    )
                    all_ok = False
            except Exception as exc:
                self.logger.warning("Telegram sendMessage failed: %s", exc)
                all_ok = False
        return all_ok

    def edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Edits an existing Telegram message in-place (used by 1-tap inline approval buttons)."""
        if not self.bot_token or not chat_id or not message_id:
            return False
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": int(message_id),
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._http.post(f"{self.base_url}/editMessageText", json=payload)
            return resp.status_code == 200
        except Exception as exc:
            self.logger.warning("Telegram editMessageText failed: %s", exc)
            return False

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        """Acknowledges a Telegram inline button tap (`answerCallbackQuery`)."""
        if not self.bot_token or not callback_query_id:
            return False
        try:
            resp = self._http.post(
                f"{self.base_url}/answerCallbackQuery",
                json={"callback_query_id": str(callback_query_id), "text": text},
            )
            return resp.status_code == 200
        except Exception as exc:
            self.logger.debug("Telegram answerCallbackQuery failed: %s", exc)
            return False

    def send_catalyst_card(
        self,
        event: Any,
        chat_id: Optional[str] = None,
    ) -> bool:
        """Sends a 1-tap interactive inline keyboard alert card for a `CatalystEvent`."""
        from data.news_scanner import format_catalyst_inline_card

        text, reply_markup = format_catalyst_inline_card(event)
        target_ids = [str(chat_id).strip()] if chat_id else list(self.allowed_chat_ids)
        if not target_ids and self.task_manager.default_chat_id:
            target_ids = [str(self.task_manager.default_chat_id)]
        if not target_ids:
            return False
        return all(self.send_message(cid, text, reply_markup=reply_markup) for cid in target_ids)

    def send_premarket_briefing(
        self,
        winners: list[Any],
        chat_id: Optional[str] = None,
        min_order_value_cr: float = 25.0,
        send_inline_cards: bool = True,
    ) -> bool:
        """Formats and pushes the Pre-Market briefing + interactive 1-tap inline cards to Telegram."""
        from data.news_scanner import format_premarket_briefing

        briefing = format_premarket_briefing(
            winners,
            min_order_value_cr=min_order_value_cr,
            require_approval=bool(winners),
        )
        target_ids = [str(chat_id).strip()] if chat_id else list(self.allowed_chat_ids)
        if not target_ids and self.task_manager.default_chat_id:
            target_ids = [str(self.task_manager.default_chat_id)]
        if not target_ids:
            return False
        ok = all(self.send_message(cid, briefing) for cid in target_ids)
        if send_inline_cards and winners:
            for ev in winners:
                self.send_catalyst_card(ev, chat_id=chat_id)
        return ok

    def _build_remaining_inline_keyboard(
        self,
        msg: dict[str, Any],
        handled_symbol: str,
    ) -> Optional[dict[str, Any]]:
        """
        Rebuilds the `InlineKeyboardMarkup` after `handled_symbol` is approved or ignored,
        keeping the buttons for all other remaining pending stocks visible on the message.
        """
        sym = handled_symbol.strip().upper()

        # 1. If Telegram included the existing inline_keyboard on callback_query.message, filter out the clicked symbol's row
        existing_markup = msg.get("reply_markup")
        if isinstance(existing_markup, dict) and isinstance(existing_markup.get("inline_keyboard"), list):
            kept_rows: list[list[dict[str, str]]] = []
            stock_rows_count = 0
            for row in existing_markup["inline_keyboard"]:
                if not isinstance(row, list):
                    continue
                is_handled_row = any(
                    isinstance(btn, dict)
                    and (
                        f":{sym}:" in str(btn.get("callback_data", "")).upper()
                        or str(btn.get("callback_data", "")).upper().endswith(f":{sym}")
                    )
                    for btn in row
                )
                if is_handled_row:
                    continue
                is_batch_row = any(
                    isinstance(btn, dict)
                    and str(btn.get("callback_data", "")).lower().startswith(("approve_all", "ignore_all"))
                    for btn in row
                )
                if not is_batch_row:
                    stock_rows_count += 1
                kept_rows.append(row)
            if stock_rows_count > 0:
                return {"inline_keyboard": kept_rows}
            return None

        # 2. Fallback: rebuild from remaining pending_news_stocks in WatchlistStore
        try:
            from data.news_scanner import CatalystEvent, build_briefing_inline_keyboard

            if hasattr(self.task_manager, "watchlist_store") and self.task_manager.watchlist_store is not None:
                wl_state = self.task_manager.watchlist_store.load()
                pending_syms = [
                    str(s).strip().upper()
                    for s in (wl_state.get("pending_news_stocks") or [])
                    if str(s).strip().upper() != sym
                ]
                if pending_syms:
                    remaining_events = [CatalystEvent(symbol=s, company_name=s) for s in pending_syms]
                    return build_briefing_inline_keyboard(remaining_events)
        except Exception:
            pass
        return None

    def handle_callback_query(self, callback_query: dict[str, Any]) -> str:
        """
        Processes a 1-tap Telegram Inline Keyboard `CallbackQuery`:
          - `approve:<SYMBOL>:<LONG|SHORT>` -> adds to `news_stocks` with chosen bias & starts MIS 15m task
          - `ignore:<SYMBOL>` -> discards pending catalyst
        Strictly enforces `is_chat_authorized(chat_id)`.
        """
        cb_id = str(callback_query.get("id", "")).strip()
        data = str(callback_query.get("data", "")).strip()
        msg = callback_query.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", "")).strip()
        message_id = int(msg.get("message_id", 0) or 0)

        if not chat_id or not self.is_chat_authorized(chat_id):
            self.logger.warning("Ignored unauthorized Telegram callback_query from chat_id=%s", chat_id)
            if cb_id:
                self.answer_callback_query(cb_id, text="⛔ Unauthorized chat ID.")
            return "⛔ Unauthorized chat ID."

        parts = data.split(":")
        action = parts[0].strip().lower() if parts else ""

        if action == "approve_all":
            confirm_text = self.task_manager.approve_premarket_news_stocks(chat_id=chat_id)
            if message_id > 0:
                orig_text = str(msg.get("text") or "").strip()
                edited = f"{orig_text}\n\n{confirm_text}".strip() if orig_text else confirm_text
                self.edit_message_text(chat_id, message_id, edited)
            if cb_id:
                self.answer_callback_query(cb_id, text="✅ Approved all news stocks (MIS 15m)")
            return confirm_text

        if action == "ignore_all":
            ignore_text = self.task_manager.reject_premarket_news_stocks()
            if message_id > 0:
                orig_text = str(msg.get("text") or "").strip()
                edited = f"{orig_text}\n\n{ignore_text}".strip() if orig_text else ignore_text
                self.edit_message_text(chat_id, message_id, edited)
            if cb_id:
                self.answer_callback_query(cb_id, text="⏭️ Skipped today's news stocks")
            return ignore_text

        if action == "approve" and len(parts) >= 3:
            sym = parts[1].strip().upper()
            bias = parts[2].strip().upper()
            category = parts[3].strip().upper() if len(parts) >= 4 else None
            confirm_text = self.task_manager.approve_catalyst_callback(
                symbol=sym,
                bias=bias,
                category=category,
                chat_id=chat_id,
            )
            if message_id > 0:
                orig_text = str(msg.get("text") or "").strip()
                edited = f"{orig_text}\n\n{confirm_text}".strip() if orig_text else confirm_text
                remaining_markup = self._build_remaining_inline_keyboard(msg, handled_symbol=sym)
                self.edit_message_text(chat_id, message_id, edited, reply_markup=remaining_markup)
            if cb_id:
                self.answer_callback_query(cb_id, text=confirm_text)
            return confirm_text

        if action == "ignore" and len(parts) >= 2:
            sym = parts[1].strip().upper()
            ignore_text = self.task_manager.ignore_catalyst_callback(symbol=sym)
            if message_id > 0:
                orig_text = str(msg.get("text") or "").strip()
                edited = f"{orig_text}\n\n{ignore_text}".strip() if orig_text else ignore_text
                remaining_markup = self._build_remaining_inline_keyboard(msg, handled_symbol=sym)
                self.edit_message_text(chat_id, message_id, edited, reply_markup=remaining_markup)
            if cb_id:
                self.answer_callback_query(cb_id, text=ignore_text)
            return ignore_text

        if cb_id:
            self.answer_callback_query(cb_id, text="Unknown action")
        return f"❓ Unknown callback action: {data}"

    def handle_command_text(self, raw_text: str, chat_id: str) -> str:
        """
        Parses and executes a Telegram command string via SLMCommandRouter (if configured)
        or fallback shared CommandRouter.
        """
        if self.slm_router is not None:
            return self.slm_router.handle(raw_text, chat_id=str(chat_id), allow_debug_commands=False)
        return self.command_router.handle(raw_text, chat_id=str(chat_id), allow_debug_commands=False)

    @staticmethod
    def _help_text() -> str:
        return CommandRouter.help_text(include_debug=False)

    def poll_once(self) -> int:
        """Performs one `getUpdates` long-poll call and dispatches incoming commands."""
        if not self.bot_token:
            return 0

        params = {
            "timeout": self.poll_timeout_seconds,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._last_update_id > 0:
            params["offset"] = self._last_update_id + 1

        resp = self._http.get(f"{self.base_url}/getUpdates", params=params)
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("ok"):
            self.logger.warning("Telegram getUpdates returned ok=false: %s", payload)
            return 0

        updates = payload.get("result", []) or []
        processed = 0
        for upd in updates:
            update_id = int(upd.get("update_id", 0))
            if update_id > self._last_update_id:
                self._last_update_id = update_id

            if "callback_query" in upd and isinstance(upd["callback_query"], dict):
                self.handle_callback_query(upd["callback_query"])
                processed += 1
                continue

            msg = upd.get("message") or {}
            text = msg.get("text")
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id", "")).strip()
            if not text or not chat_id:
                continue

            if not self.is_chat_authorized(chat_id):
                self.logger.warning(
                    "Ignored unauthorized Telegram message from chat_id=%s",
                    chat_id,
                )
                self.send_message(chat_id, "⛔ Unauthorized chat ID.")
                continue

            self.logger.info("Telegram command received [chat_id=%s]: %s", chat_id, text.strip())
            reply = self.handle_command_text(text, chat_id)
            self.send_message(chat_id, reply)
            processed += 1

        return processed

    def run_forever(self, stop_event: threading.Event) -> None:
        """Continuously long-polls Telegram for incoming commands until `stop_event` is set."""
        if not self.bot_token:
            self.logger.warning(
                "TELEGRAM_BOT_TOKEN is not set — Telegram bot listener is disabled."
            )
            return

        self.logger.info(
            "Telegram bot listener started (allowed_chat_ids=%s).",
            sorted(self.allowed_chat_ids) if self.allowed_chat_ids else "ALL",
        )
        backoff = 2.0
        while not stop_event.is_set():
            try:
                self.poll_once()
                backoff = 2.0
            except httpx.TimeoutException:
                continue
            except Exception as exc:
                self.logger.warning("Telegram polling error (%s); retrying in %.1fs", exc, backoff)
                stop_event.wait(timeout=backoff)
                backoff = min(30.0, backoff * 1.5)

        self.close()
        self.logger.info("Telegram bot listener stopped cleanly.")
