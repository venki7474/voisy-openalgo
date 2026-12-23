from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TradeChargesBreakdown:
    buy_turnover: float
    sell_turnover: float
    total_turnover: float
    brokerage: float
    stt: float
    exchange_txn_charge: float
    sebi_charge: float
    stamp_duty: float
    gst: float
    dp_charge: float
    total_charges: float


class AngelOneChargesCalculator:
    """
    Exact Angel One (NSE Equity) Brokerage & Statutory Tax Calculator (2025/2026 Schedule).

    1. Equity Delivery (`CNC` — Overnight Holdings):
       - Brokerage: min(₹20, 0.10% of order value) per executed order (min ₹2)
       - STT: 0.10% on BOTH Buy and Sell turnover
       - NSE Transaction Charge: 0.00297% on total turnover
       - SEBI Turnover Fee: ₹10 per Crore (0.0001%) on total turnover
       - Stamp Duty: 0.015% on Buy turnover
       - GST: 18% on (Brokerage + NSE Transaction Charge + SEBI Fee)
       - DP (CDSL) Charge: ₹20 + 18% GST = ₹23.60 per scrip on Sell delivery

    2. Equity Intraday (`MIS` — Same-Day Square-Off or Short Trades):
       - Brokerage: min(₹20, 0.03% of order value) per executed order
       - STT: 0.025% on Sell turnover ONLY
       - NSE Transaction Charge: 0.00297% on total turnover
       - SEBI Turnover Fee: ₹10 per Crore (0.0001%) on total turnover
       - Stamp Duty: 0.003% on Buy turnover
       - GST: 18% on (Brokerage + NSE Transaction Charge + SEBI Fee)
       - DP Charge: ₹0.00
    """

    NSE_TXN_RATE: float = 0.0000297   # 0.00297%
    SEBI_RATE: float = 0.0000010      # 0.0001% (Rs 10 / Crore)
    GST_RATE: float = 0.18            # 18%

    # Delivery (CNC) rates
    CNC_BROKERAGE_RATE: float = 0.0010    # 0.10% capped at Rs 20/order
    CNC_STT_RATE: float = 0.0010          # 0.10% on both Buy & Sell
    CNC_STAMP_RATE: float = 0.00015       # 0.015% on Buy
    CNC_DP_CHARGE_WITH_GST: float = 23.60 # Rs 20 + 18% GST per sell scrip

    # Intraday (MIS) rates
    MIS_BROKERAGE_RATE: float = 0.0003    # 0.03% capped at Rs 20/order
    MIS_STT_SELL_RATE: float = 0.00025    # 0.025% on Sell only
    MIS_STAMP_RATE: float = 0.00003       # 0.003% on Buy

    MAX_BROKERAGE_PER_ORDER: float = 20.0

    @classmethod
    def calculate_equity_charges(
        cls,
        buy_price: float,
        sell_price: float,
        quantity: int,
        num_entry_orders: int = 1,
        num_exit_orders: int = 1,
        is_intraday: bool = False,
    ) -> TradeChargesBreakdown:
        """
        Calculates exact round-trip Angel One brokerage + statutory taxes for a trade.
        `num_entry_orders` accounts for initial entry + any scale-in orders (`1 + scale_ins`).
        """
        buy_turnover = max(0.0, float(buy_price) * int(quantity))
        sell_turnover = max(0.0, float(sell_price) * int(quantity))
        total_turnover = buy_turnover + sell_turnover

        if total_turnover <= 0 or quantity <= 0:
            return TradeChargesBreakdown(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

        if is_intraday:
            # Each entry order and exit order is capped at Rs 20 or 0.03%
            avg_entry_order_val = buy_turnover / max(1, num_entry_orders)
            entry_brok = min(cls.MAX_BROKERAGE_PER_ORDER, avg_entry_order_val * cls.MIS_BROKERAGE_RATE) * max(1, num_entry_orders)
            exit_brok = min(cls.MAX_BROKERAGE_PER_ORDER, sell_turnover * cls.MIS_BROKERAGE_RATE) * max(1, num_exit_orders)
            brokerage = entry_brok + exit_brok

            stt = sell_turnover * cls.MIS_STT_SELL_RATE
            stamp_duty = buy_turnover * cls.MIS_STAMP_RATE
            dp_charge = 0.0
        else:
            avg_entry_order_val = buy_turnover / max(1, num_entry_orders)
            entry_brok = min(cls.MAX_BROKERAGE_PER_ORDER, max(2.0, avg_entry_order_val * cls.CNC_BROKERAGE_RATE)) * max(1, num_entry_orders)
            exit_brok = min(cls.MAX_BROKERAGE_PER_ORDER, max(2.0, sell_turnover * cls.CNC_BROKERAGE_RATE)) * max(1, num_exit_orders)
            brokerage = entry_brok + exit_brok

            stt = total_turnover * cls.CNC_STT_RATE
            stamp_duty = buy_turnover * cls.CNC_STAMP_RATE
            dp_charge = cls.CNC_DP_CHARGE_WITH_GST

        exchange_txn_charge = total_turnover * cls.NSE_TXN_RATE
        sebi_charge = total_turnover * cls.SEBI_RATE
        gst = (brokerage + exchange_txn_charge + sebi_charge) * cls.GST_RATE

        total_charges = brokerage + stt + exchange_txn_charge + sebi_charge + stamp_duty + gst + dp_charge

        return TradeChargesBreakdown(
            buy_turnover=round(buy_turnover, 2),
            sell_turnover=round(sell_turnover, 2),
            total_turnover=round(total_turnover, 2),
            brokerage=round(brokerage, 2),
            stt=round(stt, 2),
            exchange_txn_charge=round(exchange_txn_charge, 2),
            sebi_charge=round(sebi_charge, 2),
            stamp_duty=round(stamp_duty, 2),
            gst=round(gst, 2),
            dp_charge=round(dp_charge, 2),
            total_charges=round(total_charges, 2),
        )

