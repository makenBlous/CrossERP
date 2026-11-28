"""P2 三路径与双路径审计一致性(人工 HTTP / Agent 委托 / 导入投射)回归测试."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.catalog import ingest_project
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    Batch,
    Carrier,
    CleansingIssue,
    DemandFactor,
    EntityVersion,
    FreightCheck,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    InventoryAlert,
    InventoryDoc,
    MappingRule,
    OrderException,
    PurchaseOrder,
    RateCard,
    RawRow,
    ReportRun,
    Shipment,
    ShipmentLine,
    Sku,
    StockBalance,
    StockCount,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

P2_PREFIXES: tuple[str, ...] = (
    "/api/v1/sales",
    "/api/v1/inventory",
    "/api/v1/logistics",
    "/api/v1/procurement",
    "/api/v1/notify",
    "/api/v1/dashboard",
    "/api/v1/reports",
)

# P2 OpenAPI HTTP 写动作中不存在与 ingest_project._apply_projection 同名的单行投射目标;
# SalesOrder.ingest / TrackingEvent.ingest / FreightCheck.billed 均统一通过
# POST /api/v1/ingest/batches/{id}/project 入口执行投射, 不设同名直写 HTTP 写接口.
THREE_PATH_HTTP_ACTIONS: frozenset[str] = frozenset()

P2_PROJECTION_ACTIONS: frozenset[str] = frozenset(
    {
        "SalesOrder.ingest",
        "TrackingEvent.ingest",
        "FreightCheck.billed",
    }
)

TWO_PATH_ONLY_REASONS: dict[str, str] = {
    "InventoryAlert.ack": "库存预警确认属于人工/智能体低风险告警处置动作, 不经导入批次投射",
    "StockCount.create": "盘点单创建需实时快照仓库账面结存并校验在途仓禁令, 仅走 HTTP/Agent 接口",
    "StockCount.set_lines": "盘点实盘数量录入针对已有盘点单版本行更新, 不经导入投射生成",
    "StockCount.submit": "盘点差异提交触发高风险审批流与版本绑定, 不由导入投射直接驱动",
    "StockCount.post": "盘点过账调整库存账面结存与财务估值, 为 critical 仅真人高危动作",
    "InventoryDoc.create": "入库/出库/调拨单草稿需校验仓库权限与批次结构, 仅走 HTTP/Agent 接口",
    "InventoryDoc.post": (
        "库存单据与两段式调拨过账涉及实仓与在途仓移动加权扣增及高风险审批, 不走导入投射"
    ),
    "InventoryDoc.reverse": "红字整单冲销需按因果逆序反冲库存流水并走高风险审批, 不经导入投射",
    "DemandFactor.create": "补货需求因子提议用于调节预测权重并记录可撤销草稿, 仅走 HTTP/Agent 接口",
    "DemandFactor.approve": "需求因子批准生效属于 critical 仅真人动作且禁提议人自批, 严禁导入投射",
    "ReplenishmentPlan.create": "补货建议生成属于预测引擎即时计算动作, 不作为外部文件单行投射目标",
    "ReplenishmentPlan.set_lines": "补货建议行数量调整基于已有计划行做版本校验, 不经通用导入投射",
    "ReplenishmentPlan.lines_convert": (
        "补货行转采购单草稿跨单据生成采购明细与供应商校验, 不走单行投射"
    ),
    "Warehouse.create": "仓库主数据创建含类型与在途仓约束校验, 仅由目录管理接口维护",
    "Warehouse.status": "仓库批量启停为多 ID 运维管理指令, 不经数据导入投射",
    "Warehouse.update": "仓库属性修改走乐观锁 PATCH 接口, 不经导入投射",
    "Carrier.create": "承运商主数据创建走物流基础资料接口与 24h 撤销保护, 不经导入投射",
    "Carrier.status": "承运商批量启停为多 ID 目录运维动作, 不经导入投射",
    "Carrier.update": "承运商名称变更走乐观锁 PATCH 接口, 不经导入投射",
    "FreightCheck.submit": (
        "运费核对单提交确认/争议触发 high 风险审批流, 账单数值投射由 FreightCheck.billed 承担"
    ),
    "RateCard.create": "运价卡创建包含多段阶梯单价区间校验, 仅走 HTTP/Agent 接口",
    "RateCard.update": "运价卡更新走版本乐观锁与价格带完整校验, 不经单行导入投射",
    "Shipment.create": "头程运单创建校验双仓权限、非在途仓与批次库存, 仅走 HTTP/Agent 接口",
    "Shipment.depart": "头程发运涉及发出仓扣减与在途仓入库及高风险审批, 不走导入投射",
    "Shipment.arrive": "头程到仓涉及在途仓出库与目的仓加权入库及高风险审批, 不走导入投射",
    "Shipment.charges": (
        "头程运单录费为高风险费用确认入口(联动生成 FreightCheck), "
        "外部账单走 FreightCheck.billed 投射"
    ),
    "TrackingEvent.classify": (
        "物流轨迹异常白名单归类针对已落库事件做低风险标签联动, 轨迹导入走 TrackingEvent.ingest"
    ),
    "NotifyChannel.create": "通知渠道配置含敏感密钥信息, 属于 critical 仅真人动作, 不经导入投射",
    "NotifyChannel.update": "通知渠道密钥与配置更新为 critical 仅真人动作, 不经导入投射",
    "NotifyChannel.test": "通知渠道连通性测试为即时探测指令, 不涉及业务实体导入投射",
    "Notification.read": "站内信单条标为已读为用户态低风险操作, 不经导入投射",
    "Notification.read_all": "站内信全部标为已读为批量用户态操作, 不经导入投射",
    "NotifyRule.update": "告警通知规则开关与路由修改为 critical 仅真人安全动作, 不经导入投射",
    "Subscription.update": "个人通知订阅偏好修改为 critical 仅真人控制动作, 不经导入投射",
    "PurchaseContract.create": "采购框架合同创建校验供应商与条款区间, 仅走 HTTP/Agent 接口",
    "PurchaseContract.submit": "采购合同提交触发 high 风险审批与生效绑定, 不经导入投射",
    "PurchaseOrder.create": "采购单草稿创建含多行交期、汇率与供应商状态校验, 仅走 HTTP/Agent 接口",
    "PurchaseOrder.submit": "采购单提交触发 high 风险审批流与审批前草稿冻结, 不经导入投射",
    "PurchaseOrder.cancel": "采购单作废为 critical 仅真人高危状态阻断动作, 不经导入投射",
    "PurchaseReceipt.create": "采购收货单创建联动入库成本过账与 high 风险审批, 不经导入投射",
    "PurchaseReturn.create": "采购退货单草稿创建校验原收货数量与仓库范围, 仅走 HTTP/Agent 接口",
    "PurchaseReturn.confirm": "采购退货确认触发库存扣减与 high 风险审批, 不经导入投射",
    "Rfq.create": "询价单创建由采购员或智能体在协同工作台发起, 不经导入投射",
    "Rfq.quotes": "供应商报价登记针对已有询价单汇总多行报价, 不经通用导入投射",
    "Rfq.send": "询价单发送涉及对外发函与 high 风险审批, 不经导入投射",
    "Rfq.award": "询价定标在选定报价后联动生成采购单草稿, 不经单行导入投射",
    "SupplierStatement.create": "供应商对账单创建需聚合期间收货与退货金额, 仅走 HTTP/Agent 接口",
    "SupplierStatement.submit": "供应商对账单提交触发 high 风险财务审批, 不经导入投射",
    "SupplierStatement.dispute": "供应商对账争议标记需附带理由并走 high 风险审批, 不经导入投射",
    "SupplierScore.recalculate": "供应商评分重算为汇总统计计算任务, 不经文件导入投射",
    "Supplier.create": "供应商准入创建含税号与银行账号高风险审批, 不经导入投射",
    "Supplier.status": "供应商批量启用/冻结为协同状态指令, 仅走 HTTP/Agent 接口",
    "Supplier.update": "供应商收款账户等关键资料修改为 high 风险审批动作, 不经导入投射",
    "Report.create": (
        "自定义报表定义创建校验闭集 sourceEntity 与敏感字段权限并记录 24h 撤销, 不经导入投射"
    ),
    "Report.run": "报表即时运行并生成受范围过滤的 CSV 产物, 为低风险查询执行动作",
    "OrderException.resolve": "订单异常核销处理人工解决已存在的 OrderException, 不经导入投射",
    "OrderException.tag": "订单异常打标为轻量协同标注动作, 不经导入投射",
    "SalesOrder.ship": (
        "销售订单发货过账扣减可售库存并走 high 风险审批, 订单导入走 SalesOrder.ingest"
    ),
    "SalesOrder.returns": "销售退货发起登记基于已发货订单生成售后单, 不经通用导入投射",
    "SalesReturn.dispose": "售后退货处置涉及质检入库或报废及 high 风险审批, 不经导入投射",
}


def _p2_write_actions_from_openapi(database_url: str) -> set[str]:
    app = create_app(database_url)
    try:
        paths: dict[str, Any] = app.openapi()["paths"]
        actions: set[str] = set()
        for path, operations in paths.items():
            if not path.startswith(P2_PREFIXES):
                continue
            for method, operation in operations.items():
                if method not in {"post", "put", "patch", "delete"}:
                    continue
                x_meta = operation["x-crosserp"]
                if x_meta["riskTier"] != "none":
                    actions.add(x_meta["action"])
        return actions
    finally:
        app.state.database_engine.dispose()


def _create_principal(
    engine: Any,
    *,
    roles: tuple[str, ...],
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
    agent: bool = False,
    agent_id: str = "p2-three-path-agent",
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(
            session,
            username=f"p2tp-{uuid4().hex[:12]}",
            password="P2ThreePath-test-password-123",
            roles=(),
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="p2 three-path regression test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for store_id in store_ids or []:
            session.add(
                UserStoreGrant(
                    user_id=user.id,
                    store_id=store_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        for wh_id in warehouse_ids or []:
            session.add(
                UserWarehouseGrant(
                    user_id=user.id,
                    warehouse_id=wh_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        user_id = user.id
    return Principal(
        user_id=user_id,
        roles=frozenset(roles),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"run-{uuid4().hex[:8]}" if agent else None,
    )


def _as_agent(principal: Principal, agent_id: str = "p2-three-path-agent") -> Principal:
    assert principal.user_id is not None
    return replace(
        principal,
        actor_type=ActorType.AGENT,
        agent_id=agent_id,
        on_behalf_of=principal.user_id,
        channel="mcp",
        run_id=f"run-{uuid4().hex[:8]}",
    )


def _switch_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _seed_store(engine: Any, name: str, *, marketplace: str = "US", currency: str = "USD") -> Store:
    store = Store(
        id=uuid4(), platform="amazon", marketplace=marketplace, name=name, currency=currency
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(store)
        session.flush()
        session.expunge(store)
    return store


def _seed_warehouse(
    engine: Any,
    name: str,
    *,
    kind: str = "domestic",
    country: str = "CN",
) -> Warehouse:
    now = datetime.now(UTC)
    wh = Warehouse(
        id=uuid4(),
        name=name,
        kind=kind,
        country=country,
        owner="ops",
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(wh)
        session.flush()
        session.expunge(wh)
    return wh


def _ensure_transit_warehouse(engine: Any) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        if session.get(Warehouse, TRANSIT_WAREHOUSE_ID) is None:
            session.add(
                Warehouse(
                    id=TRANSIT_WAREHOUSE_ID,
                    name="系统在途仓",
                    kind="transit",
                    country="INT",
                    owner="system",
                    status="active",
                    version=1,
                    created_by=None,
                    created_at=now,
                    updated_at=now,
                )
            )


def _set_global_scope(
    engine: Any,
    *,
    entity: str,
    scope_type: str,
    ids: list[UUID],
    updated_by: UUID,
) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(IamDataScopeRule).where(
                IamDataScopeRule.entity == entity,
                IamDataScopeRule.scope_type == scope_type,
                IamDataScopeRule.role_id.is_(None),
            )
        )
        values = [str(item) for item in ids]
        if existing is None:
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"scope-{entity}-{scope_type}-{uuid4().hex[:6]}",
                    entity=entity,
                    scope_type=scope_type,
                    values=values,
                    updated_by=updated_by,
                    updated_at=now,
                )
            )
        else:
            existing.values = values
            existing.updated_at = now


def _seed_projection_batch(
    engine: Any,
    *,
    owner_id: UUID,
    entity: str,
    action: str,
    row_payloads: list[dict[str, Any]],
) -> tuple[UUID, list[int]]:
    now = datetime.now(UTC)
    rule_version = f"rv-p2-{uuid4().hex[:10]}"
    raw_ids: list[int] = []
    with Session(engine) as session, session.begin():
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key=f"rk-p2-{uuid4().hex[:10]}",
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
            connector_id="p2-three-path-test",
            connector_version="v1",
            file_name=f"{entity.lower()}-{uuid4().hex[:6]}.json",
            file_sha256=uuid4().hex + uuid4().hex,
            imported_at=now,
            row_count=len(row_payloads),
            status="cleansed",
            error_count=0,
            source="file",
            kind=entity.lower(),
            mapping_rule_version=rule_version,
            counts_json={},
            landed_count=len(row_payloads),
            valid_count=len(row_payloads),
            created_by=owner_id,
            received_at=now,
        )
        session.add(batch)
        session.flush()
        for idx, row_payload in enumerate(row_payloads, start=1):
            raw = RawRow(
                batch_id=batch.id,
                row_no=idx,
                payload_json=row_payload,
                received_at=now,
            )
            session.add(raw)
            session.flush()
            raw_ids.append(raw.id)
        return batch.id, raw_ids


def _add_workflow_approver(engine: Any, approval_type: str, approver_id: UUID) -> None:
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


def _assert_audit_record(
    fresh: Session,
    *,
    request_id: str,
    action: str,
    target_type: str,
    expected_actor_type: str,
    expected_on_behalf_of: UUID | None,
) -> AuditLog:
    audit = fresh.scalar(
        select(AuditLog).where(
            AuditLog.request_id == request_id,
            AuditLog.action == action,
            AuditLog.target_type == target_type,
        )
    )
    assert audit is not None, f"未找到审计日志: request_id={request_id}, action={action}"
    assert audit.actor_type == expected_actor_type
    expected_obo = None if expected_on_behalf_of is None else str(expected_on_behalf_of)
    assert audit.on_behalf_of == expected_obo
    assert audit.request_id == request_id
    return audit


def test_p2_write_actions_path_coverage_inventory(api_database: str) -> None:
    """硬断言 P2 OpenAPI 全部写动作 100% 登记且与投射目录口径严格对齐."""
    p2_actions = _p2_write_actions_from_openapi(api_database)
    registered_projections = {action for _entity, action in ingest_project._ACTION_DEFINITIONS}

    assert THREE_PATH_HTTP_ACTIONS.issubset(registered_projections)
    assert THREE_PATH_HTTP_ACTIONS.isdisjoint(TWO_PATH_ONLY_REASONS)
    assert P2_PROJECTION_ACTIONS.issubset(registered_projections)
    assert P2_PROJECTION_ACTIONS.isdisjoint(p2_actions)

    for action, reason in TWO_PATH_ONLY_REASONS.items():
        assert isinstance(reason, str) and len(reason.strip()) >= 8, action

    assert p2_actions == (THREE_PATH_HTTP_ACTIONS | set(TWO_PATH_ONLY_REASONS)), (
        f"未覆盖={sorted(p2_actions - (THREE_PATH_HTTP_ACTIONS | set(TWO_PATH_ONLY_REASONS)))}, "
        f"多余={sorted((THREE_PATH_HTTP_ACTIONS | set(TWO_PATH_ONLY_REASONS)) - p2_actions)}"
    )


def test_three_paths_freight_check_billed_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """验证 FreightCheck 在 Human HTTP / Agent 委托 / FreightCheck.billed 投射三路径的一致性."""
    _ensure_transit_warehouse(api_engine)
    wh_origin = _seed_warehouse(api_engine, "深圳发货仓", kind="domestic", country="CN")
    wh_dest = _seed_warehouse(api_engine, "美西目的仓", kind="FBA", country="US")
    wh_oob = _seed_warehouse(api_engine, "欧洲越界仓", kind="overseas", country="DE")
    store = _seed_store(api_engine, "物流测试店")
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)

    carrier = Carrier(
        id=uuid4(),
        name="中远海运三路径",
        status="active",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    rate_card = RateCard(
        id=uuid4(),
        carrier_id=carrier.id,
        charge_basis="qty",
        currency="CNY",
        zone="US",
        bands_json=[
            {"minInclusive": 0, "maxExclusive": 10, "unitPrice": "15.00"},
            {"minInclusive": 10, "unitPrice": "12.50"},
        ],
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sku = Sku(
        id=uuid4(),
        store_id=store.id,
        platform_sku="FRT-P-01",
        internal_sku="FRT-INT-01",
        title="头程运费测试商品",
        aliases_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    ship_http_h_id = uuid4()
    ship_http_a_id = uuid4()
    ship_proj_h_id = uuid4()
    ship_proj_a_id = uuid4()
    ship_oob_id = uuid4()

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add_all([carrier, rate_card, sku])
        session.flush()
        for ship_id, dest_wh_id in (
            (ship_http_h_id, wh_dest.id),
            (ship_http_a_id, wh_dest.id),
            (ship_proj_h_id, wh_dest.id),
            (ship_proj_a_id, wh_dest.id),
            (ship_oob_id, wh_oob.id),
        ):
            session.add(
                Shipment(
                    id=ship_id,
                    carrier_id=carrier.id,
                    origin_warehouse_id=wh_origin.id,
                    destination_warehouse_id=dest_wh_id,
                    status="planned",
                    provenance_json={"actionId": "seed"},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.flush()
        for ship_id in (
            ship_http_h_id,
            ship_http_a_id,
            ship_proj_h_id,
            ship_proj_a_id,
            ship_oob_id,
        ):
            session.add(
                ShipmentLine(
                    id=uuid4(),
                    shipment_id=ship_id,
                    line_no=1,
                    internal_sku="FRT-INT-01",
                    qty=10,
                    batch_id=None,
                )
            )

    human_ops = _create_principal(
        api_engine,
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write", "integration:import", "approval:create"),
        warehouse_ids=[wh_origin.id, wh_dest.id],
    )
    assert human_ops.user_id is not None
    agent_ops = _as_agent(human_ops, agent_id="p2-freight-agent")
    oob_human = _create_principal(
        api_engine,
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write", "integration:import"),
        warehouse_ids=[wh_origin.id],
    )
    assert oob_human.user_id is not None
    oob_agent = _as_agent(oob_human, agent_id="p2-freight-oob-agent")
    viewer_human = _create_principal(api_engine, roles=(Role.VIEWER.value,))
    assert viewer_human.user_id is not None
    viewer_agent = _as_agent(viewer_human, agent_id="p2-freight-viewer")

    # 1. 成功路径: qty=10, unitPrice=12.50 -> expected=125.0000 CNY, billed=130.0000 CNY
    charges_body_h = {
        "expectedVersion": 1,
        "charges": [
            {"chargeType": "freight", "amount": {"amountMinor": 1_300_000, "currency": "CNY"}}
        ],
    }
    _switch_principal(json_client, monkeypatch, human_ops)
    resp_h = json_client.post(
        f"/api/v1/logistics/shipments/{ship_http_h_id}/charges",
        json=charges_body_h,
        headers={"Idempotency-Key": "p2-frt-http-h", "X-Request-ID": "req-p2-frt-http-h"},
    )
    assert resp_h.status_code == 200, resp_h.text
    assert resp_h.json()["applied"] is True

    _switch_principal(json_client, monkeypatch, agent_ops)
    resp_a = json_client.post(
        f"/api/v1/logistics/shipments/{ship_http_a_id}/charges",
        json=charges_body_h,
        headers={"Idempotency-Key": "p2-frt-http-a", "X-Request-ID": "req-p2-frt-http-a"},
    )
    assert resp_a.status_code == 200, resp_a.text
    assert resp_a.json()["applied"] is False
    assert resp_a.json()["status"] == "awaiting_initiator"
    approval_a_id = resp_a.json()["approvalId"]

    _switch_principal(json_client, monkeypatch, human_ops)
    confirm_a = json_client.post(
        f"/api/v1/approvals/{approval_a_id}/initiator-confirm",
        json={},
        headers={"X-Request-ID": "req-p2-frt-confirm-a"},
    )
    assert confirm_a.status_code == 200, confirm_a.text
    assert confirm_a.json()["status"] == "initiator_confirmed"

    batch_proj_h, raw_proj_h = _seed_projection_batch(
        api_engine,
        owner_id=human_ops.user_id,
        entity="FreightCheck",
        action="FreightCheck.billed",
        row_payloads=[
            {
                "shipmentId": str(ship_proj_h_id),
                "billed": {"amountMinor": 1_300_000, "currency": "CNY"},
            }
        ],
    )
    _switch_principal(json_client, monkeypatch, human_ops)
    resp_proj_h = json_client.post(
        f"/api/v1/ingest/batches/{batch_proj_h}/project",
        headers={"Idempotency-Key": "p2-frt-proj-h", "X-Request-ID": "req-p2-frt-proj-h"},
    )
    assert resp_proj_h.status_code == 200, resp_proj_h.text
    assert resp_proj_h.json()["projected"] == 1

    batch_proj_a, raw_proj_a = _seed_projection_batch(
        api_engine,
        owner_id=human_ops.user_id,
        entity="FreightCheck",
        action="FreightCheck.billed",
        row_payloads=[
            {
                "shipmentId": str(ship_proj_a_id),
                "billed": {"amountMinor": 1_300_000, "currency": "CNY"},
            }
        ],
    )
    _switch_principal(json_client, monkeypatch, agent_ops)
    resp_proj_a = json_client.post(
        f"/api/v1/ingest/batches/{batch_proj_a}/project",
        headers={"Idempotency-Key": "p2-frt-proj-a", "X-Request-ID": "req-p2-frt-proj-a"},
    )
    assert resp_proj_a.status_code == 200, resp_proj_a.text
    assert resp_proj_a.json()["projected"] == 1

    # 全新 Session 验证 FreightCheck 落库金额、差额与审计三路径完全一致
    with Session(api_engine) as fresh:
        fc_by_ship: dict[UUID, FreightCheck] = {}
        for ship_id in (ship_http_h_id, ship_http_a_id, ship_proj_h_id, ship_proj_a_id):
            fc = fresh.scalar(select(FreightCheck).where(FreightCheck.shipment_id == ship_id))
            assert fc is not None
            assert fc.status == "open"
            assert to_amount_minor(fc.expected_amount) == 1_250_000
            assert fc.expected_currency == "CNY"
            assert to_amount_minor(fc.billed_amount) == 1_300_000
            assert fc.billed_currency == "CNY"
            assert to_amount_minor(fc.billed_amount - fc.expected_amount) == 50_000
            fc_by_ship[ship_id] = fc

        for ship_id, batch_id, raw_id, expected_actor in (
            (ship_proj_h_id, batch_proj_h, raw_proj_h[0], "human"),
            (ship_proj_a_id, batch_proj_a, raw_proj_a[0], "agent"),
        ):
            fc_id = str(fc_by_ship[ship_id].id)
            ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "FreightCheck",
                    EntityVersion.entity_id == fc_id,
                    EntityVersion.action_id == "IngestBatch.project",
                )
            )
            assert ver is not None
            assert ver.actor_type == expected_actor
            assert ver.source_batch_id == batch_id
            assert ver.source_raw_row_id == raw_id
            assert fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == fc_id)) is not None

        _assert_audit_record(
            fresh,
            request_id="req-p2-frt-http-h",
            action="Shipment.charges",
            target_type="Shipment",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-frt-http-a",
            action="Shipment.charges",
            target_type="Shipment",
            expected_actor_type="agent",
            expected_on_behalf_of=human_ops.user_id,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-frt-proj-h",
            action="IngestBatch.project",
            target_type="FreightCheck",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-frt-proj-a",
            action="IngestBatch.project",
            target_type="FreightCheck",
            expected_actor_type="agent",
            expected_on_behalf_of=human_ops.user_id,
        )

    # HTTP 列表视图可见, 且存在 5.0000 CNY 差额时提交核对均一致判定为 disputed
    _switch_principal(json_client, monkeypatch, human_ops)
    fee_list = json_client.get("/api/v1/logistics/fee-checks")
    assert fee_list.status_code == 200
    listed_ids = {item["id"] for item in fee_list.json()["items"]}
    assert {str(fc.id) for fc in fc_by_ship.values()}.issubset(listed_ids)

    sub_http = json_client.post(
        f"/api/v1/logistics/fee-checks/{fc_by_ship[ship_http_h_id].id}/submit",
        json={"expectedVersion": 1, "reason": "核对存在差异"},
        headers={"Idempotency-Key": "p2-frt-sub-http"},
    )
    sub_proj = json_client.post(
        f"/api/v1/logistics/fee-checks/{fc_by_ship[ship_proj_h_id].id}/submit",
        json={"expectedVersion": 1, "reason": "投射账单核对存在差异"},
        headers={"Idempotency-Key": "p2-frt-sub-proj"},
    )
    assert sub_http.status_code == 200 and sub_http.json()["status"] == "disputed"
    assert sub_proj.status_code == 200 and sub_proj.json()["status"] == "disputed"

    # 2. 拒绝原因一致性:
    # (a) 越界仓库 (缺目的仓权限): 三路径均 403 DATA_SCOPE_DENIED
    batch_oob_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=oob_human.user_id,
        entity="FreightCheck",
        action="FreightCheck.billed",
        row_payloads=[
            {
                "shipmentId": str(ship_oob_id),
                "billed": {"amountMinor": 500_000, "currency": "CNY"},
            }
        ],
    )
    for p_item in (oob_human, oob_agent):
        _switch_principal(json_client, monkeypatch, p_item)
        oob_http = json_client.post(
            f"/api/v1/logistics/shipments/{ship_oob_id}/charges",
            json=charges_body_h,
        )
        assert oob_http.status_code == 403
        assert oob_http.json()["code"] == "DATA_SCOPE_DENIED"
        oob_proj = json_client.post(f"/api/v1/ingest/batches/{batch_oob_id}/project")
        assert oob_proj.status_code == 403
        assert oob_proj.json()["code"] == "DATA_SCOPE_DENIED"

    # (b) 未知运单: HTTP 返回 404, 投射写入 unmatched_shipment 清洗问题且不新建行
    with Session(api_engine) as fresh:
        ship_count_before = fresh.scalar(select(func.count()).select_from(Shipment))
        fc_count_before = fresh.scalar(select(func.count()).select_from(FreightCheck))

    unknown_ship_id = str(uuid4())
    batch_unknown_id, _ = _seed_projection_batch(
        api_engine,
        owner_id=human_ops.user_id,
        entity="FreightCheck",
        action="FreightCheck.billed",
        row_payloads=[
            {
                "shipmentId": unknown_ship_id,
                "billed": {"amountMinor": 600_000, "currency": "CNY"},
            }
        ],
    )
    _switch_principal(json_client, monkeypatch, human_ops)
    unknown_http = json_client.post(
        f"/api/v1/logistics/shipments/{unknown_ship_id}/charges",
        json=charges_body_h,
    )
    assert unknown_http.status_code == 404

    _switch_principal(json_client, monkeypatch, agent_ops)
    unknown_proj = json_client.post(
        f"/api/v1/ingest/batches/{batch_unknown_id}/project",
        headers={"Idempotency-Key": "p2-frt-unknown-proj"},
    )
    assert unknown_proj.status_code == 200, unknown_proj.text
    assert unknown_proj.json()["projected"] == 0

    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Shipment)) == ship_count_before
        assert fresh.scalar(select(func.count()).select_from(FreightCheck)) == fc_count_before
        issue = fresh.scalar(
            select(CleansingIssue).where(CleansingIssue.batch_id == batch_unknown_id)
        )
        assert issue is not None
        assert issue.kind == "unmatched_shipment"
        assert issue.field == "shipmentId"
        assert issue.status == "open"

    # (c) 无权限角色 (viewer): 三路径均返回 404
    batch_no_perm, _ = _seed_projection_batch(
        api_engine,
        owner_id=viewer_human.user_id,
        entity="FreightCheck",
        action="FreightCheck.billed",
        row_payloads=[
            {
                "shipmentId": str(ship_http_h_id),
                "billed": {"amountMinor": 100_000, "currency": "CNY"},
            }
        ],
    )
    for p_item in (viewer_human, viewer_agent):
        _switch_principal(json_client, monkeypatch, p_item)
        assert (
            json_client.post(
                f"/api/v1/logistics/shipments/{ship_http_h_id}/charges",
                json=charges_body_h,
            ).status_code
            == 404
        )
        assert (
            json_client.post(f"/api/v1/ingest/batches/{batch_no_perm}/project").status_code == 404
        )


def test_sales_order_and_tracking_event_ingest_projection_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """验证 SalesOrder/TrackingEvent 投射双维范围、HTTP 视图衔接与跨身份审计一致性."""
    _ensure_transit_warehouse(api_engine)
    store_ok = _seed_store(api_engine, "订单允许店", marketplace="US", currency="USD")
    store_oob = _seed_store(api_engine, "订单越界店", marketplace="DE", currency="EUR")
    wh_ok = _seed_warehouse(api_engine, "订单允许仓", kind="domestic", country="CN")
    wh_dest = _seed_warehouse(api_engine, "物流目的仓", kind="FBA", country="US")
    wh_oob = _seed_warehouse(api_engine, "越界仓库", kind="overseas", country="DE")
    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)

    carrier = Carrier(
        id=uuid4(),
        name="顺丰投射承运商",
        status="active",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_ok_id = uuid4()
    ship_oob_id = uuid4()
    sku_ok = Sku(
        id=uuid4(),
        store_id=store_ok.id,
        platform_sku="SO-P-1",
        internal_sku="SO-INT-1",
        title="订单SKU",
        aliases_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add_all([carrier, sku_ok])
        session.flush()
        for ship_id, dest_id in ((ship_ok_id, wh_dest.id), (ship_oob_id, wh_oob.id)):
            session.add(
                Shipment(
                    id=ship_id,
                    carrier_id=carrier.id,
                    origin_warehouse_id=wh_ok.id,
                    destination_warehouse_id=dest_id,
                    status="in_transit",
                    provenance_json={"actionId": "seed"},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

    admin_human = _create_principal(api_engine, roles=(Role.ADMIN.value,))
    assert admin_human.user_id is not None
    admin_agent = _as_agent(admin_human, agent_id="p2-ingest-agent")

    # 双维范围配置: 仅允许 store_ok 与 {wh_ok, wh_dest}
    _set_global_scope(
        api_engine,
        entity="SalesOrder",
        scope_type="storeIds",
        ids=[store_ok.id],
        updated_by=admin_human.user_id,
    )
    _set_global_scope(
        api_engine,
        entity="SalesOrder",
        scope_type="warehouseIds",
        ids=[wh_ok.id, wh_dest.id],
        updated_by=admin_human.user_id,
    )
    _set_global_scope(
        api_engine,
        entity="TrackingEvent",
        scope_type="warehouseIds",
        ids=[wh_ok.id, wh_dest.id],
        updated_by=admin_human.user_id,
    )

    # 1. SalesOrder.ingest: 双维允许范围内投射成功, 且与 HTTP 详情/异常动作视图一致
    so_h_id, so_a_id = uuid4(), uuid4()
    batch_so_h, raw_so_h = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="SalesOrder",
        action="SalesOrder.ingest",
        row_payloads=[
            {
                "id": str(so_h_id),
                "storeId": str(store_ok.id),
                "orderNo": "SO-TP-H-1",
                "orderedAt": "2026-11-21T08:00:00+00:00",
                "status": "pending",
                "fulfillment": "FBA",
                "warehouseId": str(wh_ok.id),
                "lines": [
                    {
                        "internalSku": "SO-INT-UNMAPPED",
                        "title": "未映射测试SKU",
                        "qty": 2,
                        "unitPrice": {"amountMinor": 50_000, "currency": "USD"},
                    }
                ],
            }
        ],
    )
    batch_so_a, raw_so_a = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="SalesOrder",
        action="SalesOrder.ingest",
        row_payloads=[
            {
                "id": str(so_a_id),
                "storeId": str(store_ok.id),
                "orderNo": "SO-TP-A-1",
                "orderedAt": "2026-11-21T09:00:00+00:00",
                "status": "pending",
                "fulfillment": "FBA",
                "warehouseId": str(wh_ok.id),
                "lines": [
                    {
                        "internalSku": "SO-INT-1",
                        "title": "已映射测试SKU",
                        "qty": 3,
                        "unitPrice": {"amountMinor": 60_000, "currency": "USD"},
                    }
                ],
            }
        ],
    )

    _switch_principal(json_client, monkeypatch, admin_human)
    resp_so_h = json_client.post(
        f"/api/v1/ingest/batches/{batch_so_h}/project",
        headers={"Idempotency-Key": "p2-so-proj-h", "X-Request-ID": "req-p2-so-proj-h"},
    )
    assert resp_so_h.status_code == 200, resp_so_h.text

    _switch_principal(json_client, monkeypatch, admin_agent)
    resp_so_a = json_client.post(
        f"/api/v1/ingest/batches/{batch_so_a}/project",
        headers={"Idempotency-Key": "p2-so-proj-a", "X-Request-ID": "req-p2-so-proj-a"},
    )
    assert resp_so_a.status_code == 200, resp_so_a.text

    # 验证 HTTP 详情视图与数据库落库一致, 并验证可衔接 OrderException.tag
    for oid, expected_no in ((so_h_id, "SO-TP-H-1"), (so_a_id, "SO-TP-A-1")):
        detail = json_client.get(f"/api/v1/sales/orders/{oid}")
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["orderNo"] == expected_no
        assert body["storeId"] == str(store_ok.id)
        assert body["warehouseId"] == str(wh_ok.id)
        assert len(body["lines"]) == 1

    with Session(api_engine) as fresh:
        exc_row = fresh.scalar(
            select(OrderException).where(
                OrderException.order_id == so_h_id,
                OrderException.kind == "sku_unmapped",
            )
        )
        assert exc_row is not None
        exc_id = exc_row.id

    tag_resp = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        json={"tags": ["need_mapping"], "expectedVersion": 1},
        headers={"Idempotency-Key": "p2-so-exc-tag", "X-Request-ID": "req-p2-so-exc-tag"},
    )
    assert tag_resp.status_code == 200, tag_resp.text
    assert tag_resp.json()["tags"] == ["need_mapping"]

    # SalesOrder 双维越界拒绝一致性 (超店铺 / 超仓库 / 在途仓)
    batch_so_oob_store, _ = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="SalesOrder",
        action="SalesOrder.ingest",
        row_payloads=[
            {
                "id": str(uuid4()),
                "storeId": str(store_oob.id),
                "orderNo": "SO-OOB-STORE",
                "warehouseId": str(wh_ok.id),
            }
        ],
    )
    batch_so_oob_wh, _ = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="SalesOrder",
        action="SalesOrder.ingest",
        row_payloads=[
            {
                "id": str(uuid4()),
                "storeId": str(store_ok.id),
                "orderNo": "SO-OOB-WH",
                "warehouseId": str(wh_oob.id),
            }
        ],
    )
    batch_so_transit, _ = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="SalesOrder",
        action="SalesOrder.ingest",
        row_payloads=[
            {
                "id": str(uuid4()),
                "storeId": str(store_ok.id),
                "orderNo": "SO-TRANSIT",
                "warehouseId": str(TRANSIT_WAREHOUSE_ID),
            }
        ],
    )
    for p_item in (admin_human, admin_agent):
        _switch_principal(json_client, monkeypatch, p_item)
        r_store = json_client.post(f"/api/v1/ingest/batches/{batch_so_oob_store}/project")
        assert r_store.status_code == 403 and r_store.json()["code"] == "DATA_SCOPE_DENIED"
        r_wh = json_client.post(f"/api/v1/ingest/batches/{batch_so_oob_wh}/project")
        assert r_wh.status_code == 403 and r_wh.json()["code"] == "DATA_SCOPE_DENIED"
        r_tr = json_client.post(f"/api/v1/ingest/batches/{batch_so_transit}/project")
        assert (
            r_tr.status_code == 422 and r_tr.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"
        )

    # 2. TrackingEvent.ingest: 投射一致性 + HTTP 视图及 TrackingEvent.classify 衔接
    trk_h_id, trk_a_id = uuid4(), uuid4()
    batch_trk_h, raw_trk_h = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="TrackingEvent",
        action="TrackingEvent.ingest",
        row_payloads=[
            {
                "id": str(trk_h_id),
                "shipmentId": str(ship_ok_id),
                "at": "2026-11-22T10:00:00+00:00",
                "status": "arrived_port",
                "location": "US-LAX",
                "tags": ["normal"],
            }
        ],
    )
    batch_trk_a, raw_trk_a = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="TrackingEvent",
        action="TrackingEvent.ingest",
        row_payloads=[
            {
                "id": str(trk_a_id),
                "shipmentId": str(ship_ok_id),
                "at": "2026-11-23T12:00:00+00:00",
                "status": "customs_hold",
                "location": "US-LGB",
                "tags": ["customs_hold"],
            }
        ],
    )

    _switch_principal(json_client, monkeypatch, admin_human)
    resp_trk_h = json_client.post(
        f"/api/v1/ingest/batches/{batch_trk_h}/project",
        headers={"Idempotency-Key": "p2-trk-proj-h", "X-Request-ID": "req-p2-trk-proj-h"},
    )
    assert resp_trk_h.status_code == 200, resp_trk_h.text

    _switch_principal(json_client, monkeypatch, admin_agent)
    resp_trk_a = json_client.post(
        f"/api/v1/ingest/batches/{batch_trk_a}/project",
        headers={"Idempotency-Key": "p2-trk-proj-a", "X-Request-ID": "req-p2-trk-proj-a"},
    )
    assert resp_trk_a.status_code == 200, resp_trk_a.text

    trk_list = json_client.get("/api/v1/logistics/tracking")
    assert trk_list.status_code == 200
    listed_trk_ids = {item["id"] for item in trk_list.json()["items"]}
    assert {str(trk_h_id), str(trk_a_id)}.issubset(listed_trk_ids)

    cls_resp = json_client.post(
        f"/api/v1/logistics/tracking/{trk_h_id}/classify",
        json={"expectedVersion": 1, "tags": ["delay"]},
        headers={"Idempotency-Key": "p2-trk-cls-a", "X-Request-ID": "req-p2-trk-cls-a"},
    )
    assert cls_resp.status_code == 200, cls_resp.text
    assert cls_resp.json()["tags"] == ["delay"]

    # TrackingEvent 越界拒绝一致性
    batch_trk_oob, _ = _seed_projection_batch(
        api_engine,
        owner_id=admin_human.user_id,
        entity="TrackingEvent",
        action="TrackingEvent.ingest",
        row_payloads=[
            {
                "id": str(uuid4()),
                "shipmentId": str(ship_oob_id),
                "at": "2026-11-23T14:00:00Z",
                "status": "in_transit",
            }
        ],
    )
    for p_item in (admin_human, admin_agent):
        _switch_principal(json_client, monkeypatch, p_item)
        r_trk_oob = json_client.post(f"/api/v1/ingest/batches/{batch_trk_oob}/project")
        assert r_trk_oob.status_code == 403 and r_trk_oob.json()["code"] == "DATA_SCOPE_DENIED"

    # 全新 Session 校验 SalesOrder & TrackingEvent 的版本、溯源与审计记录
    with Session(api_engine) as fresh:
        for entity_name, eid, batch_id, raw_id, actor_type in (
            ("SalesOrder", str(so_h_id), batch_so_h, raw_so_h[0], "human"),
            ("SalesOrder", str(so_a_id), batch_so_a, raw_so_a[0], "agent"),
            ("TrackingEvent", str(trk_h_id), batch_trk_h, raw_trk_h[0], "human"),
            ("TrackingEvent", str(trk_a_id), batch_trk_a, raw_trk_a[0], "agent"),
        ):
            ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == entity_name,
                    EntityVersion.entity_id == eid,
                    EntityVersion.action_id == "IngestBatch.project",
                )
            )
            assert ver is not None
            assert ver.actor_type == actor_type
            assert ver.source_batch_id == batch_id
            assert ver.source_raw_row_id == raw_id
            assert fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == eid)) is not None

        _assert_audit_record(
            fresh,
            request_id="req-p2-so-proj-h",
            action="IngestBatch.project",
            target_type="SalesOrder",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-so-proj-a",
            action="IngestBatch.project",
            target_type="SalesOrder",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_human.user_id,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-trk-proj-h",
            action="IngestBatch.project",
            target_type="TrackingEvent",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
        _assert_audit_record(
            fresh,
            request_id="req-p2-trk-proj-a",
            action="IngestBatch.project",
            target_type="TrackingEvent",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_human.user_id,
        )


def test_two_path_p2_cross_risk_tiers_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """验证 TWO_PATH_ONLY_REASONS 四档风险(low/medium/high/critical)双路径一致性与审计留痕."""
    _ensure_transit_warehouse(api_engine)
    wh_ok = _seed_warehouse(api_engine, "双路径允许仓", kind="domestic", country="CN")
    wh_oob = _seed_warehouse(api_engine, "双路径越界仓", kind="overseas", country="US")
    store_ok = _seed_store(api_engine, "双路径测试店")
    now = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)

    supplier_id = uuid4()
    batch_id = uuid4()
    alert_h_id = uuid4()
    alert_a_id = uuid4()
    alert_oob_id = uuid4()

    supplier = Supplier(
        id=supplier_id,
        name="双路径测试供应商",
        currency="USD",
        status="active",
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sku = Sku(
        id=uuid4(),
        store_id=store_ok.id,
        platform_sku="TWOP-P-1",
        internal_sku="TWOP-INT-1",
        title="双路径测试商品",
        aliases_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    batch = Batch(
        id=batch_id,
        batch_no="B-TWOP-001",
        internal_sku="TWOP-INT-1",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    alert_h = InventoryAlert(
        id=alert_h_id,
        warehouse_id=wh_ok.id,
        internal_sku="TWOP-INT-1",
        batch_id=None,
        batch_key="",
        kind="below_safety",
        current_qty=2,
        threshold_qty=10,
        expires_at=None,
        status="open",
        acked_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    alert_a = InventoryAlert(
        id=alert_a_id,
        warehouse_id=wh_ok.id,
        internal_sku="TWOP-INT-2",
        batch_id=None,
        batch_key="",
        kind="below_safety",
        current_qty=1,
        threshold_qty=8,
        expires_at=None,
        status="open",
        acked_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    alert_oob = InventoryAlert(
        id=alert_oob_id,
        warehouse_id=wh_oob.id,
        internal_sku="TWOP-INT-OOB",
        batch_id=None,
        batch_key="",
        kind="below_safety",
        current_qty=1,
        threshold_qty=5,
        expires_at=None,
        status="open",
        acked_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add_all([supplier, sku, batch, alert_h, alert_a, alert_oob])
        session.flush()
        post_stock_movement(
            session,
            warehouse_id=wh_ok.id,
            internal_sku="TWOP-INT-1",
            batch_id=batch_id,
            qty_delta=20,
            value_delta_minor=2_000_000,
            source_type="seed",
            source_id=uuid4(),
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )

    admin_human = _create_principal(
        api_engine,
        roles=(Role.ADMIN.value,),
        warehouse_ids=[wh_ok.id],
    )
    assert admin_human.user_id is not None
    admin_agent = _as_agent(admin_human, agent_id="p2-two-path-agent")
    approver = _create_principal(
        api_engine,
        roles=(Role.FINANCE.value, Role.ADMIN.value),
        warehouse_ids=[wh_ok.id],
    )
    viewer = _create_principal(api_engine, roles=(Role.VIEWER.value,))

    _set_global_scope(
        api_engine,
        entity="*",
        scope_type="warehouseIds",
        ids=[wh_ok.id],
        updated_by=admin_human.user_id,
    )
    _set_global_scope(
        api_engine,
        entity="*",
        scope_type="storeIds",
        ids=[store_ok.id],
        updated_by=admin_human.user_id,
    )

    # --- 1. low 风险: InventoryAlert.ack 与 Report.run ---
    _switch_principal(json_client, monkeypatch, admin_human)
    rep_create = json_client.post(
        "/api/v1/reports",
        json={
            "name": "P2双路径销售报表",
            "sourceEntity": "PurchaseOrder",
            "columns": [{"field": "id"}, {"field": "status"}],
        },
        headers={"Idempotency-Key": "p2-rep-create"},
    )
    assert rep_create.status_code == 201, rep_create.text
    report_id = rep_create.json()["id"]

    for p_item, aid, tag, expected_actor, expected_obo in (
        (admin_human, alert_h_id, "h", "human", None),
        (admin_agent, alert_a_id, "a", "agent", admin_human.user_id),
    ):
        _switch_principal(json_client, monkeypatch, p_item)
        ack_resp = json_client.post(
            f"/api/v1/inventory/alerts/{aid}/ack",
            json={"comment": f"ack-{tag}"},
            headers={"Idempotency-Key": f"p2-ack-{tag}", "X-Request-ID": f"req-p2-ack-{tag}"},
        )
        assert ack_resp.status_code == 200, ack_resp.text
        assert ack_resp.json()["status"] == "acked"

        run_resp = json_client.post(
            f"/api/v1/reports/{report_id}/run",
            json={"reason": f"run-{tag}"},
            headers={"Idempotency-Key": f"p2-run-{tag}", "X-Request-ID": f"req-p2-run-{tag}"},
        )
        assert run_resp.status_code == 200, run_resp.text
        run_id = run_resp.json()["runId"]

        assert (
            json_client.post(
                f"/api/v1/inventory/alerts/{alert_oob_id}/ack",
                json={"comment": "oob"},
            ).status_code
            == 403
        )
        with Session(api_engine) as fresh:
            alert_row = fresh.get(InventoryAlert, aid)
            assert alert_row is not None and alert_row.status == "acked"
            assert fresh.get(ReportRun, UUID(run_id)) is not None
            _assert_audit_record(
                fresh,
                request_id=f"req-p2-ack-{tag}",
                action="InventoryAlert.ack",
                target_type="InventoryAlert",
                expected_actor_type=expected_actor,
                expected_on_behalf_of=expected_obo,
            )
            _assert_audit_record(
                fresh,
                request_id=f"req-p2-run-{tag}",
                action="Report.run",
                target_type="Report",
                expected_actor_type=expected_actor,
                expected_on_behalf_of=expected_obo,
            )

    # --- 2. medium 风险: PurchaseOrder.create / DemandFactor.create / Carrier.create ---
    po_ids: dict[str, UUID] = {}
    for p_item, tag, expected_actor, expected_obo in (
        (admin_human, "h", "human", None),
        (admin_agent, "a", "agent", admin_human.user_id),
    ):
        _switch_principal(json_client, monkeypatch, p_item)
        po_req_id = f"req-p2-po-c-{tag}"
        po_resp = json_client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(supplier_id),
                "currency": "USD",
                "rate": "7.2",
                "warehouseId": str(wh_ok.id),
                "lines": [
                    {
                        "internalSku": "TWOP-INT-1",
                        "qty": 5,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-10T00:00:00Z",
                    }
                ],
            },
            headers={"Idempotency-Key": f"p2-po-c-{tag}", "X-Request-ID": po_req_id},
        )
        assert po_resp.status_code == 201, po_resp.text
        po_id = po_resp.json()["id"]
        po_ids[tag] = UUID(po_id)

        df_req_id = f"req-p2-df-c-{tag}"
        df_resp = json_client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            json={
                "scope": f"warehouse:{wh_ok.id}",
                "multiplier": "1.25",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-15",
            },
            headers={"Idempotency-Key": f"p2-df-c-{tag}", "X-Request-ID": df_req_id},
        )
        assert df_resp.status_code == 201, df_resp.text
        df_id = df_resp.json()["id"]

        car_req_id = f"req-p2-car-c-{tag}"
        car_resp = json_client.post(
            "/api/v1/logistics/carriers",
            json={"name": f"双路径承运商-{tag}"},
            headers={"Idempotency-Key": f"p2-car-c-{tag}", "X-Request-ID": car_req_id},
        )
        assert car_resp.status_code == 201, car_resp.text
        car_id = car_resp.json()["id"]

        with Session(api_engine) as fresh:
            assert fresh.get(PurchaseOrder, UUID(po_id)) is not None
            assert fresh.get(DemandFactor, UUID(df_id)) is not None
            assert fresh.get(Carrier, UUID(car_id)) is not None
            for eid, action_name, target_type, req_id in (
                (po_id, "PurchaseOrder.create", "PurchaseOrder", po_req_id),
                (df_id, "DemandFactor.create", "DemandFactor", df_req_id),
                (car_id, "Carrier.create", "Carrier", car_req_id),
            ):
                undo_row = fresh.scalar(select(AgentUndo).where(AgentUndo.entity_id == eid))
                assert undo_row is not None, f"medium 动作未写入 AgentUndo: {action_name}"
                _assert_audit_record(
                    fresh,
                    request_id=req_id,
                    action=action_name,
                    target_type=target_type,
                    expected_actor_type=expected_actor,
                    expected_on_behalf_of=expected_obo,
                )

    # --- 3. high 风险: PurchaseOrder.submit 与 InventoryDoc.post ---
    _switch_principal(json_client, monkeypatch, admin_human)
    doc_auto_h = json_client.post(
        "/api/v1/inventory/docs",
        json={
            "kind": "in",
            "warehouseId": str(wh_ok.id),
            "lines": [
                {
                    "internalSku": "TWOP-INT-1",
                    "qty": 4,
                    "batchId": str(batch_id),
                    "amount": {"amountMinor": 400_000, "currency": "CNY"},
                }
            ],
        },
        headers={"Idempotency-Key": "p2-doc-c-auto-h"},
    )
    assert doc_auto_h.status_code == 201, doc_auto_h.text
    doc_auto_h_id = UUID(doc_auto_h.json()["id"])

    post_auto_h = json_client.post(
        f"/api/v1/inventory/docs/{doc_auto_h_id}/post",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p2-doc-post-auto-h", "X-Request-ID": "req-doc-post-auto-h"},
    )
    assert post_auto_h.status_code == 200, post_auto_h.text
    assert post_auto_h.json()["applied"] is True
    assert post_auto_h.json()["status"] == "posted"

    _switch_principal(json_client, monkeypatch, admin_agent)
    doc_auto_a = json_client.post(
        "/api/v1/inventory/docs",
        json={
            "kind": "in",
            "warehouseId": str(wh_ok.id),
            "lines": [
                {
                    "internalSku": "TWOP-INT-1",
                    "qty": 6,
                    "batchId": str(batch_id),
                    "amount": {"amountMinor": 600_000, "currency": "CNY"},
                }
            ],
        },
        headers={"Idempotency-Key": "p2-doc-c-auto-a"},
    )
    assert doc_auto_a.status_code == 201, doc_auto_a.text
    doc_auto_a_id = UUID(doc_auto_a.json()["id"])

    post_auto_a = json_client.post(
        f"/api/v1/inventory/docs/{doc_auto_a_id}/post",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p2-doc-post-auto-a", "X-Request-ID": "req-doc-post-auto-a"},
    )
    assert post_auto_a.status_code == 200, post_auto_a.text
    assert post_auto_a.json()["applied"] is False
    assert post_auto_a.json()["status"] == "awaiting_initiator"

    _switch_principal(json_client, monkeypatch, admin_human)
    confirm_doc = json_client.post(
        f"/api/v1/approvals/{post_auto_a.json()['approvalId']}/initiator-confirm",
        json={},
    )
    assert confirm_doc.status_code == 200 and confirm_doc.json()["status"] == "initiator_confirmed"

    with Session(api_engine) as fresh:
        assert fresh.get(InventoryDoc, doc_auto_h_id).status == "posted"  # type: ignore[union-attr]
        assert fresh.get(InventoryDoc, doc_auto_a_id).status == "posted"  # type: ignore[union-attr]
        bal = fresh.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == wh_ok.id,
                StockBalance.internal_sku == "TWOP-INT-1",
                StockBalance.batch_key == str(batch_id),
            )
        )
        assert bal is not None and bal.on_hand == 30

    # 有审批规则时: Human 与 Agent 均进入 pending, 审批人批准前不变, 批准后一致落库
    assert approver.user_id is not None
    _add_workflow_approver(api_engine, "purchaseorder", approver.user_id)
    _add_workflow_approver(api_engine, "inventorydoc", approver.user_id)

    po_sub_h = po_ids["h"]
    po_sub_a = po_ids["a"]
    doc_req_ids: list[UUID] = []
    approval_ids: list[str] = []

    for p_item, po_id, tag, expected_actor, expected_obo in (
        (admin_human, po_sub_h, "h", "human", None),
        (admin_agent, po_sub_a, "a", "agent", admin_human.user_id),
    ):
        _switch_principal(json_client, monkeypatch, p_item)
        po_sub = json_client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            json={"expectedVersion": 1, "comment": f"submit-{tag}"},
            headers={"Idempotency-Key": f"p2-po-sub-{tag}", "X-Request-ID": f"req-po-sub-{tag}"},
        )
        assert po_sub.status_code == 200, po_sub.text
        assert po_sub.json()["applied"] is False
        assert po_sub.json()["status"] == "pending"
        approval_ids.append(po_sub.json()["approvalId"])

        doc_c = json_client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(wh_ok.id),
                "lines": [{"internalSku": "TWOP-INT-1", "qty": 2, "batchId": str(batch_id)}],
            },
            headers={"Idempotency-Key": f"p2-doc-req-c-{tag}"},
        )
        assert doc_c.status_code == 201, doc_c.text
        doc_id = UUID(doc_c.json()["id"])
        doc_req_ids.append(doc_id)

        doc_p = json_client.post(
            f"/api/v1/inventory/docs/{doc_id}/post",
            json={"expectedVersion": 1},
            headers={
                "Idempotency-Key": f"p2-doc-req-p-{tag}",
                "X-Request-ID": f"req-doc-req-p-{tag}",
            },
        )
        assert doc_p.status_code == 200, doc_p.text
        assert doc_p.json()["applied"] is False
        assert doc_p.json()["status"] == "pending"
        approval_ids.append(doc_p.json()["approvalId"])

        with Session(api_engine) as fresh:
            assert fresh.get(PurchaseOrder, po_id).status == "draft"  # type: ignore[union-attr]
            assert fresh.get(InventoryDoc, doc_id).status == "draft"  # type: ignore[union-attr]
            _assert_audit_record(
                fresh,
                request_id=f"req-po-sub-{tag}",
                action="PurchaseOrder.submit",
                target_type="PurchaseOrder",
                expected_actor_type=expected_actor,
                expected_on_behalf_of=expected_obo,
            )
            _assert_audit_record(
                fresh,
                request_id=f"req-doc-req-p-{tag}",
                action="InventoryDoc.post",
                target_type="InventoryDoc",
                expected_actor_type=expected_actor,
                expected_on_behalf_of=expected_obo,
            )

    _switch_principal(json_client, monkeypatch, approver)
    for app_id in approval_ids:
        dec = json_client.post(
            f"/api/v1/approvals/{app_id}/decide",
            json={"decision": "approve", "comment": "P2双路径审批批准"},
        )
        assert dec.status_code == 200 and dec.json()["status"] == "approved"

    with Session(api_engine) as fresh:
        for po_id in (po_sub_h, po_sub_a):
            assert fresh.get(PurchaseOrder, po_id).status == "approved"  # type: ignore[union-attr]
        for doc_id in doc_req_ids:
            assert fresh.get(InventoryDoc, doc_id).status == "posted"  # type: ignore[union-attr]
        bal_after = fresh.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == wh_ok.id,
                StockBalance.internal_sku == "TWOP-INT-1",
                StockBalance.batch_key == str(batch_id),
            )
        )
        assert bal_after is not None and bal_after.on_hand == 26

    # --- 4. critical 风险: PurchaseOrder.cancel 与 StockCount.post ---
    _switch_principal(json_client, monkeypatch, admin_human)
    cnt_create = json_client.post(
        "/api/v1/inventory/counts",
        json={"warehouseId": str(wh_ok.id)},
        headers={"Idempotency-Key": "p2-cnt-create"},
    )
    assert cnt_create.status_code == 201, cnt_create.text
    count_id = UUID(cnt_create.json()["id"])

    cnt_lines = json_client.patch(
        f"/api/v1/inventory/counts/{count_id}/lines",
        json={
            "expectedVersion": 1,
            "lines": [{"internalSku": "TWOP-INT-1", "batchId": str(batch_id), "countQty": 25}],
        },
        headers={"Idempotency-Key": "p2-cnt-lines"},
    )
    assert cnt_lines.status_code == 200, cnt_lines.text

    cnt_submit = json_client.post(
        f"/api/v1/inventory/counts/{count_id}/submit",
        json={"expectedVersion": 2},
        headers={"Idempotency-Key": "p2-cnt-submit"},
    )
    assert cnt_submit.status_code == 200 and cnt_submit.json()["status"] == "approved"

    # Agent 统一被阻断 403 AI_AUTONOMY_CAPPED
    _switch_principal(json_client, monkeypatch, admin_agent)
    ai_cancel = json_client.post(
        f"/api/v1/procurement/orders/{po_sub_a}/cancel",
        json={"expectedVersion": 2, "reason": "Agent尝试作废"},
        headers={"Idempotency-Key": "p2-po-cancel-ai"},
    )
    assert ai_cancel.status_code == 403 and ai_cancel.json()["code"] == "AI_AUTONOMY_CAPPED"

    ai_cnt_post = json_client.post(
        f"/api/v1/inventory/counts/{count_id}/post",
        json={"expectedVersion": 3},
        headers={"Idempotency-Key": "p2-cnt-post-ai"},
    )
    assert ai_cnt_post.status_code == 403 and ai_cnt_post.json()["code"] == "AI_AUTONOMY_CAPPED"

    # Human 执行 critical 动作成功
    _switch_principal(json_client, monkeypatch, admin_human)
    h_cancel = json_client.post(
        f"/api/v1/procurement/orders/{po_sub_h}/cancel",
        json={"expectedVersion": 2, "reason": "真人作废采购单"},
        headers={"Idempotency-Key": "p2-po-cancel-h", "X-Request-ID": "req-po-cancel-h"},
    )
    assert h_cancel.status_code == 200, h_cancel.text
    assert h_cancel.json()["status"] == "cancelled"

    h_cnt_post = json_client.post(
        f"/api/v1/inventory/counts/{count_id}/post",
        json={"expectedVersion": 3},
        headers={"Idempotency-Key": "p2-cnt-post-h", "X-Request-ID": "req-cnt-post-h"},
    )
    assert h_cnt_post.status_code == 200, h_cnt_post.text
    assert h_cnt_post.json()["status"] == "posted"

    # 无权限角色 (viewer) 对各风险档均返回 404
    _switch_principal(json_client, monkeypatch, viewer)
    assert (
        json_client.post(
            f"/api/v1/inventory/alerts/{alert_h_id}/ack", json={"comment": "viewer"}
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/procurement/orders/{po_sub_a}/cancel", json={"expectedVersion": 2}
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/inventory/counts/{count_id}/post", json={"expectedVersion": 4}
        ).status_code
        == 404
    )

    with Session(api_engine) as fresh:
        assert fresh.get(PurchaseOrder, po_sub_h).status == "cancelled"  # type: ignore[union-attr]
        assert fresh.get(PurchaseOrder, po_sub_a).status == "approved"  # type: ignore[union-attr]
        assert fresh.get(StockCount, count_id).status == "posted"  # type: ignore[union-attr]
        _assert_audit_record(
            fresh,
            request_id="req-po-cancel-h",
            action="PurchaseOrder.cancel",
            target_type="PurchaseOrder",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
        _assert_audit_record(
            fresh,
            request_id="req-cnt-post-h",
            action="StockCount.post",
            target_type="StockCount",
            expected_actor_type="human",
            expected_on_behalf_of=None,
        )
