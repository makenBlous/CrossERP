"""高风险批准后必须执行业务动作。旧实现把 target_id 写成动作名且批准后不生效。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    FxRate,
    IamDataScopeRule,
    Issue,
    MappingRule,
    SkuCost,
    SkuMapping,
    Store,
    UserRole,
    Voucher,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal


def _principal(role: str, *, agent: bool = False) -> Principal:
    user_id = uuid4()
    return Principal(
        user_id=user_id,
        roles=frozenset({role}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="fix4-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="fix4-run" if agent else None,
    )


def _install(client: TestClient, principal: Principal, role: str | None) -> Principal:
    with Session(client.app.state.database_engine) as session, session.begin():
        user = create_user(
            session,
            username=f"fix4-{uuid4().hex[:10]}",
            password="Fix4-test-password-123",
            roles=() if role is None else (role,),
        )
        user_id = user.id
    effective = replace(
        principal,
        user_id=user_id,
        on_behalf_of=user_id if principal.is_agent else None,
    )
    client.app.dependency_overrides[get_principal] = lambda: effective
    return effective


def _switch(client: TestClient, principal: Principal) -> None:
    client.app.dependency_overrides[get_principal] = lambda: principal


def _approver_rule(engine, approval_type: str, approver_id: UUID) -> None:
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


def _approval_for(engine, target_id: str) -> Approval:
    with Session(engine) as session:
        row = session.scalar(select(Approval).where(Approval.target_id == target_id))
        assert row is not None
        session.expunge(row)
        return row


def _decide(client: TestClient, approval_id: UUID, decision: str = "approve"):
    return client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": decision, "comment": "复核"},
    )


def _fee_rule(engine, *, store_id: UUID | None = None, version: int = 1) -> str:
    rule_id = uuid4()
    body: dict[str, str] = {
        "amountType": "ItemFees",
        "amountDescription": "Commission",
        "feeCategory": "commission",
    }
    if store_id is not None:
        body["storeId"] = str(store_id)
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            MappingRule(
                id=rule_id,
                rule_key=f"fee-{rule_id.hex[:8]}",
                rule_version="v1",
                kind="fee",
                body_json=body,
                status="active",
                verified=False,
                version=version,
                created_at=now,
                updated_at=now,
            )
        )
    return str(rule_id)


def _column_rule(engine) -> str:
    rule_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            MappingRule(
                id=rule_id,
                rule_key=f"col-{rule_id.hex[:8]}",
                rule_version="v1",
                kind="column",
                body_json={"columns": {"orderId": "Order ID"}},
                status="active",
                verified=False,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return str(rule_id)


def test_fee_map_confirm_uses_rule_id_and_applies_only_after_approval(
    json_client: TestClient, api_engine
) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "mappingrule", approver.user_id)
    rule_id = _fee_rule(api_engine)

    submitted = json_client.post(
        f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-pending"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["state"] == "pending"
    assert submitted.json()["applied"] is False
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None
        assert row.verified is False
        assert row.version == 1
        approval = fresh.scalar(select(Approval).where(Approval.target_id == rule_id))
        assert approval is not None
        assert approval.target_id == rule_id
        assert approval.target_id != "MappingRule.confirm"
        assert approval.state == "pending"
        assert str(approver.user_id) in approval.approver_ids
        approval_id = approval.id

    _switch(json_client, initiator)
    self_approved = _decide(json_client, approval_id)
    assert self_approved.status_code == 404
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.verified is False and row.version == 1

    _switch(json_client, approver)
    decided = _decide(json_client, approval_id)
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "approved"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None
        assert row.verified is True
        assert row.version == 2
        event = fresh.scalar(
            select(EntityEvent).where(
                EntityEvent.event_type == "approval.decided",
                EntityEvent.entity_id == rule_id,
            )
        )
        assert event is not None
        assert event.payload_json["applied"] is True
        assert event.payload_json["decision"] == "approve"
        decide_audit = fresh.scalar(
            select(AuditLog).where(AuditLog.action == "approval.approve")
        )
        effect_audit = fresh.scalar(
            select(AuditLog).where(AuditLog.action == "MappingRule.confirm")
        )
        assert decide_audit is not None
        assert decide_audit.actor_user_id == approver.user_id
        assert effect_audit is not None
        assert effect_audit.actor_user_id == initiator.user_id
        assert effect_audit.on_behalf_of is None
        assert effect_audit.approval_id == approval_id

    repeated = _decide(json_client, approval_id)
    assert repeated.status_code == 409
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.verified is True and row.version == 2


def test_fee_map_reject_does_not_apply(json_client: TestClient, api_engine) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "mappingrule", approver.user_id)
    rule_id = _fee_rule(api_engine)
    submitted = json_client.post(
        f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-reject"},
    )
    assert submitted.status_code == 200, submitted.text
    approval = _approval_for(api_engine, rule_id)
    _switch(json_client, approver)
    rejected = _decide(json_client, approval.id, "reject")
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.verified is False and row.version == 1
        event = fresh.scalar(
            select(EntityEvent).where(EntityEvent.event_type == "approval.decided")
        )
        assert event is not None
        assert event.payload_json["applied"] is False
        assert event.payload_json["decision"] == "reject"


def test_human_without_approver_auto_effects_and_records_reason(
    json_client: TestClient, api_engine
) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    rule_id = _fee_rule(api_engine)
    response = json_client.post(
        f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-auto"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "auto_effective"
    assert response.json()["applied"] is True
    assert response.json()["resolution"]["reason"] == "no_rule"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        approval = fresh.scalar(select(Approval).where(Approval.target_id == rule_id))
        assert row is not None and row.verified is True and row.version == 2
        assert approval is not None
        assert approval.state == "auto_effective"
        assert approval.approver is None
        assert initiator.user_id is not None


def test_agent_high_risk_without_approver_waits_for_initiator(
    json_client: TestClient, api_engine
) -> None:
    agent = _install(json_client, _principal(Role.ADMIN.value, agent=True), Role.ADMIN.value)
    rule_id = _fee_rule(api_engine)
    submitted = json_client.post(
        f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-agent"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["state"] == "awaiting_initiator"
    assert submitted.json()["applied"] is False
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.verified is False and row.version == 1
    approval = _approval_for(api_engine, rule_id)
    denied = json_client.post(
        f"/api/v1/approvals/{approval.id}/initiator-confirm",
        json={"expectedVersion": 1, "id": rule_id},
    )
    assert denied.status_code == 403
    human = replace(
        agent,
        actor_type=ActorType.HUMAN,
        agent_id=None,
        on_behalf_of=None,
        channel="web",
    )
    _switch(json_client, human)
    confirmed = json_client.post(
        f"/api/v1/approvals/{approval.id}/initiator-confirm",
        json={"expectedVersion": 1, "id": rule_id},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "initiator_confirmed"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.verified is True and row.version == 2
        effect_audit = fresh.scalar(
            select(AuditLog)
            .where(AuditLog.action == "MappingRule.confirm")
            .order_by(AuditLog.seq.desc())
        )
        assert effect_audit is not None
        assert effect_audit.actor_user_id == agent.user_id
        assert effect_audit.on_behalf_of == str(agent.on_behalf_of)


def test_revoked_permission_scope_change_and_version_conflict_do_not_write(
    json_client: TestClient, api_engine
) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "mappingrule", approver.user_id)
    visible = uuid4()
    other = uuid4()
    with Session(api_engine) as session, session.begin():
        session.add_all(
            [
                Store(id=visible, platform="amazon", marketplace="US", name="可见", currency="USD"),
                Store(id=other, platform="amazon", marketplace="US", name="其他", currency="USD"),
            ]
        )
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="fix4-fee-scope",
                entity="MappingRule",
                scope_type="storeIds",
                values=[str(visible)],
                updated_by=initiator.user_id,
                updated_at=datetime.now(UTC),
            )
        )
    revoked_id = _fee_rule(api_engine, store_id=visible)
    scoped_id = _fee_rule(api_engine, store_id=visible)
    stale_id = _fee_rule(api_engine, store_id=visible)

    revoked = json_client.post(
        f"/api/v1/finance/fee-map/{revoked_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-revoke"},
    )
    scoped = json_client.post(
        f"/api/v1/finance/fee-map/{scoped_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-scope"},
    )
    stale = json_client.post(
        f"/api/v1/finance/fee-map/{stale_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-stale"},
    )
    assert revoked.status_code == scoped.status_code == stale.status_code == 200
    revoked_approval = _approval_for(api_engine, revoked_id)
    scoped_approval = _approval_for(api_engine, scoped_id)
    stale_approval = _approval_for(api_engine, stale_id)

    with Session(api_engine) as session, session.begin():
        session.execute(delete(UserRole).where(UserRole.user_id == initiator.user_id))
    _switch(json_client, approver)
    denied = _decide(json_client, revoked_approval.id)
    assert denied.status_code == 404
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(revoked_id))
        approval = fresh.get(Approval, revoked_approval.id)
        assert row is not None and row.verified is False and row.version == 1
        assert approval is not None and approval.state == "pending"

    with Session(api_engine) as session, session.begin():
        grant_role(session, initiator.user_id, Role.ADMIN.value)
        rule = session.scalar(
            select(IamDataScopeRule).where(IamDataScopeRule.name == "fix4-fee-scope")
        )
        assert rule is not None
        rule.values = [str(other)]
    out_of_scope = _decide(json_client, scoped_approval.id)
    assert out_of_scope.status_code == 403
    assert out_of_scope.json()["code"] == "DATA_SCOPE_DENIED"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(scoped_id))
        approval = fresh.get(Approval, scoped_approval.id)
        assert row is not None and row.verified is False
        assert approval is not None and approval.state == "pending"

    with Session(api_engine) as session, session.begin():
        rule = session.scalar(
            select(IamDataScopeRule).where(IamDataScopeRule.name == "fix4-fee-scope")
        )
        assert rule is not None
        rule.values = [str(visible)]
        stale_row = session.get(MappingRule, UUID(stale_id))
        assert stale_row is not None
        stale_row.version = 4
    conflict = _decide(json_client, stale_approval.id)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT_VERSION"
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(stale_id))
        approval = fresh.get(Approval, stale_approval.id)
        assert row is not None and row.verified is False and row.version == 4
        assert approval is not None and approval.state == "pending"


def test_repeated_effect_event_runs_once(json_client: TestClient, api_engine) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "mappingrule", approver.user_id)
    rule_id = _fee_rule(api_engine)
    submitted = json_client.post(
        f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "fix4-fee-once"},
    )
    assert submitted.status_code == 200, submitted.text
    approval = _approval_for(api_engine, rule_id)
    _switch(json_client, approver)
    assert _decide(json_client, approval.id).status_code == 200
    from crosserp.platform.approval_effect import apply_approved
    from crosserp.platform.permissions import DefaultPermissionService

    service = json_client.app.state.permission_service
    assert isinstance(service, DefaultPermissionService)
    with Session(api_engine) as session, session.begin():
        row = session.get(Approval, approval.id)
        assert row is not None
        second = apply_approved(session, row, service, request_id="fix4-repeat-event")
        assert second["applied"] is False
    with Session(api_engine) as fresh:
        row = fresh.get(MappingRule, UUID(rule_id))
        assert row is not None and row.version == 2
        events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.event_type == "approval.decided",
                    EntityEvent.entity_id == rule_id,
                )
            )
        )
        assert len(events) == 1


def test_fx_rate_create_waits_then_inserts(json_client: TestClient, api_engine) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "fxrate", approver.user_id)
    body = {
        "period": "2026-11",
        "fromCcy": "USD",
        "toCcy": "CNY",
        "rate": "7.12345678",
        "source": "fix4",
    }
    submitted = json_client.post(
        "/api/v1/finance/fx-rates",
        json=body,
        headers={"Idempotency-Key": "fix4-fx"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["applied"] is False
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(FxRate)) == 0
        approval = fresh.scalar(select(Approval).where(Approval.target_type == "FxRate"))
        assert approval is not None
        assert approval.target_id != "FxRate.create"
        entity_id = approval.target_id
        approval_id = approval.id
    _switch(json_client, approver)
    decided = _decide(json_client, approval_id)
    assert decided.status_code == 200, decided.text
    with Session(api_engine) as fresh:
        row = fresh.get(FxRate, UUID(entity_id))
        assert row is not None
        assert str(row.rate) == "7.12345678"
        version = fresh.scalar(
            select(func.max(EntityVersion.version)).where(EntityVersion.entity_id == entity_id)
        )
        assert version is not None and int(version) >= 1


def test_column_map_and_ingest_rule_wait_then_version(
    json_client: TestClient, api_engine
) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "mappingrule", approver.user_id)
    column_id = _column_rule(api_engine)
    ingest_id = _column_rule(api_engine)
    payload = {"expectedVersion": 1, "body": {"columns": {"orderId": "订单号"}}}
    column = json_client.put(
        f"/api/v1/finance/column-maps/{column_id}",
        json=payload,
        headers={"Idempotency-Key": "fix4-column"},
    )
    ingest = json_client.put(
        f"/api/v1/ingest/mapping-rules/{ingest_id}",
        json=payload,
        headers={"Idempotency-Key": "fix4-ingest"},
    )
    assert column.status_code == 200, column.text
    assert ingest.status_code == 200, ingest.text
    assert column.json()["applied"] is False
    assert ingest.json()["applied"] is False
    with Session(api_engine) as fresh:
        for rule_id in (column_id, ingest_id):
            row = fresh.get(MappingRule, UUID(rule_id))
            assert row is not None and row.status == "active" and row.rule_version == "v1"
            approval = fresh.scalar(select(Approval).where(Approval.target_id == rule_id))
            assert approval is not None
            assert approval.target_id != "MappingRule.update"
    _switch(json_client, approver)
    for rule_id in (column_id, ingest_id):
        approval = _approval_for(api_engine, rule_id)
        decided = _decide(json_client, approval.id)
        assert decided.status_code == 200, decided.text
    with Session(api_engine) as fresh:
        for rule_id in (column_id, ingest_id):
            old = fresh.get(MappingRule, UUID(rule_id))
            assert old is not None and old.status == "superseded"
            successor = fresh.scalar(
                select(MappingRule).where(
                    MappingRule.rule_key == old.rule_key,
                    MappingRule.status == "active",
                )
            )
            assert successor is not None
            assert successor.rule_version == "v2"
            assert successor.id != old.id


def test_sku_cost_create_waits_then_inserts(json_client: TestClient, api_engine) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "skucost", approver.user_id)
    submitted = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": "FIX4-SKU",
            "period": "2026-11",
            "unitCost": {"amountMinor": 123450, "currency": "USD"},
            "source": "manual",
        },
        headers={"Idempotency-Key": "fix4-cost"},
    )
    assert submitted.status_code == 201, submitted.text
    assert submitted.json()["applied"] is False
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(SkuCost)) == 0
        approval = fresh.scalar(select(Approval).where(Approval.target_type == "SkuCost"))
        assert approval is not None
        assert approval.target_id != "SkuCost.create"
        entity_id = approval.target_id
        approval_id = approval.id
    _switch(json_client, approver)
    assert _decide(json_client, approval_id).status_code == 200
    with Session(api_engine) as fresh:
        row = fresh.get(SkuCost, UUID(entity_id))
        assert row is not None
        assert row.internal_sku == "FIX4-SKU"
        assert row.version == 1


def test_sku_mapping_confirm_waits_then_confirms(json_client: TestClient, api_engine) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "skumapping", approver.user_id)
    mapping_id = uuid4()
    now = datetime.now(UTC)
    with Session(api_engine) as session, session.begin():
        store_id = uuid4()
        session.add(
            Store(id=store_id, platform="amazon", marketplace="US", name="映射店", currency="USD")
        )
        session.flush()
        session.add(
            SkuMapping(
                id=mapping_id,
                store_id=store_id,
                platform_sku="AMZ-FIX4",
                internal_sku="INT-FIX4",
                confidence="high",
                source="ai",
                state="suggested",
                version=0,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
    submitted = json_client.post(
        "/api/v1/catalog/mappings/confirm",
        json={"id": str(mapping_id), "expectedVersion": 0},
        headers={"Idempotency-Key": "fix4-mapping"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["applied"] is False
    with Session(api_engine) as fresh:
        row = fresh.get(SkuMapping, mapping_id)
        assert row is not None and row.state == "suggested" and row.version == 0
        approval = fresh.scalar(select(Approval).where(Approval.target_id == str(mapping_id)))
        assert approval is not None
        assert approval.target_id != "SkuMapping.confirm"
        approval_id = approval.id
    _switch(json_client, approver)
    assert _decide(json_client, approval_id).status_code == 200
    with Session(api_engine) as fresh:
        row = fresh.get(SkuMapping, mapping_id)
        assert row is not None
        assert row.state == "confirmed"
        assert row.version == 1


def test_recon_issue_draft_voucher_waits_then_writes_draft(
    json_client: TestClient, api_engine
) -> None:
    initiator = _install(json_client, _principal(Role.ADMIN.value), Role.ADMIN.value)
    approver = _install(json_client, _principal(Role.FINANCE.value), Role.FINANCE.value)
    _switch(json_client, initiator)
    _approver_rule(api_engine, "reconissue", approver.user_id)
    issue_id = uuid4()
    with Session(api_engine) as session, session.begin():
        store = Store(
            id=uuid4(), platform="amazon", marketplace="US", name="凭证店", currency="USD"
        )
        session.add(store)
        session.flush()
        session.add(
            Issue(
                id=issue_id,
                kind="AMOUNT_MISMATCH",
                severity="error",
                detail_json={
                    "store_id": str(store.id),
                    "period": "2026-10",
                    "diff": "2.5000",
                    "source_ref": "fix4",
                },
                status="open",
                created_at=datetime.now(UTC),
            )
        )
    submitted = json_client.post(
        f"/api/v1/finance/issues/{issue_id}/draft-voucher",
        json={"expectedVersion": 0},
        headers={"Idempotency-Key": "fix4-voucher"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "pending"
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0
        approval = fresh.scalar(select(Approval).where(Approval.target_id == str(issue_id)))
        assert approval is not None
        assert approval.target_id != "ReconIssue.draft_voucher"
        approval_id = approval.id
    _switch(json_client, approver)
    assert _decide(json_client, approval_id).status_code == 200
    with Session(api_engine) as fresh:
        voucher = fresh.scalar(select(Voucher).where(Voucher.source_id == str(issue_id)))
        assert voucher is not None
        assert voucher.state == "draft"
        issue = fresh.get(Issue, issue_id)
        assert issue is not None and issue.status == "open"
