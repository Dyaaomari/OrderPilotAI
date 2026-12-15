"""Deterministic unit tests for `logic/ranking.py` (Member 3)."""

from __future__ import annotations

from datetime import datetime

from contracts.models import Quote
from logic.ranking import rank_quotes


def _make_quote(
    quote_id: str,
    *,
    courier: str = "Courier A",
    fee_jod: float = 1.8,
    eta: datetime = datetime(2026, 12, 11, 17, 15),
    pickup_at: datetime = datetime(2026, 12, 11, 16, 30),
    expires_at: datetime = datetime(2026, 12, 11, 18, 0),
) -> Quote:
    return Quote(
        quote_id=quote_id,
        courier=courier,
        area="zarqa",
        fee_jod=fee_jod,
        pickup_at=pickup_at,
        eta=eta,
        food_suitable=True,
        expires_at=expires_at,
    )


def test_lowest_fee_wins():
    q_expensive = _make_quote("Q-1", courier="Courier A", fee_jod=2.5, eta=datetime(2026, 12, 11, 16, 45))
    q_cheapest = _make_quote("Q-2", courier="Courier B", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 30))
    q_mid = _make_quote("Q-3", courier="Courier C", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 0))

    ranked = rank_quotes([q_expensive, q_cheapest, q_mid])
    assert [q.quote_id for q in ranked] == ["Q-2", "Q-3", "Q-1"]


def test_earliest_eta_breaks_equal_fee_ties():
    q_late = _make_quote("Q-A", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 45))
    q_early = _make_quote("Q-B", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 0))
    q_mid = _make_quote("Q-C", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 20))

    ranked = rank_quotes([q_late, q_early, q_mid])
    assert [q.quote_id for q in ranked] == ["Q-B", "Q-C", "Q-A"]


def test_quote_id_breaks_complete_ties():
    same_eta = datetime(2026, 12, 11, 17, 15)
    q3 = _make_quote("Q-003", courier="Courier C", fee_jod=1.8, eta=same_eta)
    q1 = _make_quote("Q-001", courier="Courier A", fee_jod=1.8, eta=same_eta)
    q2 = _make_quote("Q-002", courier="Courier B", fee_jod=1.8, eta=same_eta)

    ranked = rank_quotes([q3, q1, q2])
    assert [q.quote_id for q in ranked] == ["Q-001", "Q-002", "Q-003"]


def test_input_ordering_does_not_affect_results():
    same_eta = datetime(2026, 12, 11, 17, 15)
    q1 = _make_quote("Q-01", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 30))
    q2 = _make_quote("Q-02", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 0))
    q3 = _make_quote("Q-03", fee_jod=1.8, eta=same_eta)
    q4 = _make_quote("Q-04", fee_jod=1.8, eta=same_eta)
    q5 = _make_quote("Q-05", fee_jod=2.25, eta=datetime(2026, 12, 11, 16, 45))

    order_a = rank_quotes([q5, q4, q3, q2, q1])
    order_b = rank_quotes([q3, q1, q5, q2, q4])
    order_c = rank_quotes([q1, q2, q3, q4, q5])

    expected = ["Q-01", "Q-02", "Q-03", "Q-04", "Q-05"]
    assert [q.quote_id for q in order_a] == expected
    assert [q.quote_id for q in order_b] == expected
    assert [q.quote_id for q in order_c] == expected


def test_input_list_remains_unchanged():
    original = [
        _make_quote("Q-3", fee_jod=2.5),
        _make_quote("Q-1", fee_jod=1.2),
        _make_quote("Q-2", fee_jod=1.8),
    ]
    before_ids = [q.quote_id for q in original]

    ranked = rank_quotes(original)
    assert [q.quote_id for q in original] == before_ids
    assert ranked is not original
    assert [q.quote_id for q in ranked] == ["Q-1", "Q-2", "Q-3"]


def test_empty_input_returns_empty_result():
    result = rank_quotes([])
    assert result == []
    assert isinstance(result, list)


def test_multiple_quotes_with_different_fees_and_etas():
    quotes = [
        _make_quote("Q-D", fee_jod=2.0, eta=datetime(2026, 12, 11, 16, 50)),
        _make_quote("Q-B", fee_jod=1.75, eta=datetime(2026, 12, 11, 17, 40)),
        _make_quote("Q-E", fee_jod=2.0, eta=datetime(2026, 12, 11, 16, 40)),
        _make_quote("Q-A", fee_jod=1.25, eta=datetime(2026, 12, 11, 17, 55)),
        _make_quote("Q-C", fee_jod=1.75, eta=datetime(2026, 12, 11, 17, 10)),
    ]

    ranked = rank_quotes(quotes)
    assert [q.quote_id for q in ranked] == ["Q-A", "Q-C", "Q-B", "Q-E", "Q-D"]
