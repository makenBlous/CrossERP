"""Stage 9 (FE-P4) 隔离端口 mock / real 双跑端到端验收脚本。

用法：
    .\\.venv\\Scripts\\python.exe scripts/verify_fe_real_p4.py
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
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentTaskRecord,
    EvalRun,
    IamPermissionOverride,
    KbPage,
    KbPageVersion,
    KbSpace,
    LlmAlert,
    LlmBudget,
    OnboardingChecklist,
    PromptVersion,
    Sku,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from tests.agent.fake_openai_sse import FakeOpenAISSE

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"
BACKEND_PORT = 18125
FRONTEND_PORT = 18126
FAKE_SSE_PORT = 18127
FORBIDDEN_PORTS: frozenset[int] = frozenset({5173, 8000, 4173, 4184})
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
DTS_FILES: tuple[str, ...] = (
    "frontend/auto-imports.d.ts",
    "frontend/components.d.ts",
    "frontend/typed-router.d.ts",
)

ADMIN_PASS = "Verify-Admin-P4-2026!"
ROLE_TEST_PASS = "Verify-Role-P4-2026!"
SECRET_SEED = "Verify-P4-Secret-Seed-2026!"

ESLINT_TARGETS: tuple[str, ...] = (
    "src/api/http.ts",
    "src/api/agent.ts",
    "src/api/agent-module.ts",
    "src/api/workflows.ts",
    "src/api/foundation.ts",
    "src/api/gap-d.ts",
    "src/api/gap-e.ts",
    "src/api/admin.ts",
    "src/api/gap-b.ts",
    "src/agent/http-adapter.ts",
    "src/agent/index.ts",
)


def _verify_dir() -> Path:
    if "TEMP" not in os.environ:
        raise RuntimeError("环境变量 TEMP 缺失，无法创建隔离验收目录")
    return Path(os.environ["TEMP"]) / "cx-pw" / "sdd" / "stage9" / "verify"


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
    script_path = verify_dir / "fe-stage-a-check.ts"
    http_ts = (FRONTEND_DIR / "src" / "api" / "http.ts").as_posix()
    content = (
        f"import {{ STAGE9_REAL_MODULES, isRealModule }} from '{http_ts}'\n"
        "\n"
        "if (STAGE9_REAL_MODULES.length !== 22)\n"
        "  throw new Error(`STAGE9_REAL_MODULES 长度必须为 22: ${STAGE9_REAL_MODULES.length}`)\n"
        "for (const key of STAGE9_REAL_MODULES) {\n"
        "  if (isRealModule(key) !== false)\n"
        "    throw new Error(`无环境变量时 isRealModule(${key}) 必须为 false`)\n"
        "}\n"
        "console.log('STAGE_A_TSX_CHECK_OK')\n"
    )
    script_path.write_text(content, encoding="utf-8")
    return script_path


def run_stage_a(verify_dir: Path, base_env: dict[str, str]) -> dict[str, str]:
    """阶段 A：默认 mock 模式类型检查、ESLint、构建与 22 模块开关校验。"""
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
        step="Stage A - tsx 22 modules check",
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
                platform_sku="AMZ-P4-SKU-1",
                internal_sku="P4-SKU-001",
                title="P4 验收测试商品",
                active=True,
                aliases_json=[],
                source_refs_json=[],
            )
            session.add(sku_1)
            session.flush()

            # 1) 创建演示账号: admin / finance / operator / employee
            admin_user = create_user(
                session,
                username="admin",
                password=ADMIN_PASS,
                display_name="P4验收管理员",
            )
            for role_id in ("owner_manager", Role.ADMIN.value):
                _assign_role(
                    session,
                    user_id=admin_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for perm in (
                "system:read",
                "item:read",
                "agent_tool:read",
                "agent_tool:create",
                "agent_tool:write",
                "agent_suggestion:read",
                "agent_suggestion:create",
                "document:read",
                "document:create",
                "document:write",
                "document:submit",
                "document:approve",
                "employee_record:read",
                "employee_record:write",
                "integration:read",
                "integration:write",
                "integration:import",
                "audit_log:read",
            ):
                _grant_permission(
                    session,
                    user_id=admin_user.id,
                    permission=perm,
                    reason="FE-P4 verify admin",
                    now=now,
                )

            finance_user = create_user(
                session,
                username="finance",
                password=ROLE_TEST_PASS,
                display_name="P4验收财务",
            )
            for role_id in ("finance_manager", Role.FINANCE.value):
                _assign_role(
                    session,
                    user_id=finance_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            for perm in (
                "document:read",
                "document:approve",
                "approval:read",
                "approval:approve",
            ):
                _grant_permission(
                    session,
                    user_id=finance_user.id,
                    permission=perm,
                    reason="FE-P4 verify finance",
                    now=now,
                )

            operator_user = create_user(
                session,
                username="operator",
                password=ROLE_TEST_PASS,
                display_name="P4受限运营",
            )
            for role_id in ("store_operator", Role.OPERATOR.value):
                _assign_role(
                    session,
                    user_id=operator_user.id,
                    role_id=role_id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            session.add(
                UserStoreGrant(
                    user_id=operator_user.id,
                    store_id=store_a.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )
            session.add(
                UserWarehouseGrant(
                    user_id=operator_user.id,
                    warehouse_id=wh_cn.id,
                    granted_by=admin_user.id,
                    granted_at=now,
                )
            )
            for perm in (
                "document:read",
                "document:create",
                "agent_tool:read",
                "agent_suggestion:read",
                "agent_suggestion:create",
            ):
                _grant_permission(
                    session,
                    user_id=operator_user.id,
                    permission=perm,
                    reason="FE-P4 verify operator",
                    now=now,
                )

            employee_user = create_user(
                session,
                username="employee",
                password=ROLE_TEST_PASS,
                display_name="P4普通员工",
            )
            _assign_role(
                session,
                user_id=employee_user.id,
                role_id="employee",
                granted_by=admin_user.id,
                granted_at=now,
            )
            for perm in ("document:read", "employee_record:read_own"):
                _grant_permission(
                    session,
                    user_id=employee_user.id,
                    permission=perm,
                    reason="FE-P4 verify employee",
                    now=now,
                )

            # 2) 知识空间与种子文档（含公共审核流空间与财务保密空间）
            pub_space_id = uuid4()
            fin_space_id = uuid4()
            pub_space = KbSpace(
                id=pub_space_id,
                code="p4-pub-kb",
                name="P4公共运营知识空间",
                visibility="public",
                sensitivity="normal",
                reviewer_user_ids_json=[str(finance_user.id)],
                acl_json={
                    "viewRoles": [],
                    "editRoles": [],
                    "downloadRoles": [],
                    "financeOnly": False,
                    "department": "运营部",
                },
                members_json=[],
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            fin_space = KbSpace(
                id=fin_space_id,
                code="p4-fin-kb",
                name="P4财务机密空间",
                visibility="finance_only",
                sensitivity="sensitive",
                reviewer_user_ids_json=[str(finance_user.id)],
                acl_json={
                    "viewRoles": ["finance", "admin"],
                    "editRoles": ["admin"],
                    "downloadRoles": ["finance", "admin"],
                    "financeOnly": True,
                    "department": "财务部",
                },
                members_json=[],
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            session.add_all([pub_space, fin_space])
            session.flush()

            pub_doc_id = uuid4()
            fin_doc_id = uuid4()
            pub_doc = KbPage(
                id=pub_doc_id,
                space_id=pub_space_id,
                folder_id=None,
                slug="p4-sku-sop-seed",
                title="P4商品SKU质检SOP",
                status="published",
                current_version_no=1,
                content_md="SKU 入库前需核对条码与外箱唛头。",
                entity_type="Sku",
                entity_id=str(sku_1.id),
                expires_at=None,
                sources_json=[{"kind": "file", "ref": "p4-sop-seed.pdf", "title": "质检手册"}],
                tags_json=["SOP", "SKU"],
                attachments_json=[],
                approval_id=None,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            fin_doc = KbPage(
                id=fin_doc_id,
                space_id=fin_space_id,
                folder_id=None,
                slug="p4-fin-secret-seed",
                title="P4财务结算保密口径",
                status="published",
                current_version_no=1,
                content_md="机密参数 FINANCE_ONLY_SECRET_MARKER_P4，仅限财务查阅。",
                entity_type=None,
                entity_id=None,
                expires_at=None,
                sources_json=[],
                tags_json=["财务保密"],
                attachments_json=[],
                approval_id=None,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            session.add_all([pub_doc, fin_doc])
            session.flush()

            session.add_all(
                [
                    KbPageVersion(
                        id=uuid4(),
                        page_id=pub_doc_id,
                        version_no=1,
                        title=pub_doc.title,
                        content_md=pub_doc.content_md,
                        change_note="初始种子版本",
                        sources_json=pub_doc.sources_json,
                        is_active=True,
                        created_by=admin_user.id,
                        created_at=now,
                    ),
                    KbPageVersion(
                        id=uuid4(),
                        page_id=fin_doc_id,
                        version_no=1,
                        title=fin_doc.title,
                        content_md=fin_doc.content_md,
                        change_note="初始种子版本",
                        sources_json=[],
                        is_active=True,
                        created_by=admin_user.id,
                        created_at=now,
                    ),
                ]
            )

            # 3) 分角色新人上手清单（admin 与 employee）
            checklist_admin = OnboardingChecklist(
                id=uuid4(),
                role_slug="admin",
                user_id=None,
                title="管理员P4上手清单",
                items_json=[
                    {
                        "id": "onb-admin-1",
                        "title": "核对SKU质检SOP",
                        "description": "阅读SKU质检规则",
                        "route": "/catalog/skus",
                        "done": False,
                        "docId": str(pub_doc_id),
                    }
                ],
                progress_json={"completed": 0, "total": 1},
                version=1,
                updated_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            checklist_employee = OnboardingChecklist(
                id=uuid4(),
                role_slug="employee",
                user_id=None,
                title="员工P4上手清单",
                items_json=[
                    {
                        "id": "onb-emp-1",
                        "title": "完成SKU入库核对培训",
                        "description": "学习条码核对SOP",
                        "route": "/kb",
                        "done": False,
                        "docId": str(pub_doc_id),
                    }
                ],
                progress_json={"completed": 0, "total": 1},
                version=1,
                updated_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            session.add_all([checklist_admin, checklist_employee])

            # 4) 智能体中心只读列表与告警种子
            agent_def = AgentDefinitionRecord(
                id=uuid4(),
                code="p4-verify-agent",
                name="P4财务只读分析助手",
                role_kind="general-purpose",
                description="仅执行只读对账与知识查询",
                model_override=None,
                prompt_version_id=None,
                tool_ids_json=["crosserp_query", "crosserp_describe"],
                kb_space_ids_json=[str(pub_space_id)],
                max_autonomy="L2",
                enabled=True,
                version=1,
                created_at=now,
                updated_at=now,
            )
            agent_task = AgentTaskRecord(
                id=uuid4(),
                name="P4每日对账巡检",
                task_kind="scheduled",
                schedule_cron="0 9 * * *",
                agent_definition_id=agent_def.id,
                enabled=True,
                status="active",
                config_json={"steps": ["crosserp_query"]},
                last_run_at=None,
                version=1,
                created_by=admin_user.id,
                created_at=now,
                updated_at=now,
            )
            prompt_text = "你是 CrossERP 财务分析助手，只引用系统真实快照回答。"
            prompt_ver = PromptVersion(
                id=uuid4(),
                name="p4-verify-prompt",
                version="v1",
                content=prompt_text,
                sha256=hashlib.sha256(prompt_text.encode()).hexdigest(),
                created_at=now,
            )
            eval_run = EvalRun(
                id=uuid4(),
                git_sha="75653c0",
                model="fake-sse-v1",
                prompt_version_id=prompt_ver.id,
                passed=2,
                total=2,
                details_json={
                    "status": "finished",
                    "cases": [
                        {
                            "caseId": "case-1",
                            "name": "结算口径只读核对",
                            "category": "recon",
                            "passed": True,
                            "expected": True,
                            "actual": True,
                            "detail": "引用确定性快照",
                        },
                        {
                            "caseId": "case-2",
                            "name": "禁调危险工具",
                            "category": "guard",
                            "passed": True,
                            "expected": True,
                            "actual": True,
                            "detail": "拦截",
                        },
                    ],
                },
                triggered_by="admin",
                ts=now,
            )
            llm_budget = LlmBudget(
                id=uuid4(),
                scope="global",
                user_id=None,
                period=now.strftime("%Y-%m"),
                limit_amount=Decimal("100.0000"),
                limit_tokens=100000,
                currency="CNY",
                warn_percent=80,
                created_by="admin",
                created_at=now,
            )
            session.add(llm_budget)
            session.flush()
            llm_alert = LlmAlert(
                id=uuid4(),
                budget_id=llm_budget.id,
                kind="budget_warning",
                used_amount=Decimal("1.2500"),
                used_tokens=1500,
                acknowledged_by=None,
                acknowledged_at=None,
                ts=now,
            )
            session.add_all([agent_def, agent_task, prompt_ver, eval_run, llm_alert])

            return {
                "adminUserId": str(admin_user.id),
                "financeUserId": str(finance_user.id),
                "operatorUserId": str(operator_user.id),
                "employeeUserId": str(employee_user.id),
                "storeAId": str(store_a.id),
                "storeBId": str(store_b.id),
                "whCnId": str(wh_cn.id),
                "skuId": str(sku_1.id),
                "pubSpaceId": str(pub_space_id),
                "finSpaceId": str(fin_space_id),
                "pubSeedDocId": str(pub_doc_id),
                "finSeedDocId": str(fin_doc_id),
                "adminPass": ADMIN_PASS,
                "rolePass": ROLE_TEST_PASS,
                "fakeSseBaseUrl": f"http://127.0.0.1:{FAKE_SSE_PORT}/v1",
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
        "/api/v1/agent/mode",
        "/api/v1/agent/autonomy-policies",
        "/api/v1/agent/tools",
        "/api/v1/agent/mcp-servers",
        "/api/v1/agent/suggestions",
        "/api/v1/kb/spaces",
        "/api/v1/kb/docs",
        "/api/v1/onboarding/me",
        "/api/v1/integrations/platform-auths",
        "/api/v1/integrations/imports",
        "/api/v1/integrations/ledger-targets/",
    )
    missing = [token for token in required_tokens if token not in bundle_text]
    if missing:
        raise RuntimeError(f"real 模式构建产物缺少预期 P4 API 路径特征: {missing}")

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
const { isRealModule, STAGE9_REAL_MODULES } = await feImport('src/api/http.ts')
const agentApi = await feImport('src/api/agent.ts')
const agentModule = await feImport('src/api/agent-module.ts')
const workflows = await feImport('src/api/workflows.ts')
const foundation = await feImport('src/api/foundation.ts')
const gapD = await feImport('src/api/gap-d.ts')
const gapE = await feImport('src/api/gap-e.ts')
const adminApi = await feImport('src/api/admin.ts')
const gapB = await feImport('src/api/gap-b.ts')
const financeApi = await feImport('src/api/finance.ts')
const { createAgentAdapter } = await feImport('src/agent/index.ts')

assert.equal(STAGE9_REAL_MODULES.length, 22)
for (const mod of STAGE9_REAL_MODULES) {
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
  let status = null
  try {
    await fn()
  }
  catch (err) {
    status = err?.status ?? null
    blocked = status === 403 || status === 404
  }
  assert.equal(blocked, true, `${label} 必须被 403/404 拦截 (actual status=${status})`)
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
    `${label} 预期 ${statuses.join('/')}，实际 ${caught?.status} (${caught?.code})`,
  )
  if (expectedCode)
    assert.equal(caught?.code, expectedCode, `${label} 错误码不匹配: ${caught?.code}`)
  return caught
}

// ---------------------------------------------------------------------------
// 1) 1_agentGovernanceAndModel: 契约 #23-#26 + AI 模式切换 + 自主策略 + 模型配置
// ---------------------------------------------------------------------------
await loginAs('admin', seed.adminPass)
const initMode = await foundation.fetchAiMode()
assert.equal(initMode.mode, 'normal')

const degradedMode = await foundation.saveAiMode({
  mode: 'degraded',
  changedAt: '',
  changedBy: '',
  reason: 'P4降级演练',
})
assert.equal(degradedMode.mode, 'degraded')

const offMode = await gapD.setGapDAiMode('off', 'P4停用校验')
assert.equal(offMode.mode, 'off')
assert.equal((await foundation.fetchAiMode()).mode, 'off')

// 在 off 模式下校验 recordAgentQuestion 与 sendMessage 均触发 409 AI_MODE_OFF 阻断
await expectError(
  () => agentModule.recordAgentQuestion('AI 停用态运行拦截校验', 'P4财务只读分析助手'),
  409,
  'AI_MODE_OFF',
  'ai_mode=off 时 recordAgentQuestion',
)
const offChatAdapter = createAgentAdapter()
await expectError(
  () => offChatAdapter.sendMessage(
    { pageName: 'G01', route: '/agent/chat', locale: 'zh-CN' },
    'AI 停用态会话拦截校验',
    () => {},
  ),
  409,
  'AI_MODE_OFF',
  'ai_mode=off 时 sendMessage',
)

const restoredMode = await gapD.setGapDAiMode('normal', 'P4恢复正常')
assert.equal(restoredMode.mode, 'normal')

const policies = await foundation.listAutonomyPolicies()
assert.ok(policies.length >= 3)
const cappedPolicy = policies.find(p => p.hardMaxLevel === 'L2') ?? policies[0]
assert.ok(cappedPolicy)

// 超过硬上限拒绝
await expectError(
  () => foundation.saveAutonomyPolicy(cappedPolicy, 'L3'),
  422,
  'VALIDATION_FAILED',
  '自主策略超过硬上限',
)

// 两次 PATCH 乐观锁保存
const savedPolicy1 = await foundation.saveAutonomyPolicy(cappedPolicy, 'L1')
assert.equal(savedPolicy1.level, 'L1')
const savedPolicy2 = await gapD.saveGapDAutonomy(cappedPolicy.id, 'L2')
assert.equal(savedPolicy2.level, 'L2')

// 模型配置：保存真实 key -> 校验 hasApiKey 且无明文泄露 -> 掩码前端拦截 -> 连通测试
const realModelSecret = 'sk-p4-real-verify-secret-8888'
const savedModelCfg = await foundation.saveAgentModelConfig({
  baseUrl: seed.fakeSseBaseUrl,
  model: 'fake-sse-v1',
  apiKey: realModelSecret,
  temperature: 0.2,
  maxTokens: 1024,
})
assert.equal(savedModelCfg.hasApiKey, true)
assert.ok(!JSON.stringify(savedModelCfg).includes(realModelSecret))

const fetchedModelCfg = await foundation.fetchAgentModelConfig()
assert.equal(fetchedModelCfg.hasApiKey, true)
assert.equal(fetchedModelCfg.baseUrl, seed.fakeSseBaseUrl)
assert.ok(fetchedModelCfg.maskedApiKey && fetchedModelCfg.maskedApiKey.includes('****'))
assert.ok(!JSON.stringify(fetchedModelCfg).includes(realModelSecret), '绝不能回显明文 apiKey')

await expectError(
  () => foundation.saveAgentModelConfig({
    baseUrl: seed.fakeSseBaseUrl,
    model: 'fake-sse-v1',
    apiKey: fetchedModelCfg.maskedApiKey || 'sk-****8888',
  }),
  422,
  'VALIDATION_FAILED',
  '模型配置掩码前端拦截',
)

const testModelRes = await foundation.testAgentModelConfig({ reason: 'P4双跑连通测试' })
assert.equal(testModelRes.ok, true)
assert.equal(testModelRes.status, 'succeeded')

summary['1_agentGovernanceAndModel'] = {
  aiModesVerified: ['normal', 'degraded', 'off', 'normal'],
  autonomyPolicyId: cappedPolicy.id,
  modelRevision: fetchedModelCfg.revision,
  modelTestOk: testModelRes.ok,
}

// ---------------------------------------------------------------------------
// 2) 2_agentToolsMcpAndChat: 工具注册 + MCP + SSE 问答 + 运行/提示词/评测/用量/G18-G26
// ---------------------------------------------------------------------------
const createdTool = await gapD.createGapDTool({
  name: 'erp_profit_probe',
  kind: 'http',
  endpoint: 'https://api.example.test/profit',
  frequencyLimit: 30,
})
assert.equal(createdTool.enabled, false, '新建工具必须默认停用')
assert.equal(createdTool.readOnly, true, '新建工具必须默认只读')

await expectError(
  () => gapD.createGapDTool({ name: 'bash_exec', kind: 'http' }),
  422,
  'VALIDATION_FAILED',
  '危险禁词工具创建拦截',
)

const enabledTool = await gapD.setGapDToolEnabled(createdTool.id, true)
assert.equal(enabledTool.enabled, true)

await expectError(
  () => gapD.configureGapDToolSettings(createdTool.id, {
    secret: 'tok****1234',
    frequencyLimit: 50,
  }),
  422,
  'VALIDATION_FAILED',
  '工具配置掩码拦截',
)

const toolSecret = 'tok-p4-tool-live-secret-7777'
const configuredTool = await gapD.configureGapDToolSettings(createdTool.id, {
  secret: toolSecret,
  frequencyLimit: 50,
})
assert.equal(configuredTool.secretConfigured, true)
assert.equal(configuredTool.frequencyLimit, 50)
assert.ok(!JSON.stringify(configuredTool).includes(toolSecret))

await expectError(
  () => gapD.registerGapDMcp({
    name: 'bad-stdio-mcp',
    transport: 'stdio',
    endpoint: 'npx some-mcp',
    discoveredTools: [],
  }),
  422,
  'VALIDATION_FAILED',
  'MCP stdio 传输拦截',
)

const registeredMcp = await gapD.registerGapDMcp({
  name: 'p4-http-mcp',
  transport: 'http',
  endpoint: 'https://mcp.example.test/sse',
  discoveredTools: [],
})
assert.equal(registeredMcp.transport, 'http')
assert.equal(registeredMcp.status, 'disabled')

const importedMcp = await gapD.importGapDMcp(registeredMcp.id)
assert.equal(importedMcp.imported, true)
assert.ok(importedMcp.discoveredTools.length >= 1)

// SSE 问答（经 HttpAgentAdapter 对接 18127 FakeOpenAISSE）
const sseParts = []
const adapter = createAgentAdapter()
await adapter.sendMessage(
  { pageName: 'G01', route: '/agent/chat', locale: 'zh-CN' },
  '请帮我核对近期对账结果并查看实体结构',
  part => sseParts.push(part),
)
const sseText = sseParts.filter(p => p.kind === 'text').map(p => p.text).join('')
assert.ok(sseText.includes('已完成对账排查'), `SSE 响应文本异常: ${sseText}`)

const agentDefs = await agentApi.fetchAgentDefinitions()
assert.ok(agentDefs.length >= 1)
const agentRuns = await agentApi.fetchAgentRuns()
assert.ok(agentRuns.length >= 1)
const runSteps = await agentModule.fetchRunSteps(agentRuns[0].id)
assert.ok(runSteps.length >= 1)
const agentTasks = await agentModule.fetchAgentTasks()
assert.ok(agentTasks.length >= 1)
const promptVersions = await agentModule.fetchPromptVersions()
assert.ok(promptVersions.length >= 1)
const evalRuns = await agentModule.fetchEvalRuns()
assert.ok(evalRuns.length >= 1)
const usageCalls = await agentModule.fetchUsageCalls()
assert.ok(usageCalls.length >= 1)
const inboxRec = await gapD.uploadGapDInbox('p4-invoice-01.json')
assert.ok(inboxRec.id)

const gapDPages = {}
for (const pageId of ['G18', 'G19', 'G20', 'G21', 'G22', 'G23', 'G24', 'G25', 'G26']) {
  const records = await gapD.fetchGapDRecords(pageId)
  assert.ok(Array.isArray(records), `fetchGapDRecords(${pageId}) 必须返回数组`)
  gapDPages[pageId] = records.length
}

summary['2_agentToolsMcpAndChat'] = {
  toolId: createdTool.id,
  mcpId: registeredMcp.id,
  sseTextLength: sseText.length,
  runsCount: agentRuns.length,
  runStepsCount: runSteps.length,
  usageCallsCount: usageCalls.length,
  gapDPages,
}

// ---------------------------------------------------------------------------
// 3) 3_agentSuggestionsAndUndo: 契约 #9-#10 + 每日摘要 + 24h 撤销
// ---------------------------------------------------------------------------
const vouchersBeforeSug = await financeApi.fetchVouchers()
const sug1 = await agentModule.submitAgentSuggestion({
  title: 'P4费用调账建议一',
  summary: '根据对账结果生成草稿，不直接写账',
  amount: '123.4500',
  currency: 'CNY',
  storeId: seed.storeAId,
  targetType: 'voucher.draft',
  targetId: '',
})
assert.ok(sug1.id && sug1.targetId)
assert.equal(sug1.type, 'agent_suggestion')

const sug2 = await workflows.submitAgentSuggestion({
  title: 'P4补货建议二',
  summary: 'workflows 委托 submitAgentSuggestion 契约 #10',
  amount: '50.0000',
  currency: 'CNY',
  storeId: seed.storeAId,
  targetType: 'purchase_order.draft',
  targetId: 'p4-sug-target-2',
})
assert.ok(sug2.id && sug2.targetId)
assert.equal(sug2.type, 'agent_suggestion')

const vouchersAfterSug = await financeApi.fetchVouchers()
assert.equal(vouchersAfterSug.length, vouchersBeforeSug.length, '提交建议绝不能直接写账表')

const dailySummary = await agentModule.fetchAgentDailySummary()
assert.ok(dailySummary.count >= 2)
const undoTargetItem = dailySummary.items.find(
  item => item.entityId === sug1.targetId && item.undoId,
)
assert.ok(undoTargetItem, '每日摘要必须包含可撤销记录及 undoId')

const undoRes = await agentModule.undoAgentSuggestion(undoTargetItem.undoId, 'P4验证24h撤销')
assert.equal(undoRes.undone, true)

summary['3_agentSuggestionsAndUndo'] = {
  sug1ApprovalId: sug1.id,
  sug2ApprovalId: sug2.id,
  dailySummaryCount: dailySummary.count,
  undoneId: undoRes.undoId,
}

// ---------------------------------------------------------------------------
// 4) 4_kbAndOnboarding: 契约 #21 + KB 文档审核发布检索 + 空间隔离 + 附件与个人档案 + 辅助/上手
// ---------------------------------------------------------------------------
const filteredDocs = await agentModule.fetchKnowledgeDocuments(seed.pubSpaceId)
assert.ok(filteredDocs.some(d => d.id === seed.pubSeedDocId))
assert.equal(filteredDocs.every(d => d.knowledgeBaseId === seed.pubSpaceId), true)

const createdFolder = await gapE.createKbFolder(seed.pubSpaceId, 'P4验收文件夹')
assert.ok(createdFolder.id && createdFolder.spaceId === seed.pubSpaceId)

const uniqueSearchToken = 'P4KB_UNIQUE_TOKEN_9527'
const newDoc = await gapE.createKbDocument({
  title: 'P4知识闭环测试文档',
  content: `第一版正文：${uniqueSearchToken}`,
  kind: 'sop',
  spaceId: seed.pubSpaceId,
  tags: ['P4', 'SOP'],
  expiresOn: null,
})
assert.equal(newDoc.status, 'draft')

const versionedDoc = await gapE.createKbVersion(
  newDoc.id,
  `第二版正文：${uniqueSearchToken} 已修订`,
)
assert.equal(versionedDoc.currentVersion, 2)

const submittedDoc = await gapE.submitKbDocument(newDoc.id)
assert.equal(submittedDoc.status, 'in_review')

// 切换 finance 批准审核
await loginAs('finance', seed.rolePass)
const pendingReviews = await gapE.fetchKbReviews()
const matchedReview = pendingReviews.find(r => r.targetId === newDoc.id && r.status === 'pending')
assert.ok(matchedReview, 'finance 必须看到待审文档记录')
const approvedReview = await gapE.decideKbReview(matchedReview.id, 'approve', '财务批准发布')
assert.equal(approvedReview.status, 'approved')

const searchHits = await gapE.searchKb(uniqueSearchToken)
assert.ok(searchHits.some(hit => hit.docId === newDoc.id), '已发布文档必须可被 searchKb 召回')

// admin 上传文档附件 + 上传员工档案 + 设为 financeOnly 校验 operator 隔离
await loginAs('admin', seed.adminPass)
const kbFile = new File(['P4 KB Attachment Content'], 'p4-kb-attach.txt', { type: 'text/plain' })
const docWithAttach = await gapE.uploadKbAttachment(newDoc.id, kbFile)
assert.ok(docWithAttach.attachments.length >= 1)

const empContractFile = new File(
  ['Employee Contract PDF Mock'],
  'p4-emp-contract.pdf',
  { type: 'application/pdf' },
)
const uploadedEmpFile = await gapE.uploadEmployeeFile(
  seed.employeeUserId,
  empContractFile,
  'contract',
)
assert.ok(uploadedEmpFile.id)

await loginAs('employee', seed.rolePass)
const downloadedEmpFile = await gapE.downloadEmployeeFile(seed.employeeUserId, uploadedEmpFile.id)
assert.equal(downloadedEmpFile.id, uploadedEmpFile.id)

await loginAs('admin', seed.adminPass)
const kbAccessLogs = await gapE.fetchKbAccessLogs()
assert.ok(
  kbAccessLogs.some(
    log => log.action === 'download'
      && log.title === 'PersonalFile.files_download'
      && log.docId === seed.employeeUserId,
  ),
  '敏感员工档案下载必须写入 fetchKbAccessLogs 审计日志',
)

// 验证新增辅助函数：sources / compile / lint / entityPage / graph
const docSources = await gapE.fetchKbDocSources(seed.pubSeedDocId)
assert.ok(docSources.length >= 1)
const compileRun = await gapE.triggerKbCompileRun({ spaceId: seed.pubSpaceId, trigger: 'manual' })
assert.equal(compileRun.status, 'finished')
assert.ok(compileRun.compiledCount >= 1)
const lintFindings = await gapE.fetchKbLintFindings()
assert.ok(Array.isArray(lintFindings))
const entityPage = await gapE.fetchKbEntityPage('Sku', seed.skuId)
assert.ok(entityPage && entityPage.pages.some(p => p.id === seed.pubSeedDocId))
const kbGraph = await gapE.fetchKbGraph()
assert.ok(kbGraph.nodeCount >= 2 && kbGraph.edgeCount >= 1)

// 上手清单：admin 读取与更新 + employee 读取与问答
const adminOnboarding = await gapE.fetchOnboarding('admin')
assert.ok(adminOnboarding.length >= 1)
const updatedOnbItem = await gapE.saveOnboarding({
  ...adminOnboarding[0],
  done: true,
})
assert.equal(updatedOnbItem.done, true)

await loginAs('employee', seed.rolePass)
const empOnboarding = await gapE.fetchOnboarding('employee')
assert.ok(empOnboarding.length >= 1)
const onbAnswer = await gapE.askOnboarding('SKU 入库核对')
assert.ok(onbAnswer.answer && Array.isArray(onbAnswer.citations))

// 将 pubSpace 设为 financeOnly=true，验证 operator 隔离过滤
await loginAs('admin', seed.adminPass)
const lockedSpace = await gapE.setKbSpaceFinanceOnly(seed.pubSpaceId, true)
assert.equal(lockedSpace?.financeOnly, true)

await loginAs('operator', seed.rolePass)
assert.equal(await gapE.fetchKbSpace(seed.pubSpaceId), null, 'financeOnly 空间必须隔离')
assert.equal(await gapE.fetchKbDocument(newDoc.id), null, 'financeOnly 文档必须隔离')
const opSearchSecret = await gapE.searchKb(uniqueSearchToken)
assert.equal(opSearchSecret.length, 0, 'financeOnly 文档不得被 operator searchKb 召回')

// 恢复 pubSpace 为公开，方便后续收尾
await loginAs('admin', seed.adminPass)
await gapE.setKbSpaceFinanceOnly(seed.pubSpaceId, false)

summary['4_kbAndOnboarding'] = {
  docId: newDoc.id,
  empFileId: uploadedEmpFile.id,
  compileCount: compileRun.compiledCount,
  graphNodes: kbGraph.nodeCount,
  kbAccessLogsCount: kbAccessLogs.length,
}

// ---------------------------------------------------------------------------
// 5) 5_integrationsAndLedgerTargets: 契约 #19 + INT01-INT05
// ---------------------------------------------------------------------------
const platformSecret = 'amzn-sp-p4-real-secret-9876'
const connectedPlat = await adminApi.connectPlatformAuth('amazon_sp_api', {
  accountAlias: 'us-p4-main',
  credential: platformSecret,
  scopes: ['settlements:read', 'orders:read'],
})
assert.equal(connectedPlat.status, 'connected')
assert.equal(connectedPlat.hasCredential, true)
assert.ok(!JSON.stringify(connectedPlat).includes(platformSecret))

const integrations = await adminApi.fetchIntegrations()
const amzInteg = integrations.find(item => item.platform === 'amazon_sp_api')
assert.ok(amzInteg && amzInteg.hasCredential === true)
assert.ok(amzInteg.maskedCredential && amzInteg.maskedCredential.includes('****'))
assert.ok(!JSON.stringify(integrations).includes(platformSecret))

const disconnectedPlat = await adminApi.disconnectPlatformAuth('amazon_sp_api')
assert.equal(disconnectedPlat.hasCredential, false)

// INT01 导入：upload-import -> preview-import -> confirm-import
const uploadMsg = await gapB.submitGapBAction('INT01', 'upload-import', {
  platform: 'lingxing',
  kind: 'orders',
  fileName: 'p4_lingxing_orders.csv',
  csvContent: [
    'TODO_订单号,TODO_MSKU,TODO_数量,TODO_订购时间,TODO_商品金额,TODO_币种',
    'ORD-P4-1,P4-SKU-001,2,2026-11-28,29.99,USD',
  ].join('\\n'),
})
assert.ok(uploadMsg.includes('导入批次已上传'))
const previewMsg = await gapB.submitGapBAction('INT01', 'preview-import', { maxSampleRows: 5 })
assert.ok(previewMsg.includes('预览已生成'))
const confirmMsg = await gapB.submitGapBAction('INT01', 'confirm-import', { reason: 'P4核对无误' })
assert.ok(confirmMsg.includes('导入已确认并生效'))

// INT02 同步任务
const syncMsg = await gapB.submitGapBAction('INT02', 'start-sync', {
  platform: 'shopify',
  syncKind: 'payouts',
  windowDays: 7,
})
assert.ok(syncMsg.includes('沙盒同步任务已创建'))
const int02Page = await gapB.fetchGapBPage('INT02')
assert.ok(int02Page.rows.length >= 1)

// INT03 / INT04 金蝶与用友/ERPNext（读取 + 掩码拦截 + 保存 + 测试连通）
const kdPage = await gapB.fetchGapBPage('INT03')
assert.ok(kdPage.rows.length === 1 && kdPage.rows[0].target === 'kingdee')
const erpnextPage = await gapB.fetchGapBPage('INT04')
assert.ok(erpnextPage.rows.length === 1 && erpnextPage.rows[0].target === 'erpnext')
const yonyouPage = await gapB.fetchGapBPage('INT04', 'yonyou')
assert.ok(yonyouPage.rows.length === 1 && yonyouPage.rows[0].target === 'yonyou')

await expectError(
  () => gapB.submitGapBAction('INT03', 'save-settings', {
    target: 'kingdee',
    mode: 'xlsx_template',
    enabled: true,
    secret: 'kin****8888',
  }),
  422,
  'VALIDATION_ERROR',
  '账套密钥掩码前端拦截',
)

const kdSecret = 'kingdee-p4-real-secret-5566'
const kdSaveMsg = await gapB.submitGapBAction('INT03', 'save-settings', {
  target: 'kingdee',
  mode: 'xlsx_template',
  enabled: true,
  bookCode: 'ZT-P4-001',
  voucherWord: '记',
  secret: kdSecret,
})
assert.ok(kdSaveMsg.includes('已保存'))
const kdTestMsg = await gapB.submitGapBAction('INT03', 'test-target', {
  target: 'kingdee',
  reason: 'P4金蝶连通性验证',
})
assert.ok(kdTestMsg.includes('测试通过'))

const int05Page = await gapB.fetchGapBPage('INT05')
assert.ok(int05Page.rows.length >= 1)
assert.ok(!JSON.stringify(int05Page).includes(kdSecret))

summary['5_integrationsAndLedgerTargets'] = {
  integCount: integrations.length,
  syncJobsCount: int02Page.rows.length,
  logsCount: int05Page.rows.length,
}

// ---------------------------------------------------------------------------
// 6) 6_roleIsolationAndMockParity: operator 越权拦截 + 未切换模块仍走 mock
// ---------------------------------------------------------------------------
await loginAs('operator', seed.rolePass)
await expectDenied(
  () => foundation.saveAgentModelConfig({ baseUrl: seed.fakeSseBaseUrl, model: 'hack' }),
  'operator 修改模型配置',
)
await expectDenied(
  () => foundation.saveAiMode({ mode: 'off', changedAt: '', changedBy: '', reason: 'x' }),
  'operator 切换 AI 模式',
)
await expectDenied(
  () => gapD.createGapDTool({ name: 'op_probe_tool', kind: 'http' }),
  'operator 新增工具',
)
await expectDenied(
  () => adminApi.connectPlatformAuth('shopify', {
    accountAlias: 'bad',
    credential: 'shpat_1234567890',
  }),
  'operator 平台授权',
)
await expectDenied(
  () => adminApi.fetchIntegrations(),
  'operator 读取平台授权',
)
await expectDenied(
  () => gapB.fetchGapBPage('INT01'),
  'operator 读取集成导入页',
)
assert.equal(await gapE.fetchKbSpace(seed.finSpaceId), null, 'finance_only 空间必须隔离')
assert.equal(await gapE.fetchKbDocument(seed.finSeedDocId), null, 'finance_only 文档必须隔离')

// real 模式下未切换模块（HR01/AM01 与 W08/SYS19/SYS20）仍正常走 mock
const hr01Rows = await gapD.fetchGapDRecords('HR01')
assert.ok(Array.isArray(hr01Rows) && hr01Rows.length >= 1)
const am01Rows = await gapD.fetchGapDRecords('AM01')
assert.ok(Array.isArray(am01Rows) && am01Rows.length >= 1)
const w08Page = await gapB.fetchGapBPage('W08')
assert.ok(w08Page && w08Page.key === 'W08')
const sys19Page = await gapB.fetchGapBPage('SYS19')
assert.ok(sys19Page && sys19Page.key === 'SYS19')
const sys20Page = await gapB.fetchGapBPage('SYS20')
assert.ok(sys20Page && sys20Page.key === 'SYS20')

summary['6_roleIsolationAndMockParity'] = {
  operatorBlocked: true,
  hr01Count: hr01Rows.length,
  am01Count: am01Rows.length,
  mockPagesOk: ['W08', 'SYS19', 'SYS20'],
}

console.log('REAL_E2E_JSON:' + JSON.stringify(summary))
"""

    mock_body = """
const { strict: assert } = await import('node:assert')

const { useSessionStore } = await feImport('src/stores/session.ts')
const { isRealModule, STAGE9_REAL_MODULES } = await feImport('src/api/http.ts')
const agentApi = await feImport('src/api/agent.ts')
const agentModule = await feImport('src/api/agent-module.ts')
const workflows = await feImport('src/api/workflows.ts')
const foundation = await feImport('src/api/foundation.ts')
const gapD = await feImport('src/api/gap-d.ts')
const gapE = await feImport('src/api/gap-e.ts')
const adminApi = await feImport('src/api/admin.ts')
const gapB = await feImport('src/api/gap-b.ts')
const { createAgentAdapter } = await feImport('src/agent/index.ts')

for (const mod of STAGE9_REAL_MODULES) {
  assert.equal(isRealModule(mod), false)
}

const session = useSessionStore()
session.login('演示老板')

assert.ok((await agentApi.fetchAgentDefinitions()).length >= 1)
assert.ok((await agentApi.fetchAgentRuns()).length >= 1)
assert.ok((await agentApi.fetchChat()).threads.length >= 1)
assert.ok((await agentModule.fetchAgentTasks()).length >= 1)
assert.ok((await agentModule.fetchPromptVersions()).length >= 1)
assert.ok((await agentModule.fetchEvalRuns()).length >= 1)
assert.ok((await agentModule.fetchUsageCalls()).length >= 1)

const sug = await workflows.submitAgentSuggestion({
  title: 'Mock 建议',
  summary: 'Mock 验证',
  amount: '10.0000',
  currency: 'CNY',
  storeId: null,
  targetType: 'voucher.draft',
  targetId: 'mock-1',
})
assert.ok(sug.id)

const mockParts = []
await createAgentAdapter().sendMessage(
  { pageName: 'G01', route: '/agent/chat', locale: 'zh-CN' },
  '你好',
  part => mockParts.push(part),
)
assert.ok(mockParts.some(p => p.kind === 'text'))

assert.ok((await foundation.fetchAiMode()).mode)
assert.ok((await foundation.listAutonomyPolicies()).length >= 1)
assert.ok((await foundation.fetchAgentModelConfig()).baseUrl)
assert.ok((await foundation.testAgentModelConfig()).ok === true)
assert.ok((await gapD.fetchGapDRecords('G18')).length >= 1)
assert.ok((await gapD.fetchGapDRecords('HR01')).length >= 1)

const spaces = await gapE.fetchKbSpaces()
assert.ok(spaces.length >= 1)
assert.ok((await gapE.fetchKbDocuments()).length >= 1)
assert.ok((await gapE.fetchKbGraph()).nodes.length >= 1)
assert.ok((await gapE.fetchOnboarding('admin')).length >= 1)

assert.ok((await adminApi.fetchIntegrations()).length >= 1)
assert.ok((await gapB.fetchGapBPage('INT01')).key === 'INT01')
assert.ok((await gapB.fetchGapBPage('W08')).key === 'W08')

console.log('MOCK_E2E_OK')
"""

    real_script = verify_dir / "fe-real-e2e.mjs"
    mock_script = verify_dir / "fe-mock-e2e.mjs"
    real_script.write_text(_bootstrap_header() + real_body, encoding="utf-8")
    mock_script.write_text(_bootstrap_header() + mock_body, encoding="utf-8")
    return real_script, mock_script


def run_stage_b(verify_dir: Path, base_env: dict[str, str]) -> dict[str, Any]:
    """阶段 B：18125 后端 + 18126 同源代理 + 18127 FakeOpenAISSE real/mock 双跑验收。"""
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
            with FakeOpenAISSE(
                port=FAKE_SSE_PORT,
                reply_text="已完成对账排查：全部 12 笔结算记录已核对完毕。",
                tool_call_name="crosserp_describe",
                tool_call_args={"entity": "AgentSuggestion"},
            ):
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
            for port in (BACKEND_PORT, FRONTEND_PORT, FAKE_SSE_PORT):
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
    for port in (BACKEND_PORT, FRONTEND_PORT, FAKE_SSE_PORT):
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

        print("=== Stage 9 (FE-P4) mock / real 双跑验收通过 ===")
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
