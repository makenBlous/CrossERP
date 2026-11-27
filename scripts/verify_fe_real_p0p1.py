"""Stage 2 (FE-P0P1) 隔离端口 mock / real 双跑验收脚本。

用法：
    uv run python scripts/verify_fe_real_p0p1.py
"""

# 脚本输出与验收断言沿用项目中文口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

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
from uuid import uuid4

import httpx
from sqlalchemy.orm import Session

from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    MappingRule,
    ProfitSnapshot,
    Store,
    UserRole,
    UserStoreGrant,
    WorkflowRule,
)
from crosserp.db.session import make_engine, sqlite_file_url

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"
BACKEND_PORT = 18101
FRONTEND_PORT = 18102
FORBIDDEN_PORTS: frozenset[int] = frozenset({5173, 8000, 4173, 4184})
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
DTS_FILES: tuple[str, ...] = (
    "frontend/auto-imports.d.ts",
    "frontend/components.d.ts",
    "frontend/typed-router.d.ts",
)
SAMPLE_SETTLEMENT = REPO_ROOT / "samples" / "synthetic" / "amazon_us_2026-10-01_2026-10-14.tsv"
REAL_MODULES = "auth,platform,iam,audit,approvals,catalog,ingest,finance"

INIT_OWNER_PASS = "Init-Owner-Pass-2026!"
NEW_OWNER_PASS = "Reset-Owner-Pass-2026!"
ROLE_TEST_PASS = "Role-Verify-Pass-2026!"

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
    return Path(os.environ["TEMP"]) / "cx-pw" / "sdd" / "stage2-fe-p0p1" / "verify"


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


def _write_tsx_check_script(verify_dir: Path) -> Path:
    script_path = verify_dir / "fe-mock-check.ts"
    http_ts = (FRONTEND_DIR / "src" / "api" / "http.ts").as_posix()
    money_ts = (FRONTEND_DIR / "src" / "utils" / "money.ts").as_posix()
    content = (
        f"import {{ isRealModule }} from '{http_ts}'\n"
        f"import {{ addMinor, minorFromDecimal, minorToDecimal, toDisplay }} from '{money_ts}'\n"
        "\n"
        "const realKeys = [\n"
        "  'auth', 'platform', 'iam', 'audit', 'approvals', 'catalog', 'ingest', 'finance',\n"
        "] as const\n"
        "for (const key of realKeys) {\n"
        "  if (isRealModule(key) !== false)\n"
        "    throw new Error(`默认 mock 模式下 isRealModule(${key}) 必须为 false`)\n"
        "}\n"
        "if (minorFromDecimal('12.3450') !== 123450)\n"
        "  throw new Error('minorFromDecimal(12.3450) 精度校验失败')\n"
        "if (minorToDecimal(123450) !== '12.345')\n"
        "  throw new Error('minorToDecimal(123450) 校验失败')\n"
        "if (addMinor(123450, 550) !== 124000)\n"
        "  throw new Error('addMinor(123450, 550) 校验失败')\n"
        "if (toDisplay(123450, 'USD') !== 12.35)\n"
        "  throw new Error('toDisplay(123450, USD) 校验失败')\n"
        "console.log('MOCK_TSX_CHECK_OK')\n"
    )
    script_path.write_text(content, encoding="utf-8")
    return script_path


def run_stage_a(verify_dir: Path, base_env: dict[str, str]) -> dict[str, str]:
    """阶段 A：默认 mock 模式下的前端类型检查、ESLint、构建与 TS 纯函数基准核对。"""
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

    tsx_script = _write_tsx_check_script(verify_dir)
    tsx_out = _run_cmd(
        ["node", "node_modules/tsx/dist/cli.mjs", "--tsconfig", "tsconfig.json", str(tsx_script)],
        cwd=FRONTEND_DIR,
        env=clean_env,
        step="Stage A - tsx mock & money check",
    )
    if "MOCK_TSX_CHECK_OK" not in tsx_out:
        raise RuntimeError(f"tsx 自检输出异常: {tsx_out}")

    return {
        "vueTsc": "passed",
        "eslint": "passed",
        "mockBuild": "passed",
        "tsxCheck": "MOCK_TSX_CHECK_OK",
    }


def _assign_role(
    session: Session,
    *,
    user_id: object,
    role_id: str,
    granted_by: object,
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


def _seed_isolated_db(db_url: str) -> dict[str, Any]:
    upgrade_head(db_url)
    engine = make_engine(db_url)
    now = datetime.now(UTC)
    try:
        with Session(engine) as session, session.begin():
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

            owner = create_user(
                session,
                username="owner_manager",
                password=INIT_OWNER_PASS,
                display_name="验收老板",
            )
            _assign_role(
                session,
                user_id=owner.id,
                role_id="owner_manager",
                granted_by=owner.id,
                granted_at=now,
            )

            finance_mgr = create_user(
                session,
                username="finance_manager",
                password=ROLE_TEST_PASS,
                display_name="验收财务主管",
            )
            _assign_role(
                session,
                user_id=finance_mgr.id,
                role_id="finance_manager",
                granted_by=owner.id,
                granted_at=now,
            )
            _assign_role(
                session,
                user_id=finance_mgr.id,
                role_id="finance",
                granted_by=owner.id,
                granted_at=now,
            )

            store_op_bound = create_user(
                session,
                username="store_op_bound",
                password=ROLE_TEST_PASS,
                display_name="绑定店铺运营",
            )
            _assign_role(
                session,
                user_id=store_op_bound.id,
                role_id="store_operator",
                granted_by=owner.id,
                granted_at=now,
            )
            session.add(
                UserStoreGrant(
                    user_id=store_op_bound.id,
                    store_id=store_a.id,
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

            for approval_type in ("default", "mappingrule", "fxrate"):
                session.add(
                    WorkflowRule(
                        id=uuid4(),
                        approval_type=approval_type,
                        version=1,
                        steps_json=[{"kind": "role", "role": "finance"}],
                        enabled=True,
                        updated_by=owner.id,
                        updated_at=now,
                    )
                )

            fee_rule = MappingRule(
                id=uuid4(),
                rule_key="verify-amazon-commission",
                rule_version="v1",
                kind="fee",
                body_json={
                    "amountType": "ItemFees",
                    "amountDescription": "Commission",
                    "feeCategory": "commission",
                    "storeId": str(store_a.id),
                },
                status="active",
                verified=False,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(fee_rule)

            profit_row = ProfitSnapshot(
                id=uuid4(),
                store_id=store_a.id,
                period="2026-10",
                internal_sku="SKU-VERIFY-001",
                revenue=Decimal("12.3456"),
                fees=Decimal("-1.0000"),
                refunds=Decimal("0.0000"),
                promotion=Decimal("0.0000"),
                cogs=Decimal("1.2500"),
                freight=Decimal("2.0000"),
                ads=Decimal("0.5000"),
                profit=Decimal("7.5956"),
                currency="USD",
                calc_version="profit-v1",
                inputs_hash="a" * 64,
                qty_sold=2,
                qty_refunded=0,
                qty_net=2,
                fx_rate=Decimal("7.2000"),
                profit_cny=Decimal("54.6883"),
                ads_included=True,
                status="ok",
                recon_run_id=None,
            )
            session.add(profit_row)
            session.flush()

            return {
                "storeAId": str(store_a.id),
                "storeBId": str(store_b.id),
                "ownerId": str(owner.id),
                "financeManagerId": str(finance_mgr.id),
                "feeRuleId": str(fee_rule.id),
                "profitSku": profit_row.internal_sku,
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
        "/api/v1/auth/login",
        "/api/v1/catalog/skus",
        "/api/v1/finance/imports",
        "/api/v1/finance/settlements",
        "/api/v1/approvals",
    )
    missing = [token for token in required_tokens if token not in bundle_text]
    if missing:
        raise RuntimeError(f"real 模式构建产物缺少预期 API 路径特征: {missing}")

    if "http://127.0.0.1:18101" in bundle_text:
        raise RuntimeError("real 模式前端产物不应硬编码代理目标地址 18101")

    return [path.name for path in js_files]


def _login(client: httpx.Client, username: str, password: str) -> tuple[dict[str, Any], str]:
    client.cookies.clear()
    response = client.post(
        f"{FRONTEND_URL}/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, (
        f"登录 {username} 失败: {response.status_code} {response.text}"
    )
    assert "crosserp_session" in client.cookies, "登录响应未写入 crosserp_session Cookie"
    assert "crosserp_csrf" in client.cookies, "登录响应未写入 crosserp_csrf Cookie"
    csrf = str(client.cookies["crosserp_csrf"])
    return response.json(), csrf


def _headers(csrf: str, idempotency_key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": idempotency_key}


def _run_e2e_checks(seed: dict[str, Any]) -> dict[str, Any]:
    store_a_id = seed["storeAId"]
    store_b_id = seed["storeBId"]
    fee_rule_id = seed["feeRuleId"]
    profit_sku = seed["profitSku"]

    results: dict[str, Any] = {}

    with httpx.Client(timeout=15.0, follow_redirects=False) as client:
        # 1. 前端产物页面可达性
        for route in ("/", "/login", "/forgot-password", "/reset-password"):
            page_resp = client.get(f"{FRONTEND_URL}{route}")
            assert page_resp.status_code == 200, f"页面 {route} 返回 {page_resp.status_code}"
            assert '<script type="module"' in page_resp.text, f"页面 {route} 缺少前端入口模块脚本"
        results["1_pagesReachable"] = ["/", "/login", "/forgot-password", "/reset-password"]

        # 2. 密码找回、重置与真实会话登录
        forgot_resp = client.post(
            f"{FRONTEND_URL}/api/v1/auth/forgot-password",
            json={"username": "owner_manager"},
        )
        assert forgot_resp.status_code == 200, forgot_resp.text
        forgot_json = forgot_resp.json()
        assert forgot_json["status"] == "accepted"
        reset_token = forgot_json["resetToken"]
        assert isinstance(reset_token, str) and len(reset_token) > 0

        reset_resp = client.post(
            f"{FRONTEND_URL}/api/v1/auth/reset-password",
            json={"token": reset_token, "newPassword": NEW_OWNER_PASS},
        )
        assert reset_resp.status_code == 200, reset_resp.text
        assert reset_resp.json()["status"] == "password_reset"

        login_json, owner_csrf = _login(client, "owner_manager", NEW_OWNER_PASS)
        me_resp = client.get(f"{FRONTEND_URL}/api/v1/auth/me")
        assert me_resp.status_code == 200, me_resp.text
        me_json = me_resp.json()
        assert me_json["userId"] == login_json["userId"] == seed["ownerId"]
        assert "owner_manager" in me_json["roles"]
        assert len(me_json["permissions"]) > 0
        assert me_json["csrfToken"] == owner_csrf
        results["2_authResetAndLogin"] = {
            "userId": me_json["userId"],
            "roles": me_json["roles"],
            "permissionCount": len(me_json["permissions"]),
        }

        # 3. CSRF 拦截与 RF-4 幂等键验证
        csrf_missing_token = client.post(
            f"{FRONTEND_URL}/api/v1/account/tokens",
            json={"name": "no-csrf-token"},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert csrf_missing_token.status_code == 403, csrf_missing_token.text
        assert csrf_missing_token.json()["code"] == "CSRF_INVALID"

        csrf_missing_bundle = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/bundles",
            json={
                "bundleSku": "BND-NO-CSRF",
                "components": [{"internalSku": "SKU-VERIFY-001", "qty": 1}],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert csrf_missing_bundle.status_code == 403, csrf_missing_bundle.text
        assert csrf_missing_bundle.json()["code"] == "CSRF_INVALID"

        cat_key_1 = str(uuid4())
        cat_key_2 = str(uuid4())
        cat_1 = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/categories",
            json={"name": "验收类目一"},
            headers=_headers(owner_csrf, cat_key_1),
        )
        cat_2 = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/categories",
            json={"name": "验收类目二"},
            headers=_headers(owner_csrf, cat_key_2),
        )
        assert cat_1.status_code == 201, cat_1.text
        assert cat_2.status_code == 201, cat_2.text
        assert cat_1.json()["id"] != cat_2.json()["id"]

        cat_conflict = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/categories",
            json={"name": "验收类目幂等冲突"},
            headers=_headers(owner_csrf, cat_key_1),
        )
        assert cat_conflict.status_code == 409, cat_conflict.text
        assert cat_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        sku_rf4_1 = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/skus",
            json={
                "internalSku": "SKU-RF4-A",
                "platformSku": "AMZ-RF4-A",
                "title": "RF4测试商品A",
                "storeId": store_a_id,
                "active": True,
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        sku_rf4_2 = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/skus",
            json={
                "internalSku": "SKU-RF4-B",
                "platformSku": "AMZ-RF4-B",
                "title": "RF4测试商品B",
                "storeId": store_b_id,
                "active": True,
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert sku_rf4_1.status_code == 201, sku_rf4_1.text
        assert sku_rf4_2.status_code == 201, sku_rf4_2.text
        assert sku_rf4_1.json()["id"] != sku_rf4_2.json()["id"]
        results["3_csrfAndRf4Idempotency"] = {
            "csrfBlocked": ["POST /api/v1/account/tokens", "POST /api/v1/catalog/bundles"],
            "rf4Categories": [cat_1.json()["id"], cat_2.json()["id"]],
            "rf4Skus": [sku_rf4_1.json()["id"], sku_rf4_2.json()["id"]],
            "idempotencyConflictCode": cat_conflict.json()["code"],
        }

        # 6（前置部分：为权限测试准备带成本的 SKU）-> 先切回 owner_manager 创建完整目录链
        brand_resp = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/brands",
            json={"name": "验收品牌Alpha"},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert brand_resp.status_code == 201, brand_resp.text
        brand_id = brand_resp.json()["id"]
        category_id = cat_1.json()["id"]

        sku_create_resp = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/skus",
            json={
                "internalSku": profit_sku,
                "platformSku": "AMZ-VERIFY-001",
                "title": "验收商品主力款",
                "storeId": store_a_id,
                "brandId": brand_id,
                "categoryId": category_id,
                "active": True,
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert sku_create_resp.status_code == 201, sku_create_resp.text
        sku_id = sku_create_resp.json()["id"]

        sku_patch_resp = client.patch(
            f"{FRONTEND_URL}/api/v1/catalog/skus/{sku_id}",
            json={"title": "验收商品主力款-修订", "expectedVersion": 1},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert sku_patch_resp.status_code == 200, sku_patch_resp.text
        assert sku_patch_resp.json()["version"] == 2

        cost_resp = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/costs",
            json={
                "internalSku": profit_sku,
                "period": "2026-10",
                "unitCost": {"amountMinor": 123450, "currency": "USD"},
                "source": "manual",
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert cost_resp.status_code == 201, cost_resp.text
        cost_json = cost_resp.json()
        assert isinstance(cost_json["unitCost"]["amountMinor"], int)
        assert cost_json["unitCost"]["amountMinor"] == 123450
        assert cost_json["unitCost"]["currency"] == "USD"

        listing_resp = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/listings",
            json={
                "storeId": store_a_id,
                "platformSku": "AMZ-VERIFY-001",
                "asin": "B0VERIFY01",
                "price": {"amountMinor": 299900, "currency": "USD"},
                "status": "active",
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert listing_resp.status_code == 201, listing_resp.text

        mapping_create = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/mappings",
            json={
                "storeId": store_a_id,
                "platformSku": "AMZ-MAP-001",
                "internalSku": profit_sku,
                "confidence": "high",
                "source": "human",
                "state": "suggested",
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert mapping_create.status_code == 201, mapping_create.text
        mapping_id = mapping_create.json()["id"]

        mapping_confirm = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/mappings/confirm",
            json={"id": mapping_id, "expectedVersion": 1, "reason": "双跑核验确认"},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert mapping_confirm.status_code == 200, mapping_confirm.text
        assert mapping_confirm.json()["state"] == "confirmed"

        bundle_create = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/bundles",
            json={
                "bundleSku": "BND-VERIFY-001",
                "components": [{"internalSku": profit_sku, "qty": 2}],
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert bundle_create.status_code == 201, bundle_create.text
        bundle_id = bundle_create.json()["id"]

        bundle_deactivate = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/bundles/deactivate",
            json={"ids": [bundle_id], "expectedVersion": 1},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert bundle_deactivate.status_code == 200, bundle_deactivate.text
        assert bundle_deactivate.json()["status"] == "deactivated"

        bundles_list = client.get(
            f"{FRONTEND_URL}/api/v1/catalog/bundles", params={"q": "BND-VERIFY-001"}
        )
        assert bundles_list.status_code == 200, bundles_list.text
        bundle_items = [item for item in bundles_list.json()["items"] if item["id"] == bundle_id]
        assert len(bundle_items) == 1
        assert bundle_items[0]["active"] is False

        versions_resp = client.get(f"{FRONTEND_URL}/api/v1/entities/Sku/{sku_id}/versions")
        assert versions_resp.status_code == 200, versions_resp.text
        version_numbers = [item["version"] for item in versions_resp.json()["items"]]
        assert version_numbers == [2, 1]

        lineage_resp = client.get(f"{FRONTEND_URL}/api/v1/entities/Sku/{sku_id}/lineage")
        assert lineage_resp.status_code == 200, lineage_resp.text
        lineage_json = lineage_resp.json()
        assert len(lineage_json["nodes"]) >= 3
        assert len(lineage_json["edges"]) >= 2

        results["6_catalogBundleAndLineage"] = {
            "categoryId": category_id,
            "brandId": brand_id,
            "skuId": sku_id,
            "costAmountMinor": cost_json["unitCost"]["amountMinor"],
            "listingId": listing_resp.json()["id"],
            "mappingId": mapping_id,
            "bundleId": bundle_id,
            "bundleActiveAfterDeactivate": bundle_items[0]["active"],
            "skuVersions": version_numbers,
        }

        # 5. P0 治理、审批预检与审计 #11/#12/#14
        profile_resp = client.get(f"{FRONTEND_URL}/api/v1/account/profile")
        assert profile_resp.status_code == 200, profile_resp.text
        assert profile_resp.json()["items"][0]["username"] == "owner_manager"

        token_create_resp = client.post(
            f"{FRONTEND_URL}/api/v1/account/tokens",
            json={"name": "verify-api-token"},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert token_create_resp.status_code == 200, token_create_resp.text
        token_id = token_create_resp.json()["id"]
        assert token_create_resp.json()["status"] == "created"

        token_revoke_resp = client.post(
            f"{FRONTEND_URL}/api/v1/account/tokens/{token_id}/revoke",
            json={},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert token_revoke_resp.status_code == 200, token_revoke_resp.text
        assert token_revoke_resp.json()["status"] == "revoked"

        resolve_resp = client.get(
            f"{FRONTEND_URL}/api/v1/workflow/rules/resolve",
            params={"approvalType": "default"},
        )
        assert resolve_resp.status_code == 200, resolve_resp.text
        resolve_json = resolve_resp.json()
        assert resolve_json["mode"] == "approver"
        assert seed["financeManagerId"] in resolve_json["approvers"]

        roles_resp = client.get(f"{FRONTEND_URL}/api/v1/admin/roles")
        assert roles_resp.status_code == 200, roles_resp.text
        assert len(roles_resp.json()["items"]) > 0

        matrix_resp = client.get(f"{FRONTEND_URL}/api/v1/admin/permission-matrix")
        assert matrix_resp.status_code == 200, matrix_resp.text
        assert len(matrix_resp.json()["items"]) > 0

        audit_logs_resp = client.get(f"{FRONTEND_URL}/api/v1/audit/logs")
        assert audit_logs_resp.status_code == 200, audit_logs_resp.text
        assert audit_logs_resp.json()["total"] > 0

        sec_events_resp = client.get(f"{FRONTEND_URL}/api/v1/audit/security-events")
        assert sec_events_resp.status_code == 200, sec_events_resp.text
        assert sec_events_resp.json()["total"] > 0

        audit_verify_resp = client.post(
            f"{FRONTEND_URL}/api/v1/audit/verify",
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert audit_verify_resp.status_code == 200, audit_verify_resp.text
        assert audit_verify_resp.json()["ok"] is True

        results["5_p0GovernanceAndAudit"] = {
            "profileUsername": profile_resp.json()["items"][0]["username"],
            "tokenId": token_id,
            "resolveMode": resolve_json["mode"],
            "rolesCount": len(roles_resp.json()["items"]),
            "auditLogsTotal": audit_logs_resp.json()["total"],
            "securityEventsTotal": sec_events_resp.json()["total"],
            "auditVerifyOk": audit_verify_resp.json()["ok"],
        }

        # 4. 权限与数据范围拦截
        # 4a. external_viewer 发起写动作返回 404，读取利润时敏感成本字段已裁剪且返回 200
        _, viewer_csrf = _login(client, "viewer", ROLE_TEST_PASS)
        viewer_write = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/categories",
            json={"name": "越权类目"},
            headers=_headers(viewer_csrf, str(uuid4())),
        )
        assert viewer_write.status_code == 404, viewer_write.text

        viewer_profit = client.get(f"{FRONTEND_URL}/api/v1/finance/profit")
        assert viewer_profit.status_code == 200, viewer_profit.text
        viewer_profit_items = viewer_profit.json()["items"]
        assert len(viewer_profit_items) >= 1
        assert "cogs" not in viewer_profit_items[0]
        assert "freight" not in viewer_profit_items[0]

        # 4b. store_op_empty（无店铺授权）读列表返回 200 空集合，写动作返回 403 DATA_SCOPE_DENIED
        _, empty_csrf = _login(client, "store_op_empty", ROLE_TEST_PASS)
        empty_sku_list = client.get(f"{FRONTEND_URL}/api/v1/catalog/skus")
        assert empty_sku_list.status_code == 200, empty_sku_list.text
        assert empty_sku_list.json()["items"] == []
        assert empty_sku_list.json()["total"] == 0

        empty_sku_write = client.post(
            f"{FRONTEND_URL}/api/v1/catalog/skus",
            json={
                "internalSku": "SKU-EMPTY-DENY",
                "platformSku": "AMZ-EMPTY-DENY",
                "title": "无店越权",
                "storeId": store_a_id,
                "active": True,
            },
            headers=_headers(empty_csrf, str(uuid4())),
        )
        assert empty_sku_write.status_code == 403, empty_sku_write.text
        assert empty_sku_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 4c. store_op_bound（绑定 store_a，无 sku.cost:read）可见 store_a SKU 且成本字段被裁剪
        _login(client, "store_op_bound", ROLE_TEST_PASS)
        bound_sku_list = client.get(f"{FRONTEND_URL}/api/v1/catalog/skus")
        assert bound_sku_list.status_code == 200, bound_sku_list.text
        bound_sku_names = {item["internalSku"] for item in bound_sku_list.json()["items"]}
        assert profit_sku in bound_sku_names
        assert "SKU-RF4-B" not in bound_sku_names
        for item in bound_sku_list.json()["items"]:
            assert "unitCost" not in item
            assert "freightPerUnit" not in item

        bound_profit = client.get(f"{FRONTEND_URL}/api/v1/finance/profit")
        assert bound_profit.status_code == 200, bound_profit.text
        assert len(bound_profit.json()["items"]) >= 1
        assert "cogs" not in bound_profit.json()["items"][0]
        assert "freight" not in bound_profit.json()["items"][0]

        results["4_permissionAndDataScope"] = {
            "viewerWriteStatus": viewer_write.status_code,
            "storeOpEmptyReadTotal": empty_sku_list.json()["total"],
            "storeOpEmptyWriteCode": empty_sku_write.json()["code"],
            "storeOpBoundVisibleSkus": sorted(bound_sku_names),
            "costFieldsStripped": True,
        }

        # 7. P1 财务快赢与审批决定闭环
        _, owner_csrf = _login(client, "owner_manager", NEW_OWNER_PASS)
        with SAMPLE_SETTLEMENT.open("rb") as fh:
            import_resp = client.post(
                f"{FRONTEND_URL}/api/v1/finance/imports",
                files={"file": (SAMPLE_SETTLEMENT.name, fh, "text/tab-separated-values")},
                headers=_headers(owner_csrf, str(uuid4())),
            )
        assert import_resp.status_code == 201, import_resp.text
        import_json = import_resp.json()
        assert import_json["status"] == "done"

        settlements_resp = client.get(f"{FRONTEND_URL}/api/v1/finance/settlements")
        assert settlements_resp.status_code == 200, settlements_resp.text
        settlements_items = settlements_resp.json()["items"]
        assert len(settlements_items) >= 1
        settlement_id = settlements_items[0]["id"]

        settlement_detail_resp = client.get(
            f"{FRONTEND_URL}/api/v1/finance/settlements/{settlement_id}"
        )
        assert settlement_detail_resp.status_code == 200, settlement_detail_resp.text
        settlement_detail = settlement_detail_resp.json()
        assert len(settlement_detail["lines"]) > 0
        first_line_id = settlement_detail["lines"][0]["id"]

        row_resp = client.get(f"{FRONTEND_URL}/api/v1/finance/rows/settlement_line/{first_line_id}")
        assert row_resp.status_code == 200, row_resp.text
        assert row_resp.json()["table"] == "settlement_line"
        assert row_resp.json()["sourceFile"] == SAMPLE_SETTLEMENT.name

        recon_resp = client.post(
            f"{FRONTEND_URL}/api/v1/finance/recon-runs",
            json={"storeId": store_a_id, "period": "2026-10"},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert recon_resp.status_code == 200, recon_resp.text
        assert recon_resp.json()["status"] == "done"

        issues_resp = client.get(f"{FRONTEND_URL}/api/v1/finance/issues")
        assert issues_resp.status_code == 200, issues_resp.text
        issues_items = issues_resp.json()["items"]
        assert len(issues_items) >= 1
        first_issue = issues_items[0]

        resolve_issue_resp = client.post(
            f"{FRONTEND_URL}/api/v1/finance/issues/{first_issue['id']}/resolve",
            json={
                "resolution": "explained",
                "reason": "验收阶段核对确认属于合成对账样本差异",
                "expectedVersion": first_issue["version"],
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert resolve_issue_resp.status_code == 200, resolve_issue_resp.text
        assert resolve_issue_resp.json()["status"] == "explained"

        profit_resp = client.get(f"{FRONTEND_URL}/api/v1/finance/profit")
        assert profit_resp.status_code == 200, profit_resp.text
        profit_items = profit_resp.json()["items"]
        assert len(profit_items) >= 1
        target_profit = next(item for item in profit_items if item["internalSku"] == profit_sku)
        assert isinstance(target_profit["revenue"]["amountMinor"], int)
        assert target_profit["revenue"]["amountMinor"] == 123456
        assert target_profit["cogs"]["amountMinor"] == 12500
        assert target_profit["profit"]["amountMinor"] == 75956

        fx_resp = client.post(
            f"{FRONTEND_URL}/api/v1/finance/fx-rates",
            json={
                "period": "2026-10",
                "fromCcy": "USD",
                "toCcy": "CNY",
                "rate": "7.2000",
                "source": "verify",
            },
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert fx_resp.status_code == 200, fx_resp.text
        assert fx_resp.json()["state"] == "pending"

        feemap_resp = client.post(
            f"{FRONTEND_URL}/api/v1/finance/fee-map/{fee_rule_id}/confirm",
            json={"expectedVersion": 1, "comment": "双跑确认费用映射"},
            headers=_headers(owner_csrf, str(uuid4())),
        )
        assert feemap_resp.status_code == 200, feemap_resp.text
        assert feemap_resp.json()["state"] == "pending"
        feemap_approval_id = feemap_resp.json()["approvalId"]

        # 财务主管登录审批
        _, fin_csrf = _login(client, "finance_manager", ROLE_TEST_PASS)
        approvals_list = client.get(f"{FRONTEND_URL}/api/v1/approvals")
        assert approvals_list.status_code == 200, approvals_list.text
        pending_ids = {
            item["id"] for item in approvals_list.json()["items"] if item["status"] == "pending"
        }
        assert feemap_approval_id in pending_ids

        decide_resp = client.post(
            f"{FRONTEND_URL}/api/v1/approvals/{feemap_approval_id}/decide",
            json={"decision": "approve", "comment": "财务主管审批通过"},
            headers=_headers(fin_csrf, str(uuid4())),
        )
        assert decide_resp.status_code == 200, decide_resp.text
        assert decide_resp.json()["status"] == "approved"

        results["7_financeAndApprovalLoop"] = {
            "importBatchId": import_json["batchId"],
            "settlementId": settlement_id,
            "reconRunId": recon_resp.json()["id"],
            "resolvedIssueId": first_issue["id"],
            "profitRevenueMinor": target_profit["revenue"]["amountMinor"],
            "fxApprovalState": fx_resp.json()["state"],
            "feeMapApprovalId": feemap_approval_id,
            "decidedStatus": decide_resp.json()["status"],
        }

        # 8. RF-5 登出即刻失效
        original_session_cookie = str(client.cookies["crosserp_session"])
        logout_resp = client.post(
            f"{FRONTEND_URL}/api/v1/auth/logout",
            headers=_headers(fin_csrf, str(uuid4())),
        )
        assert logout_resp.status_code == 200, logout_resp.text
        assert logout_resp.json()["status"] == "logged_out"

        stale_me = client.get(
            f"{FRONTEND_URL}/api/v1/auth/me",
            cookies={"crosserp_session": original_session_cookie},
        )
        assert stale_me.status_code == 401, stale_me.text
        assert stale_me.json()["code"] == "AUTH_REQUIRED"
        results["8_rf5LogoutInvalidation"] = {
            "logoutStatus": logout_resp.json()["status"],
            "staleMeStatus": stale_me.status_code,
            "staleMeCode": stale_me.json()["code"],
        }

    return results


def run_stage_b(verify_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    """阶段 B：18101 隔离后端 + 18102 Vite Preview 代理 real 模式全链路验证。"""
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
    backend_env["CROSSERP_DATABASE_URL"] = db_url
    backend_env["CROSSERP_MIGRATE_DATABASE_URL"] = db_url
    backend_env["CROSSERP_FILES_DIR"] = str(files_dir)

    fe_real_env = _clean_vite_env(base_env)
    fe_real_env["VITE_API_MODE"] = "real"
    fe_real_env["VITE_API_REAL_MODULES"] = REAL_MODULES
    fe_real_env["VITE_API_PROXY_TARGET"] = BACKEND_URL

    _run_cmd(
        ["node", "node_modules/vite/bin/vite.js", "build"],
        cwd=FRONTEND_DIR,
        env=fe_real_env,
        step="Stage B - vite build (real)",
    )
    bundle_files = _verify_real_dist_bundle()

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
                    "uv",
                    "run",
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

            e2e = _run_e2e_checks(seed)
            return {
                "dbUrl": db_url,
                "realBundleAssetCount": len(bundle_files),
                "e2e": e2e,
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

    print("=== Stage 2 (FE-P0P1) mock / real 双跑验收通过 ===")
    print(f"[Stage A - mock] {stage_a_summary}")
    print(f"[Stage B - real] db={stage_b_summary['dbUrl']}")
    print(f"[Stage B - real] bundleAssets={stage_b_summary['realBundleAssetCount']}")
    for key, value in stage_b_summary["e2e"].items():
        print(f"  - {key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
