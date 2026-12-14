
"""Customer-facing recovery alternatives."""
from __future__ import annotations

from contracts.constants import Fulfillment, ReasonCode
from contracts.models import (
    Alternative,
    OrderRequest,
    Quote,
    ResourceCheck,
    ValidationResult,
)


def build_alternatives(
    request: OrderRequest,
    resources: ResourceCheck,
    quotes: list[Quote],
    validation: ValidationResult,
) -> list[Alternative]:

    alternatives: list[Alternative] = []
    violations = set(validation.violations)

    if request.fulfillment == Fulfillment.DELIVERY:
        other_couriers = [
            q for q in quotes
            if q.status == "available"
            and q.food_suitable
            and q.eta <= request.deadline
            and (
                request.fee_cap_jod is None
                or q.fee_jod <= request.fee_cap_jod
            )
        ]

        if other_couriers:
            alternatives.append(
                Alternative(
                    kind="other_courier",
                    description_ar="تجربة شركة توصيل أخرى مناسبة.",
                    changes={
                        "courier_options": [
                            q.courier for q in other_couriers
                        ]
                    },
                    requires_customer_acceptance=False,
                )
            )

    if not resources.feasible_slots:
        alternatives.append(
            Alternative(
                kind="other_slot",
                description_ar="اختيار فترة تجهيز أخرى.",
                changes={},
                requires_customer_acceptance=True,
            )
        )

    if request.fulfillment == Fulfillment.DELIVERY:
        alternatives.append(
            Alternative(
                kind="pickup",
                description_ar="تحويل الطلب إلى استلام من الموقع بدلاً من التوصيل.",
                changes={"fulfillment": "pickup"},
                requires_customer_acceptance=True,
            )
        )

    if ReasonCode.STOCK_SHORTAGE in violations:
        alternatives.append(
            Alternative(
                kind="reduce_qty",
                description_ar="تقليل كمية الأصناف المتأثرة لتناسب المخزون المتاح.",
                changes={},
                requires_customer_acceptance=True,
            )
        )

    if (
        ReasonCode.FEE_CAP_EXCEEDED in violations
        and quotes
    ):
        cheapest = min(
            quotes,
            key=lambda q: q.fee_jod
        )

        alternatives.append(
            Alternative(
                kind="revised_fee",
                description_ar="مراجعة سقف رسوم التوصيل.",
                changes={
                    "suggested_fee_cap_jod": cheapest.fee_jod
                },
                requires_customer_acceptance=True,
            )
        )

    if (
        ReasonCode.NO_COVERAGE in violations
        or ReasonCode.COURIER_UNAVAILABLE in violations
        or ReasonCode.QUOTE_EXPIRED in violations
    ):
        alternatives.append(
            Alternative(
                kind="escalate",
                description_ar="تحويل الحالة للمراجعة اليدوية.",
                changes={},
                requires_customer_acceptance=True,
            )
        )

    return alternatives
