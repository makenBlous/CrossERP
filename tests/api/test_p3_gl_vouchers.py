"""P3-01 总账凭证生命周期、规则、导出与红字冲销 API 全链路集成测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crosserp.approval.service import approve as issue_approval_token
from crosserp.approval.service import create as create_approval_record
from crosserp.approval.service import submit as submit_approval_record
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AccountingPeriod,
    AuditLog,
    EntityVersion,
    ExportArtifact,
    IamDataScopeRule,
    ImportBatch,
    ProfitSnapshot,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    SettlementLine,
    SkuCost,
    Store,
    UserRole,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.ledger.write_service import create_balanced_voucher_draft
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.vouchers.service import voucher_payload


def _login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _seed_user(session: Session, username: str, *roles: Role) -> UUID:
    user = create_user(
        session,
        username=username,
        password="Gl-test-password-123",
        roles=roles,
    )
    return user.id


def _seed_store(session: Session, name: str, currency: str = "USD") -> Store:
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name=name,
        currency=currency,
        legal_entity="主体甲",
    )
    session.add(store)
    session.flush()
    return store


def _seed_profit(session: Session, store: Store, period: str = "2026-10") -> ProfitSnapshot:
    snap = ProfitSnapshot(
        id=uuid4(),
        period=period,
        internal_sku="SKU-GL-001",
        store_id=store.id,
        revenue=Decimal("120.5000"),
        fees=Decimal("-15.2500"),
        refunds=Decimal("-10.0000"),
        cogs=Decimal("40.0000"),
        freight=Decimal("5.0000"),
        ads=Decimal("8.0000"),
        profit=Decimal("52.2500"),
        currency=store.currency,
        calc_version="v1",
        inputs_hash="a" * 64,
        qty_sold=2,
        qty_refunded=0,
        qty_net=2,
        promotion=Decimal("0"),
        ads_included=True,
        status="ok",
    )
    session.add(snap)
    session.flush()
    return snap


def _seed_order(
    session: Session,
    store: Store,
    *,
    period: str = "2026-10",
    sku: str = "SKU-ORD-1",
    unit_price: Decimal = Decimal("50.0000"),
    qty: int = 2,
    unit_cost: Decimal | None = Decimal("18.0000"),
) -> SalesOrder:
    now = datetime.fromisoformat(f"{period}-15T10:00:00+00:00")
    order = SalesOrder(
        id=uuid4(),
        store_id=store.id,
        order_no=f"ORD-{uuid4().hex[:8].upper()}",
        ordered_at=now,
        status="shipped",
        fulfillment="Merchant",
        currency=store.currency,
        refund_amount_minor=Decimal("0.0000"),
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(order)
    session.flush()
    line = SalesOrderLine(
        id=uuid4(),
        order_id=order.id,
        line_no=1,
        internal_sku=sku,
        title="测试商品",
        qty=qty,
        unit_price_amount=unit_price,
        currency=store.currency,
    )
    session.add(line)
    if unit_cost is not None:
        session.add(
            SkuCost(
                id=uuid4(),
                internal_sku=sku,
                period=period,
                unit_cost=unit_cost,
                freight_per_unit=Decimal("0.0000"),
                currency=store.currency,
                source="manual",
                valid_from=now,
                created_at=now,
                version=1,
            )
        )
    session.flush()
    return order


def _seed_settlement(session: Session, store: Store, period: str = "2026-10") -> Settlement:
    now = datetime.fromisoformat(f"{period}-20T00:00:00+00:00")
    batch = ImportBatch(
        id=uuid4(),
        connector_id="amazon_settlement",
        connector_version="v1",
        file_name="settle.csv",
        file_sha256=uuid4().hex + uuid4().hex,
        imported_at=now,
        row_count=2,
        status="done",
        error_count=0,
        kind="settlement",
    )
    session.add(batch)
    session.flush()
    settlement = Settlement(
        id=uuid4(),
        store_id=store.id,
        platform="amazon",
        external_id=f"SET-{uuid4().hex[:8].upper()}",
        period_start=now,
        period_end=now,
        total=Decimal("85.0000"),
        currency=store.currency,
        source_batch_id=batch.id,
    )
    session.add(settlement)
    session.flush()
    session.add_all(
        [
            SettlementLine(
                id=uuid4(),
                settlement_id=settlement.id,
                transaction_type="Order",
                amount=Decimal("100.0000"),
            ),
            SettlementLine(
                id=uuid4(),
                settlement_id=settlement.id,
                transaction_type="Fee",
                amount=Decimal("-15.0000"),
            ),
        ]
    )
    session.flush()
    return settlement


def _headers(csrf: str, key: str, request_id: str | None = None) -> dict[str, str]:
    result = {"X-CSRF-Token": csrf, "Idempotency-Key": key}
    if request_id is not None:
        result["X-Request-ID"] = request_id
    return result


def test_gl_vouchers_auth_and_permission_matrix(json_client: TestClient, api_engine) -> None:
    vid = uuid4()
    # 1. 未登录 401
    for method, path in (
        ("GET", "/api/v1/finance/vouchers"),
        ("GET", f"/api/v1/finance/vouchers/{vid}"),
        ("PATCH", f"/api/v1/finance/vouchers/{vid}"),
        ("POST", f"/api/v1/finance/vouchers/{vid}/submit"),
        ("POST", "/api/v1/finance/vouchers/from-profit"),
        ("POST", "/api/v1/finance/vouchers/from-order"),
        ("GET", "/api/v1/finance/voucher-rules"),
        ("POST", f"/api/v1/finance/vouchers/{vid}/exports"),
        ("POST", f"/api/v1/finance/vouchers/{vid}/reverse"),
        ("GET", "/api/v1/accounting/reversals/candidates"),
    ):
        resp = json_client.request(method, path, json={})
        assert resp.status_code == 401, (method, path, resp.text)
        assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2. 无权限用户 404 隐匿
    with Session(api_engine) as session, session.begin():
        create_user(session, username="gl-nobody", password="Gl-test-password-123")
        store = _seed_store(session, "权限店")
        _seed_profit(session, store)
        store_id = str(store.id)

    csrf = _login(json_client, "gl-nobody", "Gl-test-password-123")
    assert json_client.get("/api/v1/finance/vouchers").status_code == 404
    assert json_client.get(f"/api/v1/finance/vouchers/{vid}").status_code == 404
    assert json_client.get("/api/v1/finance/voucher-rules").status_code == 404
    assert json_client.get("/api/v1/accounting/reversals/candidates").status_code == 404
    assert (
        json_client.patch(
            f"/api/v1/finance/vouchers/{vid}",
            json={"period": "2026-10"},
            headers=_headers(csrf, "nobody-patch"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/finance/vouchers/{vid}/submit",
            json={},
            headers=_headers(csrf, "nobody-sub"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/finance/vouchers/from-profit",
            json={"storeId": store_id, "period": "2026-10"},
            headers=_headers(csrf, "nobody-prof"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/finance/vouchers/from-order",
            json={"ruleCode": "per_order", "orderId": str(uuid4())},
            headers=_headers(csrf, "nobody-ord"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/finance/vouchers/{vid}/exports",
            json={},
            headers=_headers(csrf, "nobody-exp"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/finance/vouchers/{vid}/reverse",
            json={},
            headers=_headers(csrf, "nobody-rev"),
        ).status_code
        == 404
    )


def test_gl_vouchers_store_scope_and_company_level_isolation(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        uid = _seed_user(session, "gl-scoped", Role.ADMIN)
        s1 = _seed_store(session, "范围店A")
        s2 = _seed_store(session, "范围店B")
        _seed_profit(session, s1)
        _seed_profit(session, s2)
        session.add(
            IamDataScopeRule(
                name="gl-scope-a",
                entity="*",
                scope_type="storeIds",
                values=[str(s1.id)],
                updated_by=uid,
                updated_at=datetime.now(UTC),
            )
        )
        lines = (
            VoucherLineDraft(1, "inventory", "1405", "库存", Decimal("50"), Decimal("0"), "d", "s"),
            VoucherLineDraft(2, "grni", "2202.01", "暂估", Decimal("0"), Decimal("50"), "c", "s"),
        )
        v_s1 = create_balanced_voucher_draft(
            session,
            store_id=s1.id,
            period="2026-10",
            source_type="cogs",
            source_id="s1-1",
            currency="USD",
            origin="human",
            created_by=str(uid),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v_s2 = create_balanced_voucher_draft(
            session,
            store_id=s2.id,
            period="2026-10",
            source_type="cogs",
            source_id="s2-1",
            currency="USD",
            origin="human",
            created_by=str(uid),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v_corp = create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-10",
            source_type="opening",
            source_id="corp-1",
            currency="USD",
            origin="human",
            created_by=str(uid),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v_s1_id, v_s2_id, v_corp_id = str(v_s1.id), str(v_s2.id), str(v_corp.id)
        s2_id = str(s2.id)

    csrf = _login(json_client, "gl-scoped", "Gl-test-password-123")
    listed = json_client.get("/api/v1/finance/vouchers")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == v_s1_id

    # 读单条越界(含 store_id=None 公司级凭证) 返回 404
    assert json_client.get(f"/api/v1/finance/vouchers/{v_s2_id}").status_code == 404
    assert json_client.get(f"/api/v1/finance/vouchers/{v_corp_id}").status_code == 404

    # 写操作越界返回 403 DATA_SCOPE_DENIED
    for method, path, body in (
        ("PATCH", f"/api/v1/finance/vouchers/{v_s2_id}", {"period": "2026-11"}),
        ("POST", f"/api/v1/finance/vouchers/{v_s2_id}/submit", {}),
        ("POST", f"/api/v1/finance/vouchers/{v_corp_id}/submit", {}),
        ("POST", f"/api/v1/finance/vouchers/{v_s2_id}/exports", {}),
        ("POST", f"/api/v1/finance/vouchers/{v_s2_id}/reverse", {}),
        ("POST", "/api/v1/finance/vouchers/from-profit", {"storeId": s2_id, "period": "2026-10"}),
    ):
        resp = json_client.request(
            method,
            path,
            json=body,
            headers=_headers(csrf, f"scope-{uuid4().hex[:8]}"),
        )
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json()["code"] == "DATA_SCOPE_DENIED"

    # 清理 store_id=None 测试凭证以配合 api_engine teardown downgrade_base
    with Session(api_engine) as session, session.begin():
        session.execute(delete(VoucherLine).where(VoucherLine.voucher_id == UUID(v_corp_id)))
        session.execute(delete(Voucher).where(Voucher.id == UUID(v_corp_id)))


def test_voucher_rules_from_profit_from_order_and_idempotency(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gl-creator", Role.ADMIN)
        store = _seed_store(session, "生单店")
        _seed_profit(session, store, period="2026-10")
        order_ok = _seed_order(session, store, period="2026-10")
        order_zero = _seed_order(
            session,
            store,
            period="2026-10",
            sku="SKU-ORD-ZERO",
            unit_price=Decimal("0"),
            unit_cost=None,
        )
        settlement = _seed_settlement(session, store, period="2026-10")
        store_id = str(store.id)
        order_ok_id = str(order_ok.id)
        order_zero_id = str(order_zero.id)
        settlement_id = str(settlement.id)

    csrf = _login(json_client, "gl-creator", "Gl-test-password-123")

    # 1. 规则列表
    rules_resp = json_client.get("/api/v1/finance/voucher-rules", params={"sort": "code"})
    assert rules_resp.status_code == 200
    assert rules_resp.json()["total"] == 3
    codes = [item["code"] for item in rules_resp.json()["items"]]
    assert codes == ["per_order", "per_settlement", "period_summary"]

    # 2. 缺 Idempotency-Key -> 422
    no_key = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": store_id, "period": "2026-10"},
        headers={"X-CSRF-Token": csrf},
    )
    assert no_key.status_code == 422

    # 3. from-profit 正常生单 + 幂等重放 + 同 key 不同体 409
    prof_body = {"storeId": store_id, "period": "2026-10"}
    prof_resp = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json=prof_body,
        headers=_headers(csrf, "idem-prof-1", "req-prof-1"),
    )
    assert prof_resp.status_code == 200, prof_resp.text
    prof_data = prof_resp.json()
    assert prof_data["status"] == "draft"
    assert prof_data["version"] == 1
    assert prof_data["totalDebit"] == prof_data["totalCredit"]
    assert prof_data["totalDebit"]["amountMinor"] == 1537500

    replay = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json=prof_body,
        headers=_headers(csrf, "idem-prof-1"),
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == prof_data["id"]

    conflict = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": store_id, "period": "2026-11"},
        headers=_headers(csrf, "idem-prof-1"),
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 缺利润快照 404
    missing_prof = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": store_id, "period": "2025-01"},
        headers=_headers(csrf, "idem-prof-miss"),
    )
    assert missing_prof.status_code == 404

    # 4. from-order: 缺订单 404, 零金额 422, per_order / per_settlement / period_summary 均成功
    assert (
        json_client.post(
            "/api/v1/finance/vouchers/from-order",
            json={"ruleCode": "per_order", "orderId": str(uuid4())},
            headers=_headers(csrf, "idem-ord-404"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/finance/vouchers/from-order",
            json={"ruleCode": "per_order", "orderId": order_zero_id},
            headers=_headers(csrf, "idem-ord-422"),
        ).status_code
        == 422
    )

    ord_resp = json_client.post(
        "/api/v1/finance/vouchers/from-order",
        json={"ruleCode": "per_order", "orderId": order_ok_id},
        headers=_headers(csrf, "idem-ord-ok"),
    )
    assert ord_resp.status_code == 200, ord_resp.text
    assert ord_resp.json()["sourceType"] == "order"
    assert ord_resp.json()["totalDebit"]["amountMinor"] == 1360000

    settle_resp = json_client.post(
        "/api/v1/finance/vouchers/from-order",
        json={"ruleCode": "per_settlement", "settlementId": settlement_id},
        headers=_headers(csrf, "idem-settle-ok"),
    )
    assert settle_resp.status_code == 200, settle_resp.text
    assert settle_resp.json()["sourceType"] == "settlement"
    assert settle_resp.json()["totalDebit"]["amountMinor"] == 1150000

    sum_resp = json_client.post(
        "/api/v1/finance/vouchers/from-order",
        json={"ruleCode": "period_summary", "storeId": store_id, "period": "2026-10"},
        headers=_headers(csrf, "idem-sum-ok"),
    )
    assert sum_resp.status_code == 200, sum_resp.text
    assert sum_resp.json()["sourceType"] == "period_summary"

    # 5. uuid_text_match 搜索
    compact_id = ord_resp.json()["id"].replace("-", "")
    search_resp = json_client.get("/api/v1/finance/vouchers", params={"q": compact_id})
    assert search_resp.status_code == 200
    assert search_resp.json()["total"] == 1
    assert search_resp.json()["items"][0]["id"] == ord_resp.json()["id"]


def test_patch_validation_approval_lifecycle_post_export_and_reversal(
    json_client: TestClient, api_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with Session(api_engine) as session, session.begin():
        initiator_id = _seed_user(session, "gl-initiator", Role.ADMIN)
        approver_id = _seed_user(session, "gl-approver", Role.FINANCE)
        store = _seed_store(session, "全链路店")
        _seed_profit(session, store, period="2026-10")
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="voucher",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )
        now = datetime.now(UTC)
        session.add(
            AccountingPeriod(
                period="2026-08",
                status="closed",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        store_id = str(store.id)

    csrf = _login(json_client, "gl-initiator", "Gl-test-password-123")
    created = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": store_id, "period": "2026-10"},
        headers=_headers(csrf, "life-create-1"),
    )
    assert created.status_code == 200, created.text
    vid = created.json()["id"]

    # 1. 借贷差 1 万分位 -> 422 LEDGER_UNBALANCED
    unbal = json_client.patch(
        f"/api/v1/finance/vouchers/{vid}",
        json={
            "expectedVersion": 1,
            "lines": [
                {
                    "accountKey": "platform_receivable",
                    "debit": {"amountMinor": 10001, "currency": "USD"},
                    "credit": {"amountMinor": 0, "currency": "USD"},
                },
                {
                    "accountKey": "sales_revenue",
                    "debit": {"amountMinor": 0, "currency": "USD"},
                    "credit": {"amountMinor": 10000, "currency": "USD"},
                },
            ],
        },
        headers=_headers(csrf, "life-unbal"),
    )
    assert unbal.status_code == 422
    assert unbal.json()["code"] == "LEDGER_UNBALANCED"

    # 2. 乐观锁冲突 -> 409 CONFLICT_VERSION
    conflict_ver = json_client.patch(
        f"/api/v1/finance/vouchers/{vid}",
        json={"expectedVersion": 99, "period": "2026-10"},
        headers=_headers(csrf, "life-ver-err"),
    )
    assert conflict_ver.status_code == 409
    assert conflict_ver.json()["code"] == "CONFLICT_VERSION"

    # 3. 尚未过账不允许冲销 (409 ILLEGAL_TRANSITION) 与 导出拒审 (403 FORBIDDEN)
    rev_before_post = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/reverse",
        json={"reason": "过账前冲销"},
        headers=_headers(csrf, "life-rev-early"),
    )
    assert rev_before_post.status_code == 409
    assert rev_before_post.json()["code"] == "ILLEGAL_TRANSITION"

    exp_before_post = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/exports",
        json={"targetId": "kingdee_xlsx"},
        headers=_headers(csrf, "life-exp-early"),
    )
    assert exp_before_post.status_code == 403
    assert exp_before_post.json()["code"] == "FORBIDDEN"

    # 4. 提交审批 -> pending -> 自审 404 -> 审批人驳回 -> 投影 rejected
    sub1 = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/submit",
        json={"expectedVersion": 1, "comment": "初审提交"},
        headers=_headers(csrf, "life-sub-1"),
    )
    assert sub1.status_code == 200, sub1.text
    assert sub1.json()["state"] == "pending"
    app1_id = sub1.json()["approvalId"]

    assert json_client.get(f"/api/v1/finance/vouchers/{vid}").json()["status"] == "pending"
    assert json_client.get("/api/v1/finance/vouchers", params={"q": "pending"}).json()["total"] == 1

    # 待审中禁止 PATCH 和二次 submit
    assert (
        json_client.patch(
            f"/api/v1/finance/vouchers/{vid}",
            json={"expectedVersion": 1, "period": "2026-10"},
            headers=_headers(csrf, "life-patch-pend"),
        ).status_code
        == 409
    )
    assert (
        json_client.post(
            f"/api/v1/finance/vouchers/{vid}/submit",
            json={"expectedVersion": 1},
            headers=_headers(csrf, "life-sub-dup"),
        ).status_code
        == 409
    )

    # 提交人不能自审
    self_app = json_client.post(
        f"/api/v1/approvals/{app1_id}/decide",
        json={"decision": "approve", "comment": "自审"},
    )
    assert self_app.status_code == 404

    # 审批人驳回
    _login(json_client, "gl-approver", "Gl-test-password-123")
    rej = json_client.post(
        f"/api/v1/approvals/{app1_id}/decide",
        json={"decision": "reject", "comment": "金额需调整"},
    )
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"

    # 投影状态为 rejected
    csrf = _login(json_client, "gl-initiator", "Gl-test-password-123")
    assert json_client.get(f"/api/v1/finance/vouchers/{vid}").json()["status"] == "rejected"

    # 5. 被驳回后修订分录 -> 回到 draft (version=2) -> 重提 -> 批准过账 (version=3)
    patched = json_client.patch(
        f"/api/v1/finance/vouchers/{vid}",
        json={
            "expectedVersion": 1,
            "lines": [
                {
                    "accountKey": "platform_receivable",
                    "debit": {"amountMinor": 250000, "currency": "USD"},
                    "credit": {"amountMinor": 0, "currency": "USD"},
                    "memo": "修订后应收",
                },
                {
                    "accountKey": "sales_revenue",
                    "debit": {"amountMinor": 0, "currency": "USD"},
                    "credit": {"amountMinor": 250000, "currency": "USD"},
                    "memo": "修订后收入",
                },
            ],
        },
        headers=_headers(csrf, "life-patch-revise"),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["status"] == "draft"
    assert patched.json()["version"] == 2
    assert patched.json()["totalDebit"]["amountMinor"] == 250000

    assert json_client.get(f"/api/v1/finance/vouchers/{vid}").json()["status"] == "draft"

    sub2 = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/submit",
        json={"expectedVersion": 2, "comment": "修订后重提"},
        headers=_headers(csrf, "life-sub-2"),
    )
    assert sub2.status_code == 200, sub2.text
    assert sub2.json()["state"] == "pending"
    app2_id = sub2.json()["approvalId"]

    _login(json_client, "gl-approver", "Gl-test-password-123")
    approved = json_client.post(
        f"/api/v1/approvals/{app2_id}/decide",
        json={"decision": "approve", "comment": "同意过账"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"

    # 全新 Session 验证已过账落库
    with Session(api_engine) as fresh:
        v_row = fresh.get(Voucher, UUID(vid))
        assert v_row is not None
        assert v_row.state == "posted"
        assert v_row.docstatus == 1
        assert v_row.total_debit == Decimal("25.0000")

    # 6. 可冲销候选包含该已过账凭证
    csrf = _login(json_client, "gl-initiator", "Gl-test-password-123")
    cands = json_client.get("/api/v1/accounting/reversals/candidates")
    assert cands.status_code == 200
    assert any(item["id"] == vid for item in cands.json()["items"])

    # 7. 已批准凭证经唯一出口导出 (使用 approval.service 一次性 token)
    with Session(api_engine) as session, session.begin():
        v_obj = session.get(Voucher, UUID(vid))
        assert v_obj is not None
        p_hash = voucher_payload(v_obj, session)
        exp_app = create_approval_record(
            session,
            target_type="voucher",
            target_id=vid,
            requested_by="gl-initiator",
            payload_hash=p_hash,
        )
        submit_approval_record(session, exp_app)
        raw_token = issue_approval_token(
            session,
            exp_app,
            approver="gl-approver",
            approver_user_id=approver_id,
            solo_mode=False,
        )
        exp_app_id = exp_app.id

    exported = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/exports",
        json={"targetId": "kingdee_xlsx", "approvalToken": raw_token},
        headers=_headers(csrf, "life-exp-ok"),
    )
    assert exported.status_code == 200, exported.text
    exp_body = exported.json()
    assert exp_body["applied"] is True
    assert exp_body["exportPackage"]["targetId"] == "kingdee_xlsx"
    assert Path(exp_body["exportPackage"]["filePath"]).is_file()

    # 一次性 token 消费后不可再用
    reuse_tok = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/exports",
        json={"targetId": "kingdee_xlsx", "approvalToken": raw_token},
        headers=_headers(csrf, "life-exp-reuse"),
    )
    assert reuse_tok.status_code == 403
    assert reuse_tok.json()["code"] == "FORBIDDEN"

    with Session(api_engine) as fresh:
        art = fresh.scalar(select(ExportArtifact).where(ExportArtifact.approval_id == exp_app_id))
        assert art is not None and art.target_id == "kingdee_xlsx"

    # 8. 红字冲销: 已结账期间 409 PERIOD_CLOSED -> 开放期间生成红字草稿 -> 过账后原凭证 reversed
    closed_rev = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/reverse",
        json={"targetPeriod": "2026-08", "reason": "关账期"},
        headers=_headers(csrf, "life-rev-closed"),
    )
    assert closed_rev.status_code == 409
    assert closed_rev.json()["code"] == "PERIOD_CLOSED"

    rev_resp = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/reverse",
        json={"targetPeriod": "2026-11", "reason": "全额红冲"},
        headers=_headers(csrf, "life-rev-ok"),
    )
    assert rev_resp.status_code == 200, rev_resp.text
    rev_data = rev_resp.json()
    rev_id = rev_data["id"]
    assert rev_data["status"] == "draft"
    assert rev_data["version"] == 1
    assert rev_data["reversesVoucherId"] == vid
    assert rev_data["lines"][0]["debit"]["amountMinor"] == 0
    assert rev_data["lines"][0]["credit"]["amountMinor"] == 250000
    assert rev_data["lines"][1]["debit"]["amountMinor"] == 250000
    assert rev_data["lines"][1]["credit"]["amountMinor"] == 0

    # 红字草稿提交过账
    rev_sub = json_client.post(
        f"/api/v1/finance/vouchers/{rev_id}/submit",
        json={"expectedVersion": 1},
        headers=_headers(csrf, "life-rev-sub"),
    )
    assert rev_sub.status_code == 200, rev_sub.text
    rev_app_id = rev_sub.json()["approvalId"]

    _login(json_client, "gl-approver", "Gl-test-password-123")
    rev_approved = json_client.post(
        f"/api/v1/approvals/{rev_app_id}/decide",
        json={"decision": "approve", "comment": "同意冲销"},
    )
    assert rev_approved.status_code == 200, rev_approved.text

    with Session(api_engine) as fresh:
        orig_row = fresh.get(Voucher, UUID(vid))
        rev_row = fresh.get(Voucher, UUID(rev_id))
        assert orig_row is not None and rev_row is not None
        assert orig_row.state == "reversed"
        assert orig_row.docstatus == 2
        assert orig_row.reversed_by_voucher_id == rev_row.id
        assert rev_row.state == "posted"

    # 防二次冲销 409 & 从候选消失
    csrf = _login(json_client, "gl-initiator", "Gl-test-password-123")
    cands_after = json_client.get("/api/v1/accounting/reversals/candidates")
    assert all(item["id"] != vid for item in cands_after.json()["items"])

    double_rev = json_client.post(
        f"/api/v1/finance/vouchers/{vid}/reverse",
        json={"targetPeriod": "2026-11", "reason": "二次冲销"},
        headers=_headers(csrf, "life-rev-double"),
    )
    assert double_rev.status_code == 409
    assert double_rev.json()["code"] == "ILLEGAL_TRANSITION"
    assert initiator_id != approver_id


def test_placeholder_account_blocks_posting_and_export(
    json_client: TestClient, api_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ph_file = tmp_path / "placeholder-accounts.yaml"
    ph_file.write_text(
        "accounts:\n"
        "  sales_revenue: {code: '待会计核实-销售收入', name: '销售收入', direction: credit}\n"
        "  platform_fee: {code: '6601.01', name: '平台佣金', direction: debit}\n"
        "  ad_cost: {code: '6601.02', name: '广告费', direction: debit}\n"
        "  fx_diff: {code: '6603.01', name: '汇兑差', direction: either}\n"
        "  platform_receivable: {code: '1122', name: '平台应收', direction: either}\n"
        "  refund_revenue: {code: '6001.01', name: '退款冲减', direction: debit}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CROSSERP_ACCOUNTS_FILE", str(ph_file))

    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gl-ph-user", Role.ADMIN)
        store = _seed_store(session, "占位店")
        _seed_profit(session, store, period="2026-10")
        store_id = str(store.id)

    csrf = _login(json_client, "gl-ph-user", "Gl-test-password-123")
    draft_resp = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": store_id, "period": "2026-10"},
        headers=_headers(csrf, "ph-create"),
    )
    assert draft_resp.status_code == 200, draft_resp.text
    ph_vid = draft_resp.json()["id"]

    # 无审批人时 auto_effective 立即过账, 被占位编码拦截 422 PLACEHOLDER_ACCOUNT_CODE
    sub_resp = json_client.post(
        f"/api/v1/finance/vouchers/{ph_vid}/submit",
        json={"expectedVersion": 1},
        headers=_headers(csrf, "ph-submit"),
    )
    assert sub_resp.status_code == 422
    assert sub_resp.json()["code"] == "PLACEHOLDER_ACCOUNT_CODE"

    # 占位编码导出被拦截 422 PLACEHOLDER_ACCOUNT_CODE
    exp_resp = json_client.post(
        f"/api/v1/finance/vouchers/{ph_vid}/exports",
        json={"targetId": "kingdee_xlsx"},
        headers=_headers(csrf, "ph-export"),
    )
    assert exp_resp.status_code == 422
    assert exp_resp.json()["code"] == "PLACEHOLDER_ACCOUNT_CODE"


def test_ai_high_awaiting_initiator_revocation_and_critical_rejection(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        human_id = _seed_user(session, "gl-ai-owner", Role.ADMIN)
        store = _seed_store(session, "AI店")
        _seed_profit(session, store, period="2026-10")
        lines = (
            VoucherLineDraft(1, "inventory", "1405", "库存", Decimal("30"), Decimal("0"), "d", "s"),
            VoucherLineDraft(2, "grni", "2202.01", "暂估", Decimal("0"), Decimal("30"), "c", "s"),
        )
        v1 = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-10",
            source_type="cogs",
            source_id="ai-v1",
            currency="USD",
            origin="human",
            created_by=str(human_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v2 = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-10",
            source_type="cogs",
            source_id="ai-v2",
            currency="USD",
            origin="human",
            created_by=str(human_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v1_id, v2_id = str(v1.id), str(v2.id)
        store_id = str(store.id)

    human_principal = Principal(user_id=human_id, roles=frozenset({Role.ADMIN.value}))
    agent_principal = Principal(
        user_id=human_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="gl-agent",
        on_behalf_of=human_id,
        channel="mcp",
        run_id="gl-run-1",
    )

    try:
        # 1. AI critical 导出拒审 403 AI_AUTONOMY_CAPPED
        json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
        ai_exp = json_client.post(
            f"/api/v1/finance/vouchers/{v1_id}/exports",
            json={},
            headers={"Idempotency-Key": "ai-exp-1"},
        )
        assert ai_exp.status_code == 403
        assert ai_exp.json()["code"] == "AI_AUTONOMY_CAPPED"

        # 2. AI high (from-profit) 只提交审批不直接生单
        ai_prof = json_client.post(
            "/api/v1/finance/vouchers/from-profit",
            json={"storeId": store_id, "period": "2026-10"},
            headers={"Idempotency-Key": "ai-prof-1", "X-Request-ID": "req-ai-prof"},
        )
        assert ai_prof.status_code == 200, ai_prof.text
        assert ai_prof.json()["applied"] is False
        assert ai_prof.json()["state"] == "awaiting_initiator"

        # 3. AI submit v1 -> awaiting_initiator -> 真人发起人确认后过账并保留代理审计字段
        ai_sub1 = json_client.post(
            f"/api/v1/finance/vouchers/{v1_id}/submit",
            json={"expectedVersion": 1},
            headers={"Idempotency-Key": "ai-sub-1", "X-Request-ID": "req-ai-sub-1"},
        )
        assert ai_sub1.status_code == 200, ai_sub1.text
        assert ai_sub1.json()["state"] == "awaiting_initiator"
        assert ai_sub1.json()["applied"] is False
        app1_id = ai_sub1.json()["approvalId"]

        json_client.app.dependency_overrides[get_principal] = lambda: human_principal
        confirmed = json_client.post(
            f"/api/v1/approvals/{app1_id}/initiator-confirm",
            json={"voucherId": v1_id},
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "initiator_confirmed"

        with Session(api_engine) as fresh:
            row1 = fresh.get(Voucher, UUID(v1_id))
            assert row1 is not None and row1.state == "posted"
            ver_count = fresh.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(EntityVersion.entity_type == "Voucher", EntityVersion.entity_id == v1_id)
            )
            assert ver_count == 2
            audit_row = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.entity_type == "Voucher",
                    AuditLog.action == "Voucher.submit",
                    AuditLog.approval_id == UUID(app1_id),
                )
            )
            assert audit_row is not None
            assert audit_row.actor_type == "agent"
            assert audit_row.on_behalf_of == str(human_id)

        # 4. 撤权测试: AI submit v2 -> 撤销被代表人角色 -> 确认时拦 404 且不过账
        json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
        ai_sub2 = json_client.post(
            f"/api/v1/finance/vouchers/{v2_id}/submit",
            json={"expectedVersion": 1},
            headers={"Idempotency-Key": "ai-sub-2"},
        )
        assert ai_sub2.status_code == 200
        app2_id = ai_sub2.json()["approvalId"]

        with Session(api_engine) as session, session.begin():
            session.query(UserRole).filter(UserRole.user_id == human_id).delete()

        # 仅保留 OPERATOR 角色 (有 approval:create 但无 journal_entry:submit),
        # 验证审批确认时重新校验被代表人提交权限并拦截回滚
        with Session(api_engine) as session, session.begin():
            grant_role(session, human_id, Role.OPERATOR.value)
        no_submit_human = Principal(user_id=human_id, roles=frozenset({Role.OPERATOR.value}))
        json_client.app.dependency_overrides[get_principal] = lambda: no_submit_human
        revoked_confirm = json_client.post(
            f"/api/v1/approvals/{app2_id}/initiator-confirm",
            json={"voucherId": v2_id},
        )
        assert revoked_confirm.status_code == 404

        with Session(api_engine) as fresh:
            row2 = fresh.get(Voucher, UUID(v2_id))
            assert row2 is not None and row2.state == "draft"
    finally:
        json_client.app.dependency_overrides.clear()
