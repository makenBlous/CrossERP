"""库存唯一记账入口 post_stock_movement 单元测试与静态守卫。"""

from __future__ import annotations

import ast
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.core.money import to_amount_minor
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.schema import StockBalance, StockMovement, Warehouse
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.posting import post_stock_movement


def _prepare_warehouse(engine, *, kind: str = "domestic") -> Warehouse:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    wh = Warehouse(
        id=uuid4(),
        name=f"测试仓-{uuid4().hex[:6]}",
        kind=kind,
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(wh)
    return wh


@pytest.mark.parametrize(
    ("steps", "expected_qty", "expected_amount_minor", "expected_unit_cost"),
    [
        # 07 A-5.1 标准算例: 10 件 7,850,001 出 4 件 -> 出库 3,140,000, 结存 6 件 4,710,001
        (
            [
                (10, 7_850_001),
                (-4, None),
            ],
            6,
            4_710_001,
            "78.5000",
        ),
        # 多次入库出库移动加权, 零浮点误差
        (
            [
                (10, 1_000_000),  # 10 件 100.0000 元
                (10, 2_000_000),  # 20 件 300.0000 元 (单价 15.0000)
                (-5, None),  # 出 5 件: (3000000 * 5 + 10) // 20 = 750000 -> 结存 15 件 2250000
                (5, 1_100_000),  # 20 件 3350000 (单价 16.7500)
                (-3, None),  # 出 3 件: (3350000 * 3 + 10) // 20 = 502500 -> 结存 17 件 2847500
            ],
            17,
            2_847_500,
            "16.7500",
        ),
        # 全部出清归零: 单价为 "0.0000"
        (
            [
                (4, 1_234_567),
                (-4, None),
            ],
            0,
            0,
            "0.0000",
        ),
        # 定额出库 (两段调拨/红字冲销等额核销)
        (
            [
                (10, 5_000_003),
                (-4, -2_000_001),
            ],
            6,
            3_000_002,
            "50.0000",
        ),
    ],
)
def test_post_stock_movement_moving_average_table(
    tmp_path: Path,
    steps: list[tuple[int, int | None]],
    expected_qty: int,
    expected_amount_minor: int,
    expected_unit_cost: str,
) -> None:
    url = sqlite_file_url(tmp_path / "posting.db")
    upgrade_head(url)
    engine = make_engine(url)
    try:
        wh = _prepare_warehouse(engine)
        t0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
        last_movement = None
        with Session(engine) as session, session.begin():
            for idx, (qty_delta, value_delta) in enumerate(steps):
                last_movement = post_stock_movement(
                    session,
                    warehouse_id=wh.id,
                    internal_sku="SKU-A51",
                    batch_id=None,
                    qty_delta=qty_delta,
                    value_delta_minor=value_delta,
                    source_type="inventory_doc",
                    source_id=uuid4(),
                    posted_at=t0.replace(minute=idx),
                    currency="CNY",
                    is_sellable=True,
                )
        assert last_movement is not None

        with Session(engine) as session:
            movements = list(
                session.scalars(select(StockMovement).order_by(StockMovement.posted_at.asc()))
            )
            assert len(movements) == len(steps)
            if len(steps) == 2 and steps[0] == (10, 7_850_001) and steps[1] == (-4, None):
                assert to_amount_minor(movements[1].value_delta_minor) == -3_140_000
                assert movements[1].balance_qty == 6
                assert to_amount_minor(movements[1].balance_value_minor) == 4_710_001
            bal = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == wh.id,
                    StockBalance.internal_sku == "SKU-A51",
                    StockBalance.batch_key == "",
                )
            )
            assert bal is not None
            assert bal.on_hand == expected_qty
            assert to_amount_minor(bal.balance_amount_minor) == expected_amount_minor
            assert isinstance(bal.moving_avg_unit_cost, str)
            assert bal.moving_avg_unit_cost == expected_unit_cost
            assert isinstance(bal.balance_amount_minor, Decimal)
    finally:
        engine.dispose()
        downgrade_base(url)


def test_post_stock_movement_rejects_negative_stock_and_invalid_inputs(tmp_path: Path) -> None:
    url = sqlite_file_url(tmp_path / "posting_err.db")
    upgrade_head(url)
    engine = make_engine(url)
    try:
        wh = _prepare_warehouse(engine)
        t0 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)

        # 1. 无余额直接出库 -> 422 NEGATIVE_STOCK_DENIED, 不写流水与余额
        with pytest.raises(APIError) as exc_empty, Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=wh.id,
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=-1,
                value_delta_minor=None,
                source_type="sales_order",
                source_id=uuid4(),
                posted_at=t0,
            )
        assert exc_empty.value.code is ErrorCode.VALIDATION_FAILED
        assert exc_empty.value.status_code == 422
        assert exc_empty.value.details == {"rule": "NEGATIVE_STOCK_DENIED"}

        with Session(engine) as session:
            assert session.scalar(select(func.count()).select_from(StockMovement)) == 0
            assert session.scalar(select(func.count()).select_from(StockBalance)) == 0

        # 2. 先入 3 件, 再出 4 件 -> 拒绝, 余额和流水行数保持 3 件 / 1 行
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=wh.id,
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=3,
                value_delta_minor=300_000,
                source_type="purchase_receipt",
                source_id=uuid4(),
                posted_at=t0,
            )

        with pytest.raises(APIError) as exc_over, Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=wh.id,
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=-4,
                value_delta_minor=None,
                source_type="sales_order",
                source_id=uuid4(),
                posted_at=t0,
            )
        assert exc_over.value.code is ErrorCode.VALIDATION_FAILED
        assert exc_over.value.status_code == 422
        assert exc_over.value.details == {"rule": "NEGATIVE_STOCK_DENIED"}

        with Session(engine) as session:
            assert session.scalar(select(func.count()).select_from(StockMovement)) == 1
            bal = session.scalar(select(StockBalance).where(StockBalance.internal_sku == "SKU-NEG"))
            assert bal is not None
            assert bal.on_hand == 3
            assert to_amount_minor(bal.balance_amount_minor) == 300_000

        # 3. 仓库不存在 -> 404
        with pytest.raises(APIError) as exc_wh, Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=uuid4(),
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=1,
                value_delta_minor=10_000,
                source_type="inventory_doc",
                source_id=uuid4(),
                posted_at=t0,
            )
        assert exc_wh.value.status_code == 404

        # 4. qty_delta == 0 / 非 CNY / 定额出库残余负金额 -> 422
        for bad_kwargs in (
            {"qty_delta": 0, "value_delta_minor": 0, "currency": "CNY"},
            {"qty_delta": 1, "value_delta_minor": 100, "currency": "USD"},
            {"qty_delta": 1, "value_delta_minor": None, "currency": "CNY"},
            {"qty_delta": -1, "value_delta_minor": -500_000, "currency": "CNY"},
            {"qty_delta": -1, "value_delta_minor": 100, "currency": "CNY"},
        ):
            with pytest.raises(APIError) as exc_bad, Session(engine) as session, session.begin():
                post_stock_movement(
                    session,
                    warehouse_id=wh.id,
                    internal_sku="SKU-NEG",
                    batch_id=None,
                    source_type="inventory_doc",
                    source_id=uuid4(),
                    posted_at=t0,
                    **bad_kwargs,  # type: ignore[arg-type]
                )
            assert exc_bad.value.code is ErrorCode.VALIDATION_FAILED
            assert exc_bad.value.status_code == 422
    finally:
        engine.dispose()
        downgrade_base(url)


def test_post_stock_movement_concurrent_deductions_never_go_negative(tmp_path: Path) -> None:
    url = sqlite_file_url(tmp_path / "posting_concurrent.db")
    upgrade_head(url)
    engine = make_engine(url)
    try:
        wh = _prepare_warehouse(engine)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=wh.id,
                internal_sku="SKU-RACE",
                batch_id=None,
                qty_delta=5,
                value_delta_minor=500_000,
                source_type="purchase_receipt",
                source_id=uuid4(),
                posted_at=now,
            )

        def _try_issue(_idx: int) -> str:
            try:
                with Session(engine) as session, session.begin():
                    post_stock_movement(
                        session,
                        warehouse_id=wh.id,
                        internal_sku="SKU-RACE",
                        batch_id=None,
                        qty_delta=-1,
                        value_delta_minor=None,
                        source_type="sales_order",
                        source_id=uuid4(),
                        posted_at=now,
                    )
                return "ok"
            except APIError as exc:
                return exc.code.value
            except OperationalError:
                return "sqlite_busy"

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(_try_issue, range(12)))

        success_count = sum(1 for item in outcomes if item == "ok")
        assert 1 <= success_count <= 5

        with Session(engine) as session:
            bal = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == wh.id,
                    StockBalance.internal_sku == "SKU-RACE",
                )
            )
            assert bal is not None
            assert bal.on_hand >= 0
            assert bal.on_hand == 5 - success_count
            movements = list(
                session.scalars(
                    select(StockMovement).where(StockMovement.internal_sku == "SKU-RACE")
                )
            )
            assert len(movements) == 1 + success_count
            assert sum(m.qty_delta for m in movements) == bal.on_hand
            assert sum(to_amount_minor(m.value_delta_minor) for m in movements) == to_amount_minor(
                bal.balance_amount_minor
            )
    finally:
        engine.dispose()
        downgrade_base(url)


def test_stock_movement_is_append_only_across_src() -> None:
    """静态守卫: 全仓 src/ 不得存在更新或删除 StockMovement 的代码路径."""
    src_root = Path("src/crosserp")
    sql_forbidden = re.compile(r"\b(?:UPDATE|DELETE\s+FROM)\s+stock_movement\b", re.IGNORECASE)
    for py_file in src_root.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert not sql_forbidden.search(text), f"{py_file} 出现修改/删除 stock_movement 的 SQL"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"update", "delete"}
                and node.args
            ):
                first = node.args[0]
                if isinstance(first, ast.Name) and first.id == "StockMovement":
                    pytest.fail(f"{py_file}:{node.lineno} 禁止 update/delete(StockMovement)")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"update", "delete"}
                and node.args
            ):
                first = node.args[0]
                if isinstance(first, ast.Name) and first.id == "StockMovement":
                    pytest.fail(f"{py_file}:{node.lineno} 禁止 .update/.delete(StockMovement)")
