"""P4 全 104 接口 × 21 角色 × Human / Agent(normal) / Agent(off) 回归矩阵测试。"""

# 中文注释、文档字符串与提示文本沿用项目中文标点口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import set_ai_mode
from crosserp.api.routers import _platform_common
from crosserp.auth.roles import Role
from crosserp.db.repo.imports import insert_import_batch
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentInboxItem,
    AgentRun,
    AgentSuggestion,
    AgentTaskRecord,
    AgentThread,
    AgentToolReg,
    AgentUndo,
    AppUser,
    AutonomyPolicyRecord,
    EntityVersion,
    EvalRun,
    FileObject,
    IntegrationImportStaging,
    IntegrationSyncJob,
    KbCompileRun,
    KbFolder,
    KbLintFinding,
    KbPage,
    KbPageVersion,
    KbReview,
    KbSpace,
    LlmAlert,
    LlmBudget,
    LlmCall,
    McpServerRecord,
    ModelConfigRecord,
    OnboardingChecklist,
    PersonalFileRecord,
    PlatformAuthRecord,
    PromptVersion,
    Store,
    UserRole,
    Warehouse,
)
from crosserp.iam.catalog import load_role_templates
from crosserp.iam.service import IAMService
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app
from tests.agent.fake_openai_sse import FakeOpenAISSE

P4_PREFIXES = (
    "/api/v1/agent/",
    "/api/v1/kb/",
    "/api/v1/onboarding/",
    "/api/v1/integrations/",
)

# 全 104 个 P4 接口全部纳入 OPERATION_DRIVERS，无豁免；
# 另附专项测试覆盖 multipart、SSE 与跨人隔离边界。
NON_APPLICABLE_OPERATIONS: dict[tuple[str, str], str] = {}

_ORIGINAL_GET_PRINCIPAL = _platform_common.get_principal
_ORIGINAL_DISPATCHER_INIT = ActionDispatcher.__init__
_TEST_PASSWORD = "Matrix-p4-password-123"


@dataclass(frozen=True)
class PreparedRequest:
    """单次 HTTP 请求参数包。"""

    path: str
    json: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class OperationDriver:
    """单个 P4 OpenAPI 操作的泛化测试驱动配置。"""

    method: str
    path: str
    entity: str
    action: str
    permission: str
    risk_tier: str
    success_status: int
    prepare: Callable[[Session, SeedContext, bool], PreparedRequest]
    scope_mode: str = "perm_only"
    ai_mode_off_blocked: bool = False
    early_critical_agent_guard: bool = False


@dataclass
class SeedContext:
    """P4 矩阵测试种子数据与动态上下文。"""

    fake_sse_base_url: str
    store_a_id: UUID
    store_b_id: UUID
    wh_1_id: UUID
    admin_user_id: UUID
    other_user_id: UUID
    current_user_id: UUID
    current_role_slug: str
    public_space_id: UUID
    restricted_space_id: UUID
    finance_space_id: UUID
    folder_id: UUID
    doc_draft_id: UUID
    doc_published_id: UUID
    doc_restricted_id: UUID
    review_id: UUID
    compile_run_id: UUID
    lint_finding_id: UUID
    checklist_id: UUID
    agent_def_id: UUID
    autonomy_policy_id: UUID
    prompt_version_id: UUID
    eval_run_id: UUID
    agent_task_id: UUID
    agent_tool_id: UUID
    mcp_server_id: UUID
    llm_call_id: UUID
    llm_alert_id: UUID
    budget_id: UUID
    thread_id: UUID
    run_id: UUID
    suggestion_id: UUID
    undo_id: UUID
    personal_file_id: UUID
    staging_id: UUID
    counter: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter


def _set_principal(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, principal: Principal | None
) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_principal, None)
        monkeypatch.setattr(_platform_common, "get_principal", _ORIGINAL_GET_PRINCIPAL)
        return
    app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(_platform_common, "get_principal", lambda _request: principal)


def _create_role_user(
    session: Session,
    *,
    username: str,
    role_slugs: tuple[str, ...],
) -> AppUser:
    now = datetime.now(UTC)
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=())
    for role_slug in role_slugs:
        session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
    session.flush()
    return user


def _make_principal(
    user: AppUser,
    role_slug: str,
    *,
    agent: bool = False,
    agent_id: str = "p4-matrix-agent",
    represented_permissions: frozenset[str] | None = None,
) -> Principal:
    return Principal(
        user_id=user.id,
        roles=frozenset({role_slug}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user.id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"p4-run-{user.id.hex[:8]}" if agent else None,
        represented_permissions=represented_permissions,
    )


def _idem_header(ctx: SeedContext, tag: str) -> dict[str, str]:
    return {"Idempotency-Key": f"p4m-{tag}-{ctx.next_seq()}-{uuid4().hex[:6]}"}


def _install_model_config(
    session: Session,
    *,
    base_url: str,
    model: str = "fake-gpt-4o",
) -> None:
    _, ciphertext = SecretKeyRing.from_env().encrypt(
        "sk-fake-p4m-secret", aad=DEFAULT_MODEL_CONFIG_AAD
    )
    now = datetime.now(UTC)
    existing = session.scalar(
        select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
    )
    if existing is None:
        session.add(
            ModelConfigRecord(
                id=uuid4(),
                config_key="default",
                base_url=base_url,
                model=model,
                api_key_ciphertext=ciphertext,
                masked_api_key="sk-f****cret",
                key_version="v1",
                temperature_text="0.1",
                max_tokens=1024,
                revision=1,
                last_test_at=now,
                last_test_ok=True,
                updated_by=None,
                updated_at=now,
            )
        )
    else:
        existing.base_url = base_url
        existing.model = model
        existing.api_key_ciphertext = ciphertext
        existing.updated_at = now
    session.flush()


def _mint_thread(session: Session, ctx: SeedContext, *, owner_id: UUID) -> AgentThread:
    now = datetime.now(UTC)
    row = AgentThread(
        id=uuid4(),
        user_id=owner_id,
        agent_definition_id=None,
        title=f"P4线程-{ctx.next_seq()}",
        page_context_json={"route": "/agent"},
        status="active",
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_run(
    session: Session,
    ctx: SeedContext,
    *,
    owner_id: UUID,
    thread_id: UUID,
    status: str = "running",
) -> AgentRun:
    now = datetime.now(UTC)
    row = AgentRun(
        id=uuid4(),
        thread_id=thread_id,
        user_id=owner_id,
        delegation_id=None,
        status=status,
        question=f"P4问题-{ctx.next_seq()}",
        answer="确定性答案",
        initiator_json={"userId": str(owner_id), "role": "admin"},
        page_context_json={"route": "/agent"},
        error_code=None,
        error_message=None,
        version=1,
        started_at=now,
        finished_at=None if status == "running" else now,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_suggestion(
    session: Session,
    ctx: SeedContext,
    *,
    owner_id: UUID,
    run_id: UUID | None = None,
    status: str = "submitted",
) -> AgentSuggestion:
    now = datetime.now(UTC)
    row = AgentSuggestion(
        id=uuid4(),
        agent_run_id=run_id,
        kind=f"p4_kind_{ctx.next_seq()}",
        module="agent",
        autonomy_level="L2",
        confidence="medium",
        status=status,
        payload_json={"origin": "agent", "note": "matrix"},
        evidence_json=[{"kind": "doc", "ref": "seed"}],
        on_behalf_of=owner_id,
        approval_id=None,
        undo_id=None,
        undo_deadline=now + timedelta(hours=24),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_undo_for_suggestion(
    session: Session,
    ctx: SeedContext,
    *,
    owner_id: UUID,
) -> AgentUndo:
    now = datetime.now(UTC)
    sug = _mint_suggestion(session, ctx, owner_id=owner_id, status="submitted")
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="AgentSuggestion",
            entity_id=str(sug.id),
            version=1,
            changed_at=now,
            actor_type="agent",
            actor_id=owner_id,
            on_behalf_of=owner_id,
            delegation_id=None,
            run_id=None,
            is_subagent=False,
            channel="mcp",
            action_id="AgentSuggestion.create",
            source_batch_id=None,
            source_raw_row_id=None,
            source_file=None,
            source_rule_version=None,
            before_json={"exists": False, "id": str(sug.id)},
            after_json={"exists": True, "id": str(sug.id), "status": "submitted"},
            diff_json={"status": "submitted"},
            audit_log_id=None,
        )
    )
    undo_row = AgentUndo(
        id=uuid4(),
        entity_type="AgentSuggestion",
        entity_id=str(sug.id),
        action_version=1,
        undo_payload_json={
            "entity": "AgentSuggestion",
            "entityId": str(sug.id),
            "action": "AgentSuggestion.create",
            "permission": "agent_suggestion:create",
            "before": {"exists": False, "id": str(sug.id)},
            "actorId": str(owner_id),
            "onBehalfOf": str(owner_id),
            "actorType": "agent",
            "reverseAction": "AgentSuggestion.cancel_draft",
            "reversePayload": {},
            "reversePermission": "agent_suggestion:create",
        },
        deadline_at=now + timedelta(hours=24),
        undone_by=None,
        undone_at=None,
    )
    session.add(undo_row)
    sug.undo_id = undo_row.id
    session.flush()
    return undo_row


def _mint_kb_page(
    session: Session,
    ctx: SeedContext,
    *,
    space_id: UUID,
    folder_id: UUID | None = None,
    status: str = "draft",
    owner_id: UUID | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
) -> KbPage:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    creator = owner_id or ctx.admin_user_id
    page = KbPage(
        id=uuid4(),
        space_id=space_id,
        folder_id=folder_id,
        slug=f"p4m-page-{seq}-{uuid4().hex[:6]}",
        title=f"P4 矩阵知识页 {seq}",
        status=status,
        current_version_no=1,
        content_md=f"# 知识页 {seq}\n内容包含亚马逊结算与退税规则。",
        entity_type=entity_type,
        entity_id=entity_id,
        expires_at=now + timedelta(days=5),
        sources_json=[{"kind": "file", "ref": f"seed-{seq}.md", "title": "参考源文件"}],
        tags_json=["p4", "matrix"],
        attachments_json=[],
        approval_id=None,
        version=1,
        created_by=creator,
        created_at=now,
        updated_at=now,
    )
    session.add(page)
    session.flush()
    session.add(
        KbPageVersion(
            id=uuid4(),
            page_id=page.id,
            version_no=1,
            title=page.title,
            content_md=page.content_md,
            change_note="初始版本",
            sources_json=page.sources_json,
            is_active=True,
            created_by=creator,
            created_at=now,
        )
    )
    session.flush()
    return page


def _mint_kb_review(
    session: Session,
    ctx: SeedContext,
    *,
    space_id: UUID,
    submitted_by: UUID,
) -> KbReview:
    now = datetime.now(UTC)
    page = _mint_kb_page(session, ctx, space_id=space_id, status="in_review", owner_id=submitted_by)
    review = KbReview(
        id=uuid4(),
        page_id=page.id,
        version_no=1,
        status="pending",
        reviewer_user_id=None,
        submitted_by=submitted_by,
        decision_note=None,
        decided_at=None,
        created_at=now,
        updated_at=now,
    )
    session.add(review)
    session.flush()
    return review


def _mint_lint_finding(session: Session, ctx: SeedContext, *, space_id: UUID) -> KbLintFinding:
    now = datetime.now(UTC)
    row = KbLintFinding(
        id=uuid4(),
        space_id=space_id,
        page_id=ctx.doc_published_id,
        finding_kind="expiring",
        severity="medium",
        message=f"文档即将过期 #{ctx.next_seq()}",
        entity_ref_json={"pageId": str(ctx.doc_published_id)},
        status="open",
        dismissed_by=None,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_personal_file(
    session: Session,
    ctx: SeedContext,
    *,
    employee_user_id: UUID,
) -> PersonalFileRecord:
    now = datetime.now(UTC)
    raw_content = f"personal-file-{ctx.next_seq()}".encode()
    digest = hashlib.sha256(raw_content).hexdigest()
    existing_obj = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if existing_obj is None:
        file_obj = FileObject(
            id=uuid4(),
            sha256=digest,
            filename="contract.txt",
            content_type="text/plain",
            size=len(raw_content),
            storage_path=f"seed/{digest}",
            uploaded_by=employee_user_id,
            created_at=now,
        )
        session.add(file_obj)
        session.flush()
    else:
        file_obj = existing_obj
    rec = PersonalFileRecord(
        id=uuid4(),
        employee_user_id=employee_user_id,
        file_id=file_obj.id,
        title=f"员工档案-{ctx.next_seq()}",
        category="contract",
        file_name="contract.txt",
        sha256=digest,
        size_bytes=len(raw_content),
        uploaded_by=employee_user_id,
        created_at=now,
    )
    session.add(rec)
    session.flush()
    return rec


def _mint_import_staging(
    session: Session,
    ctx: SeedContext,
    *,
    owner_id: UUID,
) -> IntegrationImportStaging:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    raw_bytes = f"order_id,sku,amount\nORD-{seq},SKU-A,12.34\n".encode()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    batch = insert_import_batch(
        session,
        connector_id="lingxing",
        connector_version="1.0.0",
        file_name=f"lingxing_{seq}.csv",
        file_sha256=digest,
        imported_at=now,
    )
    staging = IntegrationImportStaging(
        id=uuid4(),
        batch_id=batch.id,
        platform="lingxing",
        connector_id="lingxing",
        file_name=f"lingxing_{seq}.csv",
        file_sha256=digest,
        status="uploaded",
        preview_json={
            "headers": ["order_id", "sku", "amount"],
            "sampleRows": [{"order_id": f"ORD-{seq}", "sku": "SKU-A", "amount": "12.34"}],
        },
        counts_json={"landed": 1, "valid": 1, "duplicate": 0, "quarantined": 0, "projected": 0},
        version=1,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
    )
    session.add(staging)
    session.flush()
    return staging


def _ensure_platform_auth_connected(
    session: Session,
    ctx: SeedContext,
    *,
    platform: str = "shopify",
) -> None:
    now = datetime.now(UTC)
    row = session.scalar(select(PlatformAuthRecord).where(PlatformAuthRecord.platform == platform))
    _, ciphertext = SecretKeyRing.from_env().encrypt(
        "tok-p4m-seed-secret", aad=f"crosserp:platform_auth:{platform}".encode()
    )
    if row is None:
        session.add(
            PlatformAuthRecord(
                id=uuid4(),
                platform=platform,
                display_name="Shopify Admin API",
                status="connected",
                account_alias="seed-shop",
                masked_credential="tok-****cret",
                credential_ciphertext=ciphertext,
                key_version="v1",
                scopes_json=["read_orders"],
                connected_by=ctx.admin_user_id,
                connected_at=now,
                updated_at=now,
            )
        )
    else:
        row.status = "connected"
        row.account_alias = "seed-shop"
        row.masked_credential = "tok-****cret"
        row.credential_ciphertext = ciphertext
        row.key_version = "v1"
        row.updated_at = now
    session.flush()


def _mint_llm_alert(session: Session, ctx: SeedContext) -> LlmAlert:
    now = datetime.now(UTC)
    row = LlmAlert(
        id=uuid4(),
        ts=now,
        budget_id=ctx.budget_id,
        kind="warn",
        used_amount=Decimal("80.0000"),
        used_tokens=8000,
        acknowledged_by=None,
        acknowledged_at=None,
    )
    session.add(row)
    session.flush()
    return row


def _seed_context(session: Session, *, fake_sse_base_url: str) -> SeedContext:
    now = datetime.now(UTC)
    admin_user = _create_role_user(session, username="p4m-seed-admin", role_slugs=("admin",))
    other_user = _create_role_user(session, username="p4m-seed-other", role_slugs=("operator",))

    store_a = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="P4店铺A",
        currency="USD",
        legal_entity="主体A",
    )
    store_b = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="DE",
        name="P4店铺B",
        currency="EUR",
        legal_entity="主体B",
    )
    wh_1 = Warehouse(
        id=uuid4(),
        name="P4测试仓1",
        kind="fba",
        country="US",
        owner="matrix",
        status="active",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    session.add_all([store_a, store_b, wh_1])
    session.flush()

    _install_model_config(session, base_url=fake_sse_base_url)

    public_space = KbSpace(
        id=uuid4(),
        code="p4m-public",
        name="P4公共知识空间",
        visibility="public",
        sensitivity="normal",
        reviewer_user_ids_json=[],
        acl_json={
            "viewRoles": [],
            "editRoles": [],
            "downloadRoles": [],
            "financeOnly": False,
        },
        members_json=[],
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    restricted_space = KbSpace(
        id=uuid4(),
        code="p4m-restricted",
        name="P4受限知识空间",
        visibility="restricted",
        sensitivity="sensitive",
        reviewer_user_ids_json=[],
        acl_json={
            "viewRoles": ["finance"],
            "editRoles": ["finance"],
            "downloadRoles": ["finance"],
            "financeOnly": False,
        },
        members_json=[],
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    finance_space = KbSpace(
        id=uuid4(),
        code="p4m-finance",
        name="P4财务绝密空间",
        visibility="finance_only",
        sensitivity="sensitive",
        reviewer_user_ids_json=[],
        acl_json={
            "viewRoles": ["finance", "accountant"],
            "editRoles": ["finance"],
            "downloadRoles": ["finance"],
            "financeOnly": True,
        },
        members_json=[],
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    session.add_all([public_space, restricted_space, finance_space])
    session.flush()

    folder = KbFolder(
        id=uuid4(),
        space_id=public_space.id,
        parent_id=None,
        name="P4标准目录",
        sort_order=1,
        is_active=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(folder)
    session.flush()

    prompt = PromptVersion(
        id=uuid4(),
        name="p4m_prompt",
        version="v1",
        sha256=hashlib.sha256(b"p4m_prompt_v1").hexdigest(),
        content="你是跨境电商合规财务助手，仅引用确定性数据。",
        created_at=now,
    )
    autonomy_policy = AutonomyPolicyRecord(
        id=uuid4(),
        action_pattern="AgentSuggestion.create",
        module="agent",
        configured_level="L1",
        hard_cap_level="L2",
        requires_human_confirm=False,
        description="P4 矩阵自主等级策略",
        version=1,
        updated_by=admin_user.id,
        updated_at=now,
    )
    agent_def = AgentDefinitionRecord(
        id=uuid4(),
        code="p4m_assistant",
        name="P4 矩阵助手",
        role_kind="general-purpose",
        description="矩阵测试智能体档案",
        model_override=None,
        prompt_version_id=prompt.id,
        kb_space_ids_json=[str(public_space.id)],
        tool_ids_json=["crosserp_describe", "crosserp_query"],
        max_autonomy="L1",
        enabled=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    agent_task = AgentTaskRecord(
        id=uuid4(),
        name="P4每日汇总任务",
        task_kind="scheduled",
        schedule_cron="0 9 * * *",
        agent_definition_id=agent_def.id,
        enabled=True,
        status="active",
        config_json={"delegatorUserId": str(admin_user.id), "delegationScope": ["agent_tool:read"]},
        last_run_at=None,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    agent_tool = AgentToolReg(
        id=uuid4(),
        name="p4m_read_tool",
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        enabled=True,
        allowed_roles_json=["admin", "owner_manager"],
        rate_limit_per_minute=60,
        max_autonomy_level="L1",
        config_ref="builtin://crosserp_query",
        secret_ciphertext=None,
        mcp_server_id=None,
        last_test_at=None,
        last_test_ok=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    mcp_server = McpServerRecord(
        id=uuid4(),
        name="p4m_http_mcp",
        transport="http",
        endpoint_url="https://mcp.example.invalid/sse",
        auth_ciphertext=None,
        masked_auth=None,
        enabled=False,
        imported_tools_json=[],
        version=1,
        created_at=now,
        updated_at=now,
    )
    eval_run = EvalRun(
        id=uuid4(),
        ts=now,
        model="deterministic-offline-eval",
        prompt_version_id=prompt.id,
        git_sha="4596003e",
        total=1,
        passed=1,
        details_json={
            "status": "finished",
            "cases": [
                {
                    "caseId": "c1",
                    "name": "verify",
                    "category": "custom",
                    "passed": True,
                    "expected": True,
                    "actual": True,
                    "detail": "ok",
                }
            ],
        },
        triggered_by=str(admin_user.id),
    )
    budget = LlmBudget(
        id=uuid4(),
        scope="global",
        user_id=None,
        period="2026-11",
        limit_amount=Decimal("500.0000"),
        limit_tokens=100000,
        currency="CNY",
        warn_percent=80,
        created_by=str(admin_user.id),
        created_at=now,
    )
    session.add_all(
        [prompt, autonomy_policy, agent_def, agent_task, agent_tool, mcp_server, eval_run, budget]
    )
    session.flush()

    llm_call = LlmCall(
        id=uuid4(),
        ts=now,
        user_id=admin_user.id,
        username=admin_user.username,
        channel="web",
        model="fake-gpt-4o",
        prompt_version_id=prompt.id,
        input_tokens=12,
        output_tokens=8,
        latency_ms=15,
        cost_estimate=Decimal("0.0100"),
        currency="CNY",
        status="ok",
        refusal_reason=None,
        question_text="查询今日汇总",
        answer_text="已汇总",
        trace_id=f"tr-{uuid4().hex[:16]}",
        request_id="req-p4m-seed",
    )
    llm_alert = LlmAlert(
        id=uuid4(),
        ts=now,
        budget_id=budget.id,
        kind="warn",
        used_amount=Decimal("100.0000"),
        used_tokens=10000,
        acknowledged_by=None,
        acknowledged_at=None,
    )
    checklist = OnboardingChecklist(
        id=uuid4(),
        role_slug="operator",
        user_id=None,
        title="运营新人上手清单",
        items_json=[{"id": "step-1", "title": "查看店铺列表", "done": False}],
        progress_json={"completed": 0},
        version=1,
        updated_by=admin_user.id,
        created_at=now,
        updated_at=now,
    )
    compile_run = KbCompileRun(
        id=uuid4(),
        space_id=public_space.id,
        status="completed",
        compiled_count=1,
        rule_entries_json=[],
        triggered_by=admin_user.id,
        created_at=now,
        finished_at=now,
    )
    sync_job = IntegrationSyncJob(
        id=uuid4(),
        platform="amazon_sp_api",
        sync_kind="orders_settlements",
        status="sandbox_simulated",
        summary_json={"mode": "sandbox_stub", "networkCalled": False},
        triggered_by=admin_user.id,
        created_at=now,
        finished_at=now,
    )
    inbox_item = AgentInboxItem(
        id=uuid4(),
        user_id=admin_user.id,
        file_id=None,
        file_name="seed_invoice.json",
        doc_kind="invoice",
        status="parsed",
        extracted_json={"amount": "100.00", "currency": "CNY"},
        suggestion_id=None,
        created_at=now,
        updated_at=now,
    )
    session.add_all([llm_call, llm_alert, checklist, compile_run, sync_job, inbox_item])
    session.flush()

    ctx = SeedContext(
        fake_sse_base_url=fake_sse_base_url,
        store_a_id=store_a.id,
        store_b_id=store_b.id,
        wh_1_id=wh_1.id,
        admin_user_id=admin_user.id,
        other_user_id=other_user.id,
        current_user_id=admin_user.id,
        current_role_slug="admin",
        public_space_id=public_space.id,
        restricted_space_id=restricted_space.id,
        finance_space_id=finance_space.id,
        folder_id=folder.id,
        doc_draft_id=uuid4(),
        doc_published_id=uuid4(),
        doc_restricted_id=uuid4(),
        review_id=uuid4(),
        compile_run_id=compile_run.id,
        lint_finding_id=uuid4(),
        checklist_id=checklist.id,
        agent_def_id=agent_def.id,
        autonomy_policy_id=autonomy_policy.id,
        prompt_version_id=prompt.id,
        eval_run_id=eval_run.id,
        agent_task_id=agent_task.id,
        agent_tool_id=agent_tool.id,
        mcp_server_id=mcp_server.id,
        llm_call_id=llm_call.id,
        llm_alert_id=llm_alert.id,
        budget_id=budget.id,
        thread_id=uuid4(),
        run_id=uuid4(),
        suggestion_id=uuid4(),
        undo_id=uuid4(),
        personal_file_id=uuid4(),
        staging_id=uuid4(),
    )

    doc_draft = _mint_kb_page(
        session, ctx, space_id=public_space.id, folder_id=folder.id, status="draft"
    )
    doc_pub = _mint_kb_page(
        session,
        ctx,
        space_id=public_space.id,
        folder_id=folder.id,
        status="published",
        entity_type="Store",
        entity_id=str(store_a.id),
    )
    doc_rest = _mint_kb_page(
        session,
        ctx,
        space_id=restricted_space.id,
        status="published",
        entity_type="Store",
        entity_id=str(store_a.id),
    )
    ctx.doc_draft_id = doc_draft.id
    ctx.doc_published_id = doc_pub.id
    ctx.doc_restricted_id = doc_rest.id
    ctx.review_id = _mint_kb_review(
        session, ctx, space_id=public_space.id, submitted_by=other_user.id
    ).id
    ctx.lint_finding_id = _mint_lint_finding(session, ctx, space_id=public_space.id).id

    thread = _mint_thread(session, ctx, owner_id=admin_user.id)
    run = _mint_run(session, ctx, owner_id=admin_user.id, thread_id=thread.id)
    sug = _mint_suggestion(session, ctx, owner_id=admin_user.id, run_id=run.id)
    undo_row = _mint_undo_for_suggestion(session, ctx, owner_id=admin_user.id)
    pfile = _mint_personal_file(session, ctx, employee_user_id=admin_user.id)
    staging = _mint_import_staging(session, ctx, owner_id=admin_user.id)
    _ensure_platform_auth_connected(session, ctx, platform="shopify")

    ctx.thread_id = thread.id
    ctx.run_id = run.id
    ctx.suggestion_id = sug.id
    ctx.undo_id = undo_row.id
    ctx.personal_file_id = pfile.id
    ctx.staging_id = staging.id
    return ctx


# ----------------------------
# 104 个 P4 接口 Request 构造器
# ----------------------------


def _prep_agent_alerts_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/alerts")


def _prep_agent_alert_ack(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    aid = _mint_llm_alert(session, ctx).id if fresh else ctx.llm_alert_id
    return PreparedRequest(
        f"/api/v1/agent/alerts/{aid}/ack",
        json={"comment": "矩阵确认告警"},
        headers=_idem_header(ctx, "ack-alert"),
    )


def _prep_autonomy_policies_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/autonomy-policies")


def _prep_autonomy_policy_patch(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/autonomy-policies/{ctx.autonomy_policy_id}",
        json={"configuredLevel": "L1", "description": "矩阵更新策略"},
        headers=_idem_header(ctx, "patch-policy"),
    )


def _prep_budgets_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/budgets",
        json={
            "scope": "global",
            "period": "2026-11",
            "limitAmount": "600.00",
            "limitTokens": 120000,
            "currency": "CNY",
            "warnPercent": 85,
        },
        headers=_idem_header(ctx, "put-budget"),
    )


def _prep_daily_summary(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/daily-summary")


def _prep_definitions_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/definitions")


def _prep_definitions_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/definitions",
        json={
            "code": f"p4m_def_{seq}",
            "name": f"矩阵档案-{seq}",
            "roleKind": "general-purpose",
            "description": "P4 矩阵创建",
            "toolIds": ["crosserp_query"],
            "maxAutonomy": "L1",
            "enabled": True,
        },
        headers=_idem_header(ctx, "create-def"),
    )


def _prep_definition_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/agent/definitions/{ctx.agent_def_id}")


def _prep_definition_patch(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/definitions/{ctx.agent_def_id}",
        json={"description": f"矩阵修改描述-{ctx.next_seq()}"},
        headers=_idem_header(ctx, "patch-def"),
    )


def _prep_definition_tools_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/definitions/{ctx.agent_def_id}/tools",
        json={"toolIds": ["crosserp_describe", "crosserp_query"]},
        headers=_idem_header(ctx, "put-def-tools"),
    )


def _prep_delegations_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/delegations")


def _prep_evals_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/evals")


def _prep_evals_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/evals",
        json={"model": "deterministic-offline-eval", "gitSha": "4596003e"},
        headers=_idem_header(ctx, "create-eval"),
    )


def _prep_eval_cases_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/agent/evals/{ctx.eval_run_id}/cases")


def _prep_inbox_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/inbox")


def _prep_inbox_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/inbox",
        json={
            "fileName": f"inv-{seq}.json",
            "docKind": "invoice",
            "vendor": "物流服务商A",
            "invoiceNo": f"INV-{seq}",
            "issueDate": "2026-11-28",
            "currency": "CNY",
            "amount": "188.50",
            "rawText": f"发票号 INV-{seq} 金额 CNY 188.50",
        },
        headers=_idem_header(ctx, "create-inbox"),
    )


def _prep_mcp_servers_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/mcp-servers")


def _prep_mcp_servers_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/mcp-servers",
        json={
            "name": f"p4m_mcp_{seq}",
            "transport": "http",
            "endpointUrl": "https://mcp.example.invalid/api",
            "enabled": False,
        },
        headers=_idem_header(ctx, "create-mcp"),
    )


def _prep_mcp_server_import(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        f"/api/v1/agent/mcp-servers/{ctx.mcp_server_id}/import",
        json={"tools": [f"p4m_mcp_tool_{seq}"], "reason": "矩阵导入"},
        headers=_idem_header(ctx, "import-mcp"),
    )


def _prep_agent_mode_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/mode")


def _prep_agent_mode_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    # 矩阵常态始终保持 normal，避免影响后续其他角色的运行。
    return PreparedRequest(
        "/api/v1/agent/mode",
        json={"mode": "normal", "reason": "矩阵保持 normal"},
        headers=_idem_header(ctx, "put-mode"),
    )


def _prep_model_config_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/model-config")


def _prep_model_config_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/model-config",
        json={
            "baseUrl": ctx.fake_sse_base_url,
            "model": "fake-gpt-4o",
            "temperature": 0.1,
            "maxTokens": 1024,
        },
        headers=_idem_header(ctx, "put-model"),
    )


def _prep_model_config_test(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/model-config/test",
        json={"reason": "矩阵连通性测试"},
        headers=_idem_header(ctx, "test-model"),
    )


def _prep_prompts_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/prompts")


def _prep_prompts_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/prompts",
        json={
            "name": f"p4m_prompt_{seq}",
            "version": f"v{seq}",
            "content": f"确定性提示词内容 #{seq}",
        },
        headers=_idem_header(ctx, "create-prompt"),
    )


def _prep_runs_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/runs")


def _prep_runs_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/runs",
        json={
            "question": f"P4矩阵问答-{ctx.next_seq()}",
            "initiator": {"userId": str(ctx.current_user_id), "role": ctx.current_role_slug},
            "pageContext": {"route": "/agent"},
        },
        headers=_idem_header(ctx, "create-run"),
    )


def _prep_run_get(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        th = _mint_thread(session, ctx, owner_id=ctx.current_user_id)
        rid = _mint_run(session, ctx, owner_id=ctx.current_user_id, thread_id=th.id).id
    else:
        rid = ctx.run_id
    return PreparedRequest(f"/api/v1/agent/runs/{rid}")


def _prep_run_cancel(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        th = _mint_thread(session, ctx, owner_id=ctx.current_user_id)
        rid = _mint_run(session, ctx, owner_id=ctx.current_user_id, thread_id=th.id).id
    else:
        rid = ctx.run_id
    return PreparedRequest(
        f"/api/v1/agent/runs/{rid}/cancel",
        json={"reason": "矩阵取消运行"},
        headers=_idem_header(ctx, "cancel-run"),
    )


def _prep_run_steps_get(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        th = _mint_thread(session, ctx, owner_id=ctx.current_user_id)
        rid = _mint_run(session, ctx, owner_id=ctx.current_user_id, thread_id=th.id).id
    else:
        rid = ctx.run_id
    return PreparedRequest(f"/api/v1/agent/runs/{rid}/steps")


def _prep_run_suggestion_step(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        th = _mint_thread(session, ctx, owner_id=ctx.current_user_id)
        rid = _mint_run(session, ctx, owner_id=ctx.current_user_id, thread_id=th.id).id
    else:
        rid = ctx.run_id
    return PreparedRequest(
        f"/api/v1/agent/runs/{rid}/suggestion-step",
        json={
            "kind": "profit_alert",
            "module": "agent",
            "autonomyLevel": "L2",
            "confidence": "medium",
            "payload": {"sku": "SKU-A"},
            "evidence": [{"kind": "doc", "ref": "seed"}],
        },
        headers=_idem_header(ctx, "sug-step"),
    )


def _prep_scope_narrowing_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/scope-narrowing")


def _prep_scope_narrowing_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/scope-narrowing",
        json={
            "agentId": "p4m-isolated-target-agent",
            "storeIds": [str(ctx.store_a_id)],
            "warehouseIds": [str(ctx.wh_1_id)],
        },
        headers=_idem_header(ctx, "put-narrow"),
    )


def _prep_suggestions_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/suggestions")


def _prep_suggestions_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/suggestions",
        json={
            "kind": f"p4m_sug_{ctx.next_seq()}",
            "module": "agent",
            "autonomyLevel": "L2",
            "confidence": "medium",
            "payload": {"summary": "矩阵建议"},
            "evidence": [{"kind": "doc", "ref": "seed"}],
        },
        headers=_idem_header(ctx, "create-sug"),
    )


def _prep_suggestion_dismiss(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    sid = (
        _mint_suggestion(session, ctx, owner_id=ctx.current_user_id, status="submitted").id
        if fresh
        else ctx.suggestion_id
    )
    return PreparedRequest(
        f"/api/v1/agent/suggestions/{sid}/dismiss",
        json={"reason": "矩阵忽略建议"},
        headers=_idem_header(ctx, "dismiss-sug"),
    )


def _prep_suggestion_undo(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    uid = (
        _mint_undo_for_suggestion(session, ctx, owner_id=ctx.current_user_id).id
        if fresh
        else ctx.undo_id
    )
    return PreparedRequest(
        f"/api/v1/agent/suggestions/{uid}/undo",
        headers=_idem_header(ctx, "undo-sug"),
    )


def _prep_tasks_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/tasks")


def _prep_tasks_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/tasks",
        json={
            "name": f"矩阵后台任务-{seq}",
            "taskKind": "scheduled",
            "scheduleCron": "0 8 * * *",
            "agentDefinitionId": str(ctx.agent_def_id),
            "enabled": True,
        },
        headers=_idem_header(ctx, "create-task"),
    )


def _prep_task_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/agent/tasks/{ctx.agent_task_id}")


def _prep_task_patch(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/tasks/{ctx.agent_task_id}",
        json={"name": f"矩阵更新任务-{ctx.next_seq()}"},
        headers=_idem_header(ctx, "patch-task"),
    )


def _prep_threads_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/threads")


def _prep_threads_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/agent/threads",
        json={"title": f"矩阵对话-{ctx.next_seq()}", "pageContext": {"route": "/agent"}},
        headers=_idem_header(ctx, "create-thread"),
    )


def _prep_thread_messages_get(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    tid = _mint_thread(session, ctx, owner_id=ctx.current_user_id).id if fresh else ctx.thread_id
    return PreparedRequest(f"/api/v1/agent/threads/{tid}/messages")


def _prep_thread_messages_post(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    tid = _mint_thread(session, ctx, owner_id=ctx.current_user_id).id if fresh else ctx.thread_id
    return PreparedRequest(
        f"/api/v1/agent/threads/{tid}/messages",
        json={
            "content": f"P4矩阵对话提问-{ctx.next_seq()}",
            "initiator": {"userId": str(ctx.current_user_id), "role": ctx.current_role_slug},
            "stream": False,
        },
        headers=_idem_header(ctx, "post-msg"),
    )


def _prep_tools_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/tools")


def _prep_tools_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/agent/tools",
        json={
            "name": f"p4m_tool_{seq}",
            "kind": "erp",
            "sideEffect": "none",
            "enabled": True,
            "allowedRoles": ["admin"],
            "maxAutonomyLevel": "L1",
            "executionMode": "in_process",
            "subagentType": "general-purpose",
        },
        headers=_idem_header(ctx, "create-tool"),
    )


def _prep_tool_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/agent/tools/{ctx.agent_tool_id}")


def _prep_tool_patch(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/tools/{ctx.agent_tool_id}",
        json={"rateLimitPerMinute": 80},
        headers=_idem_header(ctx, "patch-tool"),
    )


def _prep_tool_test(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/agent/tools/{ctx.agent_tool_id}/test",
        json={"input": {"dryRun": True}, "reason": "矩阵 dry-run"},
        headers=_idem_header(ctx, "test-tool"),
    )


def _prep_trust_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/trust")


def _prep_usage_calls_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/usage/calls")


def _prep_usage_call_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/agent/usage/calls/{ctx.llm_call_id}")


def _prep_usage_summary_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/agent/usage/summary")


def _prep_connectors_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/integrations/connectors")


def _prep_integrations_imports_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/integrations/imports",
        json={
            "platform": "lingxing",
            "kind": "orders",
            "source": "file",
            "fileName": f"lx_{seq}.csv",
            "headers": ["order_id", "sku", "amount"],
            "rows": [{"order_id": f"ORD-{seq}", "sku": "SKU-A", "amount": "19.90"}],
            "storeId": str(ctx.store_a_id),
        },
        headers=_idem_header(ctx, "int-import"),
    )


def _prep_integrations_import_confirm(
    session: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    sid = (
        _mint_import_staging(session, ctx, owner_id=ctx.current_user_id).id
        if fresh
        else ctx.staging_id
    )
    return PreparedRequest(
        f"/api/v1/integrations/imports/{sid}/confirm",
        json={"comment": "矩阵确认导入"},
        headers=_idem_header(ctx, "int-confirm"),
    )


def _prep_integrations_import_preview(
    session: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    sid = (
        _mint_import_staging(session, ctx, owner_id=ctx.current_user_id).id
        if fresh
        else ctx.staging_id
    )
    return PreparedRequest(
        f"/api/v1/integrations/imports/{sid}/preview",
        json={"maxSampleRows": 5},
        headers=_idem_header(ctx, "int-preview"),
    )


def _prep_ledger_target_get(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/integrations/ledger-targets/kingdee")


def _prep_ledger_target_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/integrations/ledger-targets/kingdee",
        json={"mode": "xlsx_template", "enabled": True, "config": {"book": "001"}},
        headers=_idem_header(ctx, "put-ledger"),
    )


def _prep_ledger_target_test(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/integrations/ledger-targets/kingdee/test",
        json={"reason": "矩阵账套测试"},
        headers=_idem_header(ctx, "test-ledger"),
    )


def _prep_integrations_logs_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/integrations/logs")


def _prep_platform_auths_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/integrations/platform-auths")


def _prep_platform_auth_delete(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        _ensure_platform_auth_connected(session, ctx, platform="shopify")
    return PreparedRequest(
        "/api/v1/integrations/platform-auths/shopify",
        headers=_idem_header(ctx, "del-pauth"),
    )


def _prep_platform_auth_connect(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        json={
            "accountAlias": f"shop-{ctx.next_seq()}",
            "credential": "spapi-secret-credential-value",
            "scopes": ["orders:read"],
        },
        headers=_idem_header(ctx, "conn-pauth"),
    )


def _prep_sync_jobs_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/integrations/sync-jobs")


def _prep_sync_jobs_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/integrations/sync-jobs",
        json={
            "platform": "amazon_sp_api",
            "syncKind": "orders_settlements",
            "storeId": str(ctx.store_a_id),
            "windowDays": 7,
        },
        headers=_idem_header(ctx, "sync-job"),
    )


def _prep_kb_compile_runs_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/kb/compile-runs",
        json={"spaceId": str(ctx.public_space_id), "trigger": "manual"},
        headers=_idem_header(ctx, "kb-compile"),
    )


def _prep_kb_compile_run_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/compile-runs/{ctx.compile_run_id}")


def _prep_kb_docs_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/docs")


def _prep_kb_docs_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/kb/docs",
        json={
            "spaceId": str(ctx.public_space_id),
            "folderId": str(ctx.folder_id),
            "title": f"矩阵新建文档-{seq}",
            "contentMd": f"# 标题 {seq}\n正文内容",
            "tags": ["matrix"],
        },
        headers=_idem_header(ctx, "kb-doc-create"),
    )


def _prep_kb_doc_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/docs/{ctx.doc_published_id}")


def _prep_kb_doc_archive(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    did = (
        _mint_kb_page(session, ctx, space_id=ctx.public_space_id, status="draft").id
        if fresh
        else ctx.doc_draft_id
    )
    return PreparedRequest(
        f"/api/v1/kb/docs/{did}/archive",
        json={"comment": "矩阵归档"},
        headers=_idem_header(ctx, "kb-doc-arch"),
    )


def _prep_kb_doc_attachments(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/kb/docs/{ctx.doc_draft_id}/attachments",
        json={
            "fileName": f"att-{ctx.next_seq()}.txt",
            "contentType": "text/plain",
            "content": "矩阵附件内容",
        },
        headers=_idem_header(ctx, "kb-doc-att"),
    )


def _prep_kb_doc_sources(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/docs/{ctx.doc_published_id}/sources")


def _prep_kb_doc_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    did = (
        _mint_kb_page(
            session,
            ctx,
            space_id=ctx.public_space_id,
            status="draft",
            owner_id=ctx.current_user_id,
        ).id
        if fresh
        else ctx.doc_draft_id
    )
    return PreparedRequest(
        f"/api/v1/kb/docs/{did}/submit",
        json={"comment": "矩阵提交发布"},
        headers=_idem_header(ctx, "kb-doc-sub"),
    )


def _prep_kb_doc_versions_list(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/docs/{ctx.doc_published_id}/versions")


def _prep_kb_doc_versions_create(
    session: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    did = (
        _mint_kb_page(session, ctx, space_id=ctx.public_space_id, status="draft").id
        if fresh
        else ctx.doc_draft_id
    )
    return PreparedRequest(
        f"/api/v1/kb/docs/{did}/versions",
        json={
            "contentMd": f"# 修订内容 {ctx.next_seq()}",
            "changeNote": "矩阵新增版本",
        },
        headers=_idem_header(ctx, "kb-doc-ver"),
    )


def _prep_kb_entity_pages(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/entity-pages/Store/{ctx.store_a_id}")


def _prep_kb_expiring(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/expiring?days=30")


def _prep_kb_folder_patch(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/kb/folders/{ctx.folder_id}",
        json={"name": f"P4标准目录-{ctx.next_seq()}"},
        headers=_idem_header(ctx, "kb-folder-patch"),
    )


def _prep_kb_graph(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/graph")


def _prep_kb_index_rebuild(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/kb/index/rebuild",
        json={"spaceId": str(ctx.public_space_id)},
        headers=_idem_header(ctx, "kb-idx"),
    )


def _prep_kb_lint_findings_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/lint-findings")


def _prep_kb_lint_finding_dismiss(
    session: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    fid = (
        _mint_lint_finding(session, ctx, space_id=ctx.public_space_id).id
        if fresh
        else ctx.lint_finding_id
    )
    return PreparedRequest(
        f"/api/v1/kb/lint-findings/{fid}/dismiss",
        json={"reason": "矩阵忽略体检告警"},
        headers=_idem_header(ctx, "kb-lint-dis"),
    )


def _prep_kb_lint_runs_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/kb/lint-runs",
        json={"spaceId": str(ctx.public_space_id)},
        headers=_idem_header(ctx, "kb-lint-run"),
    )


def _prep_kb_personal_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/personal/{ctx.current_user_id}")


def _prep_kb_personal_files_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    encoded = base64.b64encode(f"p4m-personal-{seq}".encode()).decode("ascii")
    return PreparedRequest(
        f"/api/v1/kb/personal/{ctx.current_user_id}/files",
        json={
            "title": f"个人证书-{seq}",
            "category": "certificate",
            "fileName": f"cert-{seq}.txt",
            "contentType": "text/plain",
            "contentBase64": encoded,
        },
        headers=_idem_header(ctx, "kb-pf-create"),
    )


def _prep_kb_personal_file_download(
    session: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    if fresh:
        rec = _mint_personal_file(session, ctx, employee_user_id=ctx.current_user_id)
        fid = rec.id
    else:
        fid = ctx.personal_file_id
    return PreparedRequest(
        f"/api/v1/kb/personal/{ctx.current_user_id}/files/{fid}/download",
        json={"reason": "矩阵本人下载"},
        headers=_idem_header(ctx, "kb-pf-dl"),
    )


def _prep_kb_qa_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/qa")


def _prep_kb_qa_suggest(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/kb/qa/suggest",
        json={
            "spaceId": str(ctx.public_space_id),
            "question": f"如何核对亚马逊结算单 #{seq}？",
            "answerMd": "使用确定性对账引擎核对结算行与订单。",
            "pageId": str(ctx.doc_published_id),
        },
        headers=_idem_header(ctx, "kb-qa-sug"),
    )


def _prep_kb_reviews_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/reviews")


def _prep_kb_review_decide(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    rid = (
        _mint_kb_review(
            session, ctx, space_id=ctx.public_space_id, submitted_by=ctx.other_user_id
        ).id
        if fresh
        else ctx.review_id
    )
    return PreparedRequest(
        f"/api/v1/kb/reviews/{rid}/decide",
        json={"decision": "approve", "comment": "矩阵批准发布"},
        headers=_idem_header(ctx, "kb-rev-dec"),
    )


def _prep_kb_search(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/search?q=亚马逊")


def _prep_kb_spaces_list(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/kb/spaces")


def _prep_kb_space_get(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/kb/spaces/{ctx.public_space_id}")


def _prep_kb_space_acl_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/kb/spaces/{ctx.public_space_id}/acl",
        json={
            "viewRoles": [],
            "editRoles": [],
            "downloadRoles": [],
            "financeOnly": False,
            "visibility": "public",
            "sensitivity": "normal",
        },
        headers=_idem_header(ctx, "kb-acl"),
    )


def _prep_kb_space_folders_create(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/kb/spaces/{ctx.public_space_id}/folders",
        json={"name": f"矩阵子目录-{ctx.next_seq()}", "sortOrder": 10},
        headers=_idem_header(ctx, "kb-folder-create"),
    )


def _prep_kb_space_members_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/kb/spaces/{ctx.public_space_id}/members",
        json={"members": [str(ctx.admin_user_id)]},
        headers=_idem_header(ctx, "kb-members"),
    )


def _prep_onboarding_ask(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/onboarding/ask",
        json={"question": "新人第一步应该查看什么文档？"},
    )


def _prep_onboarding_checklist_put(_s: Session, ctx: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/onboarding/checklists/{ctx.checklist_id}",
        json={
            "title": f"运营新人上手清单-{ctx.next_seq()}",
            "roleSlug": "operator",
            "items": [{"id": "step-1", "title": "查看店铺列表", "done": True}],
        },
        headers=_idem_header(ctx, "onb-put"),
    )


def _prep_onboarding_me(_s: Session, _c: SeedContext, _f: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/onboarding/me")


_DRIVER_DEFS: tuple[OperationDriver, ...] = (
    # --- Agent (56) ---
    OperationDriver(
        "GET",
        "/api/v1/agent/alerts",
        "AgentAlert",
        "AgentAlert.list",
        "agent_tool:read",
        "none",
        200,
        _prep_agent_alerts_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/alerts/{id}/ack",
        "AgentAlert",
        "AgentAlert.ack",
        "agent_tool:read",
        "low",
        200,
        _prep_agent_alert_ack,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/autonomy-policies",
        "AutonomyPolicy",
        "AutonomyPolicy.list",
        "agent_tool:read",
        "none",
        200,
        _prep_autonomy_policies_list,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/agent/autonomy-policies/{id}",
        "AutonomyPolicy",
        "AutonomyPolicy.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_autonomy_policy_patch,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/agent/budgets",
        "AgentBudget",
        "AgentBudget.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_budgets_put,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/daily-summary",
        "AgentSuggestion",
        "AgentSuggestion.daily_summary",
        "agent_suggestion:read",
        "none",
        200,
        _prep_daily_summary,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/definitions",
        "AgentDefinition",
        "AgentDefinition.list",
        "agent_tool:read",
        "none",
        200,
        _prep_definitions_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/definitions",
        "AgentDefinition",
        "AgentDefinition.create",
        "agent_tool:create",
        "critical",
        201,
        _prep_definitions_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/definitions/{id}",
        "AgentDefinition",
        "AgentDefinition.get",
        "agent_tool:read",
        "none",
        200,
        _prep_definition_get,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/agent/definitions/{id}",
        "AgentDefinition",
        "AgentDefinition.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_definition_patch,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/agent/definitions/{id}/tools",
        "AgentDefinition",
        "AgentDefinition.set_tools",
        "agent_tool:write",
        "critical",
        200,
        _prep_definition_tools_put,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/delegations",
        "Delegation",
        "Delegation.list",
        "audit_log:read",
        "none",
        200,
        _prep_delegations_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/evals",
        "EvalRun",
        "EvalRun.list",
        "agent_tool:read",
        "none",
        200,
        _prep_evals_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/evals",
        "EvalRun",
        "EvalRun.create",
        "agent_tool:write",
        "low",
        201,
        _prep_evals_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/evals/{id}/cases",
        "EvalRun",
        "EvalRun.read_cases",
        "agent_tool:read",
        "none",
        200,
        _prep_eval_cases_get,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/inbox",
        "AgentInbox",
        "AgentInbox.list",
        "agent_tool:read",
        "none",
        200,
        _prep_inbox_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/inbox",
        "AgentInbox",
        "AgentInbox.create",
        "agent_tool:read",
        "low",
        200,
        _prep_inbox_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/mcp-servers",
        "McpServer",
        "McpServer.list",
        "agent_tool:read",
        "none",
        200,
        _prep_mcp_servers_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/mcp-servers",
        "McpServer",
        "McpServer.create",
        "agent_tool:write",
        "critical",
        201,
        _prep_mcp_servers_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/mcp-servers/{id}/import",
        "McpServer",
        "McpServer.import",
        "agent_tool:write",
        "critical",
        200,
        _prep_mcp_server_import,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/mode",
        "AgentMode",
        "AgentMode.list",
        "authenticated",
        "none",
        200,
        _prep_agent_mode_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/agent/mode",
        "AgentMode",
        "AgentMode.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_agent_mode_put,
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/model-config",
        "ModelConfig",
        "ModelConfig.list",
        "agent_tool:read",
        "none",
        200,
        _prep_model_config_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/agent/model-config",
        "ModelConfig",
        "ModelConfig.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_model_config_put,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/model-config/test",
        "ModelConfig",
        "ModelConfig.test",
        "agent_tool:write",
        "low",
        200,
        _prep_model_config_test,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/prompts",
        "PromptVersion",
        "PromptVersion.list",
        "agent_tool:read",
        "none",
        200,
        _prep_prompts_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/prompts",
        "PromptVersion",
        "PromptVersion.create",
        "agent_tool:write",
        "critical",
        201,
        _prep_prompts_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/runs",
        "AgentRun",
        "AgentRun.list",
        "agent_tool:read",
        "none",
        200,
        _prep_runs_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/runs",
        "AgentRun",
        "AgentRun.create",
        "system:read",
        "none",
        200,
        _prep_runs_create,
        ai_mode_off_blocked=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/runs/{id}",
        "AgentRun",
        "AgentRun.get",
        "agent_tool:read",
        "none",
        200,
        _prep_run_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/runs/{id}/cancel",
        "AgentRun",
        "AgentRun.cancel",
        "authenticated",
        "critical",
        200,
        _prep_run_cancel,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/runs/{id}/steps",
        "AgentRun",
        "AgentRun.read_steps",
        "agent_tool:read",
        "none",
        200,
        _prep_run_steps_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/runs/{id}/suggestion-step",
        "AgentRun",
        "AgentRun.suggestion_step",
        "system:read",
        "medium",
        200,
        _prep_run_suggestion_step,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/scope-narrowing",
        "ScopeNarrowing",
        "ScopeNarrowing.list",
        "agent_tool:read",
        "none",
        200,
        _prep_scope_narrowing_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/agent/scope-narrowing",
        "ScopeNarrowing",
        "ScopeNarrowing.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_scope_narrowing_put,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/suggestions",
        "AgentSuggestion",
        "AgentSuggestion.list",
        "agent_suggestion:read",
        "none",
        200,
        _prep_suggestions_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/suggestions",
        "AgentSuggestion",
        "AgentSuggestion.create",
        "agent_suggestion:create",
        "medium",
        201,
        _prep_suggestions_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/suggestions/{id}/dismiss",
        "AgentSuggestion",
        "AgentSuggestion.dismiss",
        "agent_suggestion:read",
        "critical",
        200,
        _prep_suggestion_dismiss,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/suggestions/{id}/undo",
        "AgentSuggestion",
        "AgentSuggestion.undo",
        "agent_suggestion:create",
        "critical",
        200,
        _prep_suggestion_undo,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/tasks",
        "AgentTask",
        "AgentTask.list",
        "agent_tool:read",
        "none",
        200,
        _prep_tasks_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/tasks",
        "AgentTask",
        "AgentTask.create",
        "agent_tool:create",
        "critical",
        201,
        _prep_tasks_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/tasks/{id}",
        "AgentTask",
        "AgentTask.get",
        "agent_tool:read",
        "none",
        200,
        _prep_task_get,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/agent/tasks/{id}",
        "AgentTask",
        "AgentTask.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_task_patch,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/threads",
        "AgentThread",
        "AgentThread.list",
        "agent_tool:read",
        "none",
        200,
        _prep_threads_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/threads",
        "AgentThread",
        "AgentThread.create",
        "system:read",
        "none",
        201,
        _prep_threads_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/threads/{id}/messages",
        "AgentThread",
        "AgentThread.read_messages",
        "agent_tool:read",
        "none",
        200,
        _prep_thread_messages_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/threads/{id}/messages",
        "AgentThread",
        "AgentThread.messages",
        "system:read",
        "none",
        200,
        _prep_thread_messages_post,
        ai_mode_off_blocked=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/tools",
        "AgentTool",
        "AgentTool.list",
        "agent_tool:read",
        "none",
        200,
        _prep_tools_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/tools",
        "AgentTool",
        "AgentTool.create",
        "agent_tool:create",
        "critical",
        201,
        _prep_tools_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/tools/{id}",
        "AgentTool",
        "AgentTool.get",
        "agent_tool:read",
        "none",
        200,
        _prep_tool_get,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/agent/tools/{id}",
        "AgentTool",
        "AgentTool.update",
        "agent_tool:write",
        "critical",
        200,
        _prep_tool_patch,
    ),
    OperationDriver(
        "POST",
        "/api/v1/agent/tools/{id}/test",
        "AgentTool",
        "AgentTool.test",
        "agent_tool:write",
        "low",
        200,
        _prep_tool_test,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/trust",
        "AgentTrust",
        "AgentTrust.list",
        "agent_tool:read",
        "none",
        200,
        _prep_trust_get,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/usage/calls",
        "LlmCall",
        "LlmCall.list",
        "agent_tool:read",
        "none",
        200,
        _prep_usage_calls_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/usage/calls/{id}",
        "LlmCall",
        "LlmCall.get",
        "agent_tool:read",
        "none",
        200,
        _prep_usage_call_get,
    ),
    OperationDriver(
        "GET",
        "/api/v1/agent/usage/summary",
        "LlmUsage",
        "LlmUsage.list",
        "agent_tool:read",
        "none",
        200,
        _prep_usage_summary_get,
    ),
    # --- Integrations (13) ---
    OperationDriver(
        "GET",
        "/api/v1/integrations/connectors",
        "Connector",
        "Connector.list",
        "integration:read",
        "none",
        200,
        _prep_connectors_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/imports",
        "IngestBatch",
        "IngestBatch.create",
        "integration:import",
        "medium",
        201,
        _prep_integrations_imports_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/imports/{id}/confirm",
        "IngestBatch",
        "IngestBatch.confirm",
        "integration:import",
        "medium",
        200,
        _prep_integrations_import_confirm,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/imports/{id}/preview",
        "IngestBatch",
        "IngestBatch.preview",
        "integration:import",
        "low",
        200,
        _prep_integrations_import_preview,
    ),
    OperationDriver(
        "GET",
        "/api/v1/integrations/ledger-targets/{target}",
        "LedgerTarget",
        "LedgerTarget.get",
        "integration:read",
        "none",
        200,
        _prep_ledger_target_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/integrations/ledger-targets/{target}",
        "LedgerTarget",
        "LedgerTarget.update",
        "integration:write",
        "critical",
        200,
        _prep_ledger_target_put,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/ledger-targets/{target}/test",
        "LedgerTarget",
        "LedgerTarget.test",
        "integration:write",
        "low",
        200,
        _prep_ledger_target_test,
    ),
    OperationDriver(
        "GET",
        "/api/v1/integrations/logs",
        "IntegrationLog",
        "IntegrationLog.list",
        "integration:read",
        "none",
        200,
        _prep_integrations_logs_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/integrations/platform-auths",
        "PlatformAuth",
        "PlatformAuth.list",
        "integration:read",
        "none",
        200,
        _prep_platform_auths_list,
    ),
    OperationDriver(
        "DELETE",
        "/api/v1/integrations/platform-auths/{platform}",
        "PlatformAuth",
        "PlatformAuth.delete",
        "integration:write",
        "critical",
        200,
        _prep_platform_auth_delete,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/platform-auths/{platform}/connect",
        "PlatformAuth",
        "PlatformAuth.connect",
        "integration:write",
        "critical",
        200,
        _prep_platform_auth_connect,
    ),
    OperationDriver(
        "GET",
        "/api/v1/integrations/sync-jobs",
        "SyncJob",
        "SyncJob.list",
        "integration:read",
        "none",
        200,
        _prep_sync_jobs_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/integrations/sync-jobs",
        "SyncJob",
        "SyncJob.create",
        "integration:write",
        "low",
        200,
        _prep_sync_jobs_create,
    ),
    # --- KB (32) ---
    OperationDriver(
        "POST",
        "/api/v1/kb/compile-runs",
        "KbCompileRun",
        "KbCompileRun.create",
        "document:write",
        "low",
        200,
        _prep_kb_compile_runs_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/compile-runs/{id}",
        "KbCompileRun",
        "KbCompileRun.get",
        "document:read",
        "none",
        200,
        _prep_kb_compile_run_get,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/docs",
        "KnowledgePage",
        "KnowledgePage.list",
        "document:read",
        "none",
        200,
        _prep_kb_docs_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/docs",
        "KnowledgePage",
        "KnowledgePage.create",
        "document:create",
        "medium",
        201,
        _prep_kb_docs_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/docs/{id}",
        "KnowledgePage",
        "KnowledgePage.get",
        "document:read",
        "none",
        200,
        _prep_kb_doc_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/docs/{id}/archive",
        "KnowledgePage",
        "KnowledgePage.archive",
        "document:write",
        "critical",
        200,
        _prep_kb_doc_archive,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/docs/{id}/attachments",
        "KnowledgePage",
        "KnowledgePage.attachments",
        "document:write",
        "medium",
        200,
        _prep_kb_doc_attachments,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/docs/{id}/sources",
        "KnowledgePage",
        "KnowledgePage.read_sources",
        "document:read",
        "none",
        200,
        _prep_kb_doc_sources,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/docs/{id}/submit",
        "KnowledgePage",
        "KnowledgePage.submit",
        "document:submit",
        "high",
        200,
        _prep_kb_doc_submit,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/docs/{id}/versions",
        "KnowledgePage",
        "KnowledgePage.read_versions",
        "document:read",
        "none",
        200,
        _prep_kb_doc_versions_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/docs/{id}/versions",
        "KnowledgePage",
        "KnowledgePage.versions",
        "document:write",
        "medium",
        200,
        _prep_kb_doc_versions_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/entity-pages/{type}/{id}",
        "KnowledgePage",
        "KnowledgePage.get",
        "authenticated",
        "none",
        200,
        _prep_kb_entity_pages,
        scope_mode="entity_page_store",
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/expiring",
        "KbIndex",
        "KbIndex.list",
        "document:read",
        "none",
        200,
        _prep_kb_expiring,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/kb/folders/{id}",
        "KbSpace",
        "KbSpace.update",
        "document:write",
        "medium",
        200,
        _prep_kb_folder_patch,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/graph",
        "KbIndex",
        "KbIndex.list",
        "document:read",
        "none",
        200,
        _prep_kb_graph,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/index/rebuild",
        "KbIndex",
        "KbIndex.rebuild",
        "document:write",
        "low",
        200,
        _prep_kb_index_rebuild,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/lint-findings",
        "KbLintFinding",
        "KbLintFinding.list",
        "document:read",
        "none",
        200,
        _prep_kb_lint_findings_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/lint-findings/{id}/dismiss",
        "KbLintFinding",
        "KbLintFinding.dismiss",
        "document:write",
        "low",
        200,
        _prep_kb_lint_finding_dismiss,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/lint-runs",
        "KbLintFinding",
        "KbLintFinding.create",
        "document:write",
        "low",
        200,
        _prep_kb_lint_runs_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/personal/{employeeId}",
        "PersonalFile",
        "PersonalFile.get",
        "employee_record:read",
        "none",
        200,
        _prep_kb_personal_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/personal/{employeeId}/files",
        "PersonalFile",
        "PersonalFile.files",
        "employee_record:write",
        "critical",
        201,
        _prep_kb_personal_files_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/personal/{employeeId}/files/{id}/download",
        "PersonalFile",
        "PersonalFile.files_download",
        "employee_record:read",
        "critical",
        200,
        _prep_kb_personal_file_download,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/qa",
        "KnowledgeQa",
        "KnowledgeQa.list",
        "document:read",
        "none",
        200,
        _prep_kb_qa_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/qa/suggest",
        "KnowledgeQa",
        "KnowledgeQa.suggest",
        "document:create",
        "medium",
        200,
        _prep_kb_qa_suggest,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/reviews",
        "KnowledgePage",
        "KnowledgePage.list",
        "document:approve",
        "none",
        200,
        _prep_kb_reviews_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/reviews/{id}/decide",
        "KnowledgePage",
        "KnowledgePage.decide",
        "document:approve",
        "critical",
        200,
        _prep_kb_review_decide,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/search",
        "KbIndex",
        "KbIndex.list",
        "document:read",
        "none",
        200,
        _prep_kb_search,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/spaces",
        "KbSpace",
        "KbSpace.list",
        "document:read",
        "none",
        200,
        _prep_kb_spaces_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/kb/spaces/{id}",
        "KbSpace",
        "KbSpace.get",
        "document:read",
        "none",
        200,
        _prep_kb_space_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/kb/spaces/{id}/acl",
        "KbSpace",
        "KbSpace.set_acl",
        "document:write",
        "critical",
        200,
        _prep_kb_space_acl_put,
    ),
    OperationDriver(
        "POST",
        "/api/v1/kb/spaces/{id}/folders",
        "KbSpace",
        "KbSpace.folders",
        "document:write",
        "medium",
        201,
        _prep_kb_space_folders_create,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/kb/spaces/{id}/members",
        "KbSpace",
        "KbSpace.set_members",
        "document:write",
        "critical",
        200,
        _prep_kb_space_members_put,
    ),
    # --- Onboarding (3) ---
    OperationDriver(
        "POST",
        "/api/v1/onboarding/ask",
        "OnboardingChecklist",
        "OnboardingChecklist.ask",
        "document:read",
        "none",
        200,
        _prep_onboarding_ask,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/onboarding/checklists/{id}",
        "OnboardingChecklist",
        "OnboardingChecklist.set_checklists",
        "document:write",
        "critical",
        200,
        _prep_onboarding_checklist_put,
    ),
    OperationDriver(
        "GET",
        "/api/v1/onboarding/me",
        "OnboardingChecklist",
        "OnboardingChecklist.read_me",
        "document:read",
        "none",
        200,
        _prep_onboarding_me,
    ),
)

OPERATION_DRIVERS: dict[tuple[str, str], OperationDriver] = {
    (d.method, d.path): d for d in _DRIVER_DEFS
}


def _discover_openapi_v1_and_p4(
    api_database: str,
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    app = create_app(api_database)
    spec = app.openapi()
    total_v1 = 0
    p4_routes: dict[tuple[str, str], dict[str, Any]] = {}
    for path, path_item in spec["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            if method not in path_item:
                continue
            total_v1 += 1
            if path.startswith(P4_PREFIXES):
                p4_routes[(method.upper(), path)] = path_item[method]["x-crosserp"]
    return total_v1, p4_routes


def _expected_outcome(
    driver: OperationDriver,
    role_permissions: frozenset[str],
    *,
    is_agent: bool,
    ai_enabled: bool,
) -> tuple[int, str | None]:
    if driver.permission != "authenticated" and driver.permission not in role_permissions:
        return 404, None
    if driver.scope_mode == "entity_page_store" and "report:read" not in role_permissions:
        return 404, None

    if is_agent and not ai_enabled and (driver.risk_tier != "none" or driver.ai_mode_off_blocked):
        if driver.early_critical_agent_guard:
            return 403, "AI_AUTONOMY_CAPPED"
        return 409, "AI_MODE_OFF"
    if not is_agent and not ai_enabled and driver.ai_mode_off_blocked:
        return 409, "AI_MODE_OFF"
    if is_agent and ai_enabled and driver.risk_tier == "critical":
        return 403, "AI_AUTONOMY_CAPPED"
    return driver.success_status, None


def _send(client: TestClient, method: str, req: PreparedRequest) -> Any:
    kwargs: dict[str, Any] = {}
    if req.json is not None:
        kwargs["json"] = req.json
    if req.headers is not None:
        kwargs["headers"] = req.headers
    return client.request(method, req.path, **kwargs)


def test_p4_operations_inventory_complete(api_database: str) -> None:
    """精确断言 /api/v1/ 共 458 个接口且 P4 全 104 个接口被完整覆盖且元数据精确匹配。"""
    total_v1, p4_routes = _discover_openapi_v1_and_p4(api_database)
    assert total_v1 == 535
    assert len(p4_routes) == 104
    assert len(_DRIVER_DEFS) == 104
    assert set(OPERATION_DRIVERS).isdisjoint(NON_APPLICABLE_OPERATIONS)
    assert set(OPERATION_DRIVERS) | set(NON_APPLICABLE_OPERATIONS) == set(p4_routes)
    for key, meta in p4_routes.items():
        assert meta["entity"], key
        assert meta["action"], key
        assert meta["permission"], key
        assert meta["riskTier"], key
        if key in OPERATION_DRIVERS:
            driver = OPERATION_DRIVERS[key]
            assert meta["entity"] == driver.entity, key
            assert meta["action"] == driver.action, key
            assert meta["permission"] == driver.permission, key
            assert meta["riskTier"] == driver.risk_tier, key


def test_p4_21_roles_and_ai_http_matrix(
    json_client: TestClient,
    api_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P4 全 104 接口 × 21 角色 × Human / Agent(normal) / Agent(off) 与委托权限收窄回归矩阵。"""
    app = cast(FastAPI, json_client.app)
    iam = IAMService(api_engine)
    expected_roles = {role.value for role in Role} | set(load_role_templates())
    assert len(expected_roles) == 21
    assert set(iam.roles) == expected_roles

    ai_state = {"enabled": True}

    def _patched_dispatcher_init(self: ActionDispatcher, *args: Any, **kwargs: Any) -> None:
        if not ai_state["enabled"]:
            kwargs["ai_enabled"] = False
            kwargs["ai_mode"] = "off"
        _ORIGINAL_DISPATCHER_INIT(self, *args, **kwargs)

    monkeypatch.setattr(ActionDispatcher, "__init__", _patched_dispatcher_init)

    with FakeOpenAISSE(reply_text="P4 矩阵确定性模型回复") as fake_sse:
        with Session(api_engine, expire_on_commit=False) as session, session.begin():
            ctx = _seed_context(session, fake_sse_base_url=fake_sse.base_url)
            seeded_users: dict[str, AppUser] = {}
            for slug in sorted(expected_roles):
                user = _create_role_user(
                    session,
                    username=f"p4m-{slug}",
                    role_slugs=(slug,),
                )
                seeded_users[slug] = user
                session.expunge(user)

        role_users: dict[str, tuple[AppUser, frozenset[str]]] = {
            slug: (user, iam.current_permissions(_make_principal(user, slug)))
            for slug, user in seeded_users.items()
        }

        # 矩阵测试的 21 个预设用户建好后角色/权限覆盖不再变化：
        # 缓存 _refresh_roles 与固定用户 current_permissions 快照，
        # 避免单次 dispatch/run 中对 400+ 权限循环触发全量 SQLite 查询。
        _orig_refresh_roles = IAMService._refresh_roles
        _orig_current_perms = IAMService.current_permissions
        _refreshed_iam_ids: set[int] = set()
        _cached_user_perms: dict[UUID, frozenset[str]] = {
            user.id: perms for user, perms in role_users.values()
        }

        def _fast_refresh_roles(self: IAMService) -> None:
            iam_key = id(self)
            if iam_key in _refreshed_iam_ids and self.roles:
                return
            _orig_refresh_roles(self)
            _refreshed_iam_ids.add(iam_key)

        def _fast_current_perms(self: IAMService, principal: Principal) -> frozenset[str]:
            eff = principal.effective_user_id
            if eff is not None and eff in _cached_user_perms and not principal.permissions:
                return _cached_user_perms[eff]
            return _orig_current_perms(self, principal)

        monkeypatch.setattr(IAMService, "_refresh_roles", _fast_refresh_roles)
        monkeypatch.setattr(IAMService, "current_permissions", _fast_current_perms)

        # 1) 未登录全部 104 接口返回 401 AUTH_REQUIRED
        _set_principal(app, monkeypatch, None)
        fallback_reqs: dict[tuple[str, str], PreparedRequest] = {}
        with Session(api_engine) as session:
            for key, driver in OPERATION_DRIVERS.items():
                req = driver.prepare(session, ctx, False)
                fallback_reqs[key] = req
                resp = _send(json_client, driver.method, req)
                assert resp.status_code == 401, (driver.method, driver.path, resp.text)
                assert resp.json()["code"] == "AUTH_REQUIRED"

        # 2) 21 角色 × Human 与 Agent(ai_mode=normal) 遍历全 104 接口
        for slug in sorted(expected_roles):
            user, perms = role_users[slug]
            ctx.current_user_id = user.id
            ctx.current_role_slug = slug
            for is_agent in (False, True):
                principal = _make_principal(user, slug, agent=is_agent)
                _set_principal(app, monkeypatch, principal)
                for key, driver in OPERATION_DRIVERS.items():
                    expected_status, expected_code = _expected_outcome(
                        driver, perms, is_agent=is_agent, ai_enabled=True
                    )
                    needs_fresh = expected_status != 404
                    undo_before = 0
                    if needs_fresh:
                        with Session(api_engine) as session, session.begin():
                            req = driver.prepare(session, ctx, True)
                            if is_agent and driver.risk_tier == "medium":
                                undo_before = int(
                                    session.scalar(select(func.count()).select_from(AgentUndo)) or 0
                                )
                    else:
                        req = fallback_reqs[key]

                    resp = _send(json_client, driver.method, req)
                    assert resp.status_code == expected_status, (
                        slug,
                        is_agent,
                        driver.method,
                        driver.path,
                        resp.status_code,
                        resp.text,
                    )
                    if expected_code == "AI_AUTONOMY_CAPPED":
                        assert resp.json()["code"] == "AI_AUTONOMY_CAPPED", resp.json()
                    elif expected_status in {200, 201, 202}:
                        if is_agent and driver.risk_tier == "medium":
                            with Session(api_engine) as check:
                                undo_after = int(
                                    check.scalar(select(func.count()).select_from(AgentUndo)) or 0
                                )
                            assert undo_after >= undo_before + 1, (slug, driver.method, driver.path)
                        elif is_agent and driver.risk_tier == "high":
                            payload = resp.json()
                            assert payload["applied"] is False, (driver.path, payload)
                            assert payload.get("approvalId"), (driver.path, payload)
                            assert (payload.get("state") or payload.get("status")) in {
                                "awaiting_initiator",
                                "pending",
                            }, (driver.path, payload)

        # 3) AI 关闭态（ai_mode="off"）：
        #    Agent 对非只读动作（risk_tier != "none"）及对话/运行入口返回 409 AI_MODE_OFF；
        #    只读接口（risk_tier == "none" 且非运行发起入口）不被阻断；
        #    Human 在对话/运行入口也返回 409 AI_MODE_OFF。
        admin_user, _admin_perms = role_users[Role.ADMIN.value]
        ctx.current_user_id = admin_user.id
        ctx.current_role_slug = Role.ADMIN.value
        admin_agent = _make_principal(admin_user, Role.ADMIN.value, agent=True)
        admin_human = _make_principal(admin_user, Role.ADMIN.value, agent=False)

        with Session(api_engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_user.id)
        ai_state["enabled"] = False

        _set_principal(app, monkeypatch, admin_agent)
        for key, driver in OPERATION_DRIVERS.items():
            with Session(api_engine) as session, session.begin():
                req = driver.prepare(session, ctx, True)
            resp = _send(json_client, driver.method, req)
            if driver.early_critical_agent_guard:
                assert resp.status_code == 403, (key, resp.status_code, resp.text)
                assert resp.json()["code"] == "AI_AUTONOMY_CAPPED", resp.json()
            elif driver.risk_tier != "none" or driver.ai_mode_off_blocked:
                assert resp.status_code == 409, (key, resp.status_code, resp.text)
                assert resp.json()["code"] == "AI_MODE_OFF", resp.json()
            else:
                assert resp.status_code == driver.success_status, (key, resp.status_code, resp.text)

        degraded_off = json_client.put(
            "/api/v1/agent/mode",
            json={"mode": "degraded", "reason": "off态尝试切换degraded"},
            headers=_idem_header(ctx, "mode-off-degraded"),
        )
        assert degraded_off.status_code == 409 and degraded_off.json()["code"] == "AI_MODE_OFF"

        # Human 在 ai_mode="off" 下调用对话/运行入口同样拦截 409 AI_MODE_OFF
        _set_principal(app, monkeypatch, admin_human)
        for blocked_key in (
            ("POST", "/api/v1/agent/runs"),
            ("POST", "/api/v1/agent/threads/{id}/messages"),
        ):
            blocked_driver = OPERATION_DRIVERS[blocked_key]
            with Session(api_engine) as session, session.begin():
                req = blocked_driver.prepare(session, ctx, True)
            blocked_resp = _send(json_client, blocked_driver.method, req)
            assert blocked_resp.status_code == 409, (blocked_key, blocked_resp.text)
            assert blocked_resp.json()["code"] == "AI_MODE_OFF", blocked_resp.json()

        # 恢复 ai_mode="normal"
        with Session(api_engine) as session, session.begin():
            set_ai_mode(session, "normal", updated_by=admin_user.id)
        ai_state["enabled"] = True

        # 4) 委托权限收窄（represented_permissions）：仅放行显式委托集合
        narrowed_agent = _make_principal(
            admin_user,
            Role.ADMIN.value,
            agent=True,
            represented_permissions=frozenset({"document:read", "integration:read"}),
        )
        _set_principal(app, monkeypatch, narrowed_agent)
        assert json_client.get("/api/v1/kb/spaces").status_code == 200
        assert json_client.get("/api/v1/integrations/connectors").status_code == 200
        assert json_client.get("/api/v1/agent/tools").status_code == 404
        assert json_client.get("/api/v1/agent/suggestions").status_code == 404
        assert (
            json_client.post(
                "/api/v1/kb/docs",
                json={"spaceId": str(ctx.public_space_id), "title": "越权新建"},
                headers=_idem_header(ctx, "narrow-kb-doc"),
            ).status_code
            == 404
        )


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_line = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_line = line[5:].strip()
        if event_name and data_line:
            events.append((event_name, json.loads(data_line)))
    return events


def test_p4_multipart_sse_and_scope_isolation(
    json_client: TestClient,
    api_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """专项校验 multipart 上传、SSE 流式问答、跨人线程/档案/空间隔离、自审拦截与不可自恢。"""
    app = cast(FastAPI, json_client.app)

    with FakeOpenAISSE(reply_text="流式SSE确定性回复") as fake_sse:
        with Session(api_engine, expire_on_commit=False) as session, session.begin():
            ctx = _seed_context(session, fake_sse_base_url=fake_sse.base_url)
            admin_user = _create_role_user(session, username="p4iso-admin", role_slugs=("admin",))
            op_a = _create_role_user(session, username="p4iso-op-a", role_slugs=("operator",))
            op_b = _create_role_user(session, username="p4iso-op-b", role_slugs=("operator",))
            dept_mgr = _create_role_user(
                session, username="p4iso-dept", role_slugs=("department_manager",)
            )
            hr_user = _create_role_user(session, username="p4iso-hr", role_slugs=("hr_admin",))
            owner_mgr = _create_role_user(
                session, username="p4iso-owner", role_slugs=("owner_manager",)
            )

            thread_a = _mint_thread(session, ctx, owner_id=op_a.id)
            run_a = _mint_run(session, ctx, owner_id=op_a.id, thread_id=thread_a.id)
            pfile_a = _mint_personal_file(session, ctx, employee_user_id=op_a.id)
            review_by_owner = _mint_kb_review(
                session, ctx, space_id=ctx.public_space_id, submitted_by=owner_mgr.id
            )
            for u in (admin_user, op_a, op_b, dept_mgr, hr_user, owner_mgr):
                session.expunge(u)
            thread_a_id = thread_a.id
            run_a_id = run_a.id
            pfile_a_id = pfile_a.id
            review_owner_id = review_by_owner.id

        # 1) multipart/form-data 4 个文件上传接口（Human 正常上传 + Agent 拦截检验）
        _set_principal(app, monkeypatch, _make_principal(admin_user, "admin", agent=False))
        mp_import = json_client.post(
            "/api/v1/integrations/imports",
            files={"file": ("orders.csv", b"order_id,sku,amount\nO1,SKU1,10.00\n", "text/csv")},
            data={"meta": json.dumps({"platform": "lingxing", "kind": "orders"})},
            headers=_idem_header(ctx, "iso-mp-imp"),
        )
        assert mp_import.status_code == 201, mp_import.text

        mp_inbox = json_client.post(
            "/api/v1/agent/inbox",
            files={"file": ("receipt.txt", b"INV-9988 total CNY 99.00", "text/plain")},
            data={"meta": json.dumps({"docKind": "invoice"})},
            headers=_idem_header(ctx, "iso-mp-inbox"),
        )
        assert mp_inbox.status_code == 200, mp_inbox.text

        mp_att = json_client.post(
            f"/api/v1/kb/docs/{ctx.doc_draft_id}/attachments",
            files={"file": ("guide.txt", b"kb attachment content", "text/plain")},
            headers=_idem_header(ctx, "iso-mp-att"),
        )
        assert mp_att.status_code == 200, mp_att.text

        mp_pf = json_client.post(
            f"/api/v1/kb/personal/{op_a.id}/files",
            files={"file": ("id_copy.txt", b"personal secret bytes", "text/plain")},
            data={"meta": json.dumps({"title": "入职证件", "category": "id_copy"})},
            headers=_idem_header(ctx, "iso-mp-pf"),
        )
        assert mp_pf.status_code == 201, mp_pf.text

        _set_principal(app, monkeypatch, _make_principal(admin_user, "admin", agent=True))
        mp_pf_agent = json_client.post(
            f"/api/v1/kb/personal/{op_a.id}/files",
            files={"file": ("agent_block.txt", b"blocked", "text/plain")},
            headers=_idem_header(ctx, "iso-mp-pf-ag"),
        )
        assert mp_pf_agent.status_code == 403 and mp_pf_agent.json()["code"] == "AI_AUTONOMY_CAPPED"

        # 2) SSE 流式问答：FakeOpenAISSE 返回 delta + done
        _set_principal(app, monkeypatch, _make_principal(admin_user, "admin", agent=False))
        admin_thread_resp = json_client.post(
            "/api/v1/agent/threads",
            json={"title": "SSE流测试线程"},
            headers=_idem_header(ctx, "iso-sse-th"),
        )
        assert admin_thread_resp.status_code == 201, admin_thread_resp.text
        admin_thread_id = admin_thread_resp.json()["id"]

        sse_resp = json_client.post(
            f"/api/v1/agent/threads/{admin_thread_id}/messages",
            json={
                "content": "请流式总结测试结果",
                "initiator": {"userId": str(admin_user.id), "role": "admin"},
                "stream": True,
            },
            headers={"Accept": "text/event-stream", **_idem_header(ctx, "iso-sse-msg")},
        )
        assert sse_resp.status_code == 200, sse_resp.text
        assert "text/event-stream" in sse_resp.headers["content-type"]
        events = _parse_sse(sse_resp.text)
        assert any(name == "delta" for name, _ in events)
        done_events = [payload for name, payload in events if name == "done"]
        assert len(done_events) == 1 and "流式SSE确定性回复" in done_events[0]["answer"]

        # 3) 跨人线程/运行隔离：op_b 访问 op_a 的线程与运行均返 404
        _set_principal(app, monkeypatch, _make_principal(op_b, "operator", agent=False))
        assert json_client.get(f"/api/v1/agent/threads/{thread_a_id}/messages").status_code == 404
        assert json_client.get(f"/api/v1/agent/runs/{run_a_id}").status_code == 404
        assert json_client.get(f"/api/v1/agent/runs/{run_a_id}/steps").status_code == 404
        assert (
            json_client.post(
                f"/api/v1/agent/runs/{run_a_id}/cancel",
                json={"reason": "越权取消"},
                headers=_idem_header(ctx, "iso-cross-cancel"),
            ).status_code
            == 404
        )

        # 4) 跨人个人档案隔离：department_manager 查他人返 404，hr_admin 查他人返 200
        _set_principal(
            app, monkeypatch, _make_principal(dept_mgr, "department_manager", agent=False)
        )
        assert json_client.get(f"/api/v1/kb/personal/{op_a.id}").status_code == 404
        assert (
            json_client.post(
                f"/api/v1/kb/personal/{op_a.id}/files/{pfile_a_id}/download",
                json={"reason": "越权下载"},
                headers=_idem_header(ctx, "iso-dept-dl"),
            ).status_code
            == 404
        )
        assert json_client.get(f"/api/v1/kb/personal/{dept_mgr.id}").status_code == 200

        _set_principal(app, monkeypatch, _make_principal(hr_user, "hr_admin", agent=False))
        assert json_client.get(f"/api/v1/kb/personal/{op_a.id}").status_code == 200
        assert (
            json_client.post(
                f"/api/v1/kb/personal/{op_a.id}/files/{pfile_a_id}/download",
                json={"reason": "人事合规查阅"},
                headers=_idem_header(ctx, "iso-hr-dl"),
            ).status_code
            == 200
        )

        # 5) 无权知识空间与实体页双层权限隔离：operator 访问 restricted_space / finance_space 返 404
        _set_principal(app, monkeypatch, _make_principal(op_a, "operator", agent=False))
        assert json_client.get(f"/api/v1/kb/spaces/{ctx.restricted_space_id}").status_code == 404
        assert json_client.get(f"/api/v1/kb/spaces/{ctx.finance_space_id}").status_code == 404
        assert json_client.get(f"/api/v1/kb/docs/{ctx.doc_restricted_id}").status_code == 404
        # 实体页双层过滤：Store A 仅返回可见空间页面，不包含 restricted_space 下的页面
        ep_resp = json_client.get(f"/api/v1/kb/entity-pages/Store/{ctx.store_a_id}")
        assert ep_resp.status_code == 200, ep_resp.text
        ep_page_ids = {p["id"] for p in ep_resp.json()["pages"]}
        assert str(ctx.doc_published_id) in ep_page_ids
        assert str(ctx.doc_restricted_id) not in ep_page_ids

        # 6) 知识库发布禁止自审 (409 SELF_APPROVAL_FORBIDDEN)
        _set_principal(app, monkeypatch, _make_principal(owner_mgr, "owner_manager", agent=False))
        self_decide = json_client.post(
            f"/api/v1/kb/reviews/{review_owner_id}/decide",
            json={"decision": "approve", "comment": "尝试自审"},
            headers=_idem_header(ctx, "iso-self-rev"),
        )
        assert self_decide.status_code == 409
        assert self_decide.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

        # 7) Agent 不允许自行将 ai_mode 恢复为 normal
        _set_principal(app, monkeypatch, _make_principal(admin_user, "admin", agent=True))
        restore_resp = json_client.put(
            "/api/v1/agent/mode",
            json={"mode": "normal", "reason": "Agent尝试自恢复"},
            headers=_idem_header(ctx, "iso-agent-restore"),
        )
        assert restore_resp.status_code == 403
        assert restore_resp.json()["code"] == "AI_AUTONOMY_CAPPED"
