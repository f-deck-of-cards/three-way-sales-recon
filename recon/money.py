"""Decimal helpers. Money never touches float."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}
_STRIP = re.compile(r"[\s$£€,]|USD|GBP|EUR", re.IGNORECASE)


class MoneyError(ValueError):
    pass


def q(value: Decimal) -> Decimal:
    """Quantize to cents."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def parse_dollars(text: str) -> Decimal:
    """Parse '$1,234.50', '-$45.00', '$-45.00', '(45.00)', '£1,200', '45' into Decimal."""
    if text is None:
        raise MoneyError("blank amount")
    s = str(text).strip()
    if not s:
        raise MoneyError("blank amount")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    s = _STRIP.sub("", s)
    if s.startswith("-"):
        negative, s = not negative, s[1:]
    elif s.endswith("-"):  # trailing minus, as some ledgers write it
        negative, s = not negative, s[:-1]
    if s.startswith("+"):
        s = s[1:]
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", s):
        raise MoneyError(f"not a money amount: {text!r}")
    try:
        value = Decimal(s)
    except InvalidOperation as exc:  # pragma: no cover - regex guards this
        raise MoneyError(f"not a money amount: {text!r}") from exc
    if value != value.quantize(CENT):
        raise MoneyError(f"more than 2 decimal places: {text!r}")
    return q(-value if negative else value)


def parse_cents(text: str) -> Decimal:
    """Parse an integer count of cents ('12345', '-500') into major units."""
    s = str(text).strip().replace(",", "")
    if not re.fullmatch(r"[-+]?\d+", s):
        raise MoneyError(f"not an integer cent amount: {text!r}")
    return q(Decimal(int(s)) / 100)


def fmt(value: Decimal | None, currency: str = "USD", signed: bool = False) -> str:
    """'$1,234.50', '-$45.00' (or '+$10.00' when signed)."""
    if value is None:
        return ""
    value = q(value)
    sym = SYMBOLS.get(currency, "")
    body = f"{abs(value):,.2f}"
    text = f"{sym}{body}" if sym else f"{body} {currency}"
    if value < 0:
        return "-" + text
    if signed and value > 0:
        return "+" + text
    return text
