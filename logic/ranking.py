"""Deterministic courier quote ranking for OrderPilot AI (Member 3).

Ranks candidate `contracts.models.Quote` objects strictly by the Phase One
decision policy:
    1. Lowest `fee_jod`
    2. Earliest `eta`
    3. Ascending `quote_id` (deterministic final tie-breaker)

Contains no validation logic and never mutates the caller's input sequence.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from contracts.models import Quote, money


def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _rank_key(quote: Quote) -> tuple[float, datetime, str]:
    return (money(quote.fee_jod), _naive(quote.eta), quote.quote_id)


def rank_quotes(quotes: Sequence[Quote]) -> list[Quote]:
    """Return a new list of quotes sorted by lowest fee, earliest ETA, then quote_id."""
    if not quotes:
        return []
    return sorted(quotes, key=_rank_key)
