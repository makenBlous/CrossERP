"""Stage 4 (FE-P2) 隔离端口 mock / real 双跑验收脚本。

用法：
    uv run --no-sync python scripts/verify_fe_real_p2.py
"""

# 脚本输出与验收断言沿用项目中文口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.orm import Session

from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Batch,
    Carrier,
    DocumentLink,
    IamPermissionOverride,
    Notification,
    OrderException,
    ProfitSnapshot,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
    Shipment,
    Sku,
    Store,
    Supplier,
    TrackingEvent,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"
BACKEND_PORT = 18111
FRONTEND_PORT = 18112
FORBIDDEN_PORTS: frozenset[int] = frozenset({5173, 8000, 4173, 4184})
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
DTS_FILES: tuple[str, ...] = (
    "frontend/auto-imports.d.ts",
    "frontend/components.d.ts",
    "frontend/typed-router.d.ts",
)

OWNER_PASS = "Verify-Owner-P2-2026!"
ROLE_TEST_PASS = "Verify-Role-P2-2026!"

ESLINT_TARGETS: tuple[str, ...] = (
    "src/api",
    "src/stores",
    "src/mocks/services/errors.ts",
    "src/plugins/1.router/guards.ts",
    "src/config/pages.ts",
    "src/pages/login.vue",
    "src/pages/forgot-password.vue",
    "src/pages/reset-password.vue",
)


def _verify_dir() -> Path:
    if "TEMP" not in os.environ:
        raise RuntimeError("环境变量 TEMP 缺失，无法创建隔离验收目录")
    return Path(os.environ["TEMP"]) / "cx-pw" / "sdd" / "stage4-fe-p2" / "verify"


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    step: str,
) -> str:
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"[{step}] 执行失败 (exit={completed.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
        )
    return completed.stdout


def _restore_dts(env: dict[str, str]) -> None:
    _run_cmd(
        ["git", "checkout", "--", *DTS_FILES],
        cwd=REPO_ROOT,
        env=env,
        step="还原前端自动生成 d.ts",
    )


def _clean_vite_env(base_env: dict[str, str]) -> dict[str, str]:
    env = dict(base_env)
    for key in (
        "VITE_API_MODE",
        "VITE_API_REAL_MODULES",
        "VITE_API_PROXY_TARGET",
        "VITE_API_BASE_URL",
    ):
        env.pop(key, None)
    return env


def _build_frontend_mock(base_env: dict[str, str], *, step: str) -> None:
    mock_env = _clean_vite_env(base_env)
    mock_env["VITE_API_MODE"] = "mock"
    try:
        _run_cmd(
            ["node", "node_modules/vite/bin/vite.js", "build"],
            cwd=FRONTEND_DIR,
            env=mock_env,
            step=step,
        )
    finally:
        _restore_dts(base_env)


def _assert_port_free(port: int) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            raise RuntimeError(f"端口 {port} 仍处于监听状态")
    except OSError:
        return


def _terminate_process(proc: subprocess.Popen[str] | None, name: str) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                check=False,
                capture_output=True,
                text=True,
            )
            proc.wait(timeout=5)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"关闭子进程 {name} (pid={proc.pid}) 失败: {exc}") from exc


def _wait_ready(
    url: str,
    *,
    label: str,
    proc: subprocess.Popen[str],
    log_path: Path,
    timeout_sec: float = 20.0,
) -> None:
    deadline = time.monotonic() + timeout_sec
    last_detail = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"{label} 进程提前退出 (code={proc.returncode}):\n{log_text}")
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return
            last_detail = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last_detail = str(exc)
        time.sleep(0.3)
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    raise RuntimeError(f"等待 {label} ({url}) 就绪超时 ({timeout_sec}s): {last_detail}\n{log_text}")


def _write_stage_a_tsx_script(verify_dir: Path) -> Path:
    script_path = verify_dir / "fe-stage-a-check.ts"
    http_ts = (FRONTEND_DIR / "src" / "api" / "http.ts").as_posix()
    money_ts = (FRONTEND_DIR / "src" / "utils" / "money.ts").as_posix()
    content = (
        f"import {{ STAGE4_REAL_MODULES, isRealModule }} from '{http_ts}'\n"
        f"import {{ addMinor, minorFromDecimal, minorToDecimal, toDisplay }} from '{money_ts}'\n"
        "\n"
        "if (STAGE4_REAL_MODULES.length !== 15)\n"
        "  throw new Error(`STAGE4_REAL_MODULES 长度必须为 15: ${STAGE4_REAL_MODULES.length}`)\n"
        "for (const key of STAGE4_REAL_MODULES) {\n"
        "  if (isRealModule(key) !== false)\n"
        "    throw new Error(`无环境变量时 isRealModule(${key}) 必须为 false`)\n"
        "}\n"
        "if (minorFromDecimal('12.3450') !== 123450)\n"
        "  throw new Error('minorFromDecimal(12.3450) 精度校验失败')\n"
        "if (minorToDecimal(123450) !== '12.345')\n"
        "  throw new Error('minorToDecimal(123450) 校验失败')\n"
        "if (addMinor(123450, 550) !== 124000)\n"
        "  throw new Error('addMinor(123450, 550) 校验失败')\n"
        "if (toDisplay(1450, 'CNY') !== 0.15)\n"
        "  throw new Error(`toDisplay(1450, 'CNY') 必须为 0.15: ${toDisplay(1450, 'CNY')}`)\n"
        "console.log('STAGE_A_TSX_CHECK_OK')\n"
    )
    script_path.write_text(content, encoding="utf-8")
    return script_path


def run_stage_a(verify_dir: Path, base_env: dict[str, str]) -> dict[str, str]:
    """阶段 A：默认 mock 模式类型检查、ESLint、构建与 TS 开关/万分位精度检查。"""
    clean_env = _clean_vite_env(base_env)

    _run_cmd(
        ["node", "node_modules/vue-tsc/bin/vue-tsc.js", "--noEmit"],
        cwd=FRONTEND_DIR,
        env=clean_env,
        step="Stage A - vue-tsc",
    )
    _run_cmd(
        [
            "node",
            "node_modules/eslint/bin/eslint.js",
            *ESLINT_TARGETS,
            "-c",
            ".eslintrc.cjs",
            "--ext",
            ".ts,.js,.cjs,.vue,.tsx,.jsx",
        ],
        cwd=FRONTEND_DIR,
        env=clean_env,
        step="Stage A - eslint",
    )
    _build_frontend_mock(clean_env, step="Stage A - vite build (mock)")

    tsx_script = _write_stage_a_tsx_script(verify_dir)
    tsx_out = _run_cmd(
        ["node", "node_modules/tsx/dist/cli.mjs", "--tsconfig", "tsconfig.json", str(tsx_script)],
        cwd=FRONTEND_DIR,
        env=clean_env,
        step="Stage A - tsx mock & money check",
    )
    if "STAGE_A_TSX_CHECK_OK" not in tsx_out:
        raise RuntimeError(f"Stage A tsx 自检输出异常: {tsx_out}")

    return {
        "vueTsc": "passed",
        "eslint": "passed",
        "mockBuild": "passed",
        "tsxCheck": "STAGE_A_TSX_CHECK_OK",
    }


def _assign_role(
    session: Session,
    *,
    user_id: UUID,
    role_id: str,
    granted_by: UUID,
    granted_at: datetime,
) -> None:
    session.add(
        UserRole(
            user_id=user_id,
            role=role_id,
            granted_by=granted_by,
            granted_at=granted_at,
        )
    )


def _grant_permission(
    session: Session,
    *,
    user_id: UUID,
    permission: str,
    reason: str,
    now: datetime,
) -> None:
    session.add(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect="allow",
            reason=reason,
            data_scopes=[],
            created_at=now,
        )
    )


def _seed_isolated_db(db_url: str) -> dict[str, Any]:
    upgrade_head(db_url)
    engine = make_engine(db_url)
    now = datetime.now(UTC)
    beijing_period = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m")
    try:
        with Session(engine, expire_on_commit=False) as session, session.begin():
            if session.get(Warehouse, TRANSIT_WAREHOUSE_ID) is None:
                session.add(
                    Warehouse(
                        id=TRANSIT_WAREHOUSE_ID,
                        name="系统在途仓",
                        kind="transit",
                        country="CN",
                        owner=None,
                        status="active",
                        version=1,
                        created_by=None,
                        created_at=now,
                        updated_at=now,
                    )
                )

            wh_cn = Warehouse(
                id=uuid4(),
                name="华南主仓",
                kind="domestic",
                country="CN",
                owner=None,
                status="active",
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
            wh_us = Warehouse(
                id=uuid4(),
                name="美西海外仓",
                kind="overseas",
                country="US",
                owner=None,
                status="active",
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
            session.add_all([wh_cn, wh_us])

            store_a = Store(
                id=uuid4(),
                platform="amazon",
                marketplace="US",
                name="Amazon.com",
                currency="USD",
                version=1,
            )
            store_b = Store(
                id=uuid4(),
                platform="amazon",
                marketplace="DE",
                name="Amazon.de",
                currency="EUR",
                version=1,
            )
            session.add_all([store_a, store_b])
            session.flush()

            sku_a = Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="AMZ-P2-001",
                internal_sku="SKU-P2-001",
                title="P2 验收主测商品A",
                active=True,
                created_at=now,
                updated_at=now,
            )
            sku_b = Sku(
                id=uuid4(),
                store_id=store_b.id,
                platform_sku="AMZ-P2-002",
                internal_sku="SKU-P2-002",
                title="P2 验收店铺B商品",
                active=True,
                created_at=now,
                updated_at=now,
            )
            batch_a = Batch(
                id=uuid4(),
                batch_no="BATCH-P2-001",
                internal_sku="SKU-P2-001",
                expires_at=(now + timedelta(days=20)).date(),
                version=1,
                created_at=now,
                updated_at=now,
            )
            sup_seed = Supplier(
                id=uuid4(),
                name="P2种子CNY供应商",
                currency="CNY",
                tax_id="91440300MA5VERIFY1",
                bank_account="6222021001123456789",
                status="active",
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add_all([sku_a, sku_b, batch_a, sup_seed])
            session.flush()

            # 写入期初无批次库存与带批次库存，满足补货试算、发货、物流头程与 I12 效期列表
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku="SKU-P2-001",
                batch_id=None,
                qty_delta=10,
                value_delta_minor=100_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=now - timedelta(days=5),
                currency="CNY",
                is_sellable=True,
            )
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku="SKU-P2-001",
                batch_id=batch_a.id,
                qty_delta=10,
                value_delta_minor=100_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=now - timedelta(days=5),
                currency="CNY",
                is_sellable=True,
            )

            # 订单 A1 (pending -> shipSalesOrder -> registerSalesReturn)
            so_a = SalesOrder(
                id=uuid4(),
                store_id=store_a.id,
                order_no="SO-P2-A-001",
                ordered_at=now - timedelta(days=2),
                status="pending",
                fulfillment="Merchant",
                warehouse_id=wh_cn.id,
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            # 订单 A2 (已发货 + 历史高销量，支撑补货试算需求并供 disposeSalesReturn 测试)
            so_a_ret = SalesOrder(
                id=uuid4(),
                store_id=store_a.id,
                order_no="SO-P2-A-002",
                ordered_at=now - timedelta(days=2),
                status="shipped",
                fulfillment="Merchant",
                warehouse_id=wh_cn.id,
                shipped_at=now - timedelta(days=1),
                tracking_no="TRK-P2-A-002",
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            # 订单 B (归属 store_b / wh_us，用于验证 store_op_bound 双维越权拦截)
            so_b = SalesOrder(
                id=uuid4(),
                store_id=store_b.id,
                order_no="SO-P2-B-001",
                ordered_at=now - timedelta(days=1),
                status="pending",
                fulfillment="Merchant",
                warehouse_id=wh_us.id,
                refund_amount_minor=Decimal("0.0000"),
                currency="EUR",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add_all([so_a, so_a_ret, so_b])
            session.flush()

            session.add_all(
                [
                    SalesOrderLine(
                        id=uuid4(),
                        order_id=so_a.id,
                        line_no=1,
                        internal_sku="SKU-P2-001",
                        title="P2 验收主测商品A",
                        qty=2,
                        unit_price_amount=Decimal("25.0000"),
                        currency="USD",
                    ),
                    SalesOrderLine(
                        id=uuid4(),
                        order_id=so_a_ret.id,
                        line_no=1,
                        internal_sku="SKU-P2-001",
                        title="P2 验收主测商品A",
                        qty=40,
                        unit_price_amount=Decimal("25.0000"),
                        currency="USD",
                    ),
                    SalesOrderLine(
                        id=uuid4(),
                        order_id=so_b.id,
                        line_no=1,
                        internal_sku="SKU-P2-002",
                        title="P2 验收店铺B商品",
                        qty=1,
                        unit_price_amount=Decimal("30.0000"),
                        currency="EUR",
                    ),
                ]
            )

            # 为 so_a_ret 补齐原出库流水与待处置退货单，供 disposeSalesReturn('restock') 直接验证
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku="SKU-P2-001",
                batch_id=None,
                qty_delta=-2,
                value_delta_minor=-20_000,
                source_type="sales_order_ship",
                source_id=so_a_ret.id,
                posted_at=now - timedelta(days=1),
                currency="CNY",
                is_sellable=True,
            )
            seeded_return = SalesReturn(
                id=uuid4(),
                order_id=so_a_ret.id,
                store_id=store_a.id,
                warehouse_id=wh_cn.id,
                status="registered",
                disposition=None,
                disposed_at=None,
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
            session.add(seeded_return)
            session.flush()
            session.add(
                SalesReturnLine(
                    id=uuid4(),
                    return_id=seeded_return.id,
                    line_no=1,
                    internal_sku="SKU-P2-001",
                    qty=1,
                )
            )

            session.add(
                OrderException(
                    id=uuid4(),
                    order_id=so_a.id,
                    store_id=store_a.id,
                    warehouse_id=wh_cn.id,
                    kind="address_invalid",
                    status="open",
                    tags_json=["verify"],
                    resolution_note="待核对收货地址",
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

            # 播种利润快照与单据链，供工作台与 D05 业务链追溯使用
            session.add(
                ProfitSnapshot(
                    id=uuid4(),
                    store_id=store_a.id,
                    period=beijing_period,
                    internal_sku="SKU-P2-001",
                    revenue=Decimal("500.0000"),
                    fees=Decimal("-50.0000"),
                    refunds=Decimal("0.0000"),
                    promotion=Decimal("0.0000"),
                    cogs=Decimal("100.0000"),
                    freight=Decimal("20.0000"),
                    ads=Decimal("10.0000"),
                    profit=Decimal("320.0000"),
                    currency="USD",
                    calc_version="profit-v1",
                    inputs_hash="b" * 64,
                    qty_sold=10,
                    qty_refunded=0,
                    qty_net=10,
                    fx_rate=Decimal("7.2000"),
                    profit_cny=Decimal("2304.0000"),
                    ads_included=True,
                    status="ok",
                    recon_run_id=None,
                )
            )

            seed_carrier = Carrier(
                id=uuid4(),
                name="P2种子承运商",
                status="active",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(seed_carrier)
            session.flush()
            seeded_shipment = Shipment(
                id=uuid4(),
                carrier_id=seed_carrier.id,
                origin_warehouse_id=wh_cn.id,
                destination_warehouse_id=wh_us.id,
                status="in_transit",
                eta=(now + timedelta(days=7)).date(),
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(seeded_shipment)
            session.flush()
            session.add(
                TrackingEvent(
                    id=uuid4(),
                    shipment_id=seeded_shipment.id,
                    occurred_at=now - timedelta(hours=4),
                    status="in_transit",
                    location="洛杉矶清关口岸",
                    tags_json=["customs"],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                DocumentLink(
                    id=uuid4(),
                    from_type="SalesOrder",
                    from_id=str(so_a.id),
                    to_type="Shipment",
                    to_id=str(seeded_shipment.id),
                    relation="fulfills",
                    created_at=now,
                )
            )

            # 创建多角色账号
            owner = create_user(
                session,
                username="owner_manager",
                password=OWNER_PASS,
                display_name="验收老板",
            )
            _assign_role(
                session,
                user_id=owner.id,
                role_id="owner_manager",
                granted_by=owner.id,
                granted_at=now,
            )

            purchaser = create_user(
                session,
                username="purchaser",
                password=ROLE_TEST_PASS,
                display_name="验收采购员",
            )
            for role_id in ("store_operator", "warehouse_logistics"):
                _assign_role(
                    session,
                    user_id=purchaser.id,
                    role_id=role_id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            for perm in (
                "material_request:read",
                "material_request:create",
                "material_request:write",
                "material_request:submit",
                "purchase_order:read",
                "purchase_order:create",
                "purchase_order:write",
                "purchase_order:submit",
                "purchase_receipt:read",
                "purchase_receipt:submit",
                "supplier:read",
                "supplier:create",
                "supplier:write",
                "supplier_scorecard:read",
                "supplier_scorecard:write",
                "contract:read",
                "request_for_quotation:read",
                "request_for_quotation:create",
                "request_for_quotation:write",
                "supplier_quotation:read",
            ):
                _grant_permission(
                    session,
                    user_id=purchaser.id,
                    permission=perm,
                    reason="FE-P2 verify purchaser",
                    now=now,
                )
            for sid in (store_a.id, store_b.id):
                session.add(
                    UserStoreGrant(
                        user_id=purchaser.id,
                        store_id=sid,
                        granted_by=owner.id,
                        granted_at=now,
                    )
                )
            for wid in (wh_cn.id, wh_us.id):
                session.add(
                    UserWarehouseGrant(
                        user_id=purchaser.id,
                        warehouse_id=wid,
                        granted_by=owner.id,
                        granted_at=now,
                    )
                )

            finance_mgr = create_user(
                session,
                username="finance_manager",
                password=ROLE_TEST_PASS,
                display_name="验收审批主管",
            )
            for role_id in ("finance_manager", "finance"):
                _assign_role(
                    session,
                    user_id=finance_mgr.id,
                    role_id=role_id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            for perm in (
                "purchase_order:read",
                "material_request:read",
                "material_request:approve",
                "report:read",
            ):
                _grant_permission(
                    session,
                    user_id=finance_mgr.id,
                    permission=perm,
                    reason="FE-P2 verify approver",
                    now=now,
                )
            for sid in (store_a.id, store_b.id):
                session.add(
                    UserStoreGrant(
                        user_id=finance_mgr.id,
                        store_id=sid,
                        granted_by=owner.id,
                        granted_at=now,
                    )
                )
            for wid in (wh_cn.id, wh_us.id):
                session.add(
                    UserWarehouseGrant(
                        user_id=finance_mgr.id,
                        warehouse_id=wid,
                        granted_by=owner.id,
                        granted_at=now,
                    )
                )

            # 绑定店铺 A 与仓库 wh_cn 的运营，无 sku.cost:read 且无 supplier:write
            store_op_bound = create_user(
                session,
                username="store_op_bound",
                password=ROLE_TEST_PASS,
                display_name="绑定店铺运营",
            )
            for role_id in ("store_operator", "warehouse_logistics"):
                _assign_role(
                    session,
                    user_id=store_op_bound.id,
                    role_id=role_id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            _grant_permission(
                session,
                user_id=store_op_bound.id,
                permission="supplier:read",
                reason="FE-P2 verify masked supplier read",
                now=now,
            )
            session.add(
                UserStoreGrant(
                    user_id=store_op_bound.id,
                    store_id=store_a.id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            )
            session.add(
                UserWarehouseGrant(
                    user_id=store_op_bound.id,
                    warehouse_id=wh_cn.id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            )

            store_op_empty = create_user(
                session,
                username="store_op_empty",
                password=ROLE_TEST_PASS,
                display_name="空店铺运营",
            )
            _assign_role(
                session,
                user_id=store_op_empty.id,
                role_id="store_operator",
                granted_by=owner.id,
                granted_at=now,
            )

            viewer = create_user(
                session,
                username="viewer",
                password=ROLE_TEST_PASS,
                display_name="外部只读",
            )
            _assign_role(
                session,
                user_id=viewer.id,
                role_id="external_viewer",
                granted_by=owner.id,
                granted_at=now,
            )
            session.add(
                UserStoreGrant(
                    user_id=viewer.id,
                    store_id=store_a.id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            )
            session.add(
                UserWarehouseGrant(
                    user_id=viewer.id,
                    warehouse_id=wh_cn.id,
                    granted_by=owner.id,
                    granted_at=now,
                )
            )

            # 仅对 purchaseorder 配置审批流规则，验证契约 #3-#4
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="purchaseorder",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(finance_mgr.id)}],
                    enabled=True,
                    updated_by=owner.id,
                    updated_at=now,
                )
            )

            # 为 owner_manager 预置一条未读站内通知
            session.add(
                Notification(
                    id=uuid4(),
                    recipient_user_id=owner.id,
                    kind="inventory_alert",
                    status="unread",
                    ref_entity="InventoryAlert",
                    ref_id=str(sku_a.id),
                    payload_json={"internalSku": "SKU-P2-001", "warehouseId": str(wh_cn.id)},
                    read_at=None,
                    created_at=now,
                )
            )
            session.flush()

            return {
                "storeAId": str(store_a.id),
                "storeBId": str(store_b.id),
                "whCnId": str(wh_cn.id),
                "whUsId": str(wh_us.id),
                "skuA": "SKU-P2-001",
                "skuB": "SKU-P2-002",
                "supplierId": str(sup_seed.id),
                "soAId": str(so_a.id),
                "soBId": str(so_b.id),
                "seededReturnId": str(seeded_return.id),
                "period": beijing_period,
                "ownerPass": OWNER_PASS,
                "rolePass": ROLE_TEST_PASS,
            }
    finally:
        engine.dispose()


def _verify_real_dist_bundle() -> list[str]:
    assets_dir = FRONTEND_DIR / "dist" / "assets"
    js_files = sorted(assets_dir.glob("*.js"))
    if not js_files:
        raise RuntimeError(f"构建产物缺失 JS 文件: {assets_dir}")

    combined_parts: list[str] = []
    for path in js_files:
        combined_parts.append(path.read_text(encoding="utf-8", errors="replace"))
    bundle_text = "\n".join(combined_parts)

    required_tokens = (
        "/api/v1/sales/orders",
        "/api/v1/inventory/warehouses",
        "/api/v1/procurement/orders",
        "/api/v1/logistics/shipments",
        "/api/v1/notify/rules",
        "/api/v1/dashboard/summary",
        "/api/v1/reports",
    )
    missing = [token for token in required_tokens if token not in bundle_text]
    if missing:
        raise RuntimeError(f"real 模式构建产物缺少预期 P2 API 路径特征: {missing}")

    if "http://127.0.0.1:18111" in bundle_text or ":18111" in bundle_text:
        raise RuntimeError("real 模式前端产物不应硬编码代理目标地址或端口 18111")

    return [path.name for path in js_files]


def _write_tsx_bootstrap_and_scripts(verify_dir: Path, seed: dict[str, Any]) -> tuple[Path, Path]:
    """生成 Node + tsx 运行期适配（Pinia + Cookie/CSRF fetch 拦截器 + real/mock 双脚本）。"""
    seed_path = verify_dir / "seed.json"
    seed_path.write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8")

    tsx_api_mjs = (
        FRONTEND_DIR / "node_modules" / "tsx" / "dist" / "esm" / "api" / "index.mjs"
    ).as_uri()
    pinia_mjs = (FRONTEND_DIR / "node_modules" / "pinia" / "dist" / "pinia.mjs").as_uri()

    def _bootstrap_header() -> str:
        return (
            "import fs from 'node:fs'\n"
            "import path from 'node:path'\n"
            "import { pathToFileURL } from 'node:url'\n"
            "import { registerHooks } from 'node:module'\n"
            f"import {{ register }} from '{tsx_api_mjs}'\n"
            "\n"
            "register()\n"
            "registerHooks({\n"
            "  load(url, context, nextLoad) {\n"
            "    const res = nextLoad(url, context)\n"
            "    if (url.includes('/frontend/src/') && typeof res.source === 'string') {\n"
            "      return { ...res, source: 'import.meta.env = process.env;\\n' + res.source }\n"
            "    }\n"
            "    return res\n"
            "  },\n"
            "})\n"
            "\n"
            "function createMemoryStorage() {\n"
            "  const store = new Map()\n"
            "  return {\n"
            "    getItem: k => (store.has(k) ? store.get(k) : null),\n"
            "    setItem: (k, v) => store.set(k, String(v)),\n"
            "    removeItem: k => store.delete(k),\n"
            "    clear: () => store.clear(),\n"
            "  }\n"
            "}\n"
            "globalThis.sessionStorage = createMemoryStorage()\n"
            "globalThis.localStorage = createMemoryStorage()\n"
            "\n"
            f"const {{ createPinia, setActivePinia }} = await import('{pinia_mjs}')\n"
            "setActivePinia(createPinia())\n"
            "\n"
            "const cookieJar = new Map()\n"
            "globalThis.document = {\n"
            "  get cookie() {\n"
            "    return [...cookieJar.entries()].map(([k, v]) => `${k}=${v}`).join('; ')\n"
            "  },\n"
            "  set cookie(raw) {\n"
            "    const idx = String(raw).indexOf('=')\n"
            "    if (idx > 0) {\n"
            "      const name = String(raw).slice(0, idx).trim()\n"
            "      cookieJar.set(name, String(raw).slice(idx + 1).trim())\n"
            "    }\n"
            "  },\n"
            "}\n"
            "const nativeFetch = globalThis.fetch\n"
            f"const BASE_ORIGIN = '{FRONTEND_URL}'\n"
            "globalThis.fetch = async (input, init = {}) => {\n"
            "  const rawUrl = typeof input === 'string' ? input : input.url\n"
            "  const url = rawUrl.startsWith('/') ? `${BASE_ORIGIN}${rawUrl}` : rawUrl\n"
            "  const headers = new Headers(init.headers || {})\n"
            "  if (cookieJar.size > 0 && !headers.has('cookie')) {\n"
            "    const pairs = [...cookieJar.entries()].map(([k, v]) => `${k}=${v}`)\n"
            "    headers.set('cookie', pairs.join('; '))\n"
            "  }\n"
            "  const res = await nativeFetch(url, { ...init, headers })\n"
            "  const getCookies = res.headers.getSetCookie?.bind(res.headers)\n"
            "  const setCookies = getCookies ? getCookies() : []\n"
            "  for (const line of setCookies) {\n"
            "    const pair = line.split(';')[0]\n"
            "    const eq = pair.indexOf('=')\n"
            "    if (eq <= 0) continue\n"
            "    const name = pair.slice(0, eq).trim()\n"
            "    const val = pair.slice(eq + 1).trim()\n"
            "    if (line.toLowerCase().includes('max-age=0') || val === '')\n"
            "      cookieJar.delete(name)\n"
            "    else cookieJar.set(name, val)\n"
            "  }\n"
            "  return res\n"
            "}\n"
            "\n"
            f"const seed = JSON.parse(fs.readFileSync({json.dumps(str(seed_path))}, 'utf-8'))\n"
            f"const FE_DIR = {json.dumps(str(FRONTEND_DIR))}\n"
            "const feImport = rel => import(pathToFileURL(path.resolve(FE_DIR, rel)).href)\n"
        )

    real_body = """
const { strict: assert } = await import('node:assert')

const { useSessionStore } = await feImport('src/stores/session.ts')
const { isRealModule } = await feImport('src/api/http.ts')
const inventory = await feImport('src/api/inventory.ts')
const replenishment = await feImport('src/api/replenishment.ts')
const finCost = await feImport('src/api/fin-cost.ts')
const procurement = await feImport('src/api/procurement.ts')
const workflows = await feImport('src/api/workflows.ts')
const logistics = await feImport('src/api/logistics.ts')
const orders = await feImport('src/api/orders.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const admin = await feImport('src/api/admin.ts')
const gapB = await feImport('src/api/gap-b.ts')
const gapC = await feImport('src/api/gap-c.ts')
const gapE = await feImport('src/api/gap-e.ts')
const dashboard = await feImport('src/api/dashboard.ts')
const home = await feImport('src/api/home.ts')

assert.equal(isRealModule('sales'), true)
assert.equal(isRealModule('inv'), true)
assert.equal(isRealModule('proc'), true)
assert.equal(isRealModule('logi'), true)
assert.equal(isRealModule('notify'), true)
assert.equal(isRealModule('dash'), true)
assert.equal(isRealModule('reports'), true)

const session = useSessionStore()
const summary = {}

async function loginAs(username, password) {
  cookieJar.clear()
  await session.loginWithCredentials(username, password)
  assert.equal(session.isLoggedIn, true)
}

await loginAs('owner_manager', seed.ownerPass)

// 1) 库存与台账
const createdWh = await inventory.createWarehouse({
  code: 'WH-P2-TMP',
  name: 'P2验收新增仓',
  kind: 'overseas',
  country: 'US',
  active: true,
})
assert.ok(createdWh.id)
const updatedWh = await inventory.updateWarehouse(createdWh.id, {
  code: 'WH-P2-TMP',
  name: 'P2验收新增仓-更新',
  kind: 'overseas',
  country: 'US',
  active: true,
})
assert.equal(updatedWh.name, 'P2验收新增仓-更新')

const inDoc = await inventory.createStockDoc({
  docType: 'inbound',
  warehouseId: seed.whCnId,
  internalSku: seed.skuA,
  qty: 5,
  amountMinor: 125000,
})
const postedIn = await inventory.completeStockDoc(inDoc.id)
assert.equal(postedIn.status, 'posted')

const onHandRes = await inventory.fetchOnHand()
const onHandRow = onHandRes.rows.find(r => r.sku === seed.skuA)
assert.ok(onHandRow && onHandRow.domesticQty >= 23, '在手库存应含入库新增数量')

const balances = await inventory.fetchBalances('domestic')
assert.ok(balances.some(b => b.internalSku === seed.skuA && b.onHand > 0))
const movements = await inventory.fetchMovements()
assert.ok(movements.some(m => m.internalSku === seed.skuA && m.qtyDelta === 5))
const alerts = await inventory.fetchAlerts()
assert.ok(Array.isArray(alerts))

const ledgerOwner = await finCost.fetchStockLedger()
const ledgerEntry = ledgerOwner.find(r => r.refId === inDoc.id && r.qtyDelta === 5)
assert.ok(ledgerEntry, '台账应包含本次入库流水')
assert.equal(Number.isInteger(ledgerEntry.amountDelta), true)
assert.equal(ledgerEntry.amountDelta, 125000)
assert.equal(Number.isInteger(ledgerEntry.balanceAmount), true)
summary['1_inventoryAndLedger'] = {
  warehouseId: createdWh.id,
  inDocId: inDoc.id,
  amountMinor: ledgerEntry.amountDelta,
}

// 2) 需求因子与补货（提议人 != 审批人）
await loginAs('purchaser', seed.rolePass)
const factor = await replenishment.proposeFactor(seed.skuA, 'season', '1.50')
assert.equal(factor.status, 'proposed')

await loginAs('finance_manager', seed.rolePass)
const approvedFactor = await replenishment.approveFactor(factor.id)
assert.equal(approvedFactor.status, 'active')

await loginAs('owner_manager', seed.ownerPass)
const factors = await replenishment.listDemandFactors(seed.skuA)
assert.ok(factors.some(f => f.id === factor.id && f.status === 'active'))

const plan = await replenishment.runPlan()
assert.ok(plan.id && plan.lines.length >= 1, '补货试算必须生成至少一行计划')
const latestPlan = await replenishment.getLatestReplenishmentPlan()
assert.equal(latestPlan.id, plan.id)
const targetLine =
  latestPlan.lines.find(l => l.internalSku === seed.skuA && l.suggestedQty > 0)
  ?? latestPlan.lines[0]
const frozenLine = await replenishment.freezePlanLine(latestPlan.id, targetLine.id, true)
assert.equal(frozenLine.frozen, true)
const unfrozenLine = await replenishment.freezePlanLine(latestPlan.id, targetLine.id, false)
assert.equal(unfrozenLine.frozen, false)
const converted = await replenishment.convertPlanLine(
  latestPlan.id,
  targetLine.id,
  seed.supplierId,
)
assert.ok(converted.purchase.id)
summary['2_replenishment'] = {
  factorId: factor.id,
  planId: latestPlan.id,
  convertedPoId: converted.purchase.id,
}

// 3) 采购、审批契约 #3-#4、收退与对账
await loginAs('purchaser', seed.rolePass)
const lookups = await procurement.fetchSupplyLookups()
assert.ok(
  lookups.suppliers.length >= 1
    && lookups.warehouses.length >= 2
    && lookups.skus.length >= 1,
)

const sup = await procurement.createSupplier({
  name: 'P2验收新供应商',
  country: 'CN',
  currency: 'CNY',
  taxId: '91440300MA5NEW001',
  bankAccount: '6222021001888777666',
})
const supDetail = await procurement.fetchSupplier(sup.id)
assert.ok(supDetail && supDetail.id === sup.id)

const po = await procurement.createPurchaseOrder({
  supplierId: sup.id,
  warehouseId: seed.whCnId,
  expectedAt: '2026-12-20',
  currency: 'CNY',
  lines: [{ internalSku: seed.skuA, qty: 4, unitCost: '20.00' }],
})
assert.equal(po.status, 'draft')

const submittedPo = await workflows.submitPurchaseOrder(po.id)
assert.equal(submittedPo.status, 'submitted')

// 契约 #3-#4：审批人走 /approvals/{id}/decide 审批生效
await loginAs('finance_manager', seed.rolePass)
const approvedPo = await workflows.approvePurchaseOrder(po.id)
assert.equal(approvedPo.status, 'approved')

await loginAs('purchaser', seed.rolePass)
const received = await workflows.receivePurchaseOrder(po.id, seed.whCnId)
assert.ok(received.receiptId)
assert.equal(received.purchaseOrder.status, 'received')

const receipts = await procurement.fetchReceipts()
assert.ok(receipts.some(r => r.id === received.receiptId))

const pret = await procurement.createPurchaseReturn({
  purchaseOrderId: po.id,
  supplierId: sup.id,
  warehouseId: seed.whCnId,
  lines: [{ internalSku: seed.skuA, qty: 1 }],
})
const confirmedPret = await procurement.confirmPurchaseReturn(pret.id)
assert.equal(confirmedPret.status, 'confirmed')

const stmt = await procurement.generateStatement(sup.id, seed.period)
assert.ok(stmt.id)
const submittedStmt = await procurement.submitStatement(stmt.id)
assert.equal(submittedStmt.status, 'confirmed')
summary['3_procurementAndApproval'] = {
  supplierId: sup.id,
  poId: po.id,
  receiptId: received.receiptId,
  stmtId: stmt.id,
}

// 4) 物流头程与核对
await loginAs('owner_manager', seed.ownerPass)
const carrier = await logistics.createCarrier({ name: 'P2验收专线物流', active: true })
const rateCard = await logistics.createRateCard({
  carrierId: carrier.id,
  dest: 'US',
  unit: '件',
  price: '10.00',
  currency: 'CNY',
  validFrom: '2026-11-01',
  validTo: '2027-12-31',
})
assert.ok(rateCard.id)

const shipment = await logistics.createShipment({
  carrierId: carrier.id,
  warehouseFrom: seed.whCnId,
  warehouseTo: seed.whUsId,
  internalSku: seed.skuA,
  qty: 2,
  chargeAmount: '',
  chargeCurrency: 'CNY',
})
const chargedShipment = await logistics.saveShipmentFee({
  shipmentId: shipment.id,
  chargeType: 'freight',
  amount: '25.00',
  currency: 'CNY',
  containerNo: 'CONT-P2-01',
  volumetricKg: '12.5',
})
assert.ok(chargedShipment.id)

const departed = await workflows.departShipment(shipment.id)
assert.equal(departed.status, 'in_transit')
const arrived = await workflows.arriveShipment(shipment.id)
assert.equal(arrived.status, 'arrived')

const tracking = await logistics.fetchTracking()
assert.ok(tracking.length >= 1)
const freightChecks = await logistics.fetchFreightChecks()
const fc = freightChecks.find(item => item.shipmentId === shipment.id)
assert.ok(fc, '保存运单费用并匹配运价卡后必须生成运费核对单')
assert.equal(fc.estimateAmount, 20)
assert.equal(fc.billAmount, 25)
const submittedFc = await logistics.submitFreightCheck(fc.id, { reason: 'P2双跑运费核对' })
assert.equal(submittedFc.status, 'submitted')
assert.equal(submittedFc.estimateAmount, 200000)
assert.equal(submittedFc.billAmount, 250000)
summary['4_logistics'] = { carrierId: carrier.id, shipmentId: shipment.id, freightCheckId: fc.id }

// 5) 销售履约与双维隔离
const allOrders = await orders.fetchOrders()
assert.ok(allOrders.some(o => o.id === seed.soAId) && allOrders.some(o => o.id === seed.soBId))
const soDetail = await orders.fetchOrder(seed.soAId)
assert.ok(soDetail && soDetail.id === seed.soAId)
const fulfillments = await orders.fetchFulfillment()
assert.ok(fulfillments.length >= 1)
const channels = await orders.fetchChannels()
assert.ok(channels.length >= 1)

const shippedOrder = await workflows.shipSalesOrder(seed.soAId)
assert.equal(shippedOrder.status, 'shipped')
const regReturn = await workflows.registerSalesReturn(seed.soAId, 'restock')
assert.equal(regReturn.status, 'disposed')
const disposedSeedReturn = await workflows.disposeSalesReturn(seed.seededReturnId, 'scrap')
assert.ok(disposedSeedReturn.id)
const salesReturns = await orders.fetchReturns()
assert.ok(salesReturns.length >= 2)
const exceptions = await orders.fetchExceptions()
assert.ok(exceptions.length >= 1)

// 绑定单一店铺 A 与仓库 wh_cn 的运营越权拦截（403/404）与双维隔离
await loginAs('store_op_bound', seed.rolePass)
const scopedOrders = await scopedReads.fetchScopedOrders()
assert.ok(scopedOrders.some(o => o.id === seed.soAId))
assert.equal(
  scopedOrders.some(o => o.id === seed.soBId),
  false,
  'store_op_bound 不得看见店铺 B 订单',
)
const scopedCtx = await scopedReads.fetchScopedContext()
assert.ok(scopedCtx.shopsForSubject.includes(seed.storeAId))
assert.equal(scopedCtx.shopsForSubject.includes(seed.storeBId), false)

const crossOrderRes = await orders.fetchOrder(seed.soBId)
assert.equal(crossOrderRes, null, '跨店铺详情读取应返回 404 -> null')

let crossShipBlocked = false
try {
  await workflows.shipSalesOrder(seed.soBId)
}
catch (err) {
  crossShipBlocked = err?.status === 403 || err?.status === 404
}
assert.equal(crossShipBlocked, true, '跨店铺写操作必须被 403/404 拦截')

// 8) 字段脱敏安全显示（store_op_bound 无 sku.cost:read 且无 supplier:write）
const maskedLedger = await finCost.fetchStockLedger()
assert.ok(maskedLedger.length >= 1)
for (const row of maskedLedger) {
  assert.equal(row.amountDelta, undefined)
  assert.equal(row.balanceAmount, undefined)
}
const maskedDash = await dashboard.fetchDashboard('all', seed.period)
assert.equal(Number.isNaN(maskedDash.kpi.sales), false)
assert.equal(Number.isNaN(maskedDash.kpi.profit), false)
const maskedSuppliers = await procurement.fetchSuppliers()
assert.ok(maskedSuppliers.length >= 1)
const maskedSupDetail = await procurement.fetchSupplier(seed.supplierId)
assert.ok(
  maskedSupDetail
    && !maskedSupDetail.remark.includes('91440300MA5VERIFY1')
    && !maskedSupDetail.remark.includes('6222021001123456789'),
)

await loginAs('store_op_empty', seed.rolePass)
const emptyScopedOrders = await scopedReads.fetchScopedOrders()
assert.equal(emptyScopedOrders.length, 0)

await loginAs('viewer', seed.rolePass)
const viewerDash = await dashboard.fetchDashboard('all', seed.period)
assert.equal(Number.isNaN(viewerDash.kpi.sales), false)

summary['5_salesScopeAndMasking'] = {
  scopedCount: scopedOrders.length,
  crossShipBlocked,
  maskedSuppliers: maskedSuppliers.length,
}

// 6) 通知、报表与工作台（契约 #15-#18, #22）
await loginAs('owner_manager', seed.ownerPass)
const notifyRules = await admin.fetchNotifications()
assert.ok(notifyRules.length >= 1)
const firstRule = notifyRules[0]
const toggledRule = await admin.updateNotification(firstRule.id, !firstRule.enabled)
assert.equal(toggledRule.enabled, !firstRule.enabled)

const subs = await gapC.fetchGapCSubscriptions()
assert.ok(subs.length >= 1)
const updatedSubs = await gapC.saveGapCSubscriptions(
  subs.map((item, idx) => (idx === 0 ? { ...item, inApp: true } : item)),
)
assert.ok(updatedSubs.length >= 1)

const inbox = await gapE.fetchInboxNotifications()
const unreadMsg = inbox.find(m => !m.isRead) ?? inbox[0]
assert.ok(unreadMsg, '应至少存在一条站内通知')
const readMsg = await gapE.markInboxNotificationRead(unreadMsg.id)
assert.equal(readMsg.isRead, true)

const createdReport = await gapC.createGapCReport({
  name: 'P2双跑订单报表',
  description: 'Stage 4 双跑验收',
  permissionKey: 'report:read',
  builder: { dataSource: 'orders', fields: ['orderNo', 'status'], filters: [] },
})
const allReports = await gapC.fetchGapCReports()
assert.ok(allReports.some(r => r.id === createdReport.id))
const reportResult = await gapC.runGapCReport(createdReport.id, seed.period)
assert.ok(Array.isArray(reportResult.rows))

const dashSummary = await dashboard.fetchDashboard('all', seed.period)
assert.equal(dashSummary.periodLabel, seed.period)
const myDash = await dashboard.fetchMyDashboard('all', seed.period)
assert.ok(myDash)
const periods = await dashboard.fetchPeriods()
assert.ok(periods.length >= 1)
const todos = await dashboard.fetchTodos()
assert.ok(Array.isArray(todos))
const calendar = await dashboard.fetchCalendar()
assert.ok(Array.isArray(calendar))
const homeData = await home.fetchHome()
assert.ok(homeData.actor.userId && homeData.dashboard)
summary['6_notifyReportDashboard'] = {
  rulesCount: notifyRules.length,
  reportId: createdReport.id,
  reportRows: reportResult.rows.length,
}

// 7) gap-b 边界验证：P2 键走真实后端，未到期 P4/P5 键保留 mock 零报错
const s09 = await gapB.fetchGapBPage('S09')
assert.equal(s09.key, 'S09')
const rfqMsg = await gapB.submitGapBAction('S09', 'create-rfq', {
  supplierIds: seed.supplierId,
  internalSku: seed.skuA,
  qty: 3,
})
assert.ok(rfqMsg.includes('询价单草稿'))
const i12 = await gapB.fetchGapBPage('I12')
assert.ok(i12.rows && i12.rows.length >= 1)
const d05 = await gapB.fetchGapBPage('D05')
assert.ok(Array.isArray(d05.chain) && d05.chain.length >= 1)
const sys25 = await gapB.fetchGapBPage('SYS25')
assert.equal(sys25.key, 'SYS25')
const chMsg = await gapB.submitGapBAction('SYS25', 'create-channel', {
  plugin: 'webhook',
  name: 'P2双跑Webhook',
  endpointUrl: 'https://example.com/hook',
  secret: 'p2-secret-no-echo',
})
assert.ok(chMsg.includes('已保存'))

const int01 = await gapB.fetchGapBPage('INT01')
assert.equal(int01.key, 'INT01')
const w08 = await gapB.fetchGapBPage('W08')
assert.equal(w08.key, 'W08')
const syncMsg = await gapB.submitGapBAction('INT01', 'start-sync', { platform: 'Amazon US' })
assert.ok(syncMsg.includes('同步任务'))
summary['7_gapBBoundary'] = {
  i12Rows: i12.rows.length,
  d05Nodes: d05.chain.length,
  p4p5MockOk: true,
}

console.log('REAL_E2E_JSON:' + JSON.stringify(summary))
"""

    mock_body = """
const { strict: assert } = await import('node:assert')

const { useSessionStore } = await feImport('src/stores/session.ts')
const { isRealModule } = await feImport('src/api/http.ts')
const inventory = await feImport('src/api/inventory.ts')
const replenishment = await feImport('src/api/replenishment.ts')
const finCost = await feImport('src/api/fin-cost.ts')
const procurement = await feImport('src/api/procurement.ts')
const workflows = await feImport('src/api/workflows.ts')
const logistics = await feImport('src/api/logistics.ts')
const orders = await feImport('src/api/orders.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const admin = await feImport('src/api/admin.ts')
const gapB = await feImport('src/api/gap-b.ts')
const gapC = await feImport('src/api/gap-c.ts')
const gapE = await feImport('src/api/gap-e.ts')
const dashboard = await feImport('src/api/dashboard.ts')
const home = await feImport('src/api/home.ts')

assert.equal(isRealModule('sales'), false)
assert.equal(isRealModule('inv'), false)

const session = useSessionStore()
session.login('演示老板')

const onHand = await inventory.fetchOnHand()
assert.ok(onHand.rows.length >= 1)
const ledger = await finCost.fetchStockLedger()
assert.ok(ledger.length >= 1)
const plan = await replenishment.getLatestReplenishmentPlan()
assert.ok(plan.lines.length >= 1)
const mockOrders = await orders.fetchOrders()
assert.ok(mockOrders.length >= 1)
const mockScoped = await scopedReads.fetchScopedOrders()
assert.ok(mockScoped.length >= 1)
const mockSuppliers = await procurement.fetchSuppliers()
assert.ok(mockSuppliers.length >= 1)
const mockShipments = await logistics.fetchShipments()
assert.ok(mockShipments.length >= 1)
const mockRules = await admin.fetchNotifications()
assert.ok(mockRules.length >= 1)
const mockInbox = await gapE.fetchInboxNotifications()
assert.ok(mockInbox.length >= 1)
const mockReports = await gapC.fetchGapCReports()
assert.ok(mockReports.length >= 1)
const mockDash = await dashboard.fetchDashboard()
assert.ok(mockDash.kpi)
const mockHome = await home.fetchHome()
assert.ok(mockHome.actor.userId)
const mockS09 = await gapB.fetchGapBPage('S09')
assert.equal(mockS09.key, 'S09')
const mockInt01 = await gapB.fetchGapBPage('INT01')
assert.equal(mockInt01.key, 'INT01')
assert.equal(typeof workflows.submitPurchaseOrder, 'function')

console.log('MOCK_E2E_OK')
"""

    real_script = verify_dir / "fe-real-e2e.mjs"
    mock_script = verify_dir / "fe-mock-e2e.mjs"
    real_script.write_text(_bootstrap_header() + real_body, encoding="utf-8")
    mock_script.write_text(_bootstrap_header() + mock_body, encoding="utf-8")
    return real_script, mock_script


def run_stage_b(verify_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    """阶段 B：18111 隔离后端 + 18112 Vite Preview 同源代理 real/mock 双跑验收。"""
    home_dir = verify_dir / "home"
    files_dir = verify_dir / "files"
    home_dir.mkdir(parents=True, exist_ok=True)
    files_dir.mkdir(parents=True, exist_ok=True)
    db_path = verify_dir / "verify.db"
    db_url = sqlite_file_url(db_path)

    seed = _seed_isolated_db(db_url)

    backend_env = dict(base_env)
    backend_env["HOME"] = str(home_dir)
    backend_env["USERPROFILE"] = str(home_dir)
    backend_env["PYTHONPATH"] = str(REPO_ROOT / "src")
    backend_env["CROSSERP_DATABASE_URL"] = db_url
    backend_env["CROSSERP_MIGRATE_DATABASE_URL"] = db_url
    backend_env["CROSSERP_FILES_DIR"] = str(files_dir)

    fe_real_env = _clean_vite_env(base_env)
    fe_real_env["VITE_API_MODE"] = "real"
    fe_real_env["VITE_API_PROXY_TARGET"] = BACKEND_URL

    try:
        _run_cmd(
            ["node", "node_modules/vite/bin/vite.js", "build"],
            cwd=FRONTEND_DIR,
            env=fe_real_env,
            step="Stage B - vite build (real)",
        )
    finally:
        _restore_dts(base_env)
    bundle_files = _verify_real_dist_bundle()

    real_script, mock_script = _write_tsx_bootstrap_and_scripts(verify_dir, seed)

    backend_log_path = verify_dir / "backend.log"
    frontend_log_path = verify_dir / "frontend.log"
    backend_proc: subprocess.Popen[str] | None = None
    frontend_proc: subprocess.Popen[str] | None = None
    with (
        backend_log_path.open("w", encoding="utf-8") as backend_log,
        frontend_log_path.open("w", encoding="utf-8") as frontend_log,
    ):
        try:
            backend_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "crosserp.web.app:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(BACKEND_PORT),
                ],
                cwd=REPO_ROOT,
                env=backend_env,
                stdout=backend_log,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            _wait_ready(
                f"{BACKEND_URL}/api/v1/health",
                label="FastAPI 后端",
                proc=backend_proc,
                log_path=backend_log_path,
            )

            frontend_proc = subprocess.Popen(
                [
                    "node",
                    "node_modules/vite/bin/vite.js",
                    "preview",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(FRONTEND_PORT),
                    "--strictPort",
                ],
                cwd=FRONTEND_DIR,
                env=fe_real_env,
                stdout=frontend_log,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            _wait_ready(
                f"{FRONTEND_URL}/",
                label="Vite Preview 前端",
                proc=frontend_proc,
                log_path=frontend_log_path,
            )
            _wait_ready(
                f"{FRONTEND_URL}/api/v1/health",
                label="同源代理 /api/v1/health",
                proc=frontend_proc,
                log_path=frontend_log_path,
            )

            real_out = _run_cmd(
                ["node", str(real_script)],
                cwd=FRONTEND_DIR,
                env=fe_real_env,
                step="Stage B - tsx real E2E",
            )
            real_marker = next(
                (line for line in real_out.splitlines() if line.startswith("REAL_E2E_JSON:")),
                None,
            )
            if real_marker is None:
                raise RuntimeError(f"tsx real E2E 输出缺少 REAL_E2E_JSON:\n{real_out}")
            e2e_summary = json.loads(real_marker.removeprefix("REAL_E2E_JSON:"))

            fe_mock_env = _clean_vite_env(base_env)
            fe_mock_env["VITE_API_MODE"] = "mock"
            mock_out = _run_cmd(
                ["node", str(mock_script)],
                cwd=FRONTEND_DIR,
                env=fe_mock_env,
                step="Stage B - tsx mock baseline",
            )
            if "MOCK_E2E_OK" not in mock_out:
                raise RuntimeError(f"tsx mock 对照输出异常:\n{mock_out}")

            return {
                "dbUrl": db_url,
                "realBundleAssetCount": len(bundle_files),
                "e2e": e2e_summary,
                "mockBaseline": "MOCK_E2E_OK",
            }
        finally:
            _terminate_process(frontend_proc, "vite-preview")
            _terminate_process(backend_proc, "uvicorn-backend")
            _assert_port_free(BACKEND_PORT)
            _assert_port_free(FRONTEND_PORT)
            _build_frontend_mock(base_env, step="Stage B cleanup - restore mock build")


def main() -> int:
    if BACKEND_PORT in FORBIDDEN_PORTS or FRONTEND_PORT in FORBIDDEN_PORTS:
        raise RuntimeError("配置了禁用端口")

    verify_dir = _verify_dir()
    if verify_dir.exists():
        shutil.rmtree(verify_dir)
    verify_dir.mkdir(parents=True, exist_ok=True)

    base_env = dict(os.environ)
    stage_a_summary = run_stage_a(verify_dir, base_env)
    stage_b_summary = run_stage_b(verify_dir, base_env)

    print("=== Stage 4 (FE-P2) mock / real 双跑验收通过 ===")
    print(f"[Stage A - mock] {stage_a_summary}")
    print(f"[Stage B - real] db={stage_b_summary['dbUrl']}")
    print(f"[Stage B - real] bundleAssets={stage_b_summary['realBundleAssetCount']}")
    for key, value in stage_b_summary["e2e"].items():
        print(f"  - {key}: {value}")
    print(f"  - mockBaseline: {stage_b_summary['mockBaseline']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
