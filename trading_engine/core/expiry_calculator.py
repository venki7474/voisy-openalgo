from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import Iterable, Optional


# Standard NSE fixed/known public holidays (can be overridden via config or runtime injection)
DEFAULT_NSE_HOLIDAYS: set[date] = {
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 3),    # Holi
    date(2026, 3, 26),   # Shri Ram Navami
    date(2026, 3, 31),   # Shri Mahavir Jayanti
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 8, 15),   # Independence Day
    date(2026, 9, 14),   # Ganesh Chaturthi
    date(2026, 10, 2),   # Mahatma Gandhi Jayanti
    date(2026, 10, 20),  # Dussehra
    date(2026, 11, 10),  # Diwali Balipratipada
    date(2026, 11, 24),  # Gurunanak Jayanti
    date(2026, 12, 25),  # Christmas
}


class ExpiryCalculator:
    """
    Calculates dynamic weekly and monthly option expiry strings in uppercase DDMMMYY
    format (e.g., '26NOV26') required by OpenAlgo's `client.optionsorder`.
    """

    # Default expiry weekday rules per underlying (0=Monday, 1=Tuesday, 3=Thursday)
    DEFAULT_EXPIRY_RULES: dict[str, tuple[str, int]] = {
        "NIFTY": ("WEEKLY", 1),       # Tuesday weekly
        "BANKNIFTY": ("MONTHLY", 1),  # Last Tuesday of month
        "FINNIFTY": ("MONTHLY", 1),   # Last Tuesday of month
        "MIDCPNIFTY": ("MONTHLY", 0), # Last Monday of month
    }

    def __init__(
        self,
        holidays: Optional[Iterable[date]] = None,
        custom_rules: Optional[dict[str, tuple[str, int]]] = None,
    ) -> None:
        self.holidays: set[date] = set(holidays) if holidays is not None else set(DEFAULT_NSE_HOLIDAYS)
        self.rules: dict[str, tuple[str, int]] = dict(self.DEFAULT_EXPIRY_RULES)
        if custom_rules:
            for k, v in custom_rules.items():
                self.rules[k.upper()] = (v[0].upper(), int(v[1]))

    def is_trading_day(self, target_date: date) -> bool:
        """Returns True if target_date is a weekday (Mon-Fri) and not an NSE holiday."""
        if target_date.weekday() >= 5:
            return False
        return target_date not in self.holidays

    def adjust_to_previous_trading_day(self, expiry_date: date) -> date:
        """
        If the scheduled expiry falls on an exchange holiday or weekend,
        NSE moves the expiry to the immediately preceding trading day.
        """
        adjusted = expiry_date
        while not self.is_trading_day(adjusted):
            adjusted -= timedelta(days=1)
        return adjusted

    def get_weekly_expiry_date(
        self,
        reference_date: Optional[date] = None,
        target_weekday: int = 3,
        roll_if_same_day_after_close: bool = False,
    ) -> date:
        """
        Finds the upcoming weekly expiry date on `target_weekday` (default Thursday = 3),
        adjusted backward if that date is an exchange holiday.
        """
        ref = reference_date or date.today()
        days_ahead = (target_weekday - ref.weekday()) % 7
        if days_ahead == 0 and roll_if_same_day_after_close:
            days_ahead = 7

        candidate = ref + timedelta(days=days_ahead)
        adjusted = self.adjust_to_previous_trading_day(candidate)

        # If holiday adjustment pushed the expiry before `ref`, advance to next week's cycle
        if adjusted < ref:
            candidate = candidate + timedelta(days=7)
            adjusted = self.adjust_to_previous_trading_day(candidate)

        return adjusted

    def get_monthly_expiry_date(
        self,
        reference_date: Optional[date] = None,
        target_weekday: int = 3,
        roll_if_same_day_after_close: bool = False,
    ) -> date:
        """
        Finds the last `target_weekday` (default Thursday = 3) of the current month.
        If it has already passed relative to `reference_date`, computes for the next month.
        """
        ref = reference_date or date.today()
        expiry = self._last_weekday_of_month(ref.year, ref.month, target_weekday)
        adjusted = self.adjust_to_previous_trading_day(expiry)

        if adjusted < ref or (adjusted == ref and roll_if_same_day_after_close):
            next_year = ref.year + (1 if ref.month == 12 else 0)
            next_month = 1 if ref.month == 12 else ref.month + 1
            expiry = self._last_weekday_of_month(next_year, next_month, target_weekday)
            adjusted = self.adjust_to_previous_trading_day(expiry)

        return adjusted

    @staticmethod
    def _last_weekday_of_month(year: int, month: int, target_weekday: int) -> date:
        last_day = calendar.monthrange(year, month)[1]
        d = date(year, month, last_day)
        offset = (d.weekday() - target_weekday) % 7
        return d - timedelta(days=offset)

    @staticmethod
    def format_expiry(expiry_date: date) -> str:
        """Formats a date object into uppercase DDMMMYY (e.g., 26NOV26)."""
        return expiry_date.strftime("%d%b%y").upper()

    def get_expiry(
        self,
        underlying: str = "NIFTY",
        reference_date: Optional[date] = None,
        expiry_type: Optional[str] = None,
        target_weekday: Optional[int] = None,
    ) -> str:
        """
        Returns the formatted DDMMMYY expiry string for an underlying index or equity.
        Stock options on NFO default to monthly expiry on the last Thursday.
        """
        symbol = underlying.strip().upper()
        rule_type, rule_weekday = self.rules.get(symbol, ("MONTHLY", 3))
        resolved_type = (expiry_type or rule_type).upper()
        resolved_weekday = target_weekday if target_weekday is not None else rule_weekday

        if resolved_type == "WEEKLY":
            dt = self.get_weekly_expiry_date(reference_date=reference_date, target_weekday=resolved_weekday)
        else:
            dt = self.get_monthly_expiry_date(reference_date=reference_date, target_weekday=resolved_weekday)

        return self.format_expiry(dt)

