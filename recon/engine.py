"""Reconciliation engine. Pure functions: no database, no I/O, no clock."""

from __future__ import annotations

import re

_PREFIX = re.compile(r"^ORD[-_#\s]*", re.IGNORECASE)
_SUFFIX = re.compile(r"-[A-Z]\d+$")


def normalize_order_id(raw: str | None) -> str:
    """Trim, uppercase, strip 'ORD-' prefixes and '-R1' style suffixes."""
    s = (raw or "").strip().upper()
    s = _PREFIX.sub("", s)
    s = _SUFFIX.sub("", s)
    return s.strip()
