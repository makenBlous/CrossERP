"""P1 三路径一致性(人工 HTTP / Agent 委托 / 导入投射)与 FIX-2~5 / RF-3 回归锁定测试."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crosserp.api.routers import (
    catalog_brand,
    catalog_bundles,
    catalog_category,
    catalog_cost,
    catalog_dedup,
    catalog_ing_issue,
    catalog_ingest,
    catalog_ingest_project,
    catalog_ingest_rules,
    catalog_listing,
    catalog_mapping,
    catalog_sku,
    fin_exports,
    fin_feemap,
    fin_imports,
    fin_p3_funds,
    fin_profit,
    fin_recon,
    fin_reconissue,
    fin_ref,
    fin_rows,
    fin_settle,
    gl_cost_accounting,
    gl_periods_opening,
    gl_statements_fx,
    gl_vouchers,
    tax,
)
from crosserp.auth.roles import Role
from crosserp.catalog import ingest_project
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    ActionExecution,
    AgentUndo,
    AuditLog,
    Brand,
    Bundle,
    Category,
    EntityVersion,
    IamDataScopeRule,
    ImportBatch,
    Issue,
    Listing,
    MappingRule,
    RawRow,
    Sku,
    SkuCost,
    SkuMapping,
    Store,
    UserRole,
    Voucher,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

THREE_PATH_ACTIONS: frozenset[str] = frozenset(
    {
        "Sku.create",
        "Sku.update",
        "SkuCost.create",
        "Settlement.split_draft_voucher",
    }
)

TWO_PATH_ONLY_REASONS: dict[str, str] = {
    "Brand.create": "品牌主数据由人工或智能体在主数据目录直接维护, 不经业务文件批次投射",
    "Brand.update": "品牌属性修订走目录 PATCH 接口与乐观锁校验, 不经文件导入投射",
    "Brand.status": "品牌批量启停为目录运维命令, 不经数据导入投射",
    "Bundle.create": "组合装 BOM 需校验多组件构成, 由目录接口创建, 不经单行导入投射",
    "Bundle.update": "组合装组件变更走目录 PATCH 接口与版本校验, 不经文件导入投射",
    "Bundle.deactivate": "组合装作废为 critical 高危停用动作, 仅限人工 HTTP/Agent 阻断通道",
    "Category.create": "类目树节点创建由目录接口维护层级校验, 不经导入投射",
    "Category.update": "类目节点调整走目录 PATCH 接口, 不经导入投射",
    "Category.status": "类目批量启停为目录管理指令, 不经导入投射",
    "Sku.status": "SKU 批量启停为多 ID 运维指令, 仅走目录动作通道",
    "Listing.create": "Listing 上架主数据由目录或平台同步创建, 暂未在导入投射规则登记",
    "Listing.update": "Listing 负责人与状态调整走目录 PATCH 与店铺范围校验",
    "Listing.status": "Listing 批量上下架为多 ID 运维指令, 不走导入投射",
    "SkuMapping.create": "平台 SKU 映射创建由目录动作或映射建议写入, 不经通用导入投射",
    "SkuMapping.confirm": "映射确认涉及高风险生效审批闭环, 仅由人工/Agent 提交确认接口",
    "MappingRule.update": "列映射与导入映射规则版本更新走高风险审批修订, 不能由批次投射自身改写",
    "MappingRule.confirm": "费用映射确认直接影响结算归类与审批, 仅由确认接口触发",
    "FxRate.create": "期间汇率登记为高风险财务基准数据, 仅由人工/Agent 提交审批",
    "IngestBatch.create": "导入批次上传创建属于数据进入起点, 而非投射目标动作",
    "IngestBatch.project": "导入投射执行器本身, 不能递归作为被投射动作",
    "IngestBatch.supersede": "批次替代冲回为 critical 仅真人动作, 不能作为单行投射目标",
    "CleansingIssue.resolve": "清洗问题人工处置在投射前完成, 不经投射生成",
    "CleansingIssue.escalate": "清洗问题升级转交属于协同流程动作, 不经投射生成",
    "DedupCandidate.merge": "重复记录合并属于清洗去重阶段动作, 不经投射生成",
    "ReconRun.create": "发起对账运行为调度任务动作, 不经单行导入投射",
    "ReconIssue.resolve": "对账异常人工核销在对账阶段处理, 不经导入投射",
    "ReconIssue.draft_voucher": "对账异常生成草稿凭证由异常处置端点触发审批, 不走通用导入投射",
}

_P1_PREFIXES = ("/api/v1/catalog/", "/api/v1/ingest/", "/api/v1/finance/")

_P1_ROUTER_MODULES: tuple[ModuleType, ...] = (
    catalog_brand,
    catalog_bundles,
    catalog_category,
    catalog_cost,
    catalog_dedup,
    catalog_ing_issue,
    catalog_ingest,
    catalog_ingest_project,
    catalog_ingest_rules,
    catalog_listing,
    catalog_mapping,
    catalog_sku,
    fin_exports,
    fin_feemap,
    fin_imports,
    fin_profit,
    fin_recon,
    fin_reconissue,
    fin_ref,
    fin_rows,
    fin_settle,
)

# P3 总账/资金/税务模块共享 /api/v1/finance/ 前缀, 其写动作已由 test_p3_three_paths.py 100% 盘点.
_P3_SHARED_FINANCE_ROUTERS: tuple[ModuleType, ...] = (
    fin_p3_funds,
    gl_vouchers,
    gl_cost_accounting,
    gl_statements_fx,
    gl_periods_opening,
    tax,
)


def _router_operations(modules: tuple[ModuleType, ...]) -> set[tuple[str, str]]:
    """收集给定路由模块列表在 /api/v1 下的全部 (method, path) 操作集合."""
    operations: set[tuple[str, str]] = set()
    for mod in modules:
        for route in mod.router.routes:
            if not isinstance(route, APIRoute) or not route.methods:
                continue
            for method in route.methods:
                operations.add((method.lower(), "/api/v1" + route.path))
    return operations


def _p1_write_actions_from_openapi(database_url: str) -> set[str]:
    p1_ops = _router_operations(_P1_ROUTER_MODULES)
    p3_ops = _router_operations(_P3_SHARED_FINANCE_ROUTERS)
    overlap = p1_ops & p3_ops
    if overlap:
        raise RuntimeError(f"P1 与 P3 路由操作存在重叠: {sorted(overlap)}")

    app = create_app(database_url)
    try:
        paths: dict[str, Any] = app.openapi()["paths"]
        actions: set[str] = set()
        for path, operations in paths.items():
            if not path.startswith(_P1_PREFIXES):
                continue
            for method, operation in operations.items():
                if method not in {"post", "put", "patch", "delete"}:
                    continue
                x_meta = operation["x-crosserp"]
                if x_meta["riskTier"] == "none":
                    continue
                key = (method, path)
                if key in p1_ops:
                    actions.add(x_meta["action"])
                elif key in p3_ops:
                    continue
                else:
                    raise RuntimeError(
                        f"_P1_PREFIXES 下存在未归属 P1/P3 路由模块的写接口: "
                        f"{method.upper()} {path} ({x_meta['action']})"
                    )
        return actions
    finally:
        app.state.database_engine.dispose()


def _create_user_principal(
    engine,
    *,
    role: str,
    agent: bool = False,
    agent_id: str = "p1-three-path-agent",
) -> Principal:
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"tp-{uuid4().hex[:12]}",
            password="ThreePath-test-password-123",
            roles=(role,),
        )
        user_id = user.id
    return Principal(
        user_id=user_id,
        roles=frozenset({role}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"run-{uuid4().hex[:8]}" if agent else None,
    )


def _as_agent(principal: Principal, agent_id: str = "p1-three-path-agent") -> Principal:
    assert principal.user_id is not None
    return replace(
        principal,
        actor_type=ActorType.AGENT,
        agent_id=agent_id,
        on_behalf_of=principal.user_id,
        channel="mcp",
        run_id=f"run-{uuid4().hex[:8]}",
    )


def _as_human(principal: Principal) -> Principal:
    return replace(
        principal,
        actor_type=ActorType.HUMAN,
        agent_id=None,
        on_behalf_of=None,
        channel="web",
        run_id=None,
    )


def _switch_principal(client: TestClient, monkeypatch, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _seed_store(engine, name: str, *, marketplace: str = "US", currency: str = "USD") -> Store:
    store = Store(
        id=uuid4(), platform="amazon", marketplace=marketplace, name=name, currency=currency
    )
    with Session(engine) as session, session.begin():
        session.add(store)
        session.flush()
        session.expunge(store)
    return store


def _set_global_store_scope(
    engine, *, entity: str, store_ids: list[UUID], updated_by: UUID
) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(IamDataScopeRule).where(
                IamDataScopeRule.entity == entity,
                IamDataScopeRule.role_id.is_(None),
            )
        )
        values = [str(item) for item in store_ids]
        if existing is None:
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"scope-{entity}-{uuid4().hex[:6]}",
                    entity=entity,
                    scope_type="storeIds",
                    values=values,
                    updated_by=updated_by,
                    updated_at=now,
                )
            )
        else:
            existing.scope_type = "storeIds"
            existing.values = values
            existing.updated_at = now


def _seed_projection_batch(
    engine,
    *,
    owner_id: UUID,
    entity: str,
    action: str,
    row_payload: dict[str, Any],
) -> tuple[UUID, int]:
    now = datetime.now(UTC)
    rule_version = f"rv-{uuid4().hex[:10]}"
    with Session(engine) as session, session.begin():
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key=f"rk-{uuid4().hex[:10]}",
                rule_version=rule_version,
                kind=entity.lower(),
                body_json={"projection": {"entity": entity, "action": action}},
                status="active",
                verified=True,
                created_at=now,
            )
        )
        batch = ImportBatch(
            id=uuid4(),
            connector_id="three-path-test",
            connector_version="v1",
            file_name=f"{entity.lower()}-{uuid4().hex[:6]}.json",
            file_sha256=uuid4().hex + uuid4().hex,
            imported_at=now,
            row_count=1,
            status="cleansed",
            error_count=0,
            source="file",
            kind=entity.lower(),
            mapping_rule_version=rule_version,
            counts_json={},
            landed_count=1,
            valid_count=1,
            created_by=owner_id,
            received_at=now,
        )
        session.add(batch)
        session.flush()
        raw = RawRow(
            batch_id=batch.id,
            row_no=1,
            payload_json=row_payload,
            received_at=now,
        )
        session.add(raw)
        session.flush()
        return batch.id, raw.id


def _add_workflow_approver(engine, approval_type: str, approver_id: UUID) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )


def test_p1_write_actions_path_coverage_inventory(api_database: str) -> None:
    p1_actions = _p1_write_actions_from_openapi(api_database)
    registered_projections = {action for _entity, action in ingest_project._ACTION_DEFINITIONS}
    assert THREE_PATH_ACTIONS.issubset(registered_projections)
    assert THREE_PATH_ACTIONS.isdisjoint(TWO_PATH_ONLY_REASONS)
    for action, reason in TWO_PATH_ONLY_REASONS.items():
        assert isinstance(reason, str) and len(reason.strip()) >= 8, action
    covered = THREE_PATH_ACTIONS | set(TWO_PATH_ONLY_REASONS)
    assert p1_actions.issubset(covered), f"未覆盖 P1 写动作: {sorted(p1_actions - covered)}"
    unexpected = set(TWO_PATH_ONLY_REASONS) - p1_actions
    assert not unexpected, (
        f"TWO_PATH_ONLY_REASONS 包含未在 OpenAPI 注册的动作: {sorted(unexpected)}"
    )


def test_three_paths_sku_create_and_update_medium_consistency(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    allowed_store = _seed_store(api_engine, "允许店")
    blocked_store = _seed_store(api_engine, "越界店")
    admin_human = _create_user_principal(api_engine, role=Role.ADMIN.value, agent=False)
    admin_agent = _as_agent(admin_human)
    viewer_human = _create_user_principal(api_engine, role=Role.VIEWER.value, agent=False)
    viewer_agent = _as_agent(viewer_human)
    _set_global_store_scope(
        api_engine, entity="Sku", store_ids=[allowed_store.id], updated_by=admin_human.user_id
    )

    # 场景 A: 有权且在授权店铺范围内 -> Sku.create 三路径一致性
    _switch_principal(json_client, monkeypatch, admin_human)
    h_create = json_client.post(
        "/api/v1/catalog/skus",
        json={
            "storeId": str(allowed_store.id),
            "platformSku": "TP-H-1",
            "internalSku": "TP-INT-H-1",
            "title": "人工创建SKU",
            "active": True,
        },
        headers={"Idempotency-Key": "tp-sku-create-h"},
    )
    assert h_create.status_code == 201, h_create.text
    h_sku_id = h_create.json()["id"]

    _switch_principal(json_client, monkeypatch, admin_agent)
    a_create = json_client.post(
        "/api/v1/catalog/skus",
        json={
            "storeId": str(allowed_store.id),
            "platformSku": "TP-A-1",
            "internalSku": "TP-INT-A-1",
            "title": "Agent创建SKU",
            "active": True,
        },
        headers={"Idempotency-Key": "tp-sku-create-a"},
    )
    assert a_create.status_code == 201, a_create.text
    a_sku_id = a_create.json()["id"]

    p_sku_id = str(uuid4())
    batch_create_id, raw_create_id = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="Sku",
        action="Sku.create",
        row_payload={
            "id": p_sku_id,
            "storeId": str(allowed_store.id),
            "platformSku": "TP-P-1",
            "internalSku": "TP-INT-P-1",
            "title": "投射创建SKU",
            "active": True,
        },
    )
    _switch_principal(json_client, monkeypatch, admin_human)
    p_create = json_client.post(
        f"/api/v1/ingest/batches/{batch_create_id}/project",
        headers={"Idempotency-Key": "tp-sku-create-p"},
    )
    assert p_create.status_code == 200, p_create.text
    assert p_create.json()["status"] == "projected"

    with Session(api_engine) as fresh:
        for sku_id, expected_actor, is_proj in (
            (h_sku_id, "human", False),
            (a_sku_id, "agent", False),
            (p_sku_id, "human", True),
        ):
            row = fresh.get(Sku, UUID(sku_id))
            assert row is not None and row.store_id == allowed_store.id
            ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "Sku",
                    EntityVersion.entity_id == sku_id,
                    EntityVersion.action_id == "Sku.create",
                )
            )
            assert ver is not None and ver.version == 1
            assert ver.actor_type == expected_actor
            if expected_actor == "agent":
                assert ver.on_behalf_of == admin_agent.on_behalf_of
            if is_proj:
                assert ver.source_batch_id == batch_create_id
                assert ver.source_raw_row_id == raw_create_id
            audit = fresh.get(AuditLog, ver.audit_log_id)
            assert audit is not None and audit.actor_type == expected_actor
            undo = fresh.scalar(
                select(AgentUndo).where(
                    AgentUndo.entity_type == "Sku",
                    AgentUndo.entity_id == sku_id,
                    AgentUndo.action_version == 1,
                )
            )
            assert undo is not None

    # 场景 A: Sku.update 三路径一致性
    _switch_principal(json_client, monkeypatch, admin_human)
    h_update = json_client.patch(
        f"/api/v1/catalog/skus/{h_sku_id}",
        json={"title": "人工更新SKU", "expectedVersion": 1},
        headers={"Idempotency-Key": "tp-sku-update-h"},
    )
    assert h_update.status_code == 200, h_update.text
    assert h_update.json()["version"] == 2

    _switch_principal(json_client, monkeypatch, admin_agent)
    a_update = json_client.patch(
        f"/api/v1/catalog/skus/{a_sku_id}",
        json={"title": "Agent更新SKU", "expectedVersion": 1},
        headers={"Idempotency-Key": "tp-sku-update-a"},
    )
    assert a_update.status_code == 200, a_update.text
    assert a_update.json()["version"] == 2

    batch_update_id, raw_update_id = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="Sku",
        action="Sku.update",
        row_payload={
            "id": p_sku_id,
            "storeId": str(allowed_store.id),
            "title": "投射更新SKU",
            "active": True,
        },
    )
    _switch_principal(json_client, monkeypatch, admin_human)
    p_update = json_client.post(
        f"/api/v1/ingest/batches/{batch_update_id}/project",
        headers={"Idempotency-Key": "tp-sku-update-p"},
    )
    assert p_update.status_code == 200, p_update.text
    assert p_update.json()["status"] == "projected"

    with Session(api_engine) as fresh:
        for sku_id, expected_title, expected_actor, is_proj in (
            (h_sku_id, "人工更新SKU", "human", False),
            (a_sku_id, "Agent更新SKU", "agent", False),
            (p_sku_id, "投射更新SKU", "human", True),
        ):
            row = fresh.get(Sku, UUID(sku_id))
            assert row is not None and row.title == expected_title
            ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "Sku",
                    EntityVersion.entity_id == sku_id,
                    EntityVersion.action_id == "Sku.update",
                )
            )
            assert ver is not None and ver.version == 2
            assert ver.actor_type == expected_actor
            if is_proj:
                assert ver.source_batch_id == batch_update_id
                assert ver.source_raw_row_id == raw_update_id
            audit = fresh.get(AuditLog, ver.audit_log_id)
            assert audit is not None and audit.actor_type == expected_actor
            undo = fresh.scalar(
                select(AgentUndo).where(
                    AgentUndo.entity_type == "Sku",
                    AgentUndo.entity_id == sku_id,
                    AgentUndo.action_version == 2,
                )
            )
            assert undo is not None

    # 场景 B: 无权角色 (viewer) -> 三路径均拒绝 404, 业务表 0 新增 / 0 变更
    with Session(api_engine) as fresh:
        sku_count_before = fresh.scalar(select(func.count()).select_from(Sku))
    batch_viewer_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=viewer_human.user_id,
        entity="Sku",
        action="Sku.create",
        row_payload={
            "id": str(uuid4()),
            "storeId": str(allowed_store.id),
            "platformSku": "TP-V-1",
            "internalSku": "TP-INT-V-1",
            "title": "无权SKU",
            "active": True,
        },
    )
    for principal_item in (viewer_human, viewer_agent):
        _switch_principal(json_client, monkeypatch, principal_item)
        assert (
            json_client.post(
                "/api/v1/catalog/skus",
                json={
                    "storeId": str(allowed_store.id),
                    "platformSku": "TP-V-HTTP",
                    "internalSku": "TP-INT-V-HTTP",
                    "title": "无权",
                    "active": True,
                },
            ).status_code
            == 404
        )
        assert (
            json_client.patch(
                f"/api/v1/catalog/skus/{h_sku_id}",
                json={"title": "越权修改"},
            ).status_code
            == 404
        )
    _switch_principal(json_client, monkeypatch, viewer_human)
    assert json_client.post(f"/api/v1/ingest/batches/{batch_viewer_id}/project").status_code == 404

    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Sku)) == sku_count_before
        assert fresh.get(Sku, UUID(h_sku_id)).title == "人工更新SKU"

    # 场景 C: 跨出授权店铺范围 -> 三路径均拒绝, 业务表 0 新增 / 0 变更
    batch_oob_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="Sku",
        action="Sku.create",
        row_payload={
            "id": str(uuid4()),
            "storeId": str(blocked_store.id),
            "platformSku": "TP-OOB-P",
            "internalSku": "TP-INT-OOB-P",
            "title": "越界投射",
            "active": True,
        },
    )
    for principal_item in (admin_human, admin_agent):
        _switch_principal(json_client, monkeypatch, principal_item)
        oob_resp = json_client.post(
            "/api/v1/catalog/skus",
            json={
                "storeId": str(blocked_store.id),
                "platformSku": "TP-OOB",
                "internalSku": "TP-INT-OOB",
                "title": "越界",
                "active": True,
            },
        )
        assert oob_resp.status_code == 403
        assert oob_resp.json()["code"] == "DATA_SCOPE_DENIED"
    _switch_principal(json_client, monkeypatch, admin_human)
    p_oob = json_client.post(f"/api/v1/ingest/batches/{batch_oob_id}/project")
    assert p_oob.status_code == 403
    assert p_oob.json()["code"] == "DATA_SCOPE_DENIED"
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Sku)) == sku_count_before


def test_three_paths_sku_cost_high_risk_consistency(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    allowed_store = _seed_store(api_engine, "成本允许店")
    blocked_store = _seed_store(api_engine, "成本越界店")
    initiator_human = _create_user_principal(api_engine, role=Role.ADMIN.value, agent=False)
    initiator_agent = _as_agent(initiator_human)
    approver = _create_user_principal(api_engine, role=Role.FINANCE.value, agent=False)
    viewer = _create_user_principal(api_engine, role=Role.VIEWER.value, agent=False)

    now = datetime.now(UTC)
    with Session(api_engine) as session, session.begin():
        session.add_all(
            [
                Sku(
                    id=uuid4(),
                    store_id=allowed_store.id,
                    platform_sku="COST-P-OK",
                    internal_sku="COST-INT-OK",
                    title="成本SKU",
                    aliases_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
                Sku(
                    id=uuid4(),
                    store_id=blocked_store.id,
                    platform_sku="COST-P-OOB",
                    internal_sku="COST-INT-OOB",
                    title="越界成本SKU",
                    aliases_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
    _set_global_store_scope(
        api_engine,
        entity="SkuCost",
        store_ids=[allowed_store.id],
        updated_by=initiator_human.user_id,
    )

    # 1. 无可用审批人: Human 走 auto_effective 直接生效; Agent 走 awaiting_initiator 待本人确认
    _switch_principal(json_client, monkeypatch, initiator_human)
    h_auto = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": "COST-INT-OK",
            "period": "2026-01",
            "unitCost": {"amountMinor": 123456, "currency": "USD"},
            "source": "manual",
        },
        headers={"Idempotency-Key": "cost-h-auto"},
    )
    assert h_auto.status_code == 201, h_auto.text
    assert h_auto.json()["unitCost"] == {"amountMinor": 123456, "currency": "USD"}

    _switch_principal(json_client, monkeypatch, initiator_agent)
    a_wait = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": "COST-INT-OK",
            "period": "2026-02",
            "unitCost": {"amountMinor": 123456, "currency": "USD"},
            "source": "manual",
        },
        headers={"Idempotency-Key": "cost-a-wait"},
    )
    assert a_wait.status_code == 201, a_wait.text
    assert a_wait.json()["state"] == "awaiting_initiator"
    assert a_wait.json()["applied"] is False
    a_approval_id = a_wait.json()["approvalId"]

    # 路径3: Human 无审批规则 -> 投射应当直接生效落库 SkuCost (与路径1一致)
    p_auto_id = str(uuid4())
    batch_auto_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=initiator_human.user_id,
        entity="SkuCost",
        action="SkuCost.create",
        row_payload={
            "id": p_auto_id,
            "internalSku": "COST-INT-OK",
            "period": "2026-03",
            "unitCost": {"amountMinor": 123456, "currency": "USD"},
            "source": "manual",
        },
    )
    _switch_principal(json_client, monkeypatch, initiator_human)
    p_auto = json_client.post(
        f"/api/v1/ingest/batches/{batch_auto_id}/project",
        headers={"Idempotency-Key": "cost-p-auto"},
    )
    assert p_auto.status_code == 200, p_auto.text

    # 路径②本人确认生效
    confirm_a = json_client.post(f"/api/v1/approvals/{a_approval_id}/initiator-confirm", json={})
    assert confirm_a.status_code == 200, confirm_a.text
    assert confirm_a.json()["status"] == "initiator_confirmed"

    with Session(api_engine) as fresh:
        rows = {
            row.period: row
            for row in fresh.scalars(select(SkuCost).where(SkuCost.internal_sku == "COST-INT-OK"))
        }
        assert set(rows) >= {"2026-01", "2026-02", "2026-03"}
        for period in ("2026-01", "2026-02", "2026-03"):
            assert rows[period].unit_cost == Decimal("12.3456")

    # 2. 有审批规则 (required): 三条路径提交前均未落库, 审批人批准后全新 Session 一致落库
    _add_workflow_approver(api_engine, "skucost", approver.user_id)
    _switch_principal(json_client, monkeypatch, initiator_human)
    h_req = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": "COST-INT-OK",
            "period": "2026-04",
            "unitCost": {"amountMinor": 987654, "currency": "USD"},
            "source": "purchase",
        },
        headers={"Idempotency-Key": "cost-h-req"},
    )
    assert h_req.status_code == 201, h_req.text
    assert h_req.json()["state"] == "pending"
    assert h_req.json()["applied"] is False

    _switch_principal(json_client, monkeypatch, initiator_agent)
    a_req = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": "COST-INT-OK",
            "period": "2026-05",
            "unitCost": {"amountMinor": 987654, "currency": "USD"},
            "source": "purchase",
        },
        headers={"Idempotency-Key": "cost-a-req"},
    )
    assert a_req.status_code == 201, a_req.text
    assert a_req.json()["state"] == "pending"
    assert a_req.json()["applied"] is False

    p_req_id = str(uuid4())
    batch_req_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=initiator_human.user_id,
        entity="SkuCost",
        action="SkuCost.create",
        row_payload={
            "id": p_req_id,
            "internalSku": "COST-INT-OK",
            "period": "2026-06",
            "unitCost": {"amountMinor": 987654, "currency": "USD"},
            "source": "purchase",
        },
    )
    _switch_principal(json_client, monkeypatch, initiator_human)
    p_req = json_client.post(
        f"/api/v1/ingest/batches/{batch_req_id}/project",
        headers={"Idempotency-Key": "cost-p-req"},
    )
    assert p_req.status_code == 200, p_req.text
    p_approval_id = p_req.json()["items"][0]["result"]["approvalId"]

    with Session(api_engine) as fresh:
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(SkuCost)
                .where(SkuCost.period.in_(["2026-04", "2026-05", "2026-06"]))
            )
            == 0
        )

    _switch_principal(json_client, monkeypatch, approver)
    for app_id in (h_req.json()["approvalId"], a_req.json()["approvalId"], p_approval_id):
        decided = json_client.post(
            f"/api/v1/approvals/{app_id}/decide",
            json={"decision": "approve", "comment": "三路径审批通过"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["status"] == "approved"

    with Session(api_engine) as fresh:
        for period in ("2026-04", "2026-05", "2026-06"):
            row = fresh.scalar(
                select(SkuCost).where(
                    SkuCost.internal_sku == "COST-INT-OK",
                    SkuCost.period == period,
                )
            )
            assert row is not None
            assert row.unit_cost == Decimal("98.7654")

    # 3. 无权与跨店铺越界拒绝三路径一致
    _switch_principal(json_client, monkeypatch, viewer)
    assert (
        json_client.post(
            "/api/v1/catalog/costs",
            json={
                "internalSku": "COST-INT-OK",
                "period": "2026-07",
                "unitCost": {"amountMinor": 10000, "currency": "USD"},
                "source": "manual",
            },
        ).status_code
        == 404
    )
    batch_oob_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=initiator_human.user_id,
        entity="SkuCost",
        action="SkuCost.create",
        row_payload={
            "id": str(uuid4()),
            "internalSku": "COST-INT-OOB",
            "period": "2026-08",
            "unitCost": {"amountMinor": 10000, "currency": "USD"},
            "source": "manual",
        },
    )
    for principal_item in (initiator_human, initiator_agent):
        _switch_principal(json_client, monkeypatch, principal_item)
        oob = json_client.post(
            "/api/v1/catalog/costs",
            json={
                "internalSku": "COST-INT-OOB",
                "period": "2026-08",
                "unitCost": {"amountMinor": 10000, "currency": "USD"},
                "source": "manual",
            },
        )
        assert oob.status_code == 403
        assert oob.json()["code"] == "DATA_SCOPE_DENIED"
    _switch_principal(json_client, monkeypatch, initiator_human)
    p_oob = json_client.post(f"/api/v1/ingest/batches/{batch_oob_id}/project")
    assert p_oob.status_code == 403
    assert p_oob.json()["code"] == "DATA_SCOPE_DENIED"


def test_two_path_p1_write_actions_consistency(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    allowed_store = _seed_store(api_engine, "Amazon.com", marketplace="Amazon.com", currency="USD")
    blocked_store = _seed_store(api_engine, "Amazon.de", marketplace="Amazon.de", currency="EUR")
    admin_human = _create_user_principal(api_engine, role=Role.ADMIN.value, agent=False)
    admin_agent = _as_agent(admin_human)
    approver = _create_user_principal(api_engine, role=Role.FINANCE.value, agent=False)
    viewer_human = _create_user_principal(api_engine, role=Role.VIEWER.value, agent=False)
    viewer_agent = _as_agent(viewer_human)
    _set_global_store_scope(
        api_engine,
        entity="*",
        store_ids=[allowed_store.id],
        updated_by=admin_human.user_id,
    )
    _add_workflow_approver(api_engine, "skumapping", approver.user_id)
    _add_workflow_approver(api_engine, "mappingrule", approver.user_id)
    _add_workflow_approver(api_engine, "reconissue", approver.user_id)

    now = datetime.now(UTC)
    map_h_id, map_a_id, map_oob_id = uuid4(), uuid4(), uuid4()
    fee_h_id, fee_a_id, fee_oob_id = uuid4(), uuid4(), uuid4()
    iss_res_h_id, iss_res_a_id, iss_res_oob_id = uuid4(), uuid4(), uuid4()
    iss_v_h_id, iss_v_a_id, iss_v_oob_id = uuid4(), uuid4(), uuid4()
    with Session(api_engine) as session, session.begin():
        session.add_all(
            [
                Sku(
                    id=uuid4(),
                    store_id=allowed_store.id,
                    platform_sku="BND-P-H",
                    internal_sku="INT-H",
                    title="组合组件SKU",
                    aliases_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
                SkuMapping(
                    id=map_h_id,
                    store_id=allowed_store.id,
                    platform_sku="MAP-H",
                    internal_sku="INT-H",
                    confidence="high",
                    source="ai",
                    state="suggested",
                    version=0,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                SkuMapping(
                    id=map_a_id,
                    store_id=allowed_store.id,
                    platform_sku="MAP-A",
                    internal_sku="INT-A",
                    confidence="high",
                    source="ai",
                    state="suggested",
                    version=0,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                SkuMapping(
                    id=map_oob_id,
                    store_id=blocked_store.id,
                    platform_sku="MAP-OOB",
                    internal_sku="INT-OOB",
                    confidence="high",
                    source="ai",
                    state="suggested",
                    version=0,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                MappingRule(
                    id=fee_h_id,
                    rule_key="fee-h",
                    rule_version="v1",
                    kind="fee",
                    body_json={
                        "storeId": str(allowed_store.id),
                        "amountType": "ItemFees",
                        "amountDescription": "Commission",
                        "feeCategory": "commission",
                    },
                    status="active",
                    verified=False,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                MappingRule(
                    id=fee_a_id,
                    rule_key="fee-a",
                    rule_version="v1",
                    kind="fee",
                    body_json={
                        "storeId": str(allowed_store.id),
                        "amountType": "ItemFees",
                        "amountDescription": "FBA",
                        "feeCategory": "fba_fee",
                    },
                    status="active",
                    verified=False,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                MappingRule(
                    id=fee_oob_id,
                    rule_key="fee-oob",
                    rule_version="v1",
                    kind="fee",
                    body_json={
                        "storeId": str(blocked_store.id),
                        "amountType": "ItemFees",
                        "amountDescription": "OOB",
                        "feeCategory": "other",
                    },
                    status="active",
                    verified=False,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Issue(
                    id=iss_res_h_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(allowed_store.id),
                        "period": "2026-10",
                        "diff": "1.0000",
                    },
                    status="open",
                    created_at=now,
                ),
                Issue(
                    id=iss_res_a_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(allowed_store.id),
                        "period": "2026-10",
                        "diff": "1.0000",
                    },
                    status="open",
                    created_at=now,
                ),
                Issue(
                    id=iss_res_oob_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(blocked_store.id),
                        "period": "2026-10",
                        "diff": "1.0000",
                    },
                    status="open",
                    created_at=now,
                ),
                Issue(
                    id=iss_v_h_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(allowed_store.id),
                        "period": "2026-10",
                        "diff": "2.5000",
                    },
                    status="open",
                    created_at=now,
                ),
                Issue(
                    id=iss_v_a_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(allowed_store.id),
                        "period": "2026-10",
                        "diff": "2.5000",
                    },
                    status="open",
                    created_at=now,
                ),
                Issue(
                    id=iss_v_oob_id,
                    kind="AMOUNT_MISMATCH",
                    severity="error",
                    detail_json={
                        "store_id": str(blocked_store.id),
                        "period": "2026-10",
                        "diff": "2.5000",
                    },
                    status="open",
                    created_at=now,
                ),
            ]
        )

    # 1. Listing.create / Brand.create / Category.create / Bundle.create (medium)
    bundle_ids: list[UUID] = []
    for label, principal_item in (("h", admin_human), ("a", admin_agent)):
        _switch_principal(json_client, monkeypatch, principal_item)
        listing_resp = json_client.post(
            "/api/v1/catalog/listings",
            json={
                "storeId": str(allowed_store.id),
                "platformSku": f"LST-{label}",
                "asin": f"ASIN-{label}",
                "price": {"amountMinor": 199900, "currency": "USD"},
            },
            headers={"Idempotency-Key": f"tp-listing-{label}"},
        )
        assert listing_resp.status_code == 201, listing_resp.text
        brand_resp = json_client.post(
            "/api/v1/catalog/brands",
            json={"name": f"TP-Brand-{label}"},
            headers={"Idempotency-Key": f"tp-brand-{label}"},
        )
        assert brand_resp.status_code == 201, brand_resp.text
        cat_resp = json_client.post(
            "/api/v1/catalog/categories",
            json={"name": f"TP-Category-{label}"},
            headers={"Idempotency-Key": f"tp-cat-{label}"},
        )
        assert cat_resp.status_code == 201, cat_resp.text
        bundle_resp = json_client.post(
            "/api/v1/catalog/bundles",
            json={
                "bundleSku": f"TP-BND-{label}",
                "components": [{"internalSku": "INT-H", "qty": 1}],
            },
            headers={"Idempotency-Key": f"tp-bundle-{label}"},
        )
        assert bundle_resp.status_code == 201, bundle_resp.text
        bundle_ids.append(UUID(bundle_resp.json()["id"]))

        with Session(api_engine) as fresh:
            assert fresh.get(Listing, UUID(listing_resp.json()["id"])) is not None
            assert fresh.get(Brand, UUID(brand_resp.json()["id"])) is not None
            assert fresh.get(Category, UUID(cat_resp.json()["id"])) is not None
            assert fresh.get(Bundle, UUID(bundle_resp.json()["id"])) is not None
            for eid in (
                listing_resp.json()["id"],
                brand_resp.json()["id"],
                cat_resp.json()["id"],
                bundle_resp.json()["id"],
            ):
                assert fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == eid)) is not None

    # 2. Bundle.deactivate (critical): AI 403, Human 版本冲突 409, Human 正常作废 200
    _switch_principal(json_client, monkeypatch, admin_agent)
    ai_deact = json_client.post(
        "/api/v1/catalog/bundles/deactivate",
        json={"ids": [str(bundle_ids[0])], "expectedVersion": 1},
        headers={"Idempotency-Key": "tp-deact-ai"},
    )
    assert ai_deact.status_code == 403
    assert ai_deact.json()["code"] == "AI_AUTONOMY_CAPPED"

    _switch_principal(json_client, monkeypatch, admin_human)
    stale_deact = json_client.post(
        "/api/v1/catalog/bundles/deactivate",
        json={"ids": [str(bundle_ids[0])], "expectedVersion": 9},
        headers={"Idempotency-Key": "tp-deact-stale"},
    )
    assert stale_deact.status_code == 409
    assert stale_deact.json()["code"] == "CONFLICT_VERSION"

    ok_deact = json_client.post(
        "/api/v1/catalog/bundles/deactivate",
        json={"ids": [str(bundle_ids[0])], "expectedVersion": 1},
        headers={"Idempotency-Key": "tp-deact-ok"},
    )
    assert ok_deact.status_code == 200, ok_deact.text
    with Session(api_engine) as fresh:
        row = fresh.get(Bundle, bundle_ids[0])
        assert row is not None and row.active is False

    # 3. ReconIssue.resolve (medium): 版本冲突 + 双路径成功 + 跨店拒绝
    for principal_item, iss_id, key in (
        (admin_human, iss_res_h_id, "tp-res-h"),
        (admin_agent, iss_res_a_id, "tp-res-a"),
    ):
        _switch_principal(json_client, monkeypatch, principal_item)
        stale_res = json_client.post(
            f"/api/v1/finance/issues/{iss_id}/resolve",
            json={
                "resolution": "explained",
                "reason": "平台费用差异核销说明",
                "expectedVersion": 9,
            },
            headers={"Idempotency-Key": f"{key}-stale"},
        )
        assert stale_res.status_code == 409
        res = json_client.post(
            f"/api/v1/finance/issues/{iss_id}/resolve",
            json={
                "resolution": "explained",
                "reason": "平台费用差异核销说明",
                "expectedVersion": 0,
            },
            headers={"Idempotency-Key": key},
        )
        assert res.status_code == 200, res.text
        with Session(api_engine) as fresh:
            row = fresh.get(Issue, iss_id)
            assert row is not None and row.status == "explained"
            assert (
                fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == str(iss_id)))
                is not None
            )

    # 4. high 动作 (SkuMapping.confirm / MappingRule.confirm / ReconIssue.draft_voucher)
    approval_ids: list[UUID] = []
    for principal_item, m_id, f_id, i_id, tag in (
        (admin_human, map_h_id, fee_h_id, iss_v_h_id, "h"),
        (admin_agent, map_a_id, fee_a_id, iss_v_a_id, "a"),
    ):
        _switch_principal(json_client, monkeypatch, principal_item)
        assert (
            json_client.post(
                "/api/v1/catalog/mappings/confirm",
                json={"id": str(m_id), "expectedVersion": 9},
                headers={"Idempotency-Key": f"tp-map-stale-{tag}"},
            ).status_code
            == 409
        )
        m_resp = json_client.post(
            "/api/v1/catalog/mappings/confirm",
            json={"id": str(m_id), "expectedVersion": 0},
            headers={"Idempotency-Key": f"tp-map-{tag}"},
        )
        assert m_resp.status_code == 200 and m_resp.json()["applied"] is False

        assert (
            json_client.post(
                f"/api/v1/finance/fee-map/{f_id}/confirm",
                json={"expectedVersion": 9},
                headers={"Idempotency-Key": f"tp-fee-stale-{tag}"},
            ).status_code
            == 409
        )
        f_resp = json_client.post(
            f"/api/v1/finance/fee-map/{f_id}/confirm",
            json={"expectedVersion": 1},
            headers={"Idempotency-Key": f"tp-fee-{tag}"},
        )
        assert f_resp.status_code == 200 and f_resp.json()["applied"] is False

        assert (
            json_client.post(
                f"/api/v1/finance/issues/{i_id}/draft-voucher",
                json={"expectedVersion": 9},
                headers={"Idempotency-Key": f"tp-iss-stale-{tag}"},
            ).status_code
            == 409
        )
        i_resp = json_client.post(
            f"/api/v1/finance/issues/{i_id}/draft-voucher",
            json={"expectedVersion": 0},
            headers={"Idempotency-Key": f"tp-iss-{tag}"},
        )
        assert i_resp.status_code == 200 and i_resp.json()["status"] == "pending"
        approval_ids.extend(
            [
                UUID(m_resp.json()["approvalId"]),
                UUID(f_resp.json()["approvalId"]),
                UUID(i_resp.json()["approvalId"]),
            ]
        )

    with Session(api_engine) as fresh:
        for m_id in (map_h_id, map_a_id):
            assert fresh.get(SkuMapping, m_id).state == "suggested"
        for f_id in (fee_h_id, fee_a_id):
            assert fresh.get(MappingRule, f_id).verified is False
        assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0

    _switch_principal(json_client, monkeypatch, approver)
    for app_id in approval_ids:
        decided = json_client.post(
            f"/api/v1/approvals/{app_id}/decide",
            json={"decision": "approve", "comment": "双路径高风险批准"},
        )
        assert decided.status_code == 200, decided.text

    with Session(api_engine) as fresh:
        for m_id in (map_h_id, map_a_id):
            assert fresh.get(SkuMapping, m_id).state == "confirmed"
        for f_id in (fee_h_id, fee_a_id):
            assert fresh.get(MappingRule, f_id).verified is True
        for i_id in (iss_v_h_id, iss_v_a_id):
            v = fresh.scalar(select(Voucher).where(Voucher.source_id == str(i_id)))
            assert v is not None and v.state == "draft"

    # 5. IngestBatch.create (medium): 双路径上传成功 + 跨店拒绝
    tsv_header = (
        "settlement-id\tsettlement-start-date\tsettlement-end-date\tdeposit-date\t"
        "total-amount\tcurrency\ttransaction-type\torder-id\tmerchant-order-id\t"
        "adjustment-id\tshipment-id\tmarketplace-name\tamount-type\tamount-description\t"
        "amount\tfulfillment-id\tposted-date\tposted-date-time\torder-item-code\t"
        "merchant-order-item-id\tmerchant-adjustment-item-id\tsku\tquantity-purchased\t"
        "promotion-id"
    )
    padding = "\t" * 12
    for idx, principal_item in enumerate((admin_human, admin_agent), start=1):
        _switch_principal(json_client, monkeypatch, principal_item)
        tsv_ok = (
            f"{tsv_header}\n"
            f"SET-TP-{idx}\t2026-10-01\t2026-10-14\t2026-10-16\t10.00\tUSD\t\t\t\t\t\tAmazon.com{padding}\n"
        ).encode()
        imp = json_client.post(
            "/api/v1/finance/imports",
            files={"file": (f"tp_{idx}.tsv", io.BytesIO(tsv_ok), "text/tab-separated-values")},
            headers={"Idempotency-Key": f"tp-imp-{idx}"},
        )
        assert imp.status_code == 201, imp.text
        batch_id = UUID(imp.json()["batchId"])
        with Session(api_engine) as fresh:
            assert fresh.get(ImportBatch, batch_id) is not None
            assert (
                fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == str(batch_id)))
                is not None
            )

        tsv_oob = (
            f"{tsv_header}\n"
            f"SET-OOB-{idx}\t2026-10-01\t2026-10-14\t2026-10-16\t10,00\tEUR\t\t\t\t\t\tAmazon.de{padding}\n"
        ).encode()
        imp_oob = json_client.post(
            "/api/v1/finance/imports",
            files={"file": (f"tp_oob_{idx}.tsv", io.BytesIO(tsv_oob), "text/tab-separated-values")},
            headers={"Idempotency-Key": f"tp-imp-oob-{idx}"},
        )
        assert imp_oob.status_code == 403
        assert imp_oob.json()["code"] == "DATA_SCOPE_DENIED"

    # 6. 权限拒绝 (viewer 404) 与范围拒绝一致性 (Human & Agent)
    for principal_item in (viewer_human, viewer_agent):
        _switch_principal(json_client, monkeypatch, principal_item)
        assert (
            json_client.post(
                "/api/v1/catalog/listings",
                json={
                    "storeId": str(allowed_store.id),
                    "platformSku": "V-LST",
                    "asin": "V-ASIN",
                    "price": {"amountMinor": 10000, "currency": "USD"},
                },
            ).status_code
            == 404
        )
        assert (
            json_client.post("/api/v1/catalog/brands", json={"name": "V-Brand"}).status_code == 404
        )
        assert (
            json_client.post("/api/v1/catalog/categories", json={"name": "V-Cat"}).status_code
            == 404
        )
        assert (
            json_client.post(
                "/api/v1/catalog/bundles", json={"bundleSku": "V-B", "components": []}
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                "/api/v1/catalog/bundles/deactivate",
                json={"ids": [str(bundle_ids[1])], "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                "/api/v1/catalog/mappings/confirm",
                json={"id": str(map_oob_id), "expectedVersion": 0},
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                f"/api/v1/finance/fee-map/{fee_oob_id}/confirm",
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                f"/api/v1/finance/issues/{iss_res_oob_id}/resolve",
                json={
                    "resolution": "explained",
                    "reason": "无权核销说明测试",
                    "expectedVersion": 0,
                },
                headers={"Idempotency-Key": "v-res"},
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                f"/api/v1/finance/issues/{iss_v_oob_id}/draft-voucher",
                json={"expectedVersion": 0},
                headers={"Idempotency-Key": "v-draft"},
            ).status_code
            == 404
        )
        assert (
            json_client.post(
                "/api/v1/finance/imports",
                files={"file": ("v.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
            ).status_code
            == 404
        )

    for principal_item in (admin_human, admin_agent):
        _switch_principal(json_client, monkeypatch, principal_item)
        assert json_client.post(
            "/api/v1/catalog/listings",
            json={
                "storeId": str(blocked_store.id),
                "platformSku": "OOB-LST",
                "asin": "OOB-ASIN",
                "price": {"amountMinor": 10000, "currency": "USD"},
            },
        ).status_code in {403, 404}
        assert (
            json_client.post(
                "/api/v1/catalog/mappings/confirm",
                json={"id": str(map_oob_id), "expectedVersion": 0},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                f"/api/v1/finance/fee-map/{fee_oob_id}/confirm",
                json={"expectedVersion": 1},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                f"/api/v1/finance/issues/{iss_res_oob_id}/resolve",
                json={
                    "resolution": "explained",
                    "reason": "越界核销说明测试",
                    "expectedVersion": 0,
                },
                headers={"Idempotency-Key": "oob-res"},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                f"/api/v1/finance/issues/{iss_v_oob_id}/draft-voucher",
                json={"expectedVersion": 0},
                headers={"Idempotency-Key": "oob-draft"},
            ).status_code
            == 403
        )


def test_agent_revoked_permission_blocks_idempotency_replay(api_database: str, monkeypatch) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        with TestClient(app) as client:
            store = _seed_store(engine, "RF3店")
            human_a = _create_user_principal(engine, role=Role.ADMIN.value, agent=False)
            agent_a = _as_agent(human_a, agent_id="rf3-agent-a")
            human_b = _create_user_principal(engine, role=Role.ADMIN.value, agent=False)
            _set_global_store_scope(
                engine, entity="*", store_ids=[store.id], updated_by=human_a.user_id
            )

            # 1. RF-3: 中风险已执行成功 (Sku.create) 后撤权, 同 Idempotency-Key 重放阻断 404
            _switch_principal(client, monkeypatch, agent_a)
            sku_body = {
                "storeId": str(store.id),
                "platformSku": "RF3-P-1",
                "internalSku": "RF3-INT-1",
                "title": "RF3中风险",
                "active": True,
            }
            first_med = client.post(
                "/api/v1/catalog/skus",
                json=sku_body,
                headers={"Idempotency-Key": "rf3-med-key"},
            )
            assert first_med.status_code == 201, first_med.text

            # 2. RF-3: 高风险已提交待审 (SkuCost.create) 后撤权, 同 Idempotency-Key 重放阻断 404
            now = datetime.now(UTC)
            with Session(engine) as session, session.begin():
                session.add(
                    Sku(
                        id=uuid4(),
                        store_id=store.id,
                        platform_sku="RF3-COST-P",
                        internal_sku="RF3-COST-INT",
                        title="RF3成本SKU",
                        aliases_json=[],
                        active=True,
                        created_at=now,
                        updated_at=now,
                    )
                )
            cost_body = {
                "internalSku": "RF3-COST-INT",
                "period": "2026-09",
                "unitCost": {"amountMinor": 55000, "currency": "USD"},
                "source": "manual",
            }
            first_high = client.post(
                "/api/v1/catalog/costs",
                json=cost_body,
                headers={"Idempotency-Key": "rf3-high-key"},
            )
            assert first_high.status_code == 201, first_high.text
            assert first_high.json()["state"] == "awaiting_initiator"

            # 撤销被代表人全部角色
            with Session(engine) as session, session.begin():
                session.execute(delete(UserRole).where(UserRole.user_id == human_a.user_id))

            _switch_principal(client, monkeypatch, agent_a)
            replay_med = client.post(
                "/api/v1/catalog/skus",
                json=sku_body,
                headers={"Idempotency-Key": "rf3-med-key"},
            )
            assert replay_med.status_code == 404, replay_med.text
            assert replay_med.json()["code"] in {"FORBIDDEN", "PERMISSIONS_CHANGED"}

            replay_high = client.post(
                "/api/v1/catalog/costs",
                json=cost_body,
                headers={"Idempotency-Key": "rf3-high-key"},
            )
            assert replay_high.status_code == 404, replay_high.text
            assert replay_high.json()["code"] in {"FORBIDDEN", "PERMISSIONS_CHANGED"}

            # 3. 跨用户同键隔离回归: 不同用户及 Agent 使用同一 Idempotency-Key 独立执行
            shared_key = "shared-same-key-001"
            user_x = _create_user_principal(engine, role=Role.ADMIN.value, agent=False)
            user_y = _create_user_principal(engine, role=Role.ADMIN.value, agent=False)

            _switch_principal(client, monkeypatch, user_x)
            resp_x = client.post(
                "/api/v1/catalog/brands",
                json={"name": "CrossUser-Brand-X"},
                headers={"Idempotency-Key": shared_key},
            )
            assert resp_x.status_code == 201, resp_x.text

            _switch_principal(client, monkeypatch, user_y)
            resp_y = client.post(
                "/api/v1/catalog/brands",
                json={"name": "CrossUser-Brand-Y"},
                headers={"Idempotency-Key": shared_key},
            )
            assert resp_y.status_code == 201, resp_y.text
            assert resp_y.json()["id"] != resp_x.json()["id"]

            _switch_principal(client, monkeypatch, _as_agent(user_x, agent_id="agent-iso"))
            resp_x_agent = client.post(
                "/api/v1/catalog/brands",
                json={"name": "CrossUser-Brand-X-Agent"},
                headers={"Idempotency-Key": shared_key},
            )
            assert resp_x_agent.status_code == 201, resp_x_agent.text
            assert resp_x_agent.json()["id"] not in {resp_x.json()["id"], resp_y.json()["id"]}

            _switch_principal(client, monkeypatch, human_b)
            resp_b = client.post(
                "/api/v1/catalog/brands",
                json={"name": "CrossUser-Brand-B"},
                headers={"Idempotency-Key": shared_key},
            )
            assert resp_b.status_code == 201, resp_b.text
            with Session(engine) as fresh:
                assert fresh.get(Brand, UUID(resp_x.json()["id"])).name == "CrossUser-Brand-X"
                assert fresh.get(Brand, UUID(resp_y.json()["id"])).name == "CrossUser-Brand-Y"
                assert (
                    fresh.get(Brand, UUID(resp_x_agent.json()["id"])).name
                    == "CrossUser-Brand-X-Agent"
                )
                assert fresh.get(Brand, UUID(resp_b.json()["id"])).name == "CrossUser-Brand-B"
                assert (
                    fresh.scalar(
                        select(func.count())
                        .select_from(ActionExecution)
                        .where(ActionExecution.idempotency_key == shared_key)
                    )
                    == 4
                )
    finally:
        engine.dispose()
