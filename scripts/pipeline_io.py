"""Shared JSON and dollar-amount rules for plans and v3 checkpoints."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path


def amount(value: object) -> Decimal | None:
    """Allow only non-negative numbers that round-trip through v3 JSON storage."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0 and Decimal(str(float(number))) == number:
            return number
    except (InvalidOperation, ValueError, OverflowError):
        pass
    return None


def add_cost(left: Decimal, right: Decimal) -> Decimal:
    # JSON numbers in v3 round-trip via floats. Cover 1e308 down to 5e-324,
    # including significant digits and carry, without changing global precision.
    with localcontext() as ctx:
        ctx.prec = 660
        return left + right


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _parse_float(token: str) -> float:
    try:
        number = Decimal(token)
        value = float(number)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError("invalid JSON number") from None
    if not number.is_finite() or Decimal(str(value)) != number:
        raise ValueError("non-finite or unrepresentable JSON number")
    return value


def read_json(path: Path) -> object:
    """Reject ambiguous keys and numbers before any state or gate is interpreted."""
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object,
                      parse_float=_parse_float, parse_constant=_parse_float)
