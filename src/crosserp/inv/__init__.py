"""库存与补货领域包。"""

from __future__ import annotations

from crosserp.inv.posting import post_stock_movement
from crosserp.inv.stockledger import (
    list_balances,
    list_batches,
    list_on_hand,
    list_stock_movements,
)
from crosserp.inv.warehouse import (
    TRANSIT_WAREHOUSE_ID,
    WAREHOUSE_STATUSES,
    WRITABLE_WAREHOUSE_KINDS,
)

__all__ = [
    "TRANSIT_WAREHOUSE_ID",
    "WAREHOUSE_STATUSES",
    "WRITABLE_WAREHOUSE_KINDS",
    "list_balances",
    "list_batches",
    "list_on_hand",
    "list_stock_movements",
    "post_stock_movement",
]
