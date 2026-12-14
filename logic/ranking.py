
"""Deterministic courier quote ranking."""
from __future__ import annotations

from contracts.models import Quote


def rank_quotes(quotes: list[Quote]) -> list[Quote]:
    """Rank by lowest fee first, then earliest ETA."""
    return sorted(
        quotes,
        key=lambda quote: (
            quote.fee_jod,
            quote.eta,
            quote.courier,
        ),
    )
