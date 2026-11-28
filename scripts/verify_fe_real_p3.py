"""Stage 6 (FE-P3) 隔离端口 mock / real 双跑验收脚本。

用法：
    uv run --no-sync python scripts/verify_fe_real_p3.py
"""

# 脚本输出与验收断言沿用项目中文口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.imports import (
    insert_import_batch,
    insert_raw_row,
    insert_settlement,
    insert_settlement_line,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    Batch,
    Budget,
    Carrier,
    CashTransaction,
    ExpenseClaim,
    ExpensePolicy,
    ExportRebateCase,
    FxRate,
    FxRateDaily,
    FxRevaluation,
    IamPermissionOverride,
    Issue,
    MappingRule,
    ProfitSnapshot,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    Settlement,
    Shipment,
    ShipmentLine,
    Sku,
    SkuCost,
    Store,
    Supplier,
    SupplierStatement,
    TwinDrift,
    TwinSnapshot,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    VatReturn,
    Voucher,
    Warehouse,
    WorkflowRule,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.vouchers.model import VoucherLineDraft

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"
BACKEND_PORT = 18121
FRONTEND_PORT = 18122
FORBIDDEN_PORTS: frozenset[int] = frozenset({5173, 8000, 4173, 4184})
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
DTS_FILES: tuple[str, ...] = (
    "frontend/auto-imports.d.ts",
    "frontend/components.d.ts",
    "frontend/typed-router.d.ts",
)

ADMIN_PASS = "Verify-Admin-P3-2026!"
ROLE_TEST_PASS = "Verify-Role-P3-2026!"

ESLINT_TARGETS: tuple[str, ...] = (
    "src/api/http.ts",
    "src/api/_p3-approval.ts",
    "src/api/finance.ts",
    "src/api/fin-gl.ts",
    "src/api/fin-cost.ts",
    "src/api/gap-a.ts",
    "src/api/scoped-reads.ts",
    "src/api/home.ts",
    "src/api/twin.ts",
    "src/api/dashboard.ts",
)


def _verify_dir() -> Path:
    if "TEMP" not in os.environ:
        raise RuntimeError("环境变量 TEMP 缺失，无法创建隔离验收目录")
    return Path(os.environ["TEMP"]) / "crosserp-fe-p3-verify"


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
        f"import {{ STAGE6_REAL_MODULES, isRealModule }} from '{http_ts}'\n"
        f"import {{ addMinor, minorFromDecimal, minorToDecimal, toDisplay }} from '{money_ts}'\n"
        "\n"
        "if (STAGE6_REAL_MODULES.length !== 19)\n"
        "  throw new Error(`STAGE6_REAL_MODULES 长度必须为 19: ${STAGE6_REAL_MODULES.length}`)\n"
        "for (const key of STAGE6_REAL_MODULES) {\n"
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


def _mint_posted_voucher(
    session: Session,
    *,
    store_id: UUID | None,
    period: str,
    lines: tuple[VoucherLineDraft, ...],
    source_type: str = "manual_seed",
    source_id: str | None = None,
    currency: str = "CNY",
    actor_id: str = "seed",
) -> Voucher:
    now = datetime.now(UTC)
    voucher = create_balanced_voucher_draft(
        session,
        store_id=store_id,
        period=period,
        source_type=source_type,
        source_id=source_id or f"seed-{uuid4().hex[:10]}",
        currency=currency,
        origin="human",
        created_by=actor_id,
        on_behalf_of=None,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json={},
    )
    approval = Approval(
        id=uuid4(),
        target_type="Voucher",
        target_id=str(voucher.id),
        state="auto_effective",
        payload_hash=voucher.inputs_hash,
        requested_by=actor_id,
        requested_at=now,
        approver="system",
        decided_at=now,
        version=1,
        approval_type="voucher",
        risk_tier="high",
        actor_type="human",
        resolution={"mode": "auto_effective"},
        content_hash=voucher.inputs_hash,
        approver_ids=[],
        current_step=0,
    )
    session.add(approval)
    session.flush()
    post_approved_voucher(
        session, voucher_id=voucher.id, approval=approval, allow_closed_period=False
    )
    return voucher


def _seed_isolated_db(db_url: str) -> dict[str, Any]:
    upgrade_head(db_url)
    engine = make_engine(db_url)
    now = datetime.now(UTC)
    beijing_period = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m")
    closed_period = "2026-06"
    close_period = "2026-07"
    cogs_period = "2026-09"
    fx_period = "2026-10"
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
                legal_entity="主体A",
                version=1,
            )
            store_b = Store(
                id=uuid4(),
                platform="amazon",
                marketplace="DE",
                name="Amazon.de",
                currency="EUR",
                legal_entity="主体B",
                version=1,
            )
            session.add_all([store_a, store_b])
            session.flush()

            # 创建多角色账号: admin / finance_manager / accountant / operator / employee
            admin_user = create_user(
                session,
                username="admin",
                password=ADMIN_PASS,
                display_name="验收管理员",
            )
            for role_id in ("owner_manager", Role.ADMIN.value):
                _assign_role(
                    session,
                    user_id=admin_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for perm in ("landed_cost_voucher:create",):
                _grant_permission(
                    session,
                    user_id=admin_user.id,
                    permission=perm,
                    reason="FE-P3 verify admin landed_cost_voucher:create",
                    now=now,
                )

            finance_mgr = create_user(
                session,
                username="finance_manager",
                password=ROLE_TEST_PASS,
                display_name="验收财务主管",
            )
            for role_id in ("finance_manager", Role.FINANCE.value):
                _assign_role(
                    session,
                    user_id=finance_mgr.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for perm in (
                "budget:submit",
                "expense_claim_type:write",
                "vat_return:read",
                "vat_return:write",
                "export_tax_rebate:read",
                "export_tax_rebate:write",
            ):
                _grant_permission(
                    session,
                    user_id=finance_mgr.id,
                    permission=perm,
                    reason="FE-P3 verify finance_manager",
                    now=now,
                )

            accountant = create_user(
                session,
                username="accountant",
                password=ROLE_TEST_PASS,
                display_name="验收会计",
            )
            _assign_role(
                session,
                user_id=accountant.id,
                role_id="accountant",
                granted_by=admin_user.id,
                granted_at=now,
            )
            for perm in (
                "journal_entry:submit",
                "landed_cost_voucher:create",
                "period_closing_voucher:read",
                "period_closing_voucher:cancel",
                "exchange_rate_revaluation:read",
                "exchange_rate_revaluation:create",
                "accounts_payable:read",
            ):
                _grant_permission(
                    session,
                    user_id=accountant.id,
                    permission=perm,
                    reason="FE-P3 verify accountant",
                    now=now,
                )

            operator = create_user(
                session,
                username="operator",
                password=ROLE_TEST_PASS,
                display_name="受限运营",
            )
            for role_id in ("store_operator", "warehouse_logistics"):
                _assign_role(
                    session,
                    user_id=operator.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            session.add(
                UserStoreGrant(
                    user_id=operator.id,
                    store_id=store_a.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )
            session.add(
                UserWarehouseGrant(
                    user_id=operator.id,
                    warehouse_id=wh_cn.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )

            employee = create_user(
                session,
                username="employee",
                password=ROLE_TEST_PASS,
                display_name="普通员工",
            )
            _assign_role(
                session,
                user_id=employee.id,
                role_id="employee",
                granted_by=admin_user.id,
                granted_at=now,
            )
            for perm in (
                "expense_claim:submit",
                "employee_advance:write",
                "employee_advance:submit",
                "travel_request:write",
                "travel_request:submit",
            ):
                _grant_permission(
                    session,
                    user_id=employee.id,
                    permission=perm,
                    reason="FE-P3 verify employee",
                    now=now,
                )
            session.flush()

            # 审批规则配置: 覆盖 报销(#1) / 凭证(#2) / 到岸成本(#5) / 反结账(#6)
            for approval_type in (
                "expenseclaim",
                "voucher",
                "landedcostvoucher",
                "accountingperiod",
            ):
                session.add(
                    WorkflowRule(
                        id=uuid4(),
                        approval_type=approval_type,
                        version=1,
                        steps_json=[{"kind": "specific_user", "userId": str(finance_mgr.id)}],
                        enabled=True,
                        updated_by=admin_user.id,
                        updated_at=now,
                    )
                )

            sku_a_code = "SKU-P3-001"
            sku_b_code = "SKU-P3-002"
            sku_a = Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="AMZ-P3-001",
                internal_sku=sku_a_code,
                title="P3 验收主测商品A",
                active=True,
                created_at=now,
                updated_at=now,
            )
            sku_b = Sku(
                id=uuid4(),
                store_id=store_b.id,
                platform_sku="AMZ-P3-002",
                internal_sku=sku_b_code,
                title="P3 验收店铺B商品",
                active=True,
                created_at=now,
                updated_at=now,
            )
            batch_a = Batch(
                id=uuid4(),
                batch_no="BATCH-P3-001",
                internal_sku=sku_a_code,
                expires_at=(now + timedelta(days=60)).date(),
                version=1,
                created_at=now,
                updated_at=now,
            )
            sup_seed = Supplier(
                id=uuid4(),
                name="P3种子CNY供应商",
                currency="CNY",
                tax_id="91440300MA5P3VERIFY",
                bank_account="6222021001123456789",
                status="active",
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            carrier_seed = Carrier(
                id=uuid4(),
                name="P3种子物流商",
                status="active",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add_all([sku_a, sku_b, batch_a, sup_seed, carrier_seed])
            session.flush()

            session.add(
                SkuCost(
                    id=uuid4(),
                    internal_sku=sku_a_code,
                    valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                    valid_to=datetime(2028, 1, 1, tzinfo=UTC),
                    unit_cost=Decimal("20.0000"),
                    currency="CNY",
                    freight_per_unit=Decimal("5.0000"),
                    period=beijing_period,
                    source="manual",
                    status="effective",
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                )
            )

            # 期初库存 200.0000 CNY 并写入 2026-01 匹配的 1405 凭证，保证库存总账核对与结账平衡
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku=sku_a_code,
                batch_id=batch_a.id,
                qty_delta=10,
                value_delta_minor=2_000_000,
                source_type="opening_seed",
                source_id=uuid4(),
                posted_at=datetime(2026, 1, 15, 8, 0, tzinfo=UTC),
                currency="CNY",
                is_sellable=True,
            )
            accounts = resolve_posting_accounts(allow_placeholder=False)
            _mint_posted_voucher(
                session,
                store_id=None,
                period="2026-01",
                lines=(
                    VoucherLineDraft(
                        1,
                        "inventory",
                        accounts["inventory"].code,
                        accounts["inventory"].name,
                        Decimal("200.0000"),
                        Decimal("0"),
                        "期初库存",
                        "seed-inv",
                    ),
                    VoucherLineDraft(
                        2,
                        "opening_equity",
                        accounts["opening_equity"].code,
                        accounts["opening_equity"].name,
                        Decimal("0"),
                        Decimal("200.0000"),
                        "期初余额",
                        "seed-eq",
                    ),
                ),
                actor_id=str(admin_user.id),
            )

            # 在 cogs_period (2026-09) 写入一进一出的库存流水，保持总账平衡同时支撑 COGS 结转 run
            cogs_dt = datetime(2026, 9, 15, 8, 0, tzinfo=UTC)
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku=sku_a_code,
                batch_id=batch_a.id,
                qty_delta=2,
                value_delta_minor=400_000,
                source_type="opening_seed",
                source_id=uuid4(),
                posted_at=cogs_dt - timedelta(days=1),
                currency="CNY",
                is_sellable=True,
            )
            post_stock_movement(
                session,
                warehouse_id=wh_cn.id,
                internal_sku=sku_a_code,
                batch_id=batch_a.id,
                qty_delta=-2,
                value_delta_minor=-400_000,
                source_type="sales_order_ship",
                source_id=uuid4(),
                posted_at=cogs_dt,
                currency="CNY",
                is_sellable=True,
            )

            # 汇率（日汇率 + 月汇率）
            rate_dates = (
                date(2026, 10, 20),
                date(2026, 10, 31),
                date(2026, 11, 30),
                now.date(),
            )
            for rate_dt in rate_dates:
                for ccy, num in (("USD", 72000), ("EUR", 78000), ("GBP", 90000)):
                    session.add(
                        FxRateDaily(
                            id=uuid4(),
                            rate_date=rate_dt,
                            from_ccy=ccy,
                            to_ccy="CNY",
                            rate_num=num,
                            rate_den=10000,
                            source="中国货币网中间价",
                            status="approved",
                            requested_by=None,
                            approved_by=None,
                            version=1,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            for p_str in sorted({fx_period, beijing_period}):
                for ccy, rate_val in (
                    ("USD", Decimal("7.2000")),
                    ("EUR", Decimal("7.8000")),
                    ("GBP", Decimal("9.0000")),
                ):
                    session.add(
                        FxRate(
                            id=uuid4(),
                            period=p_str,
                            from_ccy=ccy,
                            to_ccy="CNY",
                            rate=rate_val,
                            source="manual",
                        )
                    )

            # 采购收货与应付对账单 (支撑 GRNI 与 AP/账龄)
            po = PurchaseOrder(
                id=uuid4(),
                supplier_id=sup_seed.id,
                warehouse_id=wh_cn.id,
                currency="CNY",
                fx_rate=Decimal("1.0000"),
                total_amount=Decimal("200.0000"),
                base_total_amount=Decimal("200.0000"),
                status="received",
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(po)
            session.flush()
            po_line = PurchaseOrderLine(
                id=uuid4(),
                po_id=po.id,
                line_no=1,
                internal_sku=sku_a_code,
                qty=10,
                received_qty=10,
                unit_price="20.0000",
                expected_at=now + timedelta(days=5),
                line_amount=Decimal("200.0000"),
                base_line_amount=Decimal("200.0000"),
            )
            session.add(po_line)
            session.flush()
            receipt = PurchaseReceipt(
                id=uuid4(),
                po_id=po.id,
                supplier_id=sup_seed.id,
                warehouse_id=wh_cn.id,
                occurred_at=now - timedelta(days=10),
                currency="CNY",
                total_amount=Decimal("200.0000"),
                base_total_amount=Decimal("200.0000"),
                status="confirmed",
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(receipt)
            session.flush()
            session.add(
                PurchaseReceiptLine(
                    id=uuid4(),
                    receipt_id=receipt.id,
                    po_line_id=po_line.id,
                    line_no=1,
                    internal_sku=sku_a_code,
                    qty=10,
                    line_amount=Decimal("200.0000"),
                    base_line_amount=Decimal("200.0000"),
                )
            )
            session.add(
                SupplierStatement(
                    id=uuid4(),
                    supplier_id=sup_seed.id,
                    period=fx_period,
                    currency="CNY",
                    balance_amount=Decimal("200.0000"),
                    status="confirmed",
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

            # 头程运单 (供新建并提交到岸成本分摊单 + 契约 #5)
            shipment = Shipment(
                id=uuid4(),
                carrier_id=carrier_seed.id,
                origin_warehouse_id=wh_cn.id,
                destination_warehouse_id=wh_us.id,
                eta=(now + timedelta(days=7)).date(),
                status="arrived",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(shipment)
            session.flush()
            session.add(
                ShipmentLine(
                    id=uuid4(),
                    shipment_id=shipment.id,
                    line_no=1,
                    internal_sku=sku_a_code,
                    qty=10,
                    batch_id=batch_a.id,
                    move_amount_minor=Decimal("100.0000"),
                )
            )

            # 费用映射规则 + 两条结算单 (1 条供清分生凭证, 1 条配对资金流水供核销提交)
            session.add(
                MappingRule(
                    id=uuid4(),
                    rule_key="fee-p3-principal",
                    rule_version="v1",
                    kind="fee",
                    version=1,
                    body_json={
                        "storeId": str(store_a.id),
                        "amountType": "ItemPrice",
                        "amountDescription": "Principal",
                        "feeCategory": "principal",
                        "bucket": "sales_revenue",
                    },
                    status="active",
                    verified=True,
                    created_by=admin_user.id,
                    created_at=now,
                    updated_at=now,
                )
            )

            def _seed_settlement(ext_id: str, total_amt: Decimal, p_end: datetime) -> Settlement:
                imp = insert_import_batch(
                    session,
                    connector_id="amazon.settlement_v2",
                    connector_version="0.1.0",
                    file_name=f"{ext_id}.tsv",
                    file_sha256=None,
                    imported_at=p_end,
                )
                stl = insert_settlement(
                    session,
                    store_id=store_a.id,
                    platform="amazon",
                    external_id=ext_id,
                    period_start=p_end - timedelta(days=10),
                    period_end=p_end,
                    deposit_date=None,
                    total=total_amt,
                    currency="CNY",
                    source_batch_id=imp.id,
                )
                raw = insert_raw_row(
                    session,
                    batch_id=imp.id,
                    row_no=1,
                    payload={"external-id": ext_id, "amount": str(total_amt)},
                )
                insert_settlement_line(
                    session,
                    settlement_id=stl.id,
                    transaction_type="Order",
                    order_id=f"AMZ-P3-{ext_id}",
                    order_item_code=None,
                    sku=sku_a_code,
                    qty=1,
                    amount_type="ItemPrice",
                    amount_description="Principal",
                    amount=total_amt,
                    posted_at=p_end - timedelta(days=1),
                    raw_row_id=raw.id,
                )
                return stl

            p_end_ref = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
            settle_split = _seed_settlement("EXT-P3-SPLIT-001", Decimal("500.0000"), p_end_ref)
            settle_clear = _seed_settlement("EXT-P3-CLEAR-001", Decimal("600.0000"), p_end_ref)
            cash_txn = CashTransaction(
                id=uuid4(),
                store_id=store_a.id,
                account_id="CMB-001",
                counterparty="Amazon",
                reference_no=settle_clear.external_id,
                currency="CNY",
                amount=Decimal("600.0000"),
                base_amount=Decimal("600.0000"),
                value_date=date(2026, 10, 22),
                status="unmatched",
                matched_ref=None,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add(cash_txn)

            # 对账异常 (供 tagFinanceIssue 打标)
            issue_seed = Issue(
                id=uuid4(),
                kind="AMOUNT_MISMATCH",
                severity="warning",
                detail_json={"store_id": str(store_a.id), "period": beijing_period},
                status="open",
                created_at=now,
            )
            session.add(issue_seed)

            # 利润快照 (供 draftVoucherFromProfit / createGapAProfitVoucher)
            session.add(
                ProfitSnapshot(
                    id=uuid4(),
                    period=beijing_period,
                    internal_sku=sku_a_code,
                    store_id=store_a.id,
                    revenue=Decimal("500.0000"),
                    fees=Decimal("50.0000"),
                    refunds=Decimal("0.0000"),
                    cogs=Decimal("100.0000"),
                    freight=Decimal("20.0000"),
                    ads=Decimal("10.0000"),
                    profit=Decimal("320.0000"),
                    currency="CNY",
                    calc_version="v1",
                    inputs_hash=hashlib.sha256(f"p3-profit-{uuid4()}".encode()).hexdigest(),
                    qty_sold=5,
                    qty_refunded=0,
                    qty_net=5,
                    status="ok",
                )
            )

            # 已过账凭证 (供红字冲销候选与草稿 + 导出验证)
            posted_voucher = _mint_posted_voucher(
                session,
                store_id=store_a.id,
                period=beijing_period,
                lines=(
                    VoucherLineDraft(
                        1,
                        "bank_deposit",
                        accounts["bank_deposit"].code,
                        accounts["bank_deposit"].name,
                        Decimal("80.0000"),
                        Decimal("0"),
                        "种子已过账借",
                        "seed-posted",
                    ),
                    VoucherLineDraft(
                        2,
                        "sales_revenue",
                        accounts["sales_revenue"].code,
                        accounts["sales_revenue"].name,
                        Decimal("0"),
                        Decimal("80.0000"),
                        "种子已过账贷",
                        "seed-posted",
                    ),
                ),
                actor_id=str(admin_user.id),
            )

            # 已结账期间 2026-06 (closed_by=admin, 供 accountant 发起反结账 + finance_manager 审批)
            closing_voucher = _mint_posted_voucher(
                session,
                store_id=None,
                period=closed_period,
                source_type="period_closing",
                lines=(
                    VoucherLineDraft(
                        1,
                        "sales_revenue",
                        accounts["sales_revenue"].code,
                        accounts["sales_revenue"].name,
                        Decimal("10.0000"),
                        Decimal("0"),
                        "结转损益",
                        "close-202606",
                    ),
                    VoucherLineDraft(
                        2,
                        "current_year_profit",
                        accounts["current_year_profit"].code,
                        accounts["current_year_profit"].name,
                        Decimal("0"),
                        Decimal("10.0000"),
                        "本年利润",
                        "close-202606",
                    ),
                ),
                actor_id=str(admin_user.id),
            )
            session.add(
                AccountingPeriod(
                    id=uuid4(),
                    period=closed_period,
                    status="closed",
                    closing_voucher_id=closing_voucher.id,
                    closed_by=admin_user.id,
                    closed_at=now - timedelta(days=30),
                    checklist_json=[],
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                )
            )

            # 期末汇兑重估 / VAT / 出口退税案卷
            fx_reval = FxRevaluation(
                id=uuid4(),
                period=fx_period,
                currency="USD",
                base_currency="CNY",
                base_cny=Decimal("0.0000"),
                revalued_cny=Decimal("0.0000"),
                diff_cny=Decimal("0.0000"),
                rate_text="0.0000",
                reversal_policy="no_reversal",
                status="draft",
                voucher_id=None,
                reversal_voucher_id=None,
                details_json={
                    "items": [
                        {
                            "accountKey": "platform_receivable",
                            "balanceFc": "100.0000",
                            "baseCny": "710.0000",
                        }
                    ]
                },
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            vat_return = VatReturn(
                id=uuid4(),
                store_id=store_a.id,
                country="GB",
                period=fx_period,
                currency="GBP",
                amount=Decimal("100.0000"),
                platform_collected=True,
                accrual_only=True,
                status="draft",
                voucher_id=None,
                submitted_by=None,
                submitted_at=None,
                details_json={"amountCny": "900.0000"},
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            rebate_case = ExportRebateCase(
                id=uuid4(),
                case_no="REB-P3-001",
                store_id=store_a.id,
                purchase_order_id=po.id,
                sales_order_id=None,
                period=fx_period,
                currency="CNY",
                rebate_amount=Decimal("200.0000"),
                docs_json=[],
                completeness="incomplete",
                status="collecting",
                validation_summary_json={},
                filed_by=None,
                filed_at=None,
                filing_ref=None,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add_all([fx_reval, vat_return, rebate_case])

            # 费用标准 / 预算 / 管理员已审批报销单(供差旅匹配与员工越权对照)
            policy_office = ExpensePolicy(
                id=uuid4(),
                code="office",
                name="办公费用标准",
                category="office",
                currency="CNY",
                cap_amount=Decimal("2000.0000"),
                rules_json={},
                active=True,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            budget_dept = Budget(
                id=uuid4(),
                department="dept_default",
                period=beijing_period,
                currency="CNY",
                amount=Decimal("10000.0000"),
                used=Decimal("100.0000"),
                status="active",
                adjustments_json=[],
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            admin_claim = ExpenseClaim(
                id=uuid4(),
                claim_no="CLM-P3-ADMIN-001",
                employee_id=admin_user.id,
                department="dept_default",
                currency="CNY",
                total=Decimal("100.0000"),
                lines_json=[
                    {
                        "category": "office",
                        "description": "管理员差旅办公费用",
                        "amount": {"amountMinor": 1_000_000, "currency": "CNY"},
                    }
                ],
                attachments_json=[],
                status="approved",
                origin="human",
                budget_id=None,
                travel_request_id=None,
                policy_id=None,
                voucher_id=None,
                paid_by=None,
                paid_at=None,
                payment_account=None,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add_all([policy_office, budget_dept, admin_claim])

            # 数字孪生快照与 3 条非钱账 open 偏差 (分别供 resolve / accept / escalate)
            twin_snap = TwinSnapshot(
                id=uuid4(),
                as_of=now,
                kind="manual",
                hash=hashlib.sha256(f"p3-snap-{uuid4()}".encode()).hexdigest(),
                scope_json=[f"store:{store_a.id}", f"warehouse:{wh_cn.id}"],
                state_json={"totalStockQty": 10},
                created_by=admin_user.id,
                created_at=now,
                provenance_json={},
            )
            session.add(twin_snap)
            session.flush()

            drifts: list[TwinDrift] = []
            for idx in range(3):
                drift = TwinDrift(
                    id=uuid4(),
                    handler="agent",
                    agent_attempts=0,
                    assignee_user_id=admin_user.id,
                    money_impact=False,
                    entity_type="Listing",
                    entity_id=sku_a.id,
                    store_id=store_a.id,
                    warehouse_id=wh_cn.id,
                    field=f"title_{idx + 1}",
                    system_value_json=f"old_{idx + 1}",
                    external_value_json=f"new_{idx + 1}",
                    external_source="amazon_sp_api",
                    detected_at=now,
                    status="open",
                    correction_ref=None,
                    resolution_note=None,
                    escalation_json={},
                    version=1,
                    created_by=admin_user.id,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                )
                drifts.append(drift)
                session.add(drift)
            session.flush()

            return {
                "adminUserId": str(admin_user.id),
                "storeAId": str(store_a.id),
                "storeBId": str(store_b.id),
                "whCnId": str(wh_cn.id),
                "whUsId": str(wh_us.id),
                "skuA": sku_a_code,
                "skuAId": str(sku_a.id),
                "supplierId": str(sup_seed.id),
                "shipmentId": str(shipment.id),
                "splitSettlementId": str(settle_split.id),
                "clearSettlementId": str(settle_clear.id),
                "issueId": str(issue_seed.id),
                "postedVoucherId": str(posted_voucher.id),
                "fxRevalId": str(fx_reval.id),
                "vatReturnId": str(vat_return.id),
                "rebateCaseId": str(rebate_case.id),
                "budgetId": str(budget_dept.id),
                "adminClaimId": str(admin_claim.id),
                "twinSnapshotId": str(twin_snap.id),
                "driftResolveId": str(drifts[0].id),
                "driftAcceptId": str(drifts[1].id),
                "driftEscalateId": str(drifts[2].id),
                "workPeriod": beijing_period,
                "closedPeriod": closed_period,
                "closePeriod": close_period,
                "cogsPeriod": cogs_period,
                "adminPass": ADMIN_PASS,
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
        "/api/v1/finance/vouchers",
        "/api/v1/finance/clearing",
        "/api/v1/accounting/landed-cost-vouchers",
        "/api/v1/accounting/opening",
        "/api/v1/expense/claims",
        "/api/v1/budget/budgets",
        "/api/v1/tax/vat-returns",
        "/api/v1/twin/scenarios",
    )
    missing = [token for token in required_tokens if token not in bundle_text]
    if missing:
        raise RuntimeError(f"real 模式构建产物缺少预期 P3 API 路径特征: {missing}")

    if f"http://127.0.0.1:{BACKEND_PORT}" in bundle_text or f":{BACKEND_PORT}" in bundle_text:
        raise RuntimeError(f"real 模式前端产物不应硬编码代理目标地址或端口 {BACKEND_PORT}")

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
const finance = await feImport('src/api/finance.ts')
const finGl = await feImport('src/api/fin-gl.ts')
const finCost = await feImport('src/api/fin-cost.ts')
const gapA = await feImport('src/api/gap-a.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const home = await feImport('src/api/home.ts')
const twin = await feImport('src/api/twin.ts')
const dashboard = await feImport('src/api/dashboard.ts')

for (const mod of ['gl', 'tax', 'exp', 'twin', 'finance', 'approvals']) {
  assert.equal(isRealModule(mod), true, `real 模式模块 ${mod} 必须启用`)
}

const session = useSessionStore()
const summary = {}

async function loginAs(username, password) {
  cookieJar.clear()
  await session.loginWithCredentials(username, password)
  assert.equal(session.isLoggedIn, true)
}

async function expectDenied(fn, label) {
  let blocked = false
  try {
    await fn()
  }
  catch (err) {
    blocked = err?.status === 403 || err?.status === 404
  }
  assert.equal(blocked, true, `${label} 必须被 403/404 拦截`)
}

// ---------------------------------------------------------------------------
// 1) 先在干净期间 2026-07 验证结账清单与期末结账
// ---------------------------------------------------------------------------
await loginAs('admin', seed.adminPass)
const periodsBeforeClose = await gapA.fetchGapAPeriods()
assert.ok(Array.isArray(periodsBeforeClose) && periodsBeforeClose.length >= 1)
const closedRes = await gapA.closeGapAPeriod(seed.closePeriod)
assert.equal(closedRes.period, seed.closePeriod)
assert.equal(closedRes.status, 'closed')
summary['1_periodClose'] = { closedPeriod: seed.closePeriod, status: closedRes.status }

// ---------------------------------------------------------------------------
// 2) finance.ts: 凭证生命周期 + 契约 #2 + AR/AP 四桶账龄 + 核销 + 资金 + 异常打标 + 导出
// ---------------------------------------------------------------------------
const vouchersBefore = await finance.fetchVouchers()
assert.ok(vouchersBefore.some(v => v.id === seed.postedVoucherId))
const postedDetail = await finance.fetchVoucherDetail(seed.postedVoucherId)
assert.ok(postedDetail && postedDetail.id === seed.postedVoucherId)

// 利润生草稿 -> 修改草稿 -> 提交 -> 契约 #2 财务主管批准过账
await loginAs('accountant', seed.rolePass)
const profitDraft = await finance.draftVoucherFromProfit()
assert.ok(profitDraft.id && profitDraft.status === 'draft')
const patchedDraft = await finance.updateDraftVoucher(profitDraft.id, {
  summary: 'P3双跑修改草稿摘要',
})
assert.equal(patchedDraft.id, profitDraft.id)
const submittedVoucher = await finance.submitVoucherApproval(profitDraft.id)
assert.ok(submittedVoucher)

await loginAs('finance_manager', seed.rolePass)
const approvedVoucher = await gapA.decideGapAVoucher(profitDraft.id, true)
assert.ok(approvedVoucher && approvedVoucher.status === 'posted')

await loginAs('admin', seed.adminPass)
let voucherExportStatus = 'exported'
try {
  const exported = await finance.exportPostedVoucher(seed.postedVoucherId, 'kingdee_xlsx')
  assert.ok(exported.id)
}
catch (err) {
  assert.equal(err?.status, 403, '无导出一次性审批令牌时必须返回 403')
  voucherExportStatus = 'guarded_403'
}

const arList = await finance.fetchAr()
assert.ok(arList.length >= 1)
const apList = await finance.fetchAp()
assert.ok(apList.length >= 1)
const arAging = await finance.fetchArAging()
const apAging = await finance.fetchApAging()
for (const bucketKey of ['0-30', '31-60', '61-90', '90+']) {
  assert.ok(arAging.some(b => b.key === bucketKey), `AR 账龄缺少桶 ${bucketKey}`)
  assert.ok(apAging.some(b => b.key === bucketKey), `AP 账龄缺少桶 ${bucketKey}`)
}

const clearingList = await finance.fetchClearing()
const clearCand = clearingList.find(c => c.settlementId === seed.clearSettlementId)
assert.ok(clearCand, '必须命中种子核销候选')
const clearSubmitted = await finance.submitClearingApproval([clearCand.id])
assert.ok(clearSubmitted && clearSubmitted.status === 'approved')
const cashList = await finance.fetchCash()
assert.ok(cashList.some(c => c.status === 'matched'))

const taggedIssue = await finance.tagFinanceIssue(seed.issueId, 'fee_spike', 'P3异常白名单打标')
assert.equal(taggedIssue.status, 'tagged')
assert.ok(taggedIssue.tags.includes('fee_spike'))
summary['2_finance'] = {
  profitVoucherId: profitDraft.id,
  voucherExportStatus,
  arCount: arList.length,
  apCount: apList.length,
  clearingId: clearSubmitted.targetId,
}

// ---------------------------------------------------------------------------
// 3) fin-gl + fin-cost: 对账/期初/冲销/清分/到岸成本(契约#5)/GRNI/反结账(契约#6)
// ---------------------------------------------------------------------------
const glReconcile = await finGl.fetchGlReconcile()
assert.ok(glReconcile.length >= 1)
assert.equal(glReconcile.every(r => r.difference === 0), true, '库存总账核对差异必须为 0')

const openingInit = await finGl.fetchOpening()
assert.ok(openingInit)
const openingPayload = {
  asOf: '2025-12-01',
  period: '2025-12',
  balances: [
    { accountKey: 'bank_deposit', debitMinor: 5000000, creditMinor: 0 },
    { accountKey: 'opening_equity', debitMinor: 0, creditMinor: 5000000 },
  ],
  stockLines: [],
  invoiceLines: [],
}
const openingFile = new File([JSON.stringify(openingPayload)], 'opening-p3.json', {
  type: 'application/json',
})
const importedOpening = await finGl.importOpeningFile(openingFile)
assert.ok(importedOpening.id)
const trialedOpening = await finGl.balanceOpeningTrial()
assert.equal(trialedOpening.status, 'trial_balanced')
const activatedOpening = await finGl.activateOpeningBatch()
assert.equal(activatedOpening.status, 'live')

const revCandidates = await finGl.fetchReversalCandidates()
assert.ok(revCandidates.some(c => c.id === seed.postedVoucherId && c.canReverse))
const revDraft = await finGl.draftVoucherReversal(seed.postedVoucherId)
assert.ok(revDraft.id && revDraft.status === 'draft')

const splitDetail = await finGl.fetchSettlementSplit(seed.splitSettlementId)
assert.ok(splitDetail && splitDetail.splitLines.length >= 1)
const splitVoucherRes = await finGl.draftSettlementSplitVoucher(
  seed.splitSettlementId,
  seed.workPeriod,
)
assert.ok(splitVoucherRes.voucherId || splitVoucherRes.applied)

// 契约 #5: 到岸成本创建 -> 提交 -> 财务主管审批过账
await loginAs('accountant', seed.rolePass)
const lcvDraft = await finCost.createLandedCostDraft({
  shipmentId: seed.shipmentId,
  period: seed.workPeriod,
  basis: 'qty',
  charges: [{ chargeType: 'freight', amount: { amountMinor: 100000, currency: 'CNY' } }],
})
assert.equal(lcvDraft.status, 'draft')
const lcvSubmitted = await finCost.submitLandedCostApproval(lcvDraft.id)
assert.equal(lcvSubmitted.status, 'pending')

await loginAs('finance_manager', seed.rolePass)
const lcvApproved = await finCost.approveLandedCostVoucher(lcvDraft.id)
assert.equal(lcvApproved.status, 'posted')
const lcvFetched = await finCost.fetchLandedCost(lcvDraft.id)
assert.ok(lcvFetched && lcvFetched.status === 'posted')

const ledgerRows = await finCost.fetchStockLedger()
assert.ok(ledgerRows.length >= 1)
const grniRows = await finCost.fetchGrniBalances()
assert.ok(grniRows.length >= 1)

// 契约 #6: accountant 提交反结账申请 (admin 结账) -> finance_manager 第三人批准
await loginAs('accountant', seed.rolePass)
const reopenReq = await finGl.requestPeriodReopen(
  seed.closedPeriod,
  'P3反结账双跑验证',
  '重算当期损益',
)
assert.equal(reopenReq.period, seed.closedPeriod)
assert.equal(reopenReq.status, 'pending')

await loginAs('finance_manager', seed.rolePass)
const reopenApproved = await finGl.approvePeriodReopen(reopenReq.id)
assert.equal(reopenApproved.status, 'approved')
const reopenList = await finGl.fetchReopenRequests()
assert.ok(reopenList.some(r => r.id === reopenReq.id && r.status === 'approved'))
summary['3_glAndCost'] = {
  openingId: activatedOpening.id,
  reversalDraftId: revDraft.id,
  lcvId: lcvApproved.id,
  reopenId: reopenApproved.id,
  grniCount: grniRows.length,
}

// ---------------------------------------------------------------------------
// 4) gap-a / scoped-reads / home: 报销(#1)/借款/差旅/预算/报表/COGS/FX/VAT/退税
// ---------------------------------------------------------------------------
await loginAs('employee', seed.rolePass)
const empClaim = await gapA.createGapAClaim({
  claimant: '普通员工',
  department: 'dept_default',
  attachmentName: 'p3-receipt.pdf',
  origin: 'human',
  line: {
    category: 'office',
    merchant: '办公采购',
    amount: 150000,
    currency: 'CNY',
    occurredOn: '2026-11-10',
    note: 'P3报销测试',
  },
})
assert.ok(empClaim.id && empClaim.status === 'draft')
const empSubmittedClaim = await gapA.submitGapAClaim(empClaim.id)
assert.equal(empSubmittedClaim.status, 'submitted')

// 员工视角数据范围验证: fetchScopedExpenses 仅见本人报销单，不得包含 adminClaimId
const empScopedExpenses = await scopedReads.fetchScopedExpenses()
assert.ok(empScopedExpenses.some(e => e.id === empClaim.id))
assert.equal(
  empScopedExpenses.some(e => e.id === seed.adminClaimId),
  false,
  'employee 不得看见他人报销单',
)
const empHome = await home.fetchHome()
assert.ok(empHome.actor.userId && empHome.expenses.every(e => e.id !== seed.adminClaimId))

// 契约 #1: finance_manager 批准员工报销单 -> admin 打款
await loginAs('finance_manager', seed.rolePass)
const approvedClaim = await gapA.decideGapAClaim(empClaim.id, 'finance', 'approved')
assert.equal(approvedClaim.status, 'finance_approved')

await loginAs('admin', seed.adminPass)
const paidClaim = await gapA.payGapAClaim(empClaim.id, {
  paymentAccount: 'CMB-001',
  period: seed.workPeriod,
})
assert.equal(paidClaim.status, 'posted')

// 借款 / 付款 / 还款 / 冲抵
const loan = await gapA.createGapALoan({
  department: 'dept_default',
  amountMinor: 200000,
  currency: 'CNY',
  reason: 'P3借款验证',
})
assert.ok(loan.id && loan.status === 'approved')
const paidLoan = await gapA.payGapALoan(loan.id, {
  period: seed.workPeriod,
  paymentAccount: 'CMB-001',
})
assert.ok(paidLoan && paidLoan.id === loan.id)
const repaidLoan = await gapA.repayGapALoan(loan.id, 50000)
assert.ok(repaidLoan && repaidLoan.settled >= 50000)

// 差旅 -> 提交 -> 建议匹配 -> 确认匹配 -> 借款冲抵
const trip = await gapA.createGapATrip({
  claimant: '验收管理员',
  destination: '杭州',
  startOn: '2026-11-10',
  endOn: '2026-11-12',
  budget: 500000,
  currency: 'CNY',
})
assert.ok(trip.id)
const submittedTrip = await gapA.submitGapATrip(trip.id)
assert.ok(submittedTrip && submittedTrip.status === 'approved')
const tripSuggest = await gapA.suggestGapATripClaim(trip.id)
assert.ok(tripSuggest.claim && tripSuggest.claim.id)
const matchedTrip = await gapA.confirmGapATripClaim(trip.id, tripSuggest.claim.id)
assert.ok(matchedTrip && matchedTrip.linkedClaimId === tripSuggest.claim.id)

const offsetLoan = await gapA.offsetGapALoan(loan.id, seed.adminClaimId)
assert.ok(offsetLoan)

// 费用标准与预算调整
const policies = await gapA.fetchGapAPolicies()
assert.ok(policies.length >= 1)
const updatedPolicy = await gapA.createGapAPolicy('office', 250000)
assert.equal(updatedPolicy.limit, 250000)

const budgets = await gapA.fetchGapABudgets()
assert.ok(budgets.some(b => b.id === seed.budgetId))
const adjustedBudget = await gapA.adjustGapABudget(seed.budgetId, {
  deltaMinor: 100000,
  reason: 'P3预算调增',
  currency: 'CNY',
})
assert.ok(adjustedBudget && adjustedBudget.budget === 100100000)
const savedBudget = await gapA.saveGapABudget(seed.budgetId, 110000000)
assert.equal(savedBudget.budget, 110000000)

// 总账 / 试算平衡 / 三大报表 / COGS / FX / VAT / 出口退税(FormData + validate + file)
const glEntries = await gapA.fetchGapALedger()
assert.ok(glEntries.length >= 1)
const trialBal = await gapA.fetchGapATrialBalance()
assert.ok(trialBal.length >= 1)
const incStmt = await gapA.fetchGapAStatement('income')
const balStmt = await gapA.fetchGapAStatement('balance')
const cfStmt = await gapA.fetchGapAStatement('cashflow')
assert.ok(Array.isArray(incStmt) && Array.isArray(balStmt) && Array.isArray(cfStmt))

const cogsVoucher = await gapA.createGapACogsVoucher(seed.cogsPeriod)
assert.ok(cogsVoucher && cogsVoucher.id)
const cogsList = await gapA.fetchGapACogs()
assert.ok(cogsList.length >= 1)

const fxList = await gapA.fetchGapAFx()
assert.ok(fxList.some(f => f.id === seed.fxRevalId))
const fxVoucher = await gapA.createGapAFxVoucher(seed.fxRevalId)
assert.ok(fxVoucher && fxVoucher.id)

const vatList = await gapA.fetchGapAVat()
assert.ok(vatList.some(v => v.id === seed.vatReturnId))
const vatSubmitted = await gapA.submitGapAVat(seed.vatReturnId)
assert.ok(vatSubmitted && vatSubmitted.status !== 'draft')

const rebateFile1 = new File(['customs-declaration-pdf'], 'customs.pdf', {
  type: 'application/pdf',
})
const rebateFile2 = new File(['vat-invoice-pdf'], 'invoice.pdf', { type: 'application/pdf' })
await gapA.uploadGapARebateDocument(seed.rebateCaseId, {
  documentType: '报关单',
  fileName: 'customs.pdf',
  fileType: 'application/pdf',
  size: rebateFile1.size,
  file: rebateFile1,
})
await gapA.uploadGapARebateDocument(seed.rebateCaseId, {
  documentType: '进项发票',
  fileName: 'invoice.pdf',
  fileType: 'application/pdf',
  size: rebateFile2.size,
  file: rebateFile2,
})
const validatedRebate = await gapA.validateGapARebate(seed.rebateCaseId)
assert.ok(validatedRebate && validatedRebate.missing.length === 0)
const filedRebate = await gapA.fileGapARebate(seed.rebateCaseId, { filingRef: 'FIL-P3-001' })
assert.ok(filedRebate && filedRebate.status === 'submitted')

const adminHome = await home.fetchHome()
assert.ok(adminHome.actor.userId && adminHome.dashboard)
summary['4_gapAAndScope'] = {
  empClaimId: paidClaim.id,
  loanId: loan.id,
  tripId: trip.id,
  cogsVoucherId: cogsVoucher.id,
  fxVoucherId: fxVoucher.id,
  rebateCaseId: filedRebate.id,
}

// ---------------------------------------------------------------------------
// 5) twin.ts 15 个接口 + dashboard.ts
// ---------------------------------------------------------------------------
const twinOverview = await twin.fetchTwinOverview()
assert.ok(twinOverview.stores >= 2 && twinOverview.warehouses >= 2)
const twinState = await twin.fetchTwinEntityState('Store', seed.storeAId)
assert.equal(twinState.entityId, seed.storeAId)
const twinSync = await twin.fetchTwinSyncStatus()
assert.ok(Array.isArray(twinSync.sources) && twinSync.sources.length >= 1)

const twinDrifts = await twin.fetchTwinDrifts()
assert.ok(twinDrifts.items.length >= 3)
const resolvedDrift = await twin.resolveTwinDrift(seed.driftResolveId, { note: 'P3纠偏' })
assert.equal(resolvedDrift.status, 'resolving')
const acceptedDrift = await twin.acceptTwinDrift(seed.driftAcceptId, { reason: 'P3接受偏差' })
assert.equal(acceptedDrift.status, 'accepted')
const escalatedDrift = await twin.escalateTwinDrift(seed.driftEscalateId, {
  reason: 'P3升级转交',
  assigneeUserId: seed.adminUserId,
})
assert.equal(escalatedDrift.status, 'escalated')

const snapshotsBefore = await twin.fetchTwinSnapshots()
assert.ok(snapshotsBefore.items.some(s => s.id === seed.twinSnapshotId))
const createdSnap = await twin.createTwinSnapshot({ kind: 'manual' })
assert.ok(createdSnap.id)

const scenario1 = await twin.createTwinScenario({
  name: 'P3推演转草稿',
  baseSnapshotId: createdSnap.id,
  assumptions: { storeId: seed.storeAId, warehouseId: seed.whCnId },
})
assert.equal(scenario1.status, 'draft')
const fetchedScenario1 = await twin.fetchTwinScenario(scenario1.id)
assert.equal(fetchedScenario1.id, scenario1.id)
const simulated1 = await twin.simulateTwinScenario(scenario1.id, {
  actions: [
    {
      actionId: 'PurchaseOrder.create',
      params: {
        supplierId: seed.supplierId,
        warehouseId: seed.whCnId,
        internalSku: seed.skuA,
        qty: 5,
        unitPrice: '20.0000',
      },
    },
  ],
  expectedVersion: fetchedScenario1.version,
})
assert.equal(simulated1.status, 'simulated')
const diff1 = await twin.fetchTwinScenarioDiff(scenario1.id)
assert.equal(diff1.scenarioId, scenario1.id)
const promoted1 = await twin.promoteTwinScenario(scenario1.id, {
  actionIndexes: [0],
  expectedVersion: simulated1.version,
})
assert.equal(promoted1.status, 'promoted')
assert.ok(promoted1.promotedRefs.length === 1)

const scenario2 = await twin.createTwinScenario({
  name: 'P3推演归档',
  baseSnapshotId: createdSnap.id,
})
const archived2 = await twin.archiveTwinScenario(scenario2.id, {
  expectedVersion: scenario2.version,
  reason: '归档测试',
})
assert.equal(archived2.status, 'archived')

const dashData = await dashboard.fetchDashboard('all', seed.workPeriod)
assert.ok(dashData.kpi && typeof dashData.kpi.openIssues === 'number')
assert.ok(dashData.kpi.openIssues >= 1)
summary['5_twinAndDashboard'] = {
  snapshotId: createdSnap.id,
  promotedScenarioId: scenario1.id,
  archivedScenarioId: scenario2.id,
  twinDriftsTotal: twinDrifts.total,
}

// ---------------------------------------------------------------------------
// 6) 低权限角色访问财务接口 403/404 隔离校验
// ---------------------------------------------------------------------------
await loginAs('operator', seed.rolePass)
await expectDenied(() => finance.fetchVouchers(), 'operator 访问凭证列表')
await expectDenied(() => finance.fetchClearing(), 'operator 访问核销列表')
await expectDenied(() => finGl.fetchReopenRequests(), 'operator 访问反结账申请')
await expectDenied(() => gapA.fetchGapABudgets(), 'operator 访问预算列表')
await expectDenied(() => gapA.fetchGapAVat(), 'operator 访问 VAT 申报')
await expectDenied(() => gapA.fetchGapARebates(), 'operator 访问出口退税')
summary['6_roleIsolation'] = { operatorBlockedAll: true }

console.log('REAL_E2E_JSON:' + JSON.stringify(summary))
"""

    mock_body = """
const { strict: assert } = await import('node:assert')

const { useSessionStore } = await feImport('src/stores/session.ts')
const { isRealModule } = await feImport('src/api/http.ts')
const finance = await feImport('src/api/finance.ts')
const finGl = await feImport('src/api/fin-gl.ts')
const finCost = await feImport('src/api/fin-cost.ts')
const gapA = await feImport('src/api/gap-a.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const home = await feImport('src/api/home.ts')
const twin = await feImport('src/api/twin.ts')
const dashboard = await feImport('src/api/dashboard.ts')

for (const mod of ['gl', 'tax', 'exp', 'twin']) {
  assert.equal(isRealModule(mod), false)
}

const session = useSessionStore()
session.login('演示老板')

assert.ok((await finance.fetchVouchers()).length >= 1)
assert.ok((await finance.fetchAr()).length >= 1)
assert.ok((await finance.fetchAp()).length >= 1)
assert.ok((await finance.fetchClearing()).length >= 1)
assert.ok((await finance.fetchCash()).length >= 1)
assert.ok((await finGl.fetchGlReconcile()).length >= 1)
assert.ok((await finGl.fetchOpening()).id)
assert.ok(Array.isArray(await finGl.fetchReopenRequests()))
assert.ok((await finGl.fetchReversalCandidates()).length >= 1)
assert.ok((await finCost.fetchLandedCosts()).length >= 1)
assert.ok((await finCost.fetchGrniBalances()).length >= 1)
assert.ok((await gapA.fetchGapAClaims()).length >= 1)
assert.ok((await gapA.fetchGapABudgets()).length >= 1)
assert.ok((await gapA.fetchGapAVat()).length >= 1)
assert.ok((await gapA.fetchGapARebates()).length >= 1)
assert.ok((await scopedReads.fetchScopedExpenses()).length >= 1)
assert.ok((await home.fetchHome()).actor.userId)
assert.ok((await twin.fetchTwinOverview()).stores >= 1)
assert.ok((await twin.fetchTwinDrifts()).items.length >= 1)
assert.ok((await dashboard.fetchDashboard()).kpi)

console.log('MOCK_E2E_OK')
"""

    real_script = verify_dir / "fe-real-e2e.mjs"
    mock_script = verify_dir / "fe-mock-e2e.mjs"
    real_script.write_text(_bootstrap_header() + real_body, encoding="utf-8")
    mock_script.write_text(_bootstrap_header() + mock_body, encoding="utf-8")
    return real_script, mock_script


def run_stage_b(verify_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    """阶段 B：18121 隔离后端 + 18122 Vite Preview 同源代理 real/mock 双跑验收。"""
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
            cleanup_errors: list[Exception] = []
            for proc, label in (
                (frontend_proc, "vite-preview"),
                (backend_proc, "uvicorn-backend"),
            ):
                try:
                    _terminate_process(proc, label)
                except Exception as exc:
                    cleanup_errors.append(exc)
            try:
                _assert_port_free(BACKEND_PORT)
            except Exception as exc:
                cleanup_errors.append(exc)
            try:
                _assert_port_free(FRONTEND_PORT)
            except Exception as exc:
                cleanup_errors.append(exc)
            try:
                _build_frontend_mock(base_env, step="Stage B cleanup - restore mock build")
            except Exception as exc:
                cleanup_errors.append(exc)
            if cleanup_errors:
                details = "; ".join(str(err) for err in cleanup_errors)
                raise RuntimeError(f"Stage B 清理失败: {details}") from cleanup_errors[0]


def main() -> int:
    if BACKEND_PORT in FORBIDDEN_PORTS or FRONTEND_PORT in FORBIDDEN_PORTS:
        raise RuntimeError("配置了禁用端口")

    verify_dir = _verify_dir()
    if verify_dir.exists():
        shutil.rmtree(verify_dir)
    verify_dir.mkdir(parents=True, exist_ok=True)

    base_env = dict(os.environ)
    try:
        stage_a_summary = run_stage_a(verify_dir, base_env)
        stage_b_summary = run_stage_b(verify_dir, base_env)

        print("=== Stage 6 (FE-P3) mock / real 双跑验收通过 ===")
        print(f"[Stage A - mock] {stage_a_summary}")
        print(f"[Stage B - real] db={stage_b_summary['dbUrl']}")
        print(f"[Stage B - real] bundleAssets={stage_b_summary['realBundleAssetCount']}")
        for key, value in stage_b_summary["e2e"].items():
            print(f"  - {key}: {value}")
        print(f"  - mockBaseline: {stage_b_summary['mockBaseline']}")
        return 0
    finally:
        if verify_dir.exists():
            shutil.rmtree(verify_dir, ignore_errors=False)


if __name__ == "__main__":
    sys.exit(main())
