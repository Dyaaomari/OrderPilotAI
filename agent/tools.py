"""Read-only LangGraph tool wrappers exposed to the Planner LLM (Member 1).

SAFETY INVARIANT:
- Only READ-ONLY tools are registered here (catalog lookup, DB resource check,
  DB order context, and courier quote fetch).
- Write / approval / commit / cancellation operations (`create_order`, `save_plan`,
  `record_decision`, `commit_plan`, `execute_approved_plan`, `release_reservations`)
  are NEVER exposed as LLM tools; they run strictly inside deterministic graph nodes
  gated by LangGraph `interrupt()` and `db/orders.py` / `db/reservations.py`.
- All database calls receive `conn` and deterministic `now` from `AgentDeps` via
  `RunnableConfig["configurable"]["deps"]`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from agent.courier_client import CourierAPIError
from agent.state import get_deps
from contracts.constants import AREAS, ReasonCode
from contracts.models import OrderItem
from db import orders as db_orders
from db import repository as repo


# ------------------------------------------------------------ tool input schemas

class CatalogLookupInput(BaseModel):
    query: str | None = Field(
        default=None,
        description="Optional product name or alias (Arabic, dialect, Arabizi, or English). Omit to list all active products.",
    )


class ResourceCheckInput(BaseModel):
    items: list[OrderItem] = Field(description="List of items with product_id and qty > 0.")
    ready_by: str | None = Field(
        default=None,
        description="The customer's deadline as naive local ISO datetime 'YYYY-MM-DDTHH:MM'.",
    )
    area: str | None = Field(default=None, description="Delivery area key; omit for pickup.")
    limit: int = Field(default=10, ge=1, le=50)


class OrderContextInput(BaseModel):
    order_id: str = Field(description="Order ID such as 'ORD-000001'.")


class CourierQuotesInput(BaseModel):
    area: str = Field(description="Delivery area key from contracts.constants.AREAS (e.g. 'zarqa').")
    ready_at: str = Field(description="Naive local ISO datetime 'YYYY-MM-DDTHH:MM' when food is ready for pickup by courier.")
    food_type: str | None = Field(
        default=None,
        description="Optional food handling requirement: 'hot', 'chilled', or 'ambient'.",
    )


# ------------------------------------------------------------ read-only tools

@tool("lookup_catalog", args_schema=CatalogLookupInput)
def lookup_catalog_tool(
    query: str | None = None,
    *,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Look up a product by alias/name or list active menu products from SQLite."""
    deps = get_deps(config)
    try:
        if query:
            pid = repo.find_product(deps.conn, query)
            if pid is None:
                return {
                    "ok": False,
                    "product_id": None,
                    "reason_code": str(ReasonCode.UNKNOWN_PRODUCT),
                    "message": f"No product matched '{query}'.",
                }
            product = repo.get_product(deps.conn, pid)
            return {"ok": True, "product_id": pid, "product": product}

        products = repo.list_products(deps.conn, active_only=True)
        return {"ok": True, "products": products, "count": len(products)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@tool("check_resources", args_schema=ResourceCheckInput)
def check_resources_tool(
    items: list[OrderItem],
    ready_by: str | None = None,
    limit: int = 10,
    area: str | None = None,
    *,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Check live ingredient stock (on_hand - reserved) and feasible kitchen slots in SQLite."""
    deps = get_deps(config)
    now = deps.current_now()
    try:
        ready_by_dt = _parse_naive_iso(ready_by) if ready_by else None
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid ready_by datetime '{ready_by}': {exc}"}

    try:
        normalized_items = [
            item if isinstance(item, OrderItem) else OrderItem.model_validate(item)
            for item in items
        ]
        result = repo.check_resources(
            deps.conn,
            normalized_items,
            ready_by=ready_by_dt,
            now=now,
            limit=limit,
            area=area,
        )
        return result.model_dump(mode="json")
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@tool("get_order_context", args_schema=OrderContextInput)
def get_order_context_tool(
    order_id: str,
    *,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Read an existing order, its latest plan version, and any active reservations from SQLite."""
    deps = get_deps(config)
    try:
        ctx = db_orders.get_order_context(deps.conn, order_id)
        return {"ok": True, "context": ctx}
    except db_orders.NotFound:
        return {"ok": False, "error": f"Order '{order_id}' not found."}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@tool("fetch_courier_quotes", args_schema=CourierQuotesInput)
def fetch_courier_quotes_tool(
    area: str,
    ready_at: str,
    food_type: str | None = None,
    *,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Fetch live delivery quotes from the external Courier Sandbox HTTP API. Skip for pickup orders."""
    deps = get_deps(config)
    if area not in AREAS:
        return {
            "ok": False,
            "quotes": [],
            "reason_code": str(ReasonCode.UNKNOWN_AREA),
            "error": f"Unknown delivery area '{area}'.",
        }
    if deps.courier_client is None:
        return {
            "ok": False,
            "quotes": [],
            "reason_code": str(ReasonCode.COURIER_UNAVAILABLE),
            "error": "Courier client is not configured.",
        }

    try:
        ready_at_dt = _parse_naive_iso(ready_at)
    except ValueError as exc:
        return {"ok": False, "quotes": [], "error": f"Invalid ready_at datetime '{ready_at}': {exc}"}

    now = deps.current_now()
    try:
        quotes = deps.courier_client.get_quotes(
            area,
            ready_at_dt,
            food=True,
            food_type=food_type,
            now=now,
        )
        reason_codes = [str(ReasonCode.NO_COVERAGE)] if not quotes else []
        return {
            "ok": True,
            "area": area,
            "quotes": [q.model_dump(mode="json") for q in quotes],
            "reason_codes": reason_codes,
        }
    except CourierAPIError as exc:
        return {
            "ok": False,
            "quotes": [],
            "reason_code": str(ReasonCode.COURIER_UNAVAILABLE),
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "quotes": [],
            "reason_code": str(ReasonCode.COURIER_UNAVAILABLE),
            "error": f"{type(exc).__name__}: {exc}",
        }


READ_ONLY_PLANNER_TOOLS = [
    lookup_catalog_tool,
    check_resources_tool,
    get_order_context_tool,
    fetch_courier_quotes_tool,
]


def _parse_naive_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
