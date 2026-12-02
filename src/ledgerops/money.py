"""Money is stored as integer minor units (cents/paise). Floats never touch an amount."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

MINOR_UNITS = {"USD": 2, "EUR": 2, "GBP": 2, "INR": 2, "JPY": 0, "CHF": 2, "SGD": 2, "AED": 2, "KWD": 3}


def exponent(currency: str) -> int:
    return MINOR_UNITS.get(currency.upper(), 2)


def to_minor(amount: str | int | Decimal, currency: str) -> int:
    """'1,234.56' / Decimal('1234.56') -> 123456. Rejects floats and sub-minor precision."""
    if isinstance(amount, float):
        raise TypeError("float amounts are not accepted; pass str or Decimal")
    try:
        d = Decimal(str(amount).replace(",", "").strip())
    except InvalidOperation as e:
        raise ValueError(f"not an amount: {amount!r}") from e
    scaled = d.scaleb(exponent(currency))
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{amount} has more decimals than {currency} allows")
    return int(scaled)


def from_minor(minor: int, currency: str) -> Decimal:
    e = exponent(currency)
    return (Decimal(minor).scaleb(-e)).quantize(Decimal(1).scaleb(-e), rounding=ROUND_HALF_EVEN)


def fmt(minor: int, currency: str) -> str:
    return f"{from_minor(minor, currency):,} {currency.upper()}"
