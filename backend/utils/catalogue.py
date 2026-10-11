"""
Shared catalogue helpers used across every indent-creation entry point so
disabled products can never enter any indent.

An "indent-creation entry point" is any route or background job that writes a
new document into `retailer_indents` (field team, plan-based generation,
auto-plan daily generation, sales-based forecasting, retailer self-order).
Each of these calls `filter_disabled_catalogue_items()` on the final item list
immediately before persisting, which drops anything the admin has toggled off
on the retailer catalogue (`show_on_portal = False`).

Keeping this logic in one place is the point - it means the next entry point
we add gets the same safety net for free.
"""

from typing import Iterable, List, Set


async def get_disabled_catalogue_product_ids(db) -> Set[str]:
    """Return the set of product_ids explicitly marked `show_on_portal = False`
    on the retailer_catalogue.

    Products that are missing from the catalogue entirely are treated as
    ENABLED (the default state before an admin has toggled anything), so we
    only match the strict `== False` case, never `!= True`.
    """
    disabled: Set[str] = set()
    cursor = db.retailer_catalogue.find(
        {"show_on_portal": False},
        {"_id": 0, "product_id": 1},
    )
    async for doc in cursor:
        pid = doc.get("product_id")
        if pid:
            disabled.add(pid)
    return disabled


async def filter_disabled_catalogue_items(db, items: Iterable[dict]) -> List[dict]:
    """Drop any item whose `product_id` is on the catalogue-disabled list.

    Pass the final per-indent item list through this at the last step before
    `db.retailer_indents.insert_one(...)`. The call is cheap - one small
    `retailer_catalogue` query that returns the disabled set once - so every
    entry point can safely use it without worrying about cost.
    """
    disabled = await get_disabled_catalogue_product_ids(db)
    if not disabled:
        return list(items)
    return [it for it in items if it.get("product_id") not in disabled]
