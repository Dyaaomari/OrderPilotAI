from datetime import datetime

import pytest

from contracts.models import OrderItem, Quote
from logic.pricing import calculate_cost


@pytest.fixture
def items():
    return [OrderItem(product_id="P01", qty=2)]


@pytest.fixture
def quote():
    return Quote(
        quote_id="Q-001",
        courier="Test Courier",
        area="zarqa",
        fee_jod=2.5,
        pickup_at=datetime(2026, 12, 11, 10, 0),
        eta=datetime(2026, 12, 11, 11, 0),
        food_suitable=True,
        expires_at=datetime(2026, 12, 11, 9, 0),
    )


def test_customer_pays_delivery(conn, items, quote):
    result = calculate_cost(conn, items, quote, "customer")

    assert result.revenue == 24.0
    assert result.ingredients == 16.6
    assert result.packaging == 1.0
    assert result.labor == 2.0
    assert result.delivery_merchant_paid == 0.0
    assert result.contribution == 4.4
    assert result.margin == pytest.approx(4.4 / 24.0, abs=0.001)


def test_merchant_pays_delivery(conn, items, quote):
    result = calculate_cost(conn, items, quote, "merchant")

    assert result.delivery_merchant_paid == 2.5
    assert result.contribution == 1.9
    assert result.margin == pytest.approx(1.9 / 24.0, abs=0.001)


def test_pickup_without_delivery(conn, items):
    result = calculate_cost(conn, items, quote=None)

    assert result.delivery_merchant_paid == 0.0
    assert result.contribution == 4.4


def test_invalid_delivery_payer(conn, items):
    with pytest.raises(ValueError):
        calculate_cost(conn, items, delivery_paid_by="unknown")
