"""唯一库存记账入口(移动加权计价与只追加流水)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import Batch, StockBalance, StockMovement, Warehouse

_SCALE_INT = 10000
_SCALE_DECIMAL = Decimal(10000)
_UNIT_COST_QUANTUM = Decimal("0.0001")
_ZERO_UNIT_COST = "0.0000"


def _compute_moving_avg_unit_cost(balance_amount_minor: int, balance_qty: int) -> str:
    """使用 Decimal 计算展示用移动加权单价, 禁止浮点."""
    if balance_qty == 0:
        return _ZERO_UNIT_COST
    unit_cost = (Decimal(balance_amount_minor) / (_SCALE_DECIMAL * Decimal(balance_qty))).quantize(
        _UNIT_COST_QUANTUM,
        rounding=ROUND_HALF_UP,
    )
    return format(unit_cost, "f")


def post_stock_movement(
    session: Session,
    *,
    warehouse_id: UUID,
    internal_sku: str,
    batch_id: UUID | None,
    qty_delta: int,
    value_delta_minor: int | None,
    source_type: str,
    source_id: UUID,
    posted_at: datetime,
    currency: str = "CNY",
    is_sellable: bool = True,
) -> StockMovement:
    """唯一库存台账记账入口.

    在同一事务内原子校验负库存、更新结存余额并追加只写 StockMovement 流水.
    """
    if isinstance(qty_delta, bool) or not isinstance(qty_delta, int) or qty_delta == 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "qty_delta 必须为非零整数",
            status_code=422,
        )
    if currency != "CNY":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "库存台账当前仅支持 CNY 币种",
            details={"currency": currency},
            status_code=422,
        )
    sku_clean = internal_sku.strip()
    if not sku_clean:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "internal_sku 不能为空",
            status_code=422,
        )
    if posted_at.tzinfo is None or posted_at.tzinfo.utcoffset(posted_at) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "posted_at 必须带时区",
            status_code=422,
        )

    warehouse = session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise not_found(message="仓库不存在")

    if batch_id is not None:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise not_found(message="批次不存在")
        if batch.internal_sku != sku_clean:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "批次与 internal_sku 不匹配",
                details={"batchId": str(batch_id), "internalSku": sku_clean},
                status_code=422,
            )

    batch_key = str(batch_id) if batch_id is not None else ""
    stmt = select(StockBalance).where(
        StockBalance.warehouse_id == warehouse_id,
        StockBalance.internal_sku == sku_clean,
        StockBalance.batch_key == batch_key,
    )
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    balance = session.scalar(stmt)

    old_qty = 0 if balance is None else balance.on_hand
    old_amount = 0 if balance is None else to_amount_minor(balance.balance_amount_minor)

    new_qty = old_qty + qty_delta
    if new_qty < 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "库存不足, 禁止负库存",
            details={"rule": "NEGATIVE_STOCK_DENIED"},
            status_code=422,
        )

    if qty_delta > 0:
        if (
            value_delta_minor is None
            or isinstance(value_delta_minor, bool)
            or not isinstance(value_delta_minor, int)
            or value_delta_minor < 0
        ):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "入库金额 value_delta_minor 必须为非负整数",
                details={"rule": "AMOUNT_REQUIRED"},
                status_code=422,
            )
        actual_value_delta = value_delta_minor
        new_amount = old_amount + actual_value_delta
    else:
        if value_delta_minor is None:
            q_out = -qty_delta
            issue_amount = (old_amount * q_out + old_qty // 2) // old_qty
            actual_value_delta = -issue_amount
            new_amount = old_amount - issue_amount
        else:
            if (
                isinstance(value_delta_minor, bool)
                or not isinstance(value_delta_minor, int)
                or value_delta_minor > 0
            ):
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "定额出库 value_delta_minor 必须为非正整数",
                    status_code=422,
                )
            if old_amount + value_delta_minor < 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "定额出库后结存金额不能为负",
                    status_code=422,
                )
            actual_value_delta = value_delta_minor
            new_amount = old_amount + actual_value_delta

    unit_cost_str = _compute_moving_avg_unit_cost(new_amount, new_qty)
    new_amount_dec = Decimal(new_amount).scaleb(-4)
    value_delta_dec = Decimal(actual_value_delta).scaleb(-4)
    posted_utc = posted_at.astimezone(UTC)

    if balance is None:
        balance = StockBalance(
            id=uuid4(),
            warehouse_id=warehouse_id,
            internal_sku=sku_clean,
            batch_id=batch_id,
            batch_key=batch_key,
            on_hand=new_qty,
            reserved=0,
            balance_amount_minor=new_amount_dec,
            currency=currency,
            moving_avg_unit_cost=unit_cost_str,
            is_sellable=is_sellable,
            version=1,
            updated_at=posted_utc,
        )
        session.add(balance)
        session.flush()
    else:
        old_version = balance.version
        update_stmt = (
            update(StockBalance)
            .where(
                StockBalance.id == balance.id,
                StockBalance.version == old_version,
                StockBalance.on_hand + qty_delta >= 0,
            )
            .values(
                on_hand=new_qty,
                balance_amount_minor=new_amount_dec,
                moving_avg_unit_cost=unit_cost_str,
                version=old_version + 1,
                updated_at=posted_utc,
            )
        )
        result = cast(CursorResult[Any], session.execute(update_stmt))
        if result.rowcount != 1:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "库存结存发生并发变更, 请重试",
                status_code=409,
            )
        session.expire(balance)

    movement = StockMovement(
        id=uuid4(),
        warehouse_id=warehouse_id,
        internal_sku=sku_clean,
        batch_id=batch_id,
        qty_delta=qty_delta,
        value_delta_minor=value_delta_dec,
        currency=currency,
        balance_qty=new_qty,
        balance_value_minor=new_amount_dec,
        moving_avg_unit_cost=unit_cost_str,
        source_type=source_type,
        source_id=source_id,
        posted_at=posted_utc,
    )
    session.add(movement)
    session.flush()
    return movement


__all__ = ["post_stock_movement"]
