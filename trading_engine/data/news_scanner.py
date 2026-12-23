from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx


IST = ZoneInfo("Asia/Kolkata")

# Strict routine & order cancellation exclusions
ROUTINE_EXCLUSION_REGEX = re.compile(
    r"(\btrading\s+window\b|\bnewspaper\s+publication\b|\bnewspaper\s+advertisement\b|"
    r"\binvestor\s+meet(?:ing)?\b|\banalyst\s+meet(?:ing)?\b|\bcorrigendum\b|"
    r"\bloss\s+of\s+share\s+certificate(?:s)?\b|\bduplicate\s+share\s+certificate\b|"
    r"\bclarification\b|\bcancellation\b|\bcancelled\b|\bterminated\b|\btermination\b)",
    re.IGNORECASE,
)

# Negative exclusion regex for order-win filtering backward compatibility
NEGATIVE_EXCLUSION_REGEX = re.compile(
    r"(\bcancellation\b|\bcancelled\b|\bterminated\b|\btermination\b|"
    r"\bshow\s+cause\b|\bpenalty\b|\bpenalties\b|\bclarification\b|\bcorrigendum\b|"
    r"\btrading\s+window\b|\bnewspaper\s+publication\b|\binvestor\s+meet\b|"
    r"\bloss\s+of\s+share\s+certificate\b)",
    re.IGNORECASE,
)

# Positive match keywords: order wins, tenders, LoA, LoI, EPC, L1 bidder, work orders
POSITIVE_ORDER_REGEX = re.compile(
    r"(\border(?:s)?\b|\btender(?:s)?\b|\bletter\s+of\s+award\b|\bloa\b|"
    r"\bletter\s+of\s+intent\b|\bloi\b|\bwork\s+order(?:s)?\b|\bepc\b|"
    r"\bl1\s+bidder\b|\bcontract(?:s)?\b)",
    re.IGNORECASE,
)

HIGH_PRIORITY_LOA_REGEX = re.compile(
    r"(\bletter\s+of\s+award\b|\bloa\b|\bl1\s+bidder\b)",
    re.IGNORECASE,
)

# Bidirectional BULLISH & BEARISH category regexes
BUYBACK_BONUS_REGEX = re.compile(
    r"(\bbuy\s*-?\s*back\b|\bbonus\s+(?:issue|shares|equity)\b|\bstock\s+split\b)",
    re.IGNORECASE,
)

RATING_UPGRADE_REGEX = re.compile(
    r"(?:\b(?:crisil|icra|care|fitch|moody|india\s+ratings|acuite|brickwork|credit\s+rating(?:s)?)\b.*?\bupgrad(?:e|ed)\b|"
    r"\bupgrad(?:e|ed)\b.*?\b(?:crisil|icra|care|fitch|credit\s+rating(?:s)?)\b|\brating\s+upgrad(?:e|ed)\b)",
    re.IGNORECASE | re.DOTALL,
)

STRATEGIC_MA_REGEX = re.compile(
    r"(\bacquisition\s+of\b|\bacquired\b|\bjoint\s+venture\b|\bstrategic\s+(?:partnership|alliance|tie-up)\b|"
    r"\bdefinitive\s+agreement\b|\busfda\s+(?:final\s+)?approval\b|\btentative\s+approval\s+from\s+usfda\b|"
    r"\b(?:zero|nil|0)\s+(?:form\s+483\s+)?observations\b|\beir\s+from\s+usfda\b)",
    re.IGNORECASE,
)

ZERO_OBSERVATIONS_BULLISH_REGEX = re.compile(
    r"\b(?:zero|nil|0|no)\s+(?:form\s+483\s+)?observations\b|\bform\s+483\s+with\s+(?:zero|nil|0)\s+observations\b",
    re.IGNORECASE,
)

RAID_DEFAULT_REGEX = re.compile(
    r"(\bincome\s+tax\s+(?:search|raid|survey)\b|\bit\s+raid\b|\bed\s+(?:raid|search)\b|"
    r"\benforcement\s+directorate\b|\bforensic\s+audit\b|\bdefault(?:ed)?\s+on\s+(?:payment|loan|debt|interest|repayment)\b|"
    r"\bwillful\s+defaulter\b|\binsolvency\b|\bcirp\b)",
    re.IGNORECASE,
)

REGULATORY_NEGATIVE_REGEX = re.compile(
    r"(\bform\s+483\b|\bimport\s+alert\b|\busfda\s+warning\s+letter\b|"
    r"\bsebi\s+(?:order|debar|restrain|adjudication)\b|"
    r"\blicense\s+(?:suspension|suspended|cancelled|revoked)\b|\bdebarred\b|\bblacklisted\b)",
    re.IGNORECASE,
)

RATING_DOWNGRADE_REGEX = re.compile(
    r"(?:\b(?:crisil|icra|care|fitch|moody|india\s+ratings|acuite|brickwork|credit\s+rating(?:s)?)\b.*?\bdowngrad(?:e|ed)\b|"
    r"\bdowngrad(?:e|ed)\b.*?\b(?:crisil|icra|care|fitch|credit\s+rating(?:s)?)\b|\brating\s+downgrad(?:e|ed)\b)",
    re.IGNORECASE | re.DOTALL,
)

# Regex patterns to extract INR deal values in Crores or Lakhs
CRORE_VALUE_REGEX = re.compile(
    r"(?:(?:rs\.?|inr|₹|worth|value\s+of|aggregating\s+to|amounting\s+to)\s*)?"
    r"(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?:cr\.?(?:ore(?:s)?)?|crore(?:s)?)\b",
    re.IGNORECASE,
)

LAKH_VALUE_REGEX = re.compile(
    r"(?:(?:rs\.?|inr|₹|worth|value\s+of|aggregating\s+to|amounting\s+to)\s*)?"
    r"(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?:lakh(?:s)?|lac(?:s)?)\b",
    re.IGNORECASE,
)

DEFAULT_BSE_TO_NSE_MAP: dict[str, str] = {
    "500114": "TITAN",
    "500510": "LT",
    "500103": "BHEL",
    "500049": "BEL",
    "541143": "HAL",
    "532898": "POWERGRID",
    "532555": "NTPC",
    "533278": "COALINDIA",
    "542649": "RVNL",
    "541956": "IRCON",
    "532947": "IRB",
    "532929": "BRIGADE",
    "532622": "GDL",
    "500400": "TATAPOWER",
    "532540": "TCS",
    "500209": "INFY",
    "500325": "RELIANCE",
    "532454": "BHARTIARTL",
    "532174": "ICICIBANK",
    "500180": "HDFCBANK",
    "500112": "SBIN",
    "532977": "BAJAJ-AUTO",
    "500034": "BAJFINANCE",
    "532921": "ADANIPORTS",
    "500251": "TRENT",
    "532811": "AHLUCONT",
    "532779": "TORNTPOWER",
    "532953": "VGUARD",
    "532868": "DLF",
    "532667": "SUZLON",
    "532659": "IDFC",
    "533148": "JSWENERGY",
    "532281": "HCLTECH",
    "507685": "WIPRO",
    "532648": "YESBANK",
    "540719": "SBILIFE",
    "543257": "IRFC",
    "542867": "CSBBANK",
    "533098": "NHPC",
    "533206": "SJVN",
    "532892": "MOTILALOFS",
    "532942": "KNRCON",
    "532652": "KTKBANK",
    "539336": "GUJGASLTD",
    "540575": "STARCEMENT",
    "532940": "JMC",
    "500295": "VEDL",
    "532755": "TECHM",
    "500520": "M&M",
    "532500": "MARUTI",
    "500875": "ITC",
    "524715": "SUNPHARMA",
    "500124": "DRREDDY",
    "500087": "CIPLA",
    "500257": "LUPIN",
    "524804": "AUROPHARMA",
}


class CatalystEvent:
    """
    Structured corporate catalyst event supporting both Bullish (`ORDER_WIN`, `BUYBACK_BONUS`,
    `RATING_UPGRADE`, `STRATEGIC_MA`) and Bearish (`REGULATORY_NEGATIVE`, `RAID_DEFAULT`,
    `RATING_DOWNGRADE`) SEBI Regulation 30 filings with market-cap materiality & F&O metadata.
    """

    def __init__(
        self,
        symbol: str,
        company_name: str = "",
        *args: Any,
        deal_value_cr: float = 0.0,
        headline: str = "",
        timestamp: str = "",
        source: str = "NSE",
        category: str = "ORDER_WIN",
        direction: str = "BULLISH",
        mcap_ratio_pct: float = 0.0,
        is_fno: bool = False,
        pdf_url: str = "",
        filing_id: str = "",
    ) -> None:
        self.symbol = str(symbol).strip().upper()
        self.company_name = str(company_name or self.symbol).strip()

        # Support both positional signatures:
        #   1) OrderAnnouncement(symbol, company_name, deal_value_cr, headline, timestamp[, source, category])
        #   2) CatalystEvent(symbol, company_name, category, direction, deal_value_cr, mcap_ratio_pct, is_fno, headline, pdf_url, filing_id)
        if args:
            if isinstance(args[0], (int, float)):
                deal_value_cr = float(args[0])
                if len(args) > 1:
                    headline = str(args[1])
                if len(args) > 2:
                    timestamp = str(args[2])
                if len(args) > 3:
                    source = str(args[3])
                if len(args) > 4:
                    category = str(args[4])
            elif isinstance(args[0], str):
                category = str(args[0])
                if len(args) > 1:
                    direction = str(args[1])
                if len(args) > 2:
                    deal_value_cr = float(args[2] or 0.0)
                if len(args) > 3:
                    mcap_ratio_pct = float(args[3] or 0.0)
                if len(args) > 4:
                    is_fno = bool(args[4])
                if len(args) > 5:
                    headline = str(args[5])
                if len(args) > 6:
                    pdf_url = str(args[6])
                if len(args) > 7:
                    filing_id = str(args[7])

        self.category = str(category or "ORDER_WIN").strip().upper()
        self.direction = str(direction or "BULLISH").strip().upper()
        self.deal_value_cr = round(float(deal_value_cr or 0.0), 2)
        self.mcap_ratio_pct = round(float(mcap_ratio_pct or 0.0), 2)
        self.is_fno = bool(is_fno)
        self.headline = str(headline or "").strip()
        self.timestamp = str(timestamp or datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")).strip()
        self.source = str(source or "NSE").strip().upper()
        self.pdf_url = str(pdf_url or "").strip()
        self.filing_id = str(filing_id or "").strip() or self._compute_filing_id()

    def _compute_filing_id(self) -> str:
        raw = f"{self.symbol}|{self.category}|{self.timestamp}|{self.headline[:100]}|{self.pdf_url}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @property
    def default_bias(self) -> str:
        return "SHORT" if self.direction == "BEARISH" else "LONG"

    @property
    def is_high_materiality(self) -> bool:
        return self.mcap_ratio_pct >= 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "company_name": self.company_name,
            "category": self.category,
            "direction": self.direction,
            "deal_value_cr": self.deal_value_cr,
            "mcap_ratio_pct": self.mcap_ratio_pct,
            "is_fno": self.is_fno,
            "headline": self.headline,
            "timestamp": self.timestamp,
            "source": self.source,
            "pdf_url": self.pdf_url,
            "filing_id": self.filing_id,
        }

    def __repr__(self) -> str:
        return (
            f"CatalystEvent(symbol={self.symbol!r}, category={self.category!r}, "
            f"direction={self.direction!r}, deal_value_cr={self.deal_value_cr}, "
            f"mcap_ratio_pct={self.mcap_ratio_pct}, is_fno={self.is_fno})"
        )


# Backward-compatible alias
OrderAnnouncement = CatalystEvent


def extract_deal_value_cr(text: str) -> float:
    """
    Extracts the largest monetary order value in INR Crores from an announcement or PDF text.
    Supports both Crore (`Rs. 450 Crore`, `INR 1,250.5 Cr`, `₹320 crores`) and
    Lakh (`Rs. 850 Lakhs` -> `8.50 Cr`) formats.
    """
    if not text:
        return 0.0

    best_cr = 0.0
    for match in CRORE_VALUE_REGEX.finditer(text):
        raw_num = match.group(1).replace(",", "").strip()
        try:
            val = float(raw_num)
            if 0.0 < val < 500000.0:
                best_cr = max(best_cr, val)
        except ValueError:
            continue

    for match in LAKH_VALUE_REGEX.finditer(text):
        raw_num = match.group(1).replace(",", "").strip()
        try:
            val_lakhs = float(raw_num)
            val_cr = round(val_lakhs / 100.0, 2)
            if 0.0 < val_cr < 500000.0:
                best_cr = max(best_cr, val_cr)
        except ValueError:
            continue

    return round(best_cr, 2)


# Spec alias
extract_order_value_cr = extract_deal_value_cr


def extract_pdf_text_from_bytes(pdf_bytes: bytes, max_pages: int = 2) -> str:
    """
    Extracts text from the first `max_pages` pages of an in-memory PDF byte buffer.
    Uses `pypdf.PdfReader` when available, with a fallback stream literal extractor.
    """
    if not pdf_bytes:
        return ""

    extracted_parts: list[str] = []
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        for page in list(reader.pages)[:max_pages]:
            txt = page.extract_text() or ""
            if txt.strip():
                extracted_parts.append(txt.strip())
        if extracted_parts:
            return "\n".join(extracted_parts)
    except Exception:
        pass

    # Fallback: extract printable ASCII text from PDF text objects `(...)`
    try:
        decoded = pdf_bytes.decode("latin-1", errors="ignore")
        literals = re.findall(r"\(([^()]{3,300})\)", decoded)
        if literals:
            return " ".join(literals)
    except Exception:
        pass
    return ""


def is_qualifying_order_announcement(
    text: str,
    min_order_value_cr: float = 25.0,
) -> tuple[bool, float]:
    """
    Evaluates whether a corporate filing headline/body qualifies as an actionable
    order win or government tender announcement.
    """
    if not text or not text.strip():
        return False, 0.0

    if NEGATIVE_EXCLUSION_REGEX.search(text):
        return False, 0.0

    if not POSITIVE_ORDER_REGEX.search(text):
        return False, 0.0

    deal_value_cr = extract_deal_value_cr(text)
    has_high_priority_loa = bool(HIGH_PRIORITY_LOA_REGEX.search(text))

    if deal_value_cr >= float(min_order_value_cr) or has_high_priority_loa:
        return True, deal_value_cr

    return False, deal_value_cr


def classify_catalyst_filing(
    text: str,
    min_order_value_cr: float = 25.0,
    allow_bearish: bool = True,
    allow_non_order_bullish: bool = True,
) -> tuple[bool, Optional[str], Optional[str], float]:
    """
    Classifies a corporate announcement (headline + optional PDF text) into:
      `(qualifies, category, direction, deal_value_cr)`
    Categories:
      - BULLISH: `ORDER_WIN`, `BUYBACK_BONUS`, `RATING_UPGRADE`, `STRATEGIC_MA`
      - BEARISH: `RAID_DEFAULT`, `REGULATORY_NEGATIVE`, `RATING_DOWNGRADE`
    """
    if not text or not text.strip():
        return False, None, None, 0.0

    if ROUTINE_EXCLUSION_REGEX.search(text):
        return False, None, None, 0.0

    deal_cr = extract_deal_value_cr(text)

    # Check if USFDA inspection explicitly had ZERO Form 483 observations (Bullish clearance, not Bearish!)
    if allow_non_order_bullish and ZERO_OBSERVATIONS_BULLISH_REGEX.search(text):
        return True, "STRATEGIC_MA", "BULLISH", deal_cr

    # Reject routine minor penalty / show-cause notices unless it's a major regulatory/RAID event
    if re.search(r"(\bshow\s+cause\b|\bpenalty\b|\bpenalties\b)", text, re.IGNORECASE):
        if not RAID_DEFAULT_REGEX.search(text) and not REGULATORY_NEGATIVE_REGEX.search(text):
            return False, None, None, 0.0

    # 1. Check BEARISH catalysts first (so "show cause notice / penalty on tender" is never misclassified as ORDER_WIN)
    if allow_bearish:
        if RAID_DEFAULT_REGEX.search(text):
            return True, "RAID_DEFAULT", "BEARISH", deal_cr
        if RATING_DOWNGRADE_REGEX.search(text):
            return True, "RATING_DOWNGRADE", "BEARISH", deal_cr
        if REGULATORY_NEGATIVE_REGEX.search(text):
            return True, "REGULATORY_NEGATIVE", "BEARISH", deal_cr
    else:
        if NEGATIVE_EXCLUSION_REGEX.search(text):
            return False, None, None, 0.0

    # 2. Check BULLISH non-order catalysts
    if allow_non_order_bullish:
        if BUYBACK_BONUS_REGEX.search(text):
            return True, "BUYBACK_BONUS", "BULLISH", deal_cr
        if RATING_UPGRADE_REGEX.search(text):
            return True, "RATING_UPGRADE", "BULLISH", deal_cr
        if STRATEGIC_MA_REGEX.search(text):
            # If an acquisition/M&A filing states a tiny deal value (< min_order_value_cr, e.g. ₹10 Cr or ₹22 Cr),
            # reject it so immaterial small-ticket SPV acquisitions don't pollute the focus list.
            if 0.0 < deal_cr < float(min_order_value_cr):
                return False, None, None, deal_cr
            return True, "STRATEGIC_MA", "BULLISH", deal_cr

    # 3. Check BULLISH ORDER_WIN
    if not NEGATIVE_EXCLUSION_REGEX.search(text) and POSITIVE_ORDER_REGEX.search(text):
        has_loa = bool(HIGH_PRIORITY_LOA_REGEX.search(text))
        if deal_cr >= float(min_order_value_cr) or has_loa:
            return True, "ORDER_WIN", "BULLISH", deal_cr

    return False, None, None, deal_cr


class NSEMasterStore:
    """
    Loads `config/nse_master.json` mapping `symbol -> {market_cap_cr, is_fno}`
    to compute deal materiality (`mcap_ratio_pct`) and F&O eligibility.
    """

    def __init__(self, path: str | Path = "config/nse_master.json") -> None:
        self.path = Path(path)
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {
                    str(k).strip().upper(): dict(v)
                    for k, v in raw.items()
                    if isinstance(v, dict)
                }
        except Exception:
            self._data = {}

    def get_symbol_meta(self, symbol: str) -> tuple[float, bool]:
        """Returns `(market_cap_cr, is_fno)` for `symbol`."""
        sym = symbol.strip().upper()
        entry = self._data.get(sym) or {}
        mcap = float(entry.get("market_cap_cr") or 0.0)
        is_fno = bool(entry.get("is_fno", False))
        return mcap, is_fno

    def compute_materiality(self, symbol: str, deal_value_cr: float) -> tuple[float, bool]:
        """Returns `(mcap_ratio_pct, is_fno)` for `symbol` and `deal_value_cr`."""
        mcap, is_fno = self.get_symbol_meta(symbol)
        if mcap > 0 and deal_value_cr > 0:
            ratio = round((float(deal_value_cr) / mcap) * 100.0, 2)
        else:
            ratio = 0.0
        return ratio, is_fno


class SeenFilingsStore:
    """
    Persists seen `filing_id` hashes in `state/seen_filings.json` (or `data/seen_filings.json`)
    so intraday 60-second polling never emits duplicate Telegram alerts for the same filing.
    Cleared daily at 15:35 IST.
    """

    def __init__(
        self,
        path: str | Path = "state/seen_filings.json",
        fallback_path: Optional[str | Path] = None,
    ) -> None:
        self.path = Path(path)
        self.fallback_path = Path(fallback_path) if fallback_path else Path("state/seen_filings.json")
        self._seen: set[str] = set()
        self._load()

    def _load(self) -> None:
        for candidate in (self.path, self.fallback_path):
            if candidate.exists():
                try:
                    raw = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("seen_ids"), list):
                        self._seen = {str(x) for x in raw["seen_ids"] if x}
                        return
                    if isinstance(raw, list):
                        self._seen = {str(x) for x in raw if x}
                        return
                except Exception:
                    continue

    def _save(self) -> None:
        payload = {
            "seen_ids": sorted(self._seen),
            "updated_at": datetime.now(IST).isoformat(),
        }
        for target in (self.path, self.fallback_path):
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                return
            except OSError:
                continue

    def is_seen(self, filing_id: str) -> bool:
        return str(filing_id) in self._seen

    def mark_seen(self, filing_id: str) -> None:
        fid = str(filing_id).strip()
        if fid and fid not in self._seen:
            self._seen.add(fid)
            self._save()

    def clear(self) -> None:
        self._seen.clear()
        self._save()


class WatchlistEntry(dict):
    """
    Dictionary representing a watchlist entry (`{"symbol": "BEL", "bias": "LONG", "is_fno": True, "category": "ORDER_WIN"}`)
    that also compares equal to its uppercase ticker string (`entry == "BEL"` / `"BEL" in entries`)
    so both directional dictionary consumers and string-list consumers work seamlessly.
    """

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return str(self.get("symbol", "")).strip().upper() == other.strip().upper()
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)


class WatchlistStore:
    """
    Atomic JSON manager for `config/watchlist.json` storing directional intent (`LONG`, `SHORT`, `BOTH`),
    F&O flag (`is_fno`), and catalyst category (`category`) alongside `core_stocks` and `news_stocks`.
    Automatically falls back to writable `state/watchlist.json` when `/app/config` is mounted read-only (`:ro`).
    """

    DEFAULT_CORE_STOCKS = ["RELIANCE", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "TRENT", "HAL"]

    def __init__(
        self,
        path: str | Path = "config/watchlist.json",
        default_core_stocks: Optional[list[str]] = None,
        fallback_path: Optional[str | Path] = None,
        nse_master: Optional[NSEMasterStore] = None,
    ) -> None:
        self.seed_path = Path(path)
        self.path = Path(path)
        self.fallback_path = Path(fallback_path) if fallback_path else Path("state/watchlist.json")
        self.nse_master = nse_master or NSEMasterStore()
        self.default_core = [s.strip().upper() for s in (default_core_stocks or self.DEFAULT_CORE_STOCKS) if s.strip()]
        self._memory_state: Optional[dict[str, Any]] = None
        self.logger = logging.getLogger("Data.WatchlistStore")
        self._ensure_initialized()

    def _normalize_entry(
        self,
        item: Any,
        default_bias: str = "BOTH",
        default_category: Optional[str] = None,
    ) -> Optional[WatchlistEntry]:
        if isinstance(item, dict):
            sym = str(item.get("symbol", "")).strip().upper()
            if not sym:
                return None
            bias = str(item.get("bias") or default_bias).strip().upper()
            if bias not in {"LONG", "SHORT", "BOTH"}:
                bias = default_bias
            _, master_fno = self.nse_master.get_symbol_meta(sym)
            is_fno = bool(item.get("is_fno", master_fno))
            entry_dict: dict[str, Any] = {
                "symbol": sym,
                "bias": bias,
                "is_fno": is_fno,
            }
            cat = item.get("category") or default_category
            if cat:
                entry_dict["category"] = str(cat).strip().upper()
            return WatchlistEntry(entry_dict)

        if isinstance(item, str):
            sym = item.strip().upper()
            if not sym:
                return None
            _, is_fno = self.nse_master.get_symbol_meta(sym)
            entry_dict = {
                "symbol": sym,
                "bias": default_bias,
                "is_fno": is_fno,
            }
            if default_category:
                entry_dict["category"] = default_category
            return WatchlistEntry(entry_dict)
        return None

    def _dedup_entries(
        self,
        items: list[Any],
        default_bias: str = "BOTH",
        default_category: Optional[str] = None,
    ) -> list[WatchlistEntry]:
        by_sym: dict[str, WatchlistEntry] = {}
        for item in items or []:
            entry = self._normalize_entry(item, default_bias=default_bias, default_category=default_category)
            if entry is not None:
                by_sym[entry["symbol"]] = entry
        return list(by_sym.values())

    def _default_payload(self) -> dict[str, Any]:
        return {
            "core_stocks": self._dedup_entries(self.default_core, default_bias="BOTH"),
            "news_stocks": [],
            "news_details": [],
            "pending_news_stocks": [],
            "pending_news_details": [],
            "paused": False,
            "updated_at": datetime.now(IST).isoformat(),
        }

    def _ensure_initialized(self) -> None:
        if self.fallback_path.exists() and self.fallback_path != self.path:
            self.path = self.fallback_path
            return
        if self.path.exists():
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.save(self._default_payload())
        except OSError:
            self._switch_to_fallback_and_save(self._default_payload())

    def _switch_to_fallback_and_save(self, normalized: dict[str, Any]) -> dict[str, Any]:
        self._memory_state = normalized
        if self.path != self.fallback_path:
            self.logger.info(
                "Config directory '%s' is read-only; persisting dynamic watchlist to writable '%s'",
                self.path.parent,
                self.fallback_path,
            )
            self.path = self.fallback_path
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._write_atomic(self.path, normalized)
        except OSError as exc:
            self.logger.warning("Fallback watchlist path '%s' not writable (%s); keeping in memory.", self.path, exc)
        return normalized

    @staticmethod
    def _write_atomic(target_path: Path, normalized: dict[str, Any]) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(target_path.parent),
            prefix=".watchlist_tmp_",
            suffix=".json",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(normalized, f, indent=2)
            os.replace(tmp_path, target_path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

    def load(self) -> dict[str, Any]:
        """Reads and normalizes the watchlist JSON structure without mutating read-only mounts."""
        raw: dict[str, Any] = {}
        read_candidates = []
        if self.fallback_path.exists():
            read_candidates.append(self.fallback_path)
        if self.path.exists() and self.path not in read_candidates:
            read_candidates.append(self.path)
        if self.seed_path.exists() and self.seed_path not in read_candidates:
            read_candidates.append(self.seed_path)

        for candidate in read_candidates:
            try:
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
                    break
            except Exception:
                continue

        if not raw and self._memory_state is not None:
            raw = dict(self._memory_state)
        elif not raw:
            raw = self._default_payload()

        core_entries = self._dedup_entries(raw.get("core_stocks") or [], default_bias="BOTH")
        news_entries = self._dedup_entries(
            raw.get("news_stocks") or [],
            default_bias="LONG",
            default_category="ORDER_WIN",
        )
        details = raw.get("news_details") if isinstance(raw.get("news_details"), list) else []
        pending = [
            str(s.get("symbol") if isinstance(s, dict) else s).strip().upper()
            for s in (raw.get("pending_news_stocks") or [])
            if str(s.get("symbol") if isinstance(s, dict) else s).strip()
        ]
        pending_details = raw.get("pending_news_details") if isinstance(raw.get("pending_news_details"), list) else []
        paused = bool(raw.get("paused", False))
        return {
            "core_stocks": core_entries,
            "news_stocks": news_entries,
            "news_details": details,
            "pending_news_stocks": list(dict.fromkeys(pending)),
            "pending_news_details": pending_details,
            "paused": paused,
            "updated_at": raw.get("updated_at") or datetime.now(IST).isoformat(),
        }

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        """Atomically writes the normalized watchlist dictionary to disk, falling back to `state/` if `config/` is `:ro`."""
        core_entries = self._dedup_entries(data.get("core_stocks") or [], default_bias="BOTH")
        news_entries = self._dedup_entries(
            data.get("news_stocks") or [],
            default_bias="LONG",
            default_category="ORDER_WIN",
        )
        pending = [
            str(s.get("symbol") if isinstance(s, dict) else s).strip().upper()
            for s in (data.get("pending_news_stocks") or [])
            if str(s.get("symbol") if isinstance(s, dict) else s).strip()
        ]
        normalized = {
            "core_stocks": core_entries,
            "news_stocks": news_entries,
            "news_details": data.get("news_details") if isinstance(data.get("news_details"), list) else [],
            "pending_news_stocks": list(dict.fromkeys(pending)),
            "pending_news_details": (
                data.get("pending_news_details") if isinstance(data.get("pending_news_details"), list) else []
            ),
            "paused": bool(data.get("paused", False)),
            "updated_at": datetime.now(IST).isoformat(),
        }
        self._memory_state = normalized
        try:
            self._write_atomic(self.path, normalized)
            return normalized
        except OSError:
            return self._switch_to_fallback_and_save(normalized)

    def get_core_symbols(self) -> list[str]:
        state = self.load()
        return [str(e["symbol"]) for e in state["core_stocks"]]

    def get_news_symbols(self) -> list[str]:
        state = self.load()
        return [str(e["symbol"]) for e in state["news_stocks"]]

    def get_active_watchlist(self) -> list[str]:
        """Returns the deduplicated union of `core_stocks + news_stocks` symbol strings preserving order."""
        return list(dict.fromkeys(self.get_core_symbols() + self.get_news_symbols()))

    def get_stock_bias(self, symbol: str) -> str:
        """Returns the configured directional bias (`LONG`, `SHORT`, or `BOTH`) for `symbol`."""
        sym = symbol.strip().upper()
        state = self.load()
        for entry in state["news_stocks"]:
            if entry["symbol"] == sym:
                return str(entry.get("bias", "LONG")).upper()
        for entry in state["core_stocks"]:
            if entry["symbol"] == sym:
                return str(entry.get("bias", "BOTH")).upper()
        return "BOTH"

    def is_news_only_stock(self, symbol: str) -> bool:
        """Returns True if `symbol` is present in `news_stocks`."""
        sym = symbol.strip().upper()
        return sym in self.get_news_symbols()

    def add_core_stock(self, symbol: str, bias: str = "BOTH") -> dict[str, Any]:
        """Appends `symbol` to `core_stocks` if not already present."""
        sym = symbol.strip().upper()
        state = self.load()
        if sym and sym not in [e["symbol"] for e in state["core_stocks"]]:
            _, is_fno = self.nse_master.get_symbol_meta(sym)
            state["core_stocks"].append(
                WatchlistEntry({"symbol": sym, "bias": bias.upper(), "is_fno": is_fno})
            )
        return self.save(state)

    def approve_catalyst_stock(
        self,
        symbol: str,
        bias: str = "LONG",
        category: str = "ORDER_WIN",
        is_fno: Optional[bool] = None,
    ) -> dict[str, Any]:
        """
        Directly writes an approved catalyst stock with chosen directional `bias` (`LONG` or `SHORT`)
        to `news_stocks` in `config/watchlist.json` (used by 1-tap Telegram Inline Keyboard callbacks).
        """
        sym = symbol.strip().upper()
        clean_bias = bias.strip().upper() if bias.strip().upper() in {"LONG", "SHORT", "BOTH"} else "LONG"
        state = self.load()
        if is_fno is None:
            _, resolved_fno = self.nse_master.get_symbol_meta(sym)
        else:
            resolved_fno = bool(is_fno)

        # Resolve category from pending_news_details if available
        resolved_cat = category.strip().upper() if category else "ORDER_WIN"
        matched_detail: Optional[dict[str, Any]] = None
        for d in state.get("pending_news_details") or []:
            if str(d.get("symbol", "")).strip().upper() == sym:
                matched_detail = dict(d)
                if not category and d.get("category"):
                    resolved_cat = str(d["category"]).strip().upper()
                break

        new_entry = WatchlistEntry(
            {
                "symbol": sym,
                "bias": clean_bias,
                "is_fno": resolved_fno,
                "category": resolved_cat,
            }
        )
        news_list = [e for e in state["news_stocks"] if e["symbol"] != sym]
        news_list.append(new_entry)
        state["news_stocks"] = news_list

        details = [
            d for d in (state.get("news_details") or []) if str(d.get("symbol", "")).strip().upper() != sym
        ]
        if matched_detail:
            matched_detail["bias"] = clean_bias
            details.append(matched_detail)
        else:
            details.append(
                {
                    "symbol": sym,
                    "bias": clean_bias,
                    "category": resolved_cat,
                    "is_fno": resolved_fno,
                    "deal_value_cr": 0.0,
                    "headline": f"Approved {clean_bias} catalyst ({resolved_cat})",
                    "source": "NSE",
                }
            )
        state["news_details"] = details
        state["pending_news_stocks"] = [s for s in state.get("pending_news_stocks", []) if s != sym]
        state["pending_news_details"] = [
            d for d in state.get("pending_news_details", []) if str(d.get("symbol", "")).strip().upper() != sym
        ]
        return self.save(state)

    def ignore_catalyst_stock(self, symbol: str) -> dict[str, Any]:
        """Removes `symbol` from `pending_news_stocks` when ignored via Telegram callback."""
        sym = symbol.strip().upper()
        state = self.load()
        state["pending_news_stocks"] = [s for s in state.get("pending_news_stocks", []) if s != sym]
        state["pending_news_details"] = [
            d for d in state.get("pending_news_details", []) if str(d.get("symbol", "")).strip().upper() != sym
        ]
        return self.save(state)

    def remove_stock(self, symbol: str) -> dict[str, Any]:
        """Removes `symbol` from both `core_stocks` and `news_stocks` (and pending)."""
        sym = symbol.strip().upper()
        state = self.load()
        state["core_stocks"] = [e for e in state["core_stocks"] if e["symbol"] != sym]
        state["news_stocks"] = [e for e in state["news_stocks"] if e["symbol"] != sym]
        state["news_details"] = [
            d for d in state["news_details"] if str(d.get("symbol", "")).strip().upper() != sym
        ]
        state["pending_news_stocks"] = [s for s in state.get("pending_news_stocks", []) if s != sym]
        state["pending_news_details"] = [
            d for d in state.get("pending_news_details", []) if str(d.get("symbol", "")).strip().upper() != sym
        ]
        return self.save(state)

    def stage_pending_news_stocks(self, announcements: list[CatalystEvent]) -> dict[str, Any]:
        """Stages shortlisted announcements as pending user YES/NO or 1-tap inline approval in Telegram."""
        state = self.load()
        existing_pending = {str(d.get("symbol", "")).strip().upper(): d for d in (state.get("pending_news_details") or [])}
        for a in announcements:
            sym = a.symbol.strip().upper()
            if sym:
                existing_pending[sym] = a.to_dict()
        state["pending_news_stocks"] = list(existing_pending.keys())
        state["pending_news_details"] = list(existing_pending.values())
        return self.save(state)

    def approve_pending_news_stocks(
        self,
        symbols: Optional[list[str]] = None,
        bias_override: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Moves pending news stocks into active `news_stocks` (optionally filtered to `symbols`)
        and clears the approved items from the pending queue.
        """
        state = self.load()
        pending_details = list(state.get("pending_news_details") or [])
        pending_syms = list(state.get("pending_news_stocks") or [])
        filter_set = {s.strip().upper() for s in symbols if s.strip()} if symbols else None

        approved_details: list[dict[str, Any]] = []
        remaining_details: list[dict[str, Any]] = []
        remaining_syms: list[str] = []

        if pending_details:
            for d in pending_details:
                sym = str(d.get("symbol", "")).strip().upper()
                if not sym:
                    continue
                if filter_set is None or sym in filter_set:
                    approved_details.append(d)
                else:
                    remaining_details.append(d)
                    remaining_syms.append(sym)
        elif pending_syms:
            for sym in pending_syms:
                if filter_set is None or sym in filter_set:
                    _, is_fno = self.nse_master.get_symbol_meta(sym)
                    approved_details.append(
                        {
                            "symbol": sym,
                            "category": "ORDER_WIN",
                            "direction": "BULLISH",
                            "is_fno": is_fno,
                            "deal_value_cr": 0.0,
                            "headline": "Approved pre-market stock",
                            "source": "NSE",
                        }
                    )
                else:
                    remaining_syms.append(sym)

        existing_news = list(state.get("news_stocks") or [])
        existing_details = list(state.get("news_details") or [])
        news_by_sym = {e["symbol"]: e for e in existing_news}
        detail_by_sym = {str(d.get("symbol", "")).strip().upper(): d for d in existing_details}

        for d in approved_details:
            sym = str(d.get("symbol", "")).strip().upper()
            direction = str(d.get("direction", "BULLISH")).upper()
            default_b = "SHORT" if direction == "BEARISH" else "LONG"
            bias = (bias_override or d.get("bias") or default_b).strip().upper()
            cat = str(d.get("category") or "ORDER_WIN").strip().upper()
            _, master_fno = self.nse_master.get_symbol_meta(sym)
            is_fno = bool(d.get("is_fno", master_fno))
            news_by_sym[sym] = WatchlistEntry(
                {
                    "symbol": sym,
                    "bias": bias,
                    "is_fno": is_fno,
                    "category": cat,
                }
            )
            d_copy = dict(d)
            d_copy["bias"] = bias
            d_copy["is_fno"] = is_fno
            detail_by_sym[sym] = d_copy

        state["news_stocks"] = list(news_by_sym.values())
        state["news_details"] = list(detail_by_sym.values())
        state["pending_news_stocks"] = remaining_syms
        state["pending_news_details"] = remaining_details
        self.save(state)
        return approved_details

    def reject_pending_news_stocks(self) -> list[str]:
        """Clears pending news stocks when user replies NO in Telegram."""
        state = self.load()
        rejected = list(state.get("pending_news_stocks") or [])
        state["pending_news_stocks"] = []
        state["pending_news_details"] = []
        self.save(state)
        return rejected

    def update_news_stocks(self, announcements: list[CatalystEvent]) -> dict[str, Any]:
        """Updates `news_stocks` and `news_details` directly from `CatalystEvent` objects."""
        state = self.load()
        entries: list[WatchlistEntry] = []
        for a in announcements:
            sym = a.symbol.strip().upper()
            if not sym:
                continue
            _, master_fno = self.nse_master.get_symbol_meta(sym)
            entries.append(
                WatchlistEntry(
                    {
                        "symbol": sym,
                        "bias": a.default_bias,
                        "is_fno": bool(a.is_fno or master_fno),
                        "category": a.category,
                    }
                )
            )
        state["news_stocks"] = self._dedup_entries(entries)
        state["news_details"] = [a.to_dict() for a in announcements]
        state["pending_news_stocks"] = []
        state["pending_news_details"] = []
        return self.save(state)

    def reset_news_stocks(self) -> dict[str, Any]:
        """Clears temporary `news_stocks`, `news_details`, and `pending_news_stocks` back to `[]` while preserving `core_stocks`."""
        state = self.load()
        state["news_stocks"] = []
        state["news_details"] = []
        state["pending_news_stocks"] = []
        state["pending_news_details"] = []
        return self.save(state)


class OrderWinScanner:
    """
    Bidirectional Real-Time SEBI Regulation 30 Catalyst & Order-Win Engine for NSE and BSE.
    Supports:
      - BULLISH catalysts (`ORDER_WIN`, `BUYBACK_BONUS`, `RATING_UPGRADE`, `STRATEGIC_MA`)
      - BEARISH catalysts (`REGULATORY_NEGATIVE`, `RAID_DEFAULT`, `RATING_DOWNGRADE`)
      - In-memory PDF attachment download & 2-page text extraction (`pypdf`)
      - Market-cap materiality scoring (`mcap_ratio_pct`) & F&O enrichment (`config/nse_master.json`)
      - Seen-filing hash deduplication (`SeenFilingsStore`)
    """

    NSE_BASE_URL = "https://www.nseindia.com"
    NSE_ANNOUNCEMENTS_URL = "https://www.nseindia.com/api/corporate-announcements"
    BSE_ANNOUNCEMENTS_URL = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements",
        "Connection": "keep-alive",
    }

    # Specific catalyst keywords that warrant downloading an attached PDF when deal value is not already in the headline
    PDF_TRIAGE_REGEX = re.compile(
        r"(\border(?:s)?\b|\btender(?:s)?\b|\bcontract(?:s)?\b|\bloa\b|\bloi\b|\bletter\s+of\s+award\b|"
        r"\bletter\s+of\s+intent\b|\bwork\s+order(?:s)?\b|\bepc\b|\bl1\s+bidder\b|"
        r"\bacquisition\b|\bacquired\b|\bjoint\s+venture\b|\bupgrad|\bdowngrad|"
        r"\bbuy\s*-?\s*back\b|\bbonus\b|\busfda\b|\bform\s+483\b|\bimport\s+alert\b|\bsebi\b|\braid\b|\bsearch\b|\bforensic\s+audit\b)",
        re.IGNORECASE,
    )

    SLM_CATALYST_PROMPT = """You are a senior Indian stock market SEBI Regulation 30 corporate filing analyst.
Analyze the corporate announcement snippet and return a single valid JSON object (no markdown fences) verifying whether it is a genuinely actionable stock catalyst.

RULES:
- Set "qualifies": false if the company only SUBMITTED A BID (not won yet), or if it is a routine court/tax dismissal, routine compliance notice, or non-material update.
- Set "qualifies": true if it is a genuine order/tender win (LoA, LoI, L1 bidder, work order), buyback/bonus, credit rating upgrade/downgrade, M&A/USFDA approval (including ZERO Form 483 observations = BULLISH), or adverse USFDA Form 483 observations / Import Alert / SEBI penalty / IT or ED raid (= BEARISH).
- Extract "deal_value_cr" in INR Crores as a number (convert Lakh to Crore by dividing by 100; convert word amounts like "Five Hundred Crores" to 500.0; 0.0 if none).
- Write a crisp 1-sentence trader "summary" (max 140 chars).

JSON Schema:
{
  "qualifies": true,
  "direction": "BULLISH",
  "category": "ORDER_WIN",
  "deal_value_cr": 480.0,
  "summary": "Won ₹480 Cr defence radar LoA from Ministry of Defence."
}"""

    def __init__(
        self,
        min_order_value_cr: float = 25.0,
        max_shortlisted_stocks: int = 5,
        bse_to_nse_map: Optional[dict[str, str]] = None,
        http_client: Optional[httpx.Client] = None,
        nse_master: Optional[NSEMasterStore] = None,
        seen_store: Optional[SeenFilingsStore] = None,
        enable_pdf_parsing: bool = True,
        use_slm: bool = False,
        ollama_url: Optional[str] = None,
        slm_model: Optional[str] = None,
        max_retries: int = 3,
        backoff_seconds: float = 0.5,
    ) -> None:
        self.min_order_value_cr = float(min_order_value_cr)
        self.max_shortlisted_stocks = max(1, int(max_shortlisted_stocks))
        self.bse_to_nse_map = dict(DEFAULT_BSE_TO_NSE_MAP)
        if bse_to_nse_map:
            for k, v in bse_to_nse_map.items():
                self.bse_to_nse_map[str(k).strip()] = str(v).strip().upper()
        self.nse_master = nse_master or NSEMasterStore()
        self.seen_store = seen_store
        self.enable_pdf_parsing = bool(enable_pdf_parsing)
        self.use_slm = bool(use_slm)
        raw_ollama = ollama_url or os.getenv("OLLAMA_HOST") or os.getenv("OLLAMA_URL") or "http://localhost:11434"
        self.ollama_url = str(raw_ollama).rstrip("/")
        self.slm_model = str(slm_model or os.getenv("SLM_MODEL") or "qwen2.5:1.5b").strip()
        self.max_retries = max(1, int(max_retries))
        self.backoff_seconds = float(backoff_seconds)
        self.max_pdf_downloads_per_scan: int = 40
        self._pdf_downloads_in_scan: int = 0
        self._pdf_cache: dict[str, str] = {}
        self.logger = logging.getLogger("Data.NewsScanner")
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(
            headers=self.DEFAULT_HEADERS,
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            try:
                self._http.close()
            except Exception:
                pass

    def _init_nse_cookies(self) -> bool:
        """Initializes NSE session cookies with retry backoff on 401/403."""
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._http.get(self.NSE_BASE_URL, headers=self.DEFAULT_HEADERS)
                if resp.status_code == 200:
                    return True
                if resp.status_code in {401, 403} and attempt < self.max_retries:
                    time.sleep(self.backoff_seconds * attempt)
            except Exception as exc:
                self.logger.debug("NSE cookie warmup attempt %d/%d failed: %s", attempt, self.max_retries, exc)
                if attempt < self.max_retries:
                    time.sleep(self.backoff_seconds * attempt)
        return False

    def fetch_pdf_text(self, pdf_url: str, max_pages: int = 2) -> str:
        """
        Downloads a corporate filing PDF attachment in memory (`timeout=6.0s`) with
        automatic retry & exponential backoff on transient timeouts or CDN rate-limits (403/429/5xx),
        and extracts text from the first 2 pages.
        """
        if not pdf_url or not self.enable_pdf_parsing:
            return ""
        url = pdf_url.strip()
        if not url.startswith("http"):
            url = f"https://nsearchives.nseindia.com/corporate/ixbrl/{url.lstrip('/')}"
        if url in self._pdf_cache:
            return self._pdf_cache[url]

        pdf_retries = min(2, self.max_retries)
        for attempt in range(1, pdf_retries + 1):
            try:
                resp = self._http.get(url, headers=self.DEFAULT_HEADERS, timeout=6.0)
                if resp.status_code == 200 and resp.content:
                    txt = extract_pdf_text_from_bytes(resp.content, max_pages=max_pages)
                    if txt:
                        self._pdf_cache[url] = txt
                    return txt
                if resp.status_code in {401, 403, 429, 500, 502, 503, 504} and attempt < pdf_retries:
                    time.sleep(self.backoff_seconds * attempt)
                    continue
                break
            except (httpx.TimeoutException, httpx.TransportError, Exception) as exc:
                self.logger.debug(
                    "PDF fetch attempt %d/%d failed for %s: %s",
                    attempt,
                    pdf_retries,
                    url,
                    exc,
                )
                if attempt < pdf_retries:
                    time.sleep(self.backoff_seconds * attempt)
        return ""

    def fetch_nse_announcements(
        self,
        from_date: date,
        to_date: date,
    ) -> list[dict[str, Any]]:
        """Fetches corporate equity announcements from NSE for `[from_date, to_date]`."""
        self._init_nse_cookies()
        params = {
            "index": "equities",
            "from_date": from_date.strftime("%d-%m-%Y"),
            "to_date": to_date.strftime("%d-%m-%Y"),
        }
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._http.get(
                    self.NSE_ANNOUNCEMENTS_URL,
                    params=params,
                    headers=self.DEFAULT_HEADERS,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, list):
                        return payload
                    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                        return payload["data"]
                    return []
                if resp.status_code in {401, 403} and attempt < self.max_retries:
                    self._init_nse_cookies()
                    time.sleep(self.backoff_seconds * attempt)
                else:
                    break
            except Exception as exc:
                self.logger.warning(
                    "NSE corporate announcements fetch attempt %d/%d failed: %s",
                    attempt,
                    self.max_retries,
                    exc,
                )
                if attempt < self.max_retries:
                    time.sleep(self.backoff_seconds * attempt)
        return []

    def fetch_bse_announcements(
        self,
        from_date: date,
        to_date: date,
    ) -> list[dict[str, Any]]:
        """Fetches corporate filings from BSE API."""
        bse_headers = dict(self.DEFAULT_HEADERS)
        bse_headers["Referer"] = "https://www.bseindia.com/"
        bse_headers["Origin"] = "https://www.bseindia.com"
        params = {
            "pageno": 1,
            "strCat": "Company Update",
            "strPrevDate": from_date.strftime("%Y%m%d"),
            "strScrip": "",
            "strSearch": "P",
            "strToDate": to_date.strftime("%Y%m%d"),
            "strType": "C",
            "subcategory": "Award of Order / Receipt of Order",
        }
        try:
            resp = self._http.get(
                self.BSE_ANNOUNCEMENTS_URL,
                params=params,
                headers=bse_headers,
            )
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and isinstance(payload.get("Table"), list):
                    return payload["Table"]
                if isinstance(payload, list):
                    return payload
        except Exception as exc:
            self.logger.warning("BSE corporate announcements fetch failed: %s", exc)
        return []

    def _resolve_bse_symbol(self, item: dict[str, Any]) -> Optional[str]:
        """Maps a BSE announcement record to an NSE ticker symbol if possible."""
        explicit_sym = str(item.get("symbol") or item.get("NSE_SYMBOL") or "").strip().upper()
        if explicit_sym and explicit_sym.replace("-", "").replace("&", "").isalnum():
            return explicit_sym

        scrip_code = str(item.get("SCRIP_CD") or item.get("scrip_cd") or "").strip()
        if scrip_code in self.bse_to_nse_map:
            return self.bse_to_nse_map[scrip_code]

        return None

    def analyze_filing_with_ollama(
        self,
        symbol: str,
        text: str,
        regex_category: str,
        regex_direction: str,
        regex_deal_cr: float,
    ) -> Optional[dict[str, Any]]:
        """
        Stage-2 Local Ollama SLM (`qwen2.5:1.5b`) verification & summarization for filings
        that passed Stage-1 regex triage:
          - Filters out false-positive phrasing (e.g. 'submitted a bid for a tender' vs actual win).
          - Resolves nuanced polarity (e.g. 'zero Form 483 observations' -> BULLISH).
          - Extracts deal values written in prose/words inside Regulation 30 PDFs.
          - Generates a clean 1-line trader summary for the Telegram card.
        Falls back cleanly to `None` (keeping deterministic regex output) if Ollama is offline.
        """
        if not self.use_slm:
            return None

        snippet = text[:1600].strip()
        user_prompt = (
            f"Symbol: {symbol}\n"
            f"Initial Triage: direction={regex_direction}, category={regex_category}, deal_cr={regex_deal_cr}\n"
            f"Filing Text: {snippet}"
        )
        payload = {
            "model": self.slm_model,
            "messages": [
                {"role": "system", "content": self.SLM_CATALYST_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1, "num_predict": 160},
        }
        try:
            resp = self._http.post(f"{self.ollama_url}/api/chat", json=payload, timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                raw_content = str(data.get("message", {}).get("content", "")).strip()
                match = re.search(r"(\{.*\})", raw_content, re.DOTALL)
                cleaned = match.group(1) if match else raw_content
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    return parsed
        except Exception as exc:
            self.logger.debug("Ollama SLM filing verification skipped/fallback for %s: %s", symbol, exc)
        return None

    def _evaluate_raw_filing(
        self,
        sym: str,
        company: str,
        subject: str,
        body: str,
        pdf_url: str,
        ts_str: str,
        source: str,
    ) -> Optional[CatalystEvent]:
        combined_text = f"{subject} — {body}".strip(" —")
        if ROUTINE_EXCLUSION_REGEX.search(combined_text):
            return None

        qualifies, category, direction, deal_cr = classify_catalyst_filing(
            combined_text,
            min_order_value_cr=self.min_order_value_cr,
        )

        # Download attached PDF if headline mentions an order/contract/catalyst keyword AND deal_cr is still below min_order_value_cr
        # (even if `qualifies` was already True via LoA/L1 keyword, we still need the ₹ Crore value from the PDF to rank it properly!)
        pdf_text = ""
        if (
            deal_cr < self.min_order_value_cr
            and pdf_url
            and self.enable_pdf_parsing
            and self._pdf_downloads_in_scan < self.max_pdf_downloads_per_scan
            and self.PDF_TRIAGE_REGEX.search(combined_text)
        ):
            self._pdf_downloads_in_scan += 1
            pdf_text = self.fetch_pdf_text(pdf_url, max_pages=2)
            if pdf_text:
                combined_text = f"{combined_text} {pdf_text}".strip()
                qualifies, category, direction, deal_cr = classify_catalyst_filing(
                    combined_text,
                    min_order_value_cr=self.min_order_value_cr,
                )

        if not qualifies or not category or not direction:
            return None

        headline = body if body else (subject or pdf_text[:160])

        # Stage-2 Local Ollama SLM verification & 1-sentence summarization (when use_slm=True)
        slm_verdict = self.analyze_filing_with_ollama(
            symbol=sym,
            text=combined_text,
            regex_category=category,
            regex_direction=direction,
            regex_deal_cr=deal_cr,
        )
        if isinstance(slm_verdict, dict):
            if slm_verdict.get("qualifies") is False:
                self.logger.info("Ollama SLM rejected false-positive filing for %s: %s", sym, headline[:100])
                return None
            slm_dir = str(slm_verdict.get("direction") or "").strip().upper()
            if slm_dir in {"BULLISH", "BEARISH"}:
                direction = slm_dir
            slm_cat = str(slm_verdict.get("category") or "").strip().upper()
            valid_cats = {
                "ORDER_WIN",
                "BUYBACK_BONUS",
                "RATING_UPGRADE",
                "STRATEGIC_MA",
                "REGULATORY_NEGATIVE",
                "RAID_DEFAULT",
                "RATING_DOWNGRADE",
            }
            if slm_cat in valid_cats:
                category = slm_cat
            try:
                slm_deal = float(slm_verdict.get("deal_value_cr") or 0.0)
                if slm_deal > deal_cr:
                    deal_cr = round(slm_deal, 2)
            except (TypeError, ValueError):
                pass
            slm_summary = str(slm_verdict.get("summary") or "").strip()
            if slm_summary:
                headline = slm_summary

        if len(headline) > 180:
            headline = headline[:177].rstrip() + "..."

        mcap_ratio_pct, is_fno = self.nse_master.compute_materiality(sym, deal_cr)
        event = CatalystEvent(
            symbol=sym,
            company_name=company,
            category=category,
            direction=direction,
            deal_value_cr=deal_cr,
            mcap_ratio_pct=mcap_ratio_pct,
            is_fno=is_fno,
            headline=headline,
            timestamp=ts_str or datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
            source=source,
            pdf_url=pdf_url,
        )
        return event

    def parse_announcements(
        self,
        nse_raw: list[dict[str, Any]],
        bse_raw: Optional[list[dict[str, Any]]] = None,
        skip_seen: bool = False,
    ) -> list[CatalystEvent]:
        """
        Filters, extracts deal values (from headline + optional PDF attachment), classifies
        into Bullish/Bearish categories, enriches with market-cap materiality (`mcap_ratio_pct`)
        and `is_fno`, deduplicates by NSE symbol, and ranks top `max_shortlisted_stocks`.
        """
        best_by_symbol: dict[str, CatalystEvent] = {}
        self._pdf_downloads_in_scan = 0

        # Pre-fetch candidate PDFs concurrently across 8 worker threads so 20+ PDFs extract in ~2-3 seconds total
        if self.enable_pdf_parsing and type(self._http) is httpx.Client:
            candidate_urls: list[str] = []
            for item in (nse_raw or []):
                if not isinstance(item, dict):
                    continue
                subj = str(item.get("desc") or item.get("subject") or "").strip()
                body = str(item.get("attchmntText") or item.get("details") or item.get("headline") or "").strip()
                pdf_u = str(item.get("attchmntFile") or item.get("pdf_url") or "").strip()
                comb = f"{subj} — {body}".strip(" —")
                if (
                    pdf_u
                    and not ROUTINE_EXCLUSION_REGEX.search(comb)
                    and extract_deal_value_cr(comb) < self.min_order_value_cr
                    and self.PDF_TRIAGE_REGEX.search(comb)
                ):
                    full_u = pdf_u if pdf_u.startswith("http") else f"https://nsearchives.nseindia.com/corporate/ixbrl/{pdf_u.lstrip('/')}"
                    if full_u not in self._pdf_cache and full_u not in candidate_urls:
                        candidate_urls.append(full_u)
                        if len(candidate_urls) >= self.max_pdf_downloads_per_scan:
                            break
            if len(candidate_urls) > 1:
                # Use 3 concurrent workers so NSE's Akamai CDN does not rate-limit burst connections
                with ThreadPoolExecutor(max_workers=min(3, len(candidate_urls))) as pool:
                    list(pool.map(self.fetch_pdf_text, candidate_urls))

        # 1. Process primary NSE corporate filings
        for item in nse_raw or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym or not sym.replace("-", "").replace("&", "").isalnum():
                continue

            company = str(item.get("sm_name") or item.get("companyName") or sym).strip()
            subject = str(item.get("desc") or item.get("subject") or "").strip()
            body = str(item.get("attchmntText") or item.get("details") or item.get("headline") or "").strip()
            pdf_url = str(item.get("attchmntFile") or item.get("pdf_url") or "").strip()
            ts_str = str(item.get("an_dt") or item.get("sort_date") or item.get("timestamp") or "").strip()

            event = self._evaluate_raw_filing(
                sym=sym,
                company=company,
                subject=subject,
                body=body,
                pdf_url=pdf_url,
                ts_str=ts_str,
                source="NSE",
            )
            if event is None:
                continue
            if skip_seen and self.seen_store is not None and self.seen_store.is_seen(event.filing_id):
                continue

            existing = best_by_symbol.get(sym)
            if existing is None or (event.deal_value_cr, event.mcap_ratio_pct) > (
                existing.deal_value_cr,
                existing.mcap_ratio_pct,
            ):
                best_by_symbol[sym] = event

        # 2. Process supplemental BSE corporate filings
        for item in bse_raw or []:
            if not isinstance(item, dict):
                continue
            sym = self._resolve_bse_symbol(item)
            if not sym:
                continue

            company = str(item.get("SLONGNAME") or item.get("company_name") or sym).strip()
            subject = str(item.get("SUBCATNAME") or item.get("NEWSSUB") or "Award of Order").strip()
            body = str(item.get("HEADLINE") or item.get("MORE") or item.get("NEWSSUB") or "").strip()
            pdf_url = str(item.get("ATTACHMENTNAME") or item.get("pdf_url") or "").strip()
            if pdf_url and not pdf_url.startswith("http"):
                pdf_url = f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{pdf_url}"
            ts_str = str(item.get("NEWS_DT") or item.get("DT_TM") or item.get("timestamp") or "").strip()

            event = self._evaluate_raw_filing(
                sym=sym,
                company=company,
                subject=subject,
                body=body,
                pdf_url=pdf_url,
                ts_str=ts_str,
                source="BSE",
            )
            if event is None:
                continue
            if skip_seen and self.seen_store is not None and self.seen_store.is_seen(event.filing_id):
                continue

            existing = best_by_symbol.get(sym)
            if existing is None or (event.deal_value_cr, event.mcap_ratio_pct) > (
                existing.deal_value_cr,
                existing.mcap_ratio_pct,
            ):
                best_by_symbol[sym] = event

        ranked = sorted(
            best_by_symbol.values(),
            key=lambda a: (a.deal_value_cr, a.mcap_ratio_pct, a.symbol),
            reverse=True,
        )
        shortlisted = ranked[: self.max_shortlisted_stocks]
        if skip_seen and self.seen_store is not None:
            for ev in shortlisted:
                self.seen_store.mark_seen(ev.filing_id)
        return shortlisted

    def scan(
        self,
        reference_dt: Optional[datetime] = None,
        lookback_days: int = 1,
        skip_seen: bool = False,
    ) -> list[CatalystEvent]:
        """
        Executes a live NSE + BSE corporate announcements scan from `reference_dt - lookback_days`
        to `reference_dt` (in IST) and returns the ranked `CatalystEvent` list.
        """
        now_ist = (reference_dt or datetime.now(IST)).astimezone(IST)
        eff_lookback = max(lookback_days, 3 if now_ist.weekday() == 0 else 1)
        from_dt = now_ist.date() - timedelta(days=eff_lookback)
        to_dt = now_ist.date()

        nse_items = self.fetch_nse_announcements(from_date=from_dt, to_date=to_dt)
        bse_items = self.fetch_bse_announcements(from_date=from_dt, to_date=to_dt)
        winners = self.parse_announcements(nse_raw=nse_items, bse_raw=bse_items, skip_seen=skip_seen)
        self.logger.info(
            "Catalyst news scan (%s to %s): raw_nse=%d raw_bse=%d -> shortlisted=%d %s",
            from_dt.isoformat(),
            to_dt.isoformat(),
            len(nse_items),
            len(bse_items),
            len(winners),
            [f"{w.symbol}({w.direction}:{w.category}:₹{w.deal_value_cr}Cr)" for w in winners],
        )
        return winners


def format_catalyst_inline_card(event: CatalystEvent) -> tuple[str, dict[str, Any]]:
    """
    Formats an interactive 1-tap Telegram Inline Keyboard card (`(text, reply_markup)`)
    for a detected `CatalystEvent`.
    """
    fno_str = "Yes" if event.is_fno else "No"
    dir_icon = "🚨" if event.direction == "BULLISH" else "🔻"
    mcap_str = f" ({event.mcap_ratio_pct:.1f}% of MCap)" if event.mcap_ratio_pct > 0 else ""
    mat_badge = " 🔥 HIGH MATERIALITY" if event.is_high_materiality else ""
    if event.deal_value_cr > 0:
        deal_line = f"💰 Deal: ₹{event.deal_value_cr:,.1f} Cr{mcap_str}{mat_badge}"
    else:
        deal_line = f"💰 Catalyst: {event.category} ({event.source}){mat_badge}"

    text = (
        f"{dir_icon} [{event.direction} | {event.category}] {event.symbol} (F&O: {fno_str})\n"
        f"{deal_line}\n"
        f"📝 Summary: {event.headline}"
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve LONG", "callback_data": f"approve:{event.symbol}:LONG"},
                {"text": "🔻 Approve SHORT", "callback_data": f"approve:{event.symbol}:SHORT"},
                {"text": "❌ Ignore", "callback_data": f"ignore:{event.symbol}"},
            ]
        ]
    }
    return text, reply_markup


def build_briefing_inline_keyboard(winners: list[CatalystEvent]) -> Optional[dict[str, Any]]:
    """
    Builds a Telegram `InlineKeyboardMarkup` dictionary for a list of shortlisted `CatalystEvent` items
    so the `/SCAN` briefing message itself renders real clickable 1-tap inline buttons in Telegram.
    """
    if not winners:
        return None

    if len(winners) == 1:
        w = winners[0]
        return {
            "inline_keyboard": [
                [
                    {"text": f"✅ {w.symbol} LONG", "callback_data": f"approve:{w.symbol}:LONG"},
                    {"text": f"🔻 {w.symbol} SHORT", "callback_data": f"approve:{w.symbol}:SHORT"},
                    {"text": f"❌ {w.symbol}", "callback_data": f"ignore:{w.symbol}"},
                ]
            ]
        }

    rows: list[list[dict[str, str]]] = []
    for w in winners:
        rows.append(
            [
                {"text": f"✅ {w.symbol} LONG", "callback_data": f"approve:{w.symbol}:LONG"},
                {"text": f"🔻 {w.symbol} SHORT", "callback_data": f"approve:{w.symbol}:SHORT"},
                {"text": f"❌ {w.symbol}", "callback_data": f"ignore:{w.symbol}"},
            ]
        )
    rows.append(
        [
            {"text": "✅ Approve All (MIS 15m)", "callback_data": "approve_all:MIS:15m"},
            {"text": "❌ Skip All", "callback_data": "ignore_all"},
        ]
    )
    return {"inline_keyboard": rows}


def format_premarket_briefing(
    winners: list[CatalystEvent],
    min_order_value_cr: float = 25.0,
    now: Optional[datetime] = None,
    require_approval: bool = False,
    approved_product: str = "MIS",
    approved_interval: str = "15m",
    already_approved: Optional[dict[str, str]] = None,
) -> str:
    """
    Formats the Telegram Pre-Market Order Win & Catalyst Briefing message.
    If zero qualifying announcements were found, returns a clean confirmation line.
    """
    now_ist = (now or datetime.now(IST)).astimezone(IST)
    if not winners:
        return (
            f"ℹ️ 08:45 AM Scan ({now_ist.strftime('%d %b %Y')}): "
            f"No major order/tender wins above ₹{min_order_value_cr:g} Cr found."
        )

    approved_map = {str(k).upper(): str(v).upper() for k, v in (already_approved or {}).items()}
    unapproved = [w for w in winners if w.symbol.upper() not in approved_map]

    lines = [
        f"📰 PRE-MARKET ORDER WIN & TENDER SCAN ({now_ist.strftime('%d %b %Y, %H:%M IST')})",
        f"• Shortlisted Focus Stocks ({len(winners)}):",
    ]
    for idx, w in enumerate(winners, start=1):
        val_str = f"₹{w.deal_value_cr:,.1f} Cr" if w.deal_value_cr > 0 else w.category
        mcap_tag = f" ({w.mcap_ratio_pct:.1f}% MCap)" if w.mcap_ratio_pct > 0 else ""
        fno_tag = " | F&O: Yes" if w.is_fno else ""
        dir_tag = f"[{w.direction} | {w.category}]"
        active_bias = approved_map.get(w.symbol.upper())
        status_tag = f" — ✅ ACTIVE ({active_bias} | {approved_product} {approved_interval})" if active_bias else ""
        lines.append(
            f"\n{idx}. 🔥 {w.symbol} ({w.company_name}) — {val_str}{mcap_tag} {dir_tag} [{w.source}{fno_tag}]{status_tag}\n"
            f"   • {w.headline}"
        )
    lines.append(
        "\n🛡️ News Guardrails: Opening wait until 09:25 IST | Max Gap-Up <= 6.5% | Auto-reset at 15:35 IST."
    )
    if require_approval:
        if unapproved:
            syms_list = " ".join(w.symbol for w in unapproved[:2])
            lines.append(
                f"\n❓ Tap an inline button below, or Reply `YES` to auto-start {approved_interval} Intraday ({approved_product} {approved_interval}) "
                f"(or `YES {syms_list}` / `NO`)."
            )
        else:
            lines.append(
                f"\n✅ All shortlisted stocks above are already approved and active in the engine ({approved_product} {approved_interval})."
            )
    return "\n".join(lines)
