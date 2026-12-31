"""Order-price helper for exits the model didn't price itself."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from integrations.alpaca_client import OptionQuote


def exit_limit(q: OptionQuote) -> Decimal:
    """Sell at mid − 25% of the spread, never below the bid or a cent."""
    px = q.mid - (q.ask - q.bid) * Decimal("0.25")
    return max(max(px, q.bid), Decimal("0.01")).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
