"""Shared constants for every OrderPilot AI module.

All values are fictional, team-generated reference data (see DATA_SOURCE.md).
Times are naive local Jordan time in ISO format ("YYYY-MM-DDTHH:MM").
Money is in Jordanian dinars (JOD), rounded to 3 decimals (fils).
"""

from enum import StrEnum

CURRENCY = "JOD"
MONEY_DECIMALS = 3

# Where the fictional home kitchen is located.
KITCHEN_AREA = "amman_jubeiha"

# Delivery areas. distance_km is an approximate synthetic road distance from
# the kitchen, for the courier sandbox (member 3) to price and time quotes.
AREAS: dict[str, dict] = {
    "amman_jubeiha":  {"name_ar": "عمّان - الجبيهة",   "name_en": "Amman - Jubeiha",   "distance_km": 3},
    "amman_khalda":   {"name_ar": "عمّان - خلدا",      "name_en": "Amman - Khalda",    "distance_km": 6},
    "amman_sweifieh": {"name_ar": "عمّان - الصويفية",  "name_en": "Amman - Sweifieh",  "distance_km": 10},
    "amman_downtown": {"name_ar": "عمّان - وسط البلد", "name_en": "Amman - Downtown",  "distance_km": 11},
    "amman_marka":    {"name_ar": "عمّان - ماركا",     "name_en": "Amman - Marka",     "distance_km": 14},
    "russeifa":       {"name_ar": "الرصيفة",           "name_en": "Russeifa",          "distance_km": 18},
    "salt":           {"name_ar": "السلط",             "name_en": "Salt",              "distance_km": 22},
    "zarqa":          {"name_ar": "الزرقاء",           "name_en": "Zarqa",             "distance_km": 25},
    "madaba":         {"name_ar": "مادبا",             "name_en": "Madaba",            "distance_km": 38},
    "irbid":          {"name_ar": "إربد",              "name_en": "Irbid",             "distance_km": 80},
}

# Daily kitchen production slots (start, end). Capacity per slot is generated.
SLOT_TEMPLATES: list[tuple[str, str]] = [
    ("09:00", "12:00"),
    ("12:00", "15:00"),
    ("15:00", "18:00"),
    ("18:00", "21:00"),
]
CAPACITY_DAYS = 30


class Fulfillment(StrEnum):
    DELIVERY = "delivery"
    PICKUP = "pickup"


class FoodType(StrEnum):
    """Courier suitability: hot needs an insulated bag, chilled a cooler."""
    HOT = "hot"
    CHILLED = "chilled"
    AMBIENT = "ambient"


class OrderStatus(StrEnum):
    DRAFT = "draft"
    NEEDS_CLARIFICATION = "needs_clarification"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    COMMITTED = "committed"
    PENDING_EXECUTION = "pending_execution"  # committed but a PDF/courier task is still retrying
    REJECTED = "rejected"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"


class PlanStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"          # state or quote changed after it was shown
    SUPERSEDED = "superseded"  # replaced by a newer version
    COMMITTED = "committed"


class Decision(StrEnum):
    APPROVE = "approve"
    EDIT = "edit"
    REJECT = "reject"


class ReasonCode(StrEnum):
    STOCK_SHORTAGE = "STOCK_SHORTAGE"
    NO_SLOT = "NO_SLOT"
    QUOTE_EXPIRED = "QUOTE_EXPIRED"
    COURIER_UNAVAILABLE = "COURIER_UNAVAILABLE"
    NOT_FOOD_SAFE = "NOT_FOOD_SAFE"
    FEE_CAP_EXCEEDED = "FEE_CAP_EXCEEDED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    LATE_ARRIVAL = "LATE_ARRIVAL"
    LOW_MARGIN = "LOW_MARGIN"
    NO_COVERAGE = "NO_COVERAGE"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    DUPLICATE = "DUPLICATE"
    UNKNOWN_PRODUCT = "UNKNOWN_PRODUCT"
    UNKNOWN_AREA = "UNKNOWN_AREA"
