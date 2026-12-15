"""User-editable settings (stored in the settings table) with defaults."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy.orm import Session

from recon.models import Setting


@dataclass(frozen=True)
class ReconSettings:
    tolerance: Decimal = Decimal("0.01")
    refund_window_days: int = 5  # refunds and shipping changes must appear downstream within this
    amount_match_window_days: int = 2  # secondary match for processor rows with no merchant_ref
    baseline_hours: Decimal = Decimal("40")  # manual Finance hours per month before this tool


_TYPES = {"tolerance": Decimal, "refund_window_days": int, "amount_match_window_days": int, "baseline_hours": Decimal}


def load_settings(session: Session) -> ReconSettings:
    values = {}
    for row in session.query(Setting).all():
        if row.key in _TYPES:
            values[row.key] = _TYPES[row.key](row.value)
    return replace(ReconSettings(), **values)


def save_settings(session: Session, **values) -> ReconSettings:
    for key, value in values.items():
        if key not in _TYPES:
            raise KeyError(key)
        typed = _TYPES[key](str(value))
        row = session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=str(typed)))
        else:
            row.value = str(typed)
    session.flush()
    return load_settings(session)
