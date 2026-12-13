from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

CENT = Decimal("0.01")
ZERO = Decimal("0")
ONE = Decimal("1")
_INTS = (ZERO, ONE)


def D(value: Any) -> Decimal:
    """Exact Decimal from anything numeric-ish. Floats go through str()."""
    if isinstance(value, Decimal):
        return value
    if type(value) is int:  # hot path in book walks
        return _INTS[value] if 0 <= value < 2 else Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if value is None or value == "":
        return ZERO
    return Decimal(str(value))


def money(value: Any) -> Decimal:
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def round_up_cent(value: Any) -> Decimal:
    return D(value).quantize(CENT, rounding=ROUND_CEILING)


def floor_int(value: Any) -> int:
    return int(D(value).quantize(ONE, rounding=ROUND_DOWN))


def cents_to_dollars(cents: Any) -> Decimal:
    return (D(cents) / Decimal(100)).quantize(Decimal("0.0001"))


def pct(value: Any) -> str:
    return f"{D(value) * 100:.2f}%"