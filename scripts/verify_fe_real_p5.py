"""Stage 11 (FE-P5-FINAL) 隔离端口 mock / real 双跑端到端验收脚本。

用法：
    .\\.venv\\Scripts\\python.exe scripts/verify_fe_real_p5.py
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
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    CrmCustomer,
    CrmCustomerReview,
    CrmOpportunity,
    HrDepartment,
    HrEmployee,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    OfficeSupply,
    Sku,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import build_effect
from crosserp.platform.principal import Principal

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"
BACKEND_PORT = 18135
FRONTEND_PORT = 18136
FORBIDDEN_PORTS: frozenset[int] = frozenset({5173, 8000, 4173, 4184})
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
DTS_FILES: tuple[str, ...] = (
    "frontend/auto-imports.d.ts",
    "frontend/components.d.ts",
    "frontend/typed-router.d.ts",
)

ADMIN_PASS = "Verify-Admin-P5-2026!"
ROLE_TEST_PASS = "Verify-Role-P5-2026!"
SECRET_SEED = "Verify-P5-Secret-Seed-2026!"

ESLINT_TARGETS: tuple[str, ...] = (
    "src/api/http.ts",
    "src/types/gap-d.ts",
    "src/mocks/services/gap-d.ts",
    "src/views/gap-d/BatchDPage.vue",
    "src/api/gap-d.ts",
    "src/api/foundation.ts",
    "src/api/scoped-reads.ts",
    "src/api/crm.ts",
    "src/api/ads.ts",
    "src/api/gap-b.ts",
)


def _verify_dir() -> Path:
    if "TEMP" not in os.environ:
        raise RuntimeError("环境变量 TEMP 缺失，无法创建隔离验收目录")
    return Path(os.environ["TEMP"]) / "cx-pw" / "sdd" / "stage11" / "verify"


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


def _ensure_iconify_css(base_env: dict[str, str]) -> None:
    icons_css = FRONTEND_DIR / "src" / "plugins" / "iconify" / "icons.css"
    if icons_css.exists():
        return
    _run_cmd(
        ["node", "node_modules/tsx/dist/cli.mjs", "src/plugins/iconify/build-icons.ts"],
        cwd=FRONTEND_DIR,
        env=_clean_vite_env(base_env),
        step="生成前端图标样式 icons.css",
    )


def _build_frontend_mock(base_env: dict[str, str], *, step: str) -> None:
    _ensure_iconify_css(base_env)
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
    script_path = verify_dir / "fe-stage-a-check.mjs"
    http_ts = (FRONTEND_DIR / "src" / "api" / "http.ts").as_uri()
    scan_paths = [
        (FRONTEND_DIR / "src" / "types" / "gap-d.ts").as_posix(),
        (FRONTEND_DIR / "src" / "mocks" / "services" / "gap-d.ts").as_posix(),
        (FRONTEND_DIR / "src" / "views" / "gap-d" / "BatchDPage.vue").as_posix(),
        (FRONTEND_DIR / "src" / "api" / "gap-d.ts").as_posix(),
    ]
    content = (
        "import fs from 'node:fs'\n"
        "import { registerHooks } from 'node:module'\n"
        "\n"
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
        f"const {{ STAGE11_REAL_MODULES, isRealModule }} = await import('{http_ts}')\n"
        "\n"
        "const EXPECTED_27_MODULES = [\n"
        "  'auth', 'platform', 'iam', 'audit', 'approvals', 'catalog', 'ingest', 'finance',\n"
        "  'sales', 'inv', 'proc', 'logi', 'notify', 'dash', 'reports',\n"
        "  'gl', 'tax', 'exp', 'twin',\n"
        "  'agent', 'kb', 'integ',\n"
        "  'hr', 'office', 'crm', 'ads', 'channels',\n"
        "]\n"
        "\n"
        "if (STAGE11_REAL_MODULES.length !== 27)\n"
        "  throw new Error(`STAGE11_REAL_MODULES 长度必须为 27: ${STAGE11_REAL_MODULES.length}`)\n"
        "for (const expectedKey of EXPECTED_27_MODULES) {\n"
        "  if (!STAGE11_REAL_MODULES.includes(expectedKey))\n"
        "    throw new Error(`STAGE11_REAL_MODULES 缺少模块键: ${expectedKey}`)\n"
        "}\n"
        "\n"
        "delete process.env.VITE_API_REAL_MODULES\n"
        "process.env.VITE_API_MODE = 'mock'\n"
        "for (const key of STAGE11_REAL_MODULES) {\n"
        "  if (isRealModule(key) !== false)\n"
        "    throw new Error(`默认 mock 下 isRealModule(${key}) 必须为 false`)\n"
        "}\n"
        "\n"
        "process.env.VITE_API_MODE = 'real'\n"
        "for (const key of STAGE11_REAL_MODULES) {\n"
        "  if (isRealModule(key) !== true)\n"
        "    throw new Error(\n"
        "      `VITE_API_MODE=real 时 isRealModule(${key}) 必须为 true`,\n"
        "    )\n"
        "}\n"
        "\n"
        f"const scanPaths = {json.dumps(scan_paths)}\n"
        "const centsPattern = /[A-Za-z0-9_]*Cents\\b/\n"
        "for (const targetPath of scanPaths) {\n"
        "  const text = fs.readFileSync(targetPath, 'utf-8')\n"
        "  const centsHit = centsPattern.exec(text)\n"
        "  if (centsHit)\n"
        "    throw new Error(`${targetPath} 仍包含禁止的 *Cents 标识符: ${centsHit[0]}`)\n"
        "  if (text.includes('minorFromCents'))\n"
        "    throw new Error(`${targetPath} 仍包含禁止的 minorFromCents 字符串`)\n"
        "}\n"
        "\n"
        "console.log('STAGE_A_TSX_CHECK_OK')\n"
    )
    script_path.write_text(content, encoding="utf-8")
    return script_path


def run_stage_a(verify_dir: Path, base_env: dict[str, str]) -> dict[str, str]:
    """阶段 A：默认 mock 模式类型检查、ESLint、构建与 27 模块开关及金额规范校验。"""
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
        step="Stage A - tsx 27 modules & Cents check",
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


def _seed_workflow_rule(
    session: Session,
    *,
    approval_type: str,
    role_slug: str,
    now: datetime,
) -> None:
    existing = session.scalar(
        select(WorkflowRule).where(WorkflowRule.approval_type == approval_type)
    )
    steps = [{"kind": "role", "role": role_slug}]
    if existing is None:
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=steps,
                enabled=True,
                updated_at=now,
            )
        )
    else:
        existing.steps_json = steps
        existing.enabled = True
        existing.version += 1
        existing.updated_at = now


def _seed_pending_skucost_approval(
    session: Session,
    *,
    submitter_id: UUID,
    store_id: UUID,
    internal_sku: str,
    amount_minor: int,
    currency: str = "CNY",
) -> str:
    target_id = str(uuid4())
    payload = {
        "storeId": str(store_id),
        "internalSku": internal_sku,
        "period": "2026-11",
        "unitCost": {"amountMinor": amount_minor, "currency": currency},
        "amount": {"amountMinor": amount_minor, "currency": currency},
        "source": "manual",
    }
    submitter_principal = Principal(
        user_id=submitter_id,
        roles=frozenset({Role.ADMIN.value}),
    )
    effect = build_effect(
        action="SkuCost.create",
        entity="SkuCost",
        entity_id=target_id,
        permission="sku_cost:write",
        payload=payload,
        bound_version=0,
        risk_tier="high",
        principal=submitter_principal,
        request_id=f"seed-im-p5-{uuid4().hex[:8]}",
    )
    submission = ApprovalGatewayImpl(session).submit(
        principal=submitter_principal,
        entity="SkuCost",
        action="SkuCost.create",
        payload=payload,
        risk_tier="high",
        approval_type="skucost",
        target_id=target_id,
        effect=effect,
        request_id=f"seed-im-p5-{uuid4().hex[:8]}",
    )
    return str(submission.approval_id)


def _seed_isolated_db(db_url: str) -> dict[str, Any]:
    upgrade_head(db_url)
    engine = make_engine(db_url)
    now = datetime.now(UTC)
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
            session.add(wh_cn)

            session.add(
                AccountingPeriod(
                    id=uuid4(),
                    period="2026-11",
                    status="open",
                    closed_by=None,
                    closed_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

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

            sku_1 = Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="AMZ-P5-SKU-1",
                internal_sku="P5-SKU-001",
                title="P5 验收测试商品A",
                active=True,
                aliases_json=[],
                source_refs_json=[],
            )
            sku_2 = Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="AMZ-P5-SKU-2",
                internal_sku="P5-SKU-002",
                title="P5 验收测试商品B",
                active=True,
                aliases_json=[],
                source_refs_json=[],
            )
            session.add_all([sku_1, sku_2])
            session.flush()

            # 1) 创建 P5 验收用户：admin / dept_mgr / employee / fin_mgr / finance
            admin_user = create_user(
                session,
                username="admin",
                password=ADMIN_PASS,
                display_name="P5验收管理员",
            )
            for role_id in ("owner_manager", Role.ADMIN.value, "hr_admin"):
                _assign_role(
                    session,
                    user_id=admin_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for store_obj in (store_a, store_b):
                session.add(
                    UserStoreGrant(
                        user_id=admin_user.id,
                        store_id=store_obj.id,
                        granted_by=admin_user.id,
                        granted_at=now,
                    )
                )
            session.add(
                UserWarehouseGrant(
                    user_id=admin_user.id,
                    warehouse_id=wh_cn.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )
            for perm in (
                "system:read",
                "item:read",
                "document:read",
                "document:create",
                "document:write",
                "document:submit",
                "document:approve",
                "employee_record:read",
                "employee_record:read_own",
                "employee_record:write",
                "employee_record:create",
                "employee.salary:read",
                "employee.id_number:read",
                "employee.bank_account:read",
                "salary_structure:read",
                "salary_structure:write",
                "salary_structure:approve",
                "salary_slip:read",
                "salary_slip:read_all",
                "salary_slip:create",
                "salary_slip:review",
                "salary_slip:submit",
                "salary_slip:approve",
                "attendance:read",
                "attendance:write",
                "leave_application:read",
                "leave_application:create",
                "contract:read",
                "contract:create",
                "contract:write",
                "asset:read",
                "asset:create",
                "asset:write",
                "notification:read",
                "notification:write",
                "office_supply:read",
                "office_supply:create",
                "customer:read",
                "customer:create",
                "customer:write",
                "lead:read",
                "lead:create",
                "lead:write",
                "contact:read",
                "ticket:read",
                "ticket:create",
                "ticket:write",
                "advertisement:read",
                "advertisement:write",
                "advertisement:import",
                "integration:read",
                "integration:write",
                "approval:read",
                "approval:write",
                "approval:approve",
                "sku_cost:read",
                "sku_cost:write",
                "audit_log:read",
            ):
                _grant_permission(
                    session,
                    user_id=admin_user.id,
                    permission=perm,
                    reason="FE-P5 verify admin",
                    now=now,
                )

            dept_mgr_user = create_user(
                session,
                username="dept_mgr",
                password=ROLE_TEST_PASS,
                display_name="P5运营部主管",
            )
            _assign_role(
                session,
                user_id=dept_mgr_user.id,
                role_id="department_manager",
                granted_by=admin_user.id,
                granted_at=now,
            )
            for perm in (
                "approval:read",
                "approval:approve",
                "leave_application:read",
                "employee_record:read",
            ):
                _grant_permission(
                    session,
                    user_id=dept_mgr_user.id,
                    permission=perm,
                    reason="FE-P5 verify dept_mgr",
                    now=now,
                )

            # 为 department_manager 配置部门范围规则（仅限 dept_a）
            dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
            if dept_role is None:
                raise RuntimeError("内置角色 department_manager 不存在")
            for entity_key in (
                "Employee",
                "employee_record:read",
                "LeaveRequest",
                "leave_application:read",
            ):
                session.add(
                    IamDataScopeRule(
                        id=uuid4(),
                        name=f"p5-dept-a-{entity_key}",
                        role_id=dept_role.id,
                        entity=entity_key,
                        scope_type="department",
                        values=["dept_a"],
                        updated_at=now,
                    )
                )

            employee_user = create_user(
                session,
                username="employee",
                password=ROLE_TEST_PASS,
                display_name="P5普通员工甲",
            )
            _assign_role(
                session,
                user_id=employee_user.id,
                role_id="employee",
                granted_by=admin_user.id,
                granted_at=now,
            )
            for perm in (
                "document:read",
                "employee_record:read",
                "employee_record:read_own",
                "salary_slip:read_own",
                "leave_application:read",
                "leave_application:create",
                "office_supply:read",
                "office_supply:create",
                "approval:read",
            ):
                _grant_permission(
                    session,
                    user_id=employee_user.id,
                    permission=perm,
                    reason="FE-P5 verify employee",
                    now=now,
                )

            emp_role = session.scalar(select(IamRole).where(IamRole.slug == "employee"))
            if emp_role is None:
                raise RuntimeError("内置角色 employee 不存在")
            for entity_key in (
                "Employee",
                "employee_record:read",
                "LeaveRequest",
                "leave_application:read",
                "Payslip",
                "salary_slip:read_own",
            ):
                session.add(
                    IamDataScopeRule(
                        id=uuid4(),
                        name=f"p5-emp-self-{entity_key}",
                        role_id=emp_role.id,
                        entity=entity_key,
                        scope_type="self",
                        values=[],
                        updated_at=now,
                    )
                )

            fin_mgr_user = create_user(
                session,
                username="fin_mgr",
                password=ROLE_TEST_PASS,
                display_name="P5财务主管",
            )
            for role_id in ("finance_manager", Role.FINANCE.value):
                _assign_role(
                    session,
                    user_id=fin_mgr_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for store_obj in (store_a, store_b):
                session.add(
                    UserStoreGrant(
                        user_id=fin_mgr_user.id,
                        store_id=store_obj.id,
                        granted_by=admin_user.id,
                        granted_at=now,
                    )
                )
            for perm in (
                "approval:read",
                "approval:write",
                "approval:approve",
                "salary_slip:read",
                "salary_slip:approve",
                "salary_structure:read",
                "salary_structure:approve",
                "employee_record:read",
                "asset:read",
                "ticket:read",
                "advertisement:read",
                "integration:read",
            ):
                _grant_permission(
                    session,
                    user_id=fin_mgr_user.id,
                    permission=perm,
                    reason="FE-P5 verify fin_mgr",
                    now=now,
                )

            fin_mgr_role = session.scalar(select(IamRole).where(IamRole.slug == "finance_manager"))
            if fin_mgr_role is None:
                raise RuntimeError("内置角色 finance_manager 不存在")
            for entity_key in (
                "PayrollRun",
                "salary_slip:read",
                "salary_slip:approve",
                "Employee",
                "employee_record:read",
                "Payslip",
            ):
                session.add(
                    IamDataScopeRule(
                        id=uuid4(),
                        name=f"p5-finmgr-all-{entity_key}",
                        role_id=fin_mgr_role.id,
                        entity=entity_key,
                        scope_type="all",
                        values=[],
                        updated_at=now,
                    )
                )

            finance_user = create_user(
                session,
                username="finance",
                password=ROLE_TEST_PASS,
                display_name="P5普通财务",
            )
            _assign_role(
                session,
                user_id=finance_user.id,
                role_id=Role.FINANCE.value,
                granted_by=admin_user.id,
                granted_at=now,
            )
            session.add(
                UserStoreGrant(
                    user_id=finance_user.id,
                    store_id=store_a.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )
            for perm in (
                "document:read",
                "approval:read",
                "approval:approve",
                "salary_slip:read",
                "integration:read",
            ):
                _grant_permission(
                    session,
                    user_id=finance_user.id,
                    permission=perm,
                    reason="FE-P5 verify finance",
                    now=now,
                )

            # 2) HR 部门与员工种子（dept_a / dept_b 分属不同部门，含完整敏感字段以验证脱敏）
            dept_a = HrDepartment(
                id=uuid4(),
                code="dept_a",
                name="运营一部",
                parent_id=None,
                head_user_id=dept_mgr_user.id,
                status="active",
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            dept_b = HrDepartment(
                id=uuid4(),
                code="dept_b",
                name="财务核算部",
                parent_id=None,
                head_user_id=fin_mgr_user.id,
                status="active",
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add_all([dept_a, dept_b])
            session.flush()

            emp_a = HrEmployee(
                id=uuid4(),
                employee_no="EMP-P5-001",
                user_id=employee_user.id,
                name="员工甲",
                department_id=dept_a.id,
                department_code="dept_a",
                position="跨境运营专员",
                email="emp-a@example.test",
                manager_user_id=dept_mgr_user.id,
                employment_status="active",
                hire_date=now.date(),
                base_salary_amount=Decimal("12000.0000"),
                currency="CNY",
                id_number="310101199201011234",
                bank_account="6222021001122334455",
                leave_balance_days=10,
                contract_meta_json={},
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            emp_b = HrEmployee(
                id=uuid4(),
                employee_no="EMP-P5-002",
                user_id=fin_mgr_user.id,
                name="员工乙",
                department_id=dept_b.id,
                department_code="dept_b",
                position="财务主管",
                email="emp-b@example.test",
                manager_user_id=admin_user.id,
                employment_status="active",
                hire_date=now.date(),
                base_salary_amount=Decimal("18000.0000"),
                currency="CNY",
                id_number="310101198905052345",
                bank_account="6222021001122334466",
                leave_balance_days=12,
                contract_meta_json={},
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add_all([emp_a, emp_b])
            session.flush()

            # 3) 行政办公用品库存种子（供 AM05 领用扣减库存）
            supply_1 = OfficeSupply(
                id=uuid4(),
                code="SUP-P5-A4",
                name="P5测试A4打印纸",
                unit="box",
                on_hand_qty=20,
                safety_qty=2,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add(supply_1)

            # 4) CRM 种子商机（含绑定店铺与 SKU、金额 > 0，供 D05 win-opportunity）及客户评价
            seed_cust = CrmCustomer(
                id=uuid4(),
                name="P5种子大客户Summit",
                kind="enterprise",
                country="US",
                currency="USD",
                owner_user_id=admin_user.id,
                website="https://summit.example.test",
                email="summit@example.test",
                phone="+1-555-0100",
                note="P5 D05 赢单联动种子客户",
                tags_json=["VIP"],
                status="active",
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add(seed_cust)
            session.flush()

            seed_opp = CrmOpportunity(
                id=uuid4(),
                customer_id=seed_cust.id,
                lead_id=None,
                store_id=store_a.id,
                name="Summit 年度采购商机",
                expected_amount=Decimal("2500.0000"),
                currency="USD",
                internal_sku=sku_1.internal_sku,
                qty=2,
                stage="open",
                lose_reason=None,
                sales_order_id=None,
                owner_user_id=admin_user.id,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            seed_review = CrmCustomerReview(
                id=uuid4(),
                store_id=store_a.id,
                listing_id=None,
                internal_sku=sku_1.internal_sku,
                source="amazon",
                author="AliceBuyer",
                rating=5,
                title="质量稳定",
                content="包装完好发货迅速，P5 客户评价实测。",
                status="published",
                reviewed_at=now,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
            session.add_all([seed_opp, seed_review])

            # 5) 审批流规则：指向 dept_mgr / fin_mgr（避免 admin 自审）
            _seed_workflow_rule(
                session,
                approval_type="leaverequest",
                role_slug="department_manager",
                now=now,
            )
            for approval_type in (
                "payrollrun",
                "asset",
                "ticket",
                "adcampaign",
                "skucost",
            ):
                _seed_workflow_rule(
                    session,
                    approval_type=approval_type,
                    role_slug="finance_manager",
                    now=now,
                )
            session.flush()

            # 6) IM 审批卡片待审单：2 张小额（分别走 W08 与 HMAC webhook）+ 1 张超额
            im_small_app_1 = _seed_pending_skucost_approval(
                session,
                submitter_id=admin_user.id,
                store_id=store_a.id,
                internal_sku=sku_1.internal_sku,
                amount_minor=12000 * 10000,
                currency="CNY",
            )
            im_small_app_2 = _seed_pending_skucost_approval(
                session,
                submitter_id=admin_user.id,
                store_id=store_a.id,
                internal_sku=sku_2.internal_sku,
                amount_minor=18000 * 10000,
                currency="CNY",
            )
            im_over_app = _seed_pending_skucost_approval(
                session,
                submitter_id=admin_user.id,
                store_id=store_a.id,
                internal_sku=sku_1.internal_sku,
                amount_minor=65000 * 10000,
                currency="CNY",
            )

            return {
                "adminUserId": str(admin_user.id),
                "deptMgrUserId": str(dept_mgr_user.id),
                "employeeUserId": str(employee_user.id),
                "finMgrUserId": str(fin_mgr_user.id),
                "financeUserId": str(finance_user.id),
                "empAId": str(emp_a.id),
                "empBId": str(emp_b.id),
                "storeAId": str(store_a.id),
                "storeBId": str(store_b.id),
                "whCnId": str(wh_cn.id),
                "skuCode": sku_1.internal_sku,
                "sku2Code": sku_2.internal_sku,
                "supplyId": str(supply_1.id),
                "supplyName": supply_1.name,
                "openOppId": str(seed_opp.id),
                "imSmallApp1Id": im_small_app_1,
                "imSmallApp2Id": im_small_app_2,
                "imOverAppId": im_over_app,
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
        "/api/v1/hr/departments",
        "/api/v1/hr/employees",
        "/api/v1/hr/payroll-runs/calculate",
        "/api/v1/office/contracts",
        "/api/v1/office/assets",
        "/api/v1/office/supplies",
        "/api/v1/crm/accounts",
        "/api/v1/crm/leads",
        "/api/v1/crm/tickets",
        "/api/v1/ads/campaigns",
        "/api/v1/ads/imports",
        "/api/v1/im/bindings/me",
        "/api/v1/im/approval-settings",
    )
    missing = [token for token in required_tokens if token not in bundle_text]
    if missing:
        raise RuntimeError(f"real 模式构建产物缺少预期 P5 API 路径特征: {missing}")

    if f"http://127.0.0.1:{BACKEND_PORT}" in bundle_text or f":{BACKEND_PORT}" in bundle_text:
        raise RuntimeError(f"real 模式前端产物不应硬编码代理目标地址或端口 {BACKEND_PORT}")

    return [path.name for path in js_files]


def _write_tsx_bootstrap_and_scripts(verify_dir: Path, seed: dict[str, Any]) -> tuple[Path, Path]:
    """生成 Node + tsx 运行期适配（Pinia + Cookie/CSRF fetch shim + real/mock 双脚本）。"""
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
            "import crypto from 'node:crypto'\n"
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
const { isRealModule, STAGE11_REAL_MODULES } = await feImport('src/api/http.ts')
const foundation = await feImport('src/api/foundation.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const gapD = await feImport('src/api/gap-d.ts')
const approvalsApi = await feImport('src/api/approvals.ts')
const p3Approval = await feImport('src/api/_p3-approval.ts')
const crmApi = await feImport('src/api/crm.ts')
const adsApi = await feImport('src/api/ads.ts')
const gapB = await feImport('src/api/gap-b.ts')

assert.equal(STAGE11_REAL_MODULES.length, 27)
for (const mod of STAGE11_REAL_MODULES) {
  assert.equal(isRealModule(mod), true, `real 模式模块 ${mod} 必须启用`)
}

const session = useSessionStore()
const summary = {}

async function loginAs(username, password) {
  cookieJar.clear()
  await session.loginWithCredentials(username, password)
  assert.equal(session.isLoggedIn, true)
}

async function expectError(fn, expectedStatuses, expectedCode, label) {
  let caught = null
  try {
    await fn()
  }
  catch (err) {
    caught = err
  }
  assert.ok(caught, `${label} 必须抛错阻断`)
  const statuses = Array.isArray(expectedStatuses) ? expectedStatuses : [expectedStatuses]
  assert.ok(
    statuses.includes(caught?.status),
    `${label} 预期 ${statuses.join('/')}，实际 ${caught?.status}`
    + ` (${caught?.code}: ${caught?.message})`,
  )
  if (expectedCode)
    assert.equal(caught?.code, expectedCode, `${label} 错误码不匹配: ${caught?.code}`)
  return caught
}

// ---------------------------------------------------------------------------
// 1) 1_hrOrgEmployeeAndScope: 契约 #20 + HR01 + HR02 脱敏与范围隔离 + HR05 CSV
// ---------------------------------------------------------------------------
await loginAs('admin', seed.adminPass)
const initDepts = await foundation.listDepartments()
assert.ok(initDepts.some(d => d.code === 'dept_a') && initDepts.some(d => d.code === 'dept_b'))

const newDept = await gapD.saveGapDOperation('HR01', { title: 'P5研发效能部' })
assert.ok(newDept.id)
const hr01Records = await gapD.fetchGapDRecords('HR01')
assert.ok(hr01Records.some(r => r.id === newDept.id && r.title === 'P5研发效能部'))

const adminEmps = await gapD.fetchGapDRecords('HR02')
assert.ok(adminEmps.some(r => r.id === seed.empAId) && adminEmps.some(r => r.id === seed.empBId))
const adminEmpA = adminEmps.find(r => r.id === seed.empAId)
assert.ok(typeof adminEmpA.salaryAmountMinor === 'number' && adminEmpA.salaryAmountMinor > 0)
assert.equal(adminEmpA.idNumber, '310101199201011234')

const attImport = await gapD.registerMockImport('attendance', 'p5-att-real.csv', 2)
assert.equal(attImport.kind, 'attendance')
assert.equal(attImport.status, '已登记')
const hr05Records = await gapD.fetchGapDRecords('HR05')
assert.ok(hr05Records.length >= 2)

// 切换部门主管：仅见 dept_a 员工，不可见 dept_b 员工
await loginAs('dept_mgr', seed.rolePass)
const deptMgrScopedEmps = await scopedReads.fetchScopedEmployees()
assert.equal(deptMgrScopedEmps.length, 1)
assert.equal(deptMgrScopedEmps[0].id, seed.empAId)
const deptMgrHr02 = await gapD.fetchGapDRecords('HR02')
assert.equal(deptMgrHr02.length, 1)
assert.equal(deptMgrHr02[0].id, seed.empAId)

// 切换普通员工：salaryAmountMinor 与证件脱敏不回显
await loginAs('employee', seed.rolePass)
const empHr02 = await gapD.fetchGapDRecords('HR02')
assert.equal(empHr02.length, 1)
assert.equal(empHr02[0].id, seed.empAId)
assert.equal(empHr02[0].salaryAmountMinor, undefined, '普通员工不能读取未授权薪资')
assert.equal(empHr02[0].idNumber, undefined, '普通员工不能读取未授权证件号')
const empScoped = await scopedReads.fetchScopedEmployees()
assert.equal(empScoped.length, 1)
assert.equal(empScoped[0].salary, undefined, 'scoped-reads 不能回显脱敏薪资')
assert.equal(empScoped[0].idCard, undefined, 'scoped-reads 不能回显脱敏身份证')
assert.equal(empScoped[0].bankAccount, undefined, 'scoped-reads 不能回显脱敏银行卡')

summary['1_hrOrgEmployeeAndScope'] = {
  departmentsCount: hr01Records.length,
  adminVisibleEmployees: adminEmps.length,
  deptMgrVisibleEmployees: deptMgrScopedEmps.length,
  employeeSensitiveRedacted: true,
  attendanceRows: hr05Records.length,
}

// ---------------------------------------------------------------------------
// 2) 2_hrLeaveAndPayrollFlow: HR06 请假 + 契约 #7 + HR10 核实门控 + 算薪复核审批发布 + HR12
// ---------------------------------------------------------------------------
const leaveReq = await gapD.submitLeave({
  employeeId: seed.empAId,
  startDate: '2026-11-23',
  endDate: '2026-11-24',
  reason: 'P5年假调休申请',
})
assert.equal(leaveReq.status, '待主管审批')

await loginAs('dept_mgr', seed.rolePass)
const approvedLeave = await gapD.approveLeave(leaveReq.id)
assert.equal(approvedLeave.status, '已批准')

await loginAs('admin', seed.adminPass)
const unverifiedRule = await gapD.savePayrollRule({
  city: 'SH',
  effectiveFrom: '2026-01-01',
  pensionRate: 0.08,
  medicalRate: 0.02,
  unemploymentRate: 0.005,
  housingFundRate: 0.07,
  baseMinAmountMinor: 70000000,
  baseMaxAmountMinor: 360000000,
})
assert.equal(unverifiedRule.verified, false)

// 未核实规则禁止算薪（422 UNVERIFIED_RULE_VERSION）
await expectError(
  () => gapD.calculateGapDPayrollRun('2026-11'),
  422,
  'UNVERIFIED_RULE_VERSION',
  '未核实规则算薪',
)

const verifiedRule = await gapD.verifyGapDPayrollRule(unverifiedRule.id)
assert.equal(verifiedRule.verified, true)

const calcRun = await gapD.calculateGapDPayrollRun('2026-11')
assert.equal(calcRun.period, '2026-11')
assert.equal(calcRun.status, '待复核')
assert.ok(calcRun.employeeCount >= 2 && calcRun.payslips.length >= 2)
for (const slip of calcRun.payslips) {
  assert.ok(Number.isInteger(slip.grossAmountMinor) && slip.grossAmountMinor > 0)
  assert.ok(Number.isInteger(slip.netAmountMinor) && slip.netAmountMinor > 0)
}

const fetchedBySlug = await gapD.fetchGapDPayrollRun('payroll-2026-11')
assert.ok(fetchedBySlug && fetchedBySlug.id === calcRun.id)

const reviewedRun = await gapD.reviewPayroll(calcRun.id, 'P5人事复核无误')
assert.equal(reviewedRun.status, '待审批')

// admin 先调用 approvePayroll 会触发 POST /submit 推进至 pending，随即被防自批拦截
await expectError(
  () => gapD.approvePayroll(calcRun.id),
  [403, 404],
  'FORBIDDEN',
  '算薪/复核/提交人不得自批薪资批次',
)

// 切换财务主管（非算薪/复核/提交人）通过契约 #8 approvePayroll 批准并发布工资条
await loginAs('fin_mgr', seed.rolePass)
const approvedRun = await gapD.approvePayroll(calcRun.id)
assert.equal(approvedRun.status, '已出凭证')

const publishedRun = await gapD.publishPayslips(calcRun.id)
assert.ok(publishedRun.publishedAt)
assert.ok(publishedRun.payslips.every(p => p.status === '已发布'))

// 普通员工 HR12 仅读本人已发布工资条
await loginAs('employee', seed.rolePass)
const myPayslips = await gapD.fetchGapDRecords('HR12')
assert.equal(myPayslips.length, 1)
assert.equal(myPayslips[0].status, '已发布')
assert.ok(myPayslips[0].title.includes('2026-11'))

summary['2_hrLeaveAndPayrollFlow'] = {
  leaveStatus: approvedLeave.status,
  payrollRunId: calcRun.id,
  employeeCount: publishedRun.employeeCount,
  myPayslipsCount: myPayslips.length,
}

// ---------------------------------------------------------------------------
// 3) 3_officeContractsAssetsSupplies: AM01 合同 + AM02 资产审批领用归还 + AM04 + AM05
// ---------------------------------------------------------------------------
await loginAs('admin', seed.adminPass)
const createdContract = await gapD.saveGapDOperation('AM01', {
  title: 'P5园区宽带服务合同',
  detail: '联通政企专线',
})
assert.ok(createdContract.id)

const editedContract = await gapD.editContract(createdContract.id, {
  title: 'P5园区宽带服务合同-生效版',
  status: '生效',
})
assert.equal(editedContract.title, 'P5园区宽带服务合同-生效版')
assert.equal(editedContract.status, '生效')

await gapD.saveGapDOperation('AM02', {
  title: 'P5测试ThinkPad工作站',
  detail: '工程研发配备',
})

// 资产创建为高风险 L2 审批，切财务主管批准生效
await loginAs('fin_mgr', seed.rolePass)
const pendingApprovals = await p3Approval.fetchAllApprovalItems()
const assetApproval = pendingApprovals.find(
  a => a.status === 'pending' && String(a.targetType ?? '').toLowerCase() === 'asset',
)
assert.ok(assetApproval, 'AM02 必须生成待审批资产记录')
const decidedAssetApp = await approvalsApi.decideApproval(
  String(assetApproval.id),
  'approved',
  '核准新增固定资产',
)
assert.equal(decidedAssetApp?.status, 'approved')

await loginAs('admin', seed.adminPass)
const am02Assets = await gapD.fetchGapDRecords('AM02')
const createdAsset = am02Assets.find(a => a.title === 'P5测试ThinkPad工作站')
assert.ok(createdAsset && createdAsset.id, '审批后应可在 AM02 查出资产记录')
assert.equal(createdAsset.status, '可领用')

const checkedOutAsset = await gapD.checkoutAsset(createdAsset.id, seed.empAId)
assert.equal(checkedOutAsset.status, '已领用')
assert.equal(checkedOutAsset.holderEmployeeId, seed.empAId)

const returnedAsset = await gapD.returnAsset(createdAsset.id)
assert.equal(returnedAsset.status, '可领用')

const draftAnnouncement = await gapD.saveGapDOperation('AM04', {
  title: 'P5双十一运营保障公告',
  detail: '请各仓配及客服小组做好值班安排',
})
assert.equal(draftAnnouncement.status, '草稿')

const supplyReq = await gapD.saveGapDOperation('AM05', {
  title: seed.supplyName,
  detail: '运营一部领用',
})
assert.ok(supplyReq.id)
const am05After = await gapD.fetchGapDRecords('AM05')
const supplyAfter = am05After.find(s => s.id === seed.supplyId)
assert.ok(
  supplyAfter && supplyAfter.detail?.includes('19'),
  `办公用品库存应从 20 扣减至 19: ${supplyAfter?.detail}`,
)

summary['3_officeContractsAssetsSupplies'] = {
  contractStatus: editedContract.status,
  assetId: createdAsset.id,
  assetFinalStatus: returnedAsset.status,
  announcementStatus: draftAnnouncement.status,
  supplyDetailAfter: supplyAfter.detail,
}

// ---------------------------------------------------------------------------
// 4) 4_crmFullLifecycle: CRM 看板/客户/线索转化/D05赢单联动/工单回复审批/评价
// ---------------------------------------------------------------------------
const crmDash = await crmApi.fetchCrmDashboard()
assert.equal(typeof crmDash.leads, 'number')
assert.equal(typeof crmDash.opportunities, 'number')

const crmAcc = await crmApi.createCrmAccount({
  name: 'P5北美渠道商Acme',
  kind: 'enterprise',
  country: 'US',
  currency: 'USD',
  email: 'contact@acme-p5.test',
})
assert.ok(crmAcc.id)

const crmLead = await crmApi.createCrmLead({
  name: 'P5官网大额询盘',
  company: 'Acme Retail Group',
  email: 'lead@acme-p5.test',
  source: 'website',
})
assert.equal(crmLead.stage, 'new')

const qualifiedLead = await crmApi.updateCrmLeadStage(crmLead.id, 'qualified')
assert.equal(qualifiedLead?.stage, 'qualified')

const converted = await crmApi.convertCrmLead(crmLead.id)
assert.ok(converted && converted.account.id && converted.contact.id && converted.opportunity.id)

// 验证 D05 win-opportunity 生成关联 SalesOrder 草稿
const winMsg = await gapB.submitGapBAction('D05', 'win-opportunity', {
  id: seed.openOppId,
  storeId: seed.storeAId,
  internalSku: seed.skuCode,
  qty: 2,
})
assert.ok(winMsg.includes('销售订单草稿'))
const wonSeedOpp = await crmApi.fetchOpportunity(seed.openOppId)
assert.ok(wonSeedOpp && wonSeedOpp.stage === 'won' && wonSeedOpp.relatedOrders.length >= 1)

// 工单创建 -> 状态更新 -> 对外回复（L2审批）-> 批准后 fetchTicket 可见回复
const crmTicket = await crmApi.createCrmTicket({
  accountId: crmAcc.id,
  orderNo: null,
  subject: 'P5售后退换货核查',
})
assert.ok(crmTicket.id && crmTicket.accountId === crmAcc.id)

const updatedTicket = await crmApi.updateCrmTicketStatus(crmTicket.id, '处理中')
assert.ok(updatedTicket)

await crmApi.replyCrmTicket(crmTicket.id, {
  content: '已核实订单信息，将于今日为您补发配件。',
})

await loginAs('fin_mgr', seed.rolePass)
const finApprovals = await p3Approval.fetchAllApprovalItems()
const ticketApproval = finApprovals.find(
  a => a.status === 'pending' && String(a.targetId ?? '') === crmTicket.id,
)
assert.ok(ticketApproval, '工单对外回复必须生成待审批记录')
await approvalsApi.decideApproval(String(ticketApproval.id), 'approved', '同意发送工单对外回复')

await loginAs('admin', seed.adminPass)
const ticketDetail = await crmApi.fetchTicket(crmTicket.id)
assert.ok(ticketDetail && ticketDetail.messages.length >= 1)
const crmReviews = await crmApi.fetchCrmReviews()
assert.ok(crmReviews.some(r => r.author === 'AliceBuyer'))

summary['4_crmFullLifecycle'] = {
  accountId: crmAcc.id,
  convertedOppId: converted.opportunity.id,
  d05RelatedOrders: wonSeedOpp.relatedOrders.length,
  ticketReplies: ticketDetail.messages.length,
  reviewsCount: crmReviews.length,
}

// ---------------------------------------------------------------------------
// 5) 5_adsImportPerfAndAllocation: FormData 导入 -> 活动/效果 -> 100%分摊过审读取
// ---------------------------------------------------------------------------
const adBatch = await adsApi.uploadAdImport('p5-ads-spend-verify.csv')
assert.ok(adBatch.id)
const adImports = await adsApi.fetchAdImports()
assert.ok(adImports.some(b => b.id === adBatch.id))

const campaigns = await adsApi.fetchAdCampaigns()
assert.ok(campaigns.length >= 1)
const targetCampaign = campaigns[0]

const perfRows = await adsApi.fetchAdPerformance()
assert.ok(
  perfRows.length >= 1
  && perfRows[0].spend > 0
  && perfRows[0].sales > 0
  && perfRows[0].roas > 0,
)

await adsApi.saveAdAllocation(
  targetCampaign.id,
  [
    { sku: seed.skuCode, ratio: 60 },
    { sku: seed.sku2Code, ratio: 40 },
  ],
  '2026-11',
)

await loginAs('fin_mgr', seed.rolePass)
const adsApprovals = await p3Approval.fetchAllApprovalItems()
const allocApproval = adsApprovals.find(
  a => a.status === 'pending' && String(a.targetId ?? '') === targetCampaign.id,
)
assert.ok(allocApproval, '广告分摊必须生成 L2 待审批单')
await approvalsApi.decideApproval(String(allocApproval.id), 'approved', '核准广告分摊比例')

await loginAs('admin', seed.adminPass)
const allocations = await adsApi.fetchAllocations()
const totalRatio = allocations.reduce((acc, item) => acc + item.ratio, 0)
assert.equal(allocations.length, 2)
assert.equal(totalRatio, 100)

summary['5_adsImportPerfAndAllocation'] = {
  importBatchId: adBatch.id,
  campaignsCount: campaigns.length,
  perfCount: perfRows.length,
  allocationCount: allocations.length,
  allocationTotalRatio: totalRatio,
}

// ---------------------------------------------------------------------------
// 6) 6_imBindingsSettingsCardAndMockParity: SYS19 + SYS20 + W08 + HMAC Webhook
// ---------------------------------------------------------------------------
await loginAs('fin_mgr', seed.rolePass)
const initSys19 = await gapB.fetchGapBPage('SYS19')
assert.equal(initSys19.rows.length, 3)

const bindFeishuMsg = await gapB.submitGapBAction('SYS19', 'bind-channel', {
  channelKey: 'feishu',
  externalUserId: 'ext-p5-finmgr-feishu',
})
assert.ok(bindFeishuMsg.includes('已绑定'))

const bindWecomMsg = await gapB.submitGapBAction('SYS19', 'bind-channel', {
  channelKey: 'wecom',
  externalUserId: 'ext-p5-finmgr-wecom',
})
assert.ok(bindWecomMsg.includes('已绑定'))
const unbindWecomMsg = await gapB.submitGapBAction('SYS19', 'unbind-channel', {
  channelKey: 'wecom',
})
assert.ok(unbindWecomMsg.includes('已解绑'))

const afterSys19 = await gapB.fetchGapBPage('SYS19')
const feishuBindRow = afterSys19.rows.find(r => r.channelKey === 'feishu')
const wecomBindRow = afterSys19.rows.find(r => r.channelKey === 'wecom')
assert.equal(feishuBindRow?.status, 'bound')
assert.equal(feishuBindRow?.account, 'ext-p5-finmgr-feishu')
assert.equal(wecomBindRow?.status, 'unbound')

// admin 配置 SYS20，验证 *** 掩码新密钥拦截 422 与正常加密保存不回显
await loginAs('admin', seed.adminPass)
const initSys20 = await gapB.fetchGapBPage('SYS20')
assert.equal(initSys20.kind, 'form')

await expectError(
  () => gapB.submitGapBAction('SYS20', 'save-settings', {
    enabled: true,
    channels: 'feishu',
    allowedTypes: 'skucost',
    webOnlyThresholdAmount: '50000',
    channelKey: 'feishu',
    callbackSecret: 'sec***masked',
  }),
  422,
  'VALIDATION_ERROR',
  'SYS20 掩码密钥保存拦截',
)

const feishuSecret = 'p5-feishu-live-hmac-secret-9988'
const saveSettingsMsg = await gapB.submitGapBAction('SYS20', 'save-settings', {
  enabled: true,
  channels: 'feishu',
  allowedTypes: 'skucost',
  webOnlyThresholdAmount: '50000',
  callbackSecrets: JSON.stringify({ feishu: feishuSecret }),
})
assert.ok(saveSettingsMsg.includes('已保存'))

const afterSys20 = await gapB.fetchGapBPage('SYS20')
assert.ok(!JSON.stringify(afterSys20).includes(feishuSecret), 'SYS20 绝不能回显明文密钥')
const feishuSettingRow = afterSys20.rows.find(r => r.channelKey === 'feishu')
assert.equal(feishuSettingRow?.signature, '已配置')
assert.equal(feishuSettingRow?.status, 'active')

// W08 待审卡片预览：小额防自批 + 超额门槛对照
const w08AdminPage = await gapB.fetchGapBPage('W08')
const adminSmall1 = w08AdminPage.rows.find(r => r.id === seed.imSmallApp1Id)
const adminOver = w08AdminPage.rows.find(r => r.id === seed.imOverAppId)
assert.ok(
  adminSmall1
  && typeof adminSmall1.contentHash === 'string'
  && adminSmall1.contentHash.length === 64,
)
assert.equal(adminSmall1.status, 'pending')
assert.ok(adminOver && adminOver.status === 'web_required')
assert.equal(adminOver.thresholdMinor, 500000000)

await expectError(
  () => gapB.submitGapBAction('W08', 'approve-im', { id: seed.imSmallApp1Id }),
  403,
  'FORBIDDEN',
  'W08 提交人禁止自批',
)
await expectError(
  () => gapB.submitGapBAction('W08', 'approve-im', { id: seed.imOverAppId }),
  409,
  'CONFLICT_VERSION',
  'W08 超额卡片 web_required 阻断 IM 批准',
)

// 切换 fin_mgr 非自批批准小额卡片 1（经 W08 approve-im）
await loginAs('fin_mgr', seed.rolePass)
const w08FinPage = await gapB.fetchGapBPage('W08')
const finSmall1 = w08FinPage.rows.find(r => r.id === seed.imSmallApp1Id)
const finSmall2 = w08FinPage.rows.find(r => r.id === seed.imSmallApp2Id)
const finOver = w08FinPage.rows.find(r => r.id === seed.imOverAppId)
assert.ok(finSmall1 && finSmall2 && finSmall2.contentHash.length === 64)
assert.ok(finOver && typeof finOver.contentHash === 'string' && finOver.contentHash.length === 64)

const imApproveMsg = await gapB.submitGapBAction('W08', 'approve-im', {
  id: seed.imSmallApp1Id,
  contentHash: finSmall1.contentHash,
})
assert.ok(imApproveMsg.includes('已通过 IM 审批'))

// 构造超额卡片真实 HMAC 回调验证后端 403 AMOUNT_LIMIT_EXCEEDED 阻断
const overTs = Math.floor(Date.now() / 1000)
const overNonce = `p5-hmac-over-${Date.now()}`
const overSigning = [
  'feishu',
  String(overTs),
  overNonce,
  seed.imOverAppId,
  'ext-p5-finmgr-feishu',
  'approve',
  finOver.contentHash,
].join('\\n')
const overSig = crypto.createHmac('sha256', feishuSecret).update(overSigning, 'utf-8').digest('hex')
const overCbRes = await fetch('/api/v1/im/callbacks/feishu', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({
    channel: 'feishu',
    raw: {
      nonce: overNonce,
      timestamp: overTs,
      signature: overSig,
      externalUserId: 'ext-p5-finmgr-feishu',
      approvalId: seed.imOverAppId,
      decision: 'approve',
      contentHash: finOver.contentHash,
    },
  }),
})
assert.equal(overCbRes.status, 403)
const overCbBody = await overCbRes.json()
assert.equal(overCbBody.code, 'AMOUNT_LIMIT_EXCEEDED')

// 构造真实 HMAC-SHA256 回调验证第二张小额待审单通过 /api/v1/im/callbacks/feishu 批准生效
const cbTimestamp = Math.floor(Date.now() / 1000)
const cbNonce = `p5-hmac-nonce-${Date.now()}`
const signingInput = [
  'feishu',
  String(cbTimestamp),
  cbNonce,
  seed.imSmallApp2Id,
  'ext-p5-finmgr-feishu',
  'approve',
  finSmall2.contentHash,
].join('\\n')
const cbSig = crypto.createHmac('sha256', feishuSecret).update(signingInput, 'utf-8').digest('hex')

const cbRes = await fetch('/api/v1/im/callbacks/feishu', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({
    channel: 'feishu',
    raw: {
      nonce: cbNonce,
      timestamp: cbTimestamp,
      signature: cbSig,
      externalUserId: 'ext-p5-finmgr-feishu',
      approvalId: seed.imSmallApp2Id,
      decision: 'approve',
      contentHash: finSmall2.contentHash,
      comment: 'P5真实HMAC回调通过',
    },
  }),
})
assert.equal(cbRes.status, 200, `IM HMAC 回调失败: ${cbRes.status}`)
const cbPayload = await cbRes.json()
assert.equal(cbPayload.replayed, false)
assert.equal(cbPayload.status, 'approved')
assert.equal(cbPayload.applied, true)
assert.equal(cbPayload.channel, 'feishu')

const verifiedApp2 = await approvalsApi.fetchApproval(seed.imSmallApp2Id)
assert.equal(verifiedApp2?.status, 'approved')

summary['6_imBindingsSettingsCardAndMockParity'] = {
  feishuBoundAccount: feishuBindRow.account,
  wecomUnboundStatus: wecomBindRow.status,
  imMaskBlocked: true,
  w08OverThresholdStatus: adminOver.status,
  w08ApprovedId: seed.imSmallApp1Id,
  hmacCallbackApprovedId: seed.imSmallApp2Id,
}

console.log('REAL_E2E_JSON:' + JSON.stringify(summary))
"""

    mock_body = """
const { strict: assert } = await import('node:assert')

const { useSessionStore } = await feImport('src/stores/session.ts')
const { isRealModule, STAGE11_REAL_MODULES } = await feImport('src/api/http.ts')
const foundation = await feImport('src/api/foundation.ts')
const scopedReads = await feImport('src/api/scoped-reads.ts')
const gapD = await feImport('src/api/gap-d.ts')
const crmApi = await feImport('src/api/crm.ts')
const adsApi = await feImport('src/api/ads.ts')
const gapB = await feImport('src/api/gap-b.ts')

for (const mod of STAGE11_REAL_MODULES) {
  assert.equal(isRealModule(mod), false, `mock 模式模块 ${mod} 必须为 false`)
}

const session = useSessionStore()
session.login('演示管理员')
session.setRole('admin')

// 1) HR 组织、员工、考勤
assert.ok((await foundation.listDepartments()).length >= 1)
const mockDept = await gapD.saveGapDOperation('HR01', { title: 'Mock研发中心' })
assert.ok(mockDept.id)
assert.ok((await gapD.fetchGapDRecords('HR02')).length >= 1)
assert.ok((await scopedReads.fetchScopedEmployees()).length >= 1)
const mockAtt = await gapD.registerMockImport('attendance', 'mock-att-p5.csv', 3)
assert.equal(mockAtt.status, '已登记')

// 2) 请假两级审批 + 算薪全流（mock 模式下不允许复核人自审，使用 setRole 切换主体）
session.setRole('employee')
const mockLeave = await gapD.submitLeave({
  employeeId: 'demo-employee',
  startDate: '2026-11-25',
  endDate: '2026-11-26',
  reason: 'Mock请假',
})
session.setRole('department_manager')
assert.equal((await gapD.approveLeave(mockLeave.id)).status, '待人事审批')
session.setRole('hr_admin')
assert.equal((await gapD.approveLeave(mockLeave.id)).status, '已批准')

session.setRole('admin')
const mockRule = await gapD.savePayrollRule({
  city: '上海',
  effectiveFrom: '2026-01-01',
  pensionRate: 0.08,
  medicalRate: 0.02,
  unemploymentRate: 0.005,
  housingFundRate: 0.07,
  baseMinAmountMinor: 26900000,
  baseMaxAmountMinor: 365490000,
})
assert.equal((await gapD.verifyGapDPayrollRule(mockRule.id)).verified, true)

const mockRun = await gapD.calculateGapDPayrollRun('2026-11')
assert.ok(mockRun.id && mockRun.payslips.length >= 1)
assert.ok(await gapD.fetchGapDPayrollRun(mockRun.id))
assert.equal((await gapD.reviewPayroll(mockRun.id, 'Mock复核')).status, '待审批')

session.setRole('finance_manager')
assert.equal((await gapD.approvePayroll(mockRun.id)).status, '已出凭证')
session.setRole('admin')
const mockPublished = await gapD.publishPayslips(mockRun.id)
assert.ok(mockPublished.publishedAt)

session.setRole('employee')
assert.ok((await gapD.fetchGapDRecords('HR12')).length >= 1)

// 3) Office 合同/资产/公告/办公用品
session.setRole('admin')
const mockContract = await gapD.saveGapDOperation('AM01', {
  title: 'Mock年度合同',
  detail: 'Mock物业',
})
assert.ok(mockContract.id)
const editedMockContract = await gapD.editContract('contract-001', { title: 'Mock年度合同-改' })
assert.equal(editedMockContract.title, 'Mock年度合同-改')
const mockAsset = await gapD.saveGapDOperation('AM02', {
  title: 'Mock测试笔记本',
  detail: '研发设备',
})
assert.ok(mockAsset.id)
assert.equal((await gapD.checkoutAsset('asset-001', 'demo-employee')).status, '已领用')
assert.equal((await gapD.returnAsset('asset-001')).status, '可领用')
assert.ok((await gapD.fetchGapDRecords('AM04')).length >= 1)
assert.ok((await gapD.saveGapDOperation('AM05', { title: 'A4 复印纸', detail: '领用' })).id)

// 4) CRM 全流程 + D05
assert.equal(typeof (await crmApi.fetchCrmDashboard()).leads, 'number')
const mockAcc = await crmApi.createCrmAccount({ name: 'Mock客户' })
const mockLead = await crmApi.createCrmLead({ name: 'Mock线索', company: 'MockCo' })
await crmApi.updateCrmLeadStage(mockLead.id, 'qualified')
const mockConv = await crmApi.convertCrmLead(mockLead.id)
assert.ok(mockConv && mockConv.opportunity.id)
assert.ok((await gapB.submitGapBAction('D05', 'win-opportunity')).includes('销售订单草稿'))
const mockTicket = await crmApi.createCrmTicket({
  accountId: mockAcc.id,
  orderNo: null,
  subject: 'Mock工单',
})
await crmApi.updateCrmTicketStatus(mockTicket.id, '处理中')
await crmApi.replyCrmTicket(mockTicket.id, { content: 'Mock回复' })
assert.ok((await crmApi.fetchTicket(mockTicket.id))?.messages.length >= 1)
assert.ok((await crmApi.fetchCrmReviews()).length >= 1)

// 5) Ads 导入/效果/分摊
session.setRole('advertising')
const mockAdImp = await adsApi.uploadAdImport('mock-ads-p5.csv')
assert.ok(mockAdImp.id)
const mockCamps = await adsApi.fetchAdCampaigns()
assert.ok(mockCamps.length >= 1)
assert.ok((await adsApi.fetchAdPerformance()).length >= 1)
const mockAlloc = await adsApi.saveAdAllocation(mockCamps[0].id, [{ sku: 'SKU-001', ratio: 100 }])
assert.ok(mockAlloc && mockAlloc.length >= 1)
assert.ok((await adsApi.fetchAllocations()).length >= 1)

// 6) IM 渠道绑定/设置/卡片
session.setRole('admin')
assert.equal((await gapB.fetchGapBPage('SYS19')).key, 'SYS19')
const mockBindMsg = await gapB.submitGapBAction('SYS19', 'bind-channel', {
  id: 'binding-wecom',
  account: 'mock-wecom',
})
assert.ok(mockBindMsg.includes('已绑定'))
const mockUnbindMsg = await gapB.submitGapBAction('SYS19', 'unbind-channel', {
  id: 'binding-wecom',
})
assert.ok(mockUnbindMsg.includes('已解绑'))
assert.equal((await gapB.fetchGapBPage('SYS20')).key, 'SYS20')
const mockSaveSetMsg = await gapB.submitGapBAction('SYS20', 'save-settings', {
  id: 'im-feishu',
  threshold: 50000,
})
assert.ok(mockSaveSetMsg.includes('已保存'))
assert.equal((await gapB.fetchGapBPage('W08')).key, 'W08')
const mockImApproveMsg = await gapB.submitGapBAction('W08', 'approve-im', { id: 'im-3000' })
assert.ok(mockImApproveMsg.includes('已通过 IM 审批'))

console.log('MOCK_E2E_OK')
"""

    real_script = verify_dir / "fe-real-e2e.mjs"
    mock_script = verify_dir / "fe-mock-e2e.mjs"
    real_script.write_text(_bootstrap_header() + real_body, encoding="utf-8")
    mock_script.write_text(_bootstrap_header() + mock_body, encoding="utf-8")
    return real_script, mock_script


def run_stage_b(verify_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    """阶段 B：18135 后端 + 18136 同源代理 + P5 6 组真实端到端流与 mock 对照验收。"""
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
    backend_env["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT}"
    backend_env["CROSSERP_DATABASE_URL"] = db_url
    backend_env["CROSSERP_MIGRATE_DATABASE_URL"] = db_url
    backend_env["CROSSERP_FILES_DIR"] = str(files_dir)
    backend_env["CROSSERP_SECRET_KEY"] = SECRET_SEED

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
            for port in (BACKEND_PORT, FRONTEND_PORT):
                try:
                    _assert_port_free(port)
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
    for port in (BACKEND_PORT, FRONTEND_PORT):
        if port in FORBIDDEN_PORTS:
            raise RuntimeError(f"配置了禁用端口: {port}")
        _assert_port_free(port)

    verify_dir = _verify_dir()
    if verify_dir.exists():
        shutil.rmtree(verify_dir)
    verify_dir.mkdir(parents=True, exist_ok=True)

    base_env = dict(os.environ)
    try:
        stage_a_summary = run_stage_a(verify_dir, base_env)
        stage_b_summary = run_stage_b(verify_dir, base_env)

        print("=== Stage 11 (FE-P5-FINAL) mock / real 双跑验收通过 ===")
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
