"""新增 sales_order、sales_order_line、order_exception 表并回填历史 order_line。"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0049_sales_order_and_exc"
down_revision: str | Sequence[str] | None = "0048_inv_alert"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _backfill_from_order_line(conn: sa.Connection) -> None:
    """将已有 order_line 按 (store_id, platform_order_id) 聚合回填到 sales_order 与明细表."""
    order_line_table = sa.table(
        "order_line",
        sa.column("id", sa.Uuid()),
        sa.column("store_id", sa.Uuid()),
        sa.column("platform_order_id", sa.String(length=64)),
        sa.column("platform_sku", sa.String(length=128)),
        sa.column("qty", sa.Integer()),
        sa.column("order_date", UtcDateTime()),
        sa.column("item_price", Money4()),
        sa.column("currency", sa.String(length=3)),
        sa.column("raw_row_id", sa.BigInteger()),
    )
    sku_table = sa.table(
        "sku",
        sa.column("store_id", sa.Uuid()),
        sa.column("platform_sku", sa.String(length=128)),
        sa.column("internal_sku", sa.String(length=128)),
        sa.column("title", sa.String(length=512)),
    )
    sales_order_table = sa.table(
        "sales_order",
        sa.column("id", sa.Uuid()),
        sa.column("store_id", sa.Uuid()),
        sa.column("order_no", sa.String(length=128)),
        sa.column("ordered_at", UtcDateTime()),
        sa.column("status", sa.String(length=32)),
        sa.column("fulfillment", sa.String(length=32)),
        sa.column("warehouse_id", sa.Uuid()),
        sa.column("tracking_no", sa.String(length=128)),
        sa.column("shipped_at", UtcDateTime()),
        sa.column("refund_amount_minor", Money4()),
        sa.column("currency", sa.String(length=8)),
        sa.column("customer_id", sa.Uuid()),
        sa.column("opportunity_id", sa.Uuid()),
        sa.column("shipment_id", sa.Uuid()),
        sa.column("buyer_name", sa.String(length=255)),
        sa.column("buyer_email", sa.String(length=255)),
        sa.column("provenance_json", sa.JSON()),
        sa.column("version", sa.Integer()),
        sa.column("created_at", UtcDateTime()),
        sa.column("updated_at", UtcDateTime()),
    )
    sales_order_line_table = sa.table(
        "sales_order_line",
        sa.column("id", sa.Uuid()),
        sa.column("order_id", sa.Uuid()),
        sa.column("line_no", sa.Integer()),
        sa.column("internal_sku", sa.String(length=128)),
        sa.column("title", sa.String(length=255)),
        sa.column("qty", sa.Integer()),
        sa.column("unit_price_amount", Money4()),
        sa.column("currency", sa.String(length=8)),
    )

    lines = list(
        conn.execute(
            sa.select(
                order_line_table.c.id,
                order_line_table.c.store_id,
                order_line_table.c.platform_order_id,
                order_line_table.c.platform_sku,
                order_line_table.c.qty,
                order_line_table.c.order_date,
                order_line_table.c.item_price,
                order_line_table.c.currency,
                order_line_table.c.raw_row_id,
            ).order_by(
                order_line_table.c.store_id,
                order_line_table.c.platform_order_id,
                order_line_table.c.id,
            )
        ).mappings()
    )
    if len(lines) == 0:
        return None

    sku_map: dict[tuple[UUID | None, str], tuple[str, str]] = {}
    for sku_row in conn.execute(
        sa.select(
            sku_table.c.store_id,
            sku_table.c.platform_sku,
            sku_table.c.internal_sku,
            sku_table.c.title,
        )
    ).mappings():
        raw_title = sku_row["title"]
        title_str = "" if raw_title is None else str(raw_title)[:255]
        sku_map[(sku_row["store_id"], str(sku_row["platform_sku"]))] = (
            str(sku_row["internal_sku"]),
            title_str,
        )

    groups: dict[tuple[UUID, str], list[Any]] = defaultdict(list)
    for item in lines:
        groups[(item["store_id"], str(item["platform_order_id"]))].append(item)

    now = datetime.now(UTC)
    order_inserts: list[dict[str, Any]] = []
    line_inserts: list[dict[str, Any]] = []
    for (store_id, order_no), group in groups.items():
        order_id = uuid4()
        min_ordered_at = min(item["order_date"] for item in group)
        raw_row_ids = [item["raw_row_id"] for item in group if item["raw_row_id"] is not None]
        order_inserts.append(
            {
                "id": order_id,
                "store_id": store_id,
                "order_no": order_no,
                "ordered_at": min_ordered_at,
                "status": "pending",
                "fulfillment": "Merchant",
                "warehouse_id": None,
                "tracking_no": None,
                "shipped_at": None,
                "refund_amount_minor": Decimal("0.0000"),
                "currency": str(group[0]["currency"]),
                "customer_id": None,
                "opportunity_id": None,
                "shipment_id": None,
                "buyer_name": None,
                "buyer_email": None,
                "provenance_json": {
                    "sourceTable": "order_line",
                    "orderLineIds": [str(item["id"]) for item in group],
                    "rawRowIds": raw_row_ids,
                },
                "version": 1,
                "created_at": now,
                "updated_at": now,
            }
        )
        for index, item in enumerate(group, start=1):
            platform_sku = str(item["platform_sku"])
            if (store_id, platform_sku) in sku_map:
                internal_sku, title = sku_map[(store_id, platform_sku)]
            elif (None, platform_sku) in sku_map:
                internal_sku, title = sku_map[(None, platform_sku)]
            else:
                internal_sku, title = platform_sku, ""
            line_inserts.append(
                {
                    "id": uuid4(),
                    "order_id": order_id,
                    "line_no": index,
                    "internal_sku": internal_sku,
                    "title": title,
                    "qty": int(item["qty"]),
                    "unit_price_amount": item["item_price"],
                    "currency": str(item["currency"]),
                }
            )

    conn.execute(sales_order_table.insert(), order_inserts)
    conn.execute(sales_order_line_table.insert(), line_inserts)


def upgrade() -> None:
    op.create_table(
        "sales_order",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=False),
        sa.Column("order_no", sa.String(length=128), nullable=False),
        sa.Column("ordered_at", UtcDateTime(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("fulfillment", sa.String(length=32), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("tracking_no", sa.String(length=128), nullable=True),
        sa.Column("shipped_at", UtcDateTime(), nullable=True),
        sa.Column("refund_amount_minor", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=True),
        sa.Column("opportunity_id", sa.Uuid(), nullable=True),
        sa.Column("shipment_id", sa.Uuid(), nullable=True),
        sa.Column("buyer_name", sa.String(length=255), nullable=True),
        sa.Column("buyer_email", sa.String(length=255), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["store_id"], ["store.id"], name="fk_sales_order_store_id_store"),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_sales_order_warehouse_id_warehouse"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sales_order"),
        sa.UniqueConstraint("store_id", "order_no", name="uq_sales_order_store_order_no"),
    )
    op.create_index("ix_sales_order_store_id", "sales_order", ["store_id"])
    op.create_index("ix_sales_order_order_no", "sales_order", ["order_no"])
    op.create_index("ix_sales_order_ordered_at", "sales_order", ["ordered_at"])
    op.create_index("ix_sales_order_status", "sales_order", ["status"])
    op.create_index("ix_sales_order_fulfillment", "sales_order", ["fulfillment"])
    op.create_index("ix_sales_order_warehouse_id", "sales_order", ["warehouse_id"])

    op.create_table(
        "sales_order_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("unit_price_amount", Money4(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"], ["sales_order.id"], name="fk_sales_order_line_order_id_sales_order"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sales_order_line"),
    )
    op.create_index("ix_sales_order_line_order_id", "sales_order_line", ["order_id"])
    op.create_index("ix_sales_order_line_internal_sku", "sales_order_line", ["internal_sku"])

    op.create_table(
        "order_exception",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("tags_json", sa.JSON(), nullable=False),
        sa.Column("resolution_note", sa.String(length=2000), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"], ["sales_order.id"], name="fk_order_exception_order_id_sales_order"
        ),
        sa.ForeignKeyConstraint(
            ["store_id"], ["store.id"], name="fk_order_exception_store_id_store"
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_order_exception_warehouse_id_warehouse"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_order_exception"),
    )
    op.create_index("ix_order_exception_order_id", "order_exception", ["order_id"])
    op.create_index("ix_order_exception_store_id", "order_exception", ["store_id"])
    op.create_index("ix_order_exception_warehouse_id", "order_exception", ["warehouse_id"])
    op.create_index("ix_order_exception_kind", "order_exception", ["kind"])
    op.create_index("ix_order_exception_status", "order_exception", ["status"])

    _backfill_from_order_line(op.get_bind())


def downgrade() -> None:
    op.drop_index("ix_order_exception_status", table_name="order_exception")
    op.drop_index("ix_order_exception_kind", table_name="order_exception")
    op.drop_index("ix_order_exception_warehouse_id", table_name="order_exception")
    op.drop_index("ix_order_exception_store_id", table_name="order_exception")
    op.drop_index("ix_order_exception_order_id", table_name="order_exception")
    op.drop_table("order_exception")

    op.drop_index("ix_sales_order_line_internal_sku", table_name="sales_order_line")
    op.drop_index("ix_sales_order_line_order_id", table_name="sales_order_line")
    op.drop_table("sales_order_line")

    op.drop_index("ix_sales_order_warehouse_id", table_name="sales_order")
    op.drop_index("ix_sales_order_fulfillment", table_name="sales_order")
    op.drop_index("ix_sales_order_status", table_name="sales_order")
    op.drop_index("ix_sales_order_ordered_at", table_name="sales_order")
    op.drop_index("ix_sales_order_order_no", table_name="sales_order")
    op.drop_index("ix_sales_order_store_id", table_name="sales_order")
    op.drop_table("sales_order")
