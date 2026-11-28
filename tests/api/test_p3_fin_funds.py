"""P3-01-funds 10 接口全量测试: 清分生单, 异常打标, AR/AP 账龄, 核销与资金流水."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.imports import (
    insert_import_batch,
    insert_raw_row,
    insert_settlement,
    insert_settlement_line,
)
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AuditLog,
    CashTransaction,
    Clearing,
    FxRate,
    FxRateDaily,
    IamDataScopeRule,
    IamPermissionOverride,
    Issue,
    MappingRule,
    PurchaseOrder,
    PurchaseReceipt,
    Settlement,
    SettlementSplitLine,
    Store,
    Supplier,
    SupplierStatement,
    UserRole,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal

_PASSWORD = "P3-funds-test-password-123"


def _setup_user(
    engine,
    *,
    role: str | None = Role.ADMIN.value,
    grant_amount: bool = True,
    extra_permissions: tuple[str, ...] = (),
) -> UUID:
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p3funds-{uuid4().hex[:10]}",
            password=_PASSWORD,
        )
        if role is not None:
            grant_role(session, user.id, role)
        perms = list(extra_permissions)
        if grant_amount:
            perms.append("sku.cost:read")
        for perm in perms:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="test grant",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str] = frozenset({Role.ADMIN.value}),
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="p3-funds-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p3-funds-run" if agent else None,
    )
    client.app.dependency_overrides[get_principal] = lambda: principal
    return principal


def _store(session: Session, name: str, currency: str = "USD") -> Store:
    row = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name=name,
        currency=currency,
    )
    session.add(row)
    session.flush()
    return row


def _fee_rule(
    session: Session,
    *,
    amount_type: str,
    amount_description: str,
    fee_category: str,
    verified: bool = True,
    store_id: UUID | None = None,
) -> MappingRule:
    now = datetime.now(UTC)
    body: dict[str, str] = {
        "amountType": amount_type,
        "amountDescription": amount_description,
        "feeCategory": fee_category,
    }
    if store_id is not None:
        body["storeId"] = str(store_id)
    rule = MappingRule(
        id=uuid4(),
        rule_key=f"fee-{uuid4().hex[:8]}",
        rule_version="v1",
        kind="fee",
        body_json=body,
        status="active",
        verified=verified,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(rule)
    session.flush()
    return rule


def _seed_settlement(
    session: Session,
    store: Store,
    *,
    external_id: str,
    total: Decimal,
    period_end: datetime,
    lines: tuple[tuple[str, str, str, Decimal], ...],
    currency: str | None = None,
) -> Settlement:
    ccy = store.currency if currency is None else currency
    batch = insert_import_batch(
        session,
        connector_id="amazon.settlement_v2",
        connector_version="0.1.0",
        file_name=f"{external_id}.tsv",
        file_sha256=None,
        imported_at=period_end,
    )
    settle = insert_settlement(
        session,
        store_id=store.id,
        platform=store.platform,
        external_id=external_id,
        period_start=period_end - timedelta(days=13),
        period_end=period_end,
        deposit_date=None,
        total=total,
        currency=ccy,
        source_batch_id=batch.id,
    )
    for idx, (txn_type, amt_type, amt_desc, amt) in enumerate(lines, start=1):
        raw = insert_raw_row(
            session,
            batch_id=batch.id,
            row_no=idx,
            payload={"external-id": external_id, "amount": str(amt)},
        )
        insert_settlement_line(
            session,
            settlement_id=settle.id,
            transaction_type=txn_type,
            order_id=f"ORD-{idx}",
            order_item_code=None,
            sku="SKU-A",
            qty=1,
            amount_type=amt_type,
            amount_description=amt_desc,
            amount=amt,
            posted_at=period_end - timedelta(days=1),
            raw_row_id=raw.id,
        )
    session.flush()
    return settle


def _seed_daily_rate(
    session: Session,
    *,
    rate_date: date,
    from_ccy: str,
    rate_num: int,
    rate_den: int,
    status: str = "approved",
) -> FxRateDaily:
    now = datetime.now(UTC)
    row = FxRateDaily(
        id=uuid4(),
        rate_date=rate_date,
        from_ccy=from_ccy,
        to_ccy="CNY",
        rate_num=rate_num,
        rate_den=rate_den,
        source="manual",
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _seed_monthly_rate(
    session: Session,
    *,
    period: str,
    from_ccy: str,
    rate: Decimal,
) -> FxRate:
    row = FxRate(
        id=uuid4(),
        period=period,
        from_ccy=from_ccy,
        to_ccy="CNY",
        rate=rate,
        source="manual",
    )
    session.add(row)
    session.flush()
    return row


def _seed_cash(
    session: Session,
    *,
    store_id: UUID | None,
    currency: str,
    amount: Decimal,
    base_amount: Decimal,
    value_date: date,
    reference_no: str | None = None,
    counterparty: str = "Amazon Payout",
    status: str = "unmatched",
) -> CashTransaction:
    now = datetime.now(UTC)
    row = CashTransaction(
        id=uuid4(),
        store_id=store_id,
        account_id="BANK-USD-01",
        currency=currency,
        amount=amount,
        base_amount=base_amount,
        value_date=value_date,
        counterparty=counterparty,
        reference_no=reference_no,
        status=status,
        matched_ref=None,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def test_p3_funds_openapi_metadata_and_auth_guards(json_client: TestClient, api_engine) -> None:
    paths = json_client.app.openapi()["paths"]
    expected = {
        "/api/v1/finance/settlements/{id}/split": (
            "get",
            "Settlement",
            "Settlement.read_split",
            "payment_reconciliation:read",
            "none",
        ),
        "/api/v1/finance/settlements/{id}/split/draft-voucher": (
            "post",
            "Settlement",
            "Settlement.split_draft_voucher",
            "journal_entry:create",
            "high",
        ),
        "/api/v1/finance/issues/{id}/tag": (
            "post",
            "ReconIssue",
            "ReconIssue.tag",
            "integration:write",
            "low",
        ),
        "/api/v1/finance/ar": (
            "get",
            "ReceivableView",
            "ReceivableView.list",
            "report:read",
            "none",
        ),
        "/api/v1/finance/ar/aging": (
            "get",
            "ReceivableView",
            "ReceivableView.read_aging",
            "report:read",
            "none",
        ),
        "/api/v1/finance/ap": (
            "get",
            "PayableView",
            "PayableView.list",
            "accounts_payable:read",
            "none",
        ),
        "/api/v1/finance/ap/aging": (
            "get",
            "PayableView",
            "PayableView.read_aging",
            "accounts_payable:read",
            "none",
        ),
        "/api/v1/finance/clearing": (
            "get",
            "Clearing",
            "Clearing.list",
            "payment_entry:read",
            "none",
        ),
        "/api/v1/finance/clearing/submit": (
            "post",
            "Clearing",
            "Clearing.submit",
            "approval:create",
            "high",
        ),
        "/api/v1/finance/cash": (
            "get",
            "CashTransaction",
            "CashTransaction.list",
            "payment_entry:read",
            "none",
        ),
    }
    for path, (method, entity, action, perm, risk) in expected.items():
        assert paths[path][method]["x-crosserp"] == {
            "entity": entity,
            "action": action,
            "permission": perm,
            "riskTier": risk,
        }

    # 401 未登录
    for path, (method, *_rest) in expected.items():
        url = path.replace("/api/v1", "/api/v1").replace("{id}", str(uuid4()))
        resp = (
            json_client.get(url)
            if method == "get"
            else json_client.post(url, json={}, headers={"Idempotency-Key": f"anon-{path}"})
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "AUTH_REQUIRED"

    # 404 无权访问
    nobody_id = _setup_user(api_engine, role=None, grant_amount=False)
    _use_principal(json_client, nobody_id, roles=frozenset())
    for path, (method, *_rest) in expected.items():
        url = path.replace("{id}", str(uuid4()))
        resp = (
            json_client.get(url)
            if method == "get"
            else json_client.post(url, json={}, headers={"Idempotency-Key": f"noperm-{path}"})
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "FORBIDDEN"


def test_settlement_split_buckets_fx_unmapped_and_rounding_guard(
    json_client: TestClient, api_engine
) -> None:
    user_id = _setup_user(api_engine, role=Role.ADMIN.value, grant_amount=True)
    _use_principal(json_client, user_id)

    with Session(api_engine) as session, session.begin():
        store = _store(session, "清分测试店", "USD")
        unconfirmed_rule = _fee_rule(
            session,
            amount_type="ItemFees",
            amount_description="MysteryFee",
            fee_category="other",
            verified=False,
        )
        _fee_rule(
            session,
            amount_type="ItemPrice",
            amount_description="Principal",
            fee_category="principal",
            verified=True,
        )
        _fee_rule(
            session,
            amount_type="ItemFees",
            amount_description="Commission",
            fee_category="commission",
            verified=True,
        )
        _fee_rule(
            session,
            amount_type="ItemFees",
            amount_description="FBAPerUnit",
            fee_category="fba",
            verified=True,
        )
        _fee_rule(
            session,
            amount_type="CostOfAdvertising",
            amount_description="AdSpend",
            fee_category="ads",
            verified=True,
        )
        _fee_rule(
            session,
            amount_type="Reserve",
            amount_description="Hold",
            fee_category="platform_reserve",
            verified=True,
        )
        end_dt = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
        _seed_monthly_rate(session, period="2026-10", from_ccy="USD", rate=Decimal("7.1000"))
        _seed_daily_rate(
            session, rate_date=date(2026, 10, 14), from_ccy="USD", rate_num=72, rate_den=10
        )

        s_unmapped = _seed_settlement(
            session,
            store,
            external_id="STL-UNMAPPED",
            total=Decimal("90.0000"),
            period_end=end_dt,
            lines=(
                ("Order", "ItemPrice", "Principal", Decimal("100.0000")),
                ("ServiceFee", "ItemFees", "MysteryFee", Decimal("-10.0000")),
            ),
        )
        # 构造 1 万分位折算尾差: 两笔 sales_revenue 各 0.0005, rate=0.5 (5/10),
        # round_half_up(0.0005*0.5)=0.0003, 两笔合计 0.0006 != round_half_up(0.0010*0.5)=0.0005
        store_eur = _store(session, "尾差测试店", "EUR")
        _seed_daily_rate(
            session, rate_date=date(2026, 10, 14), from_ccy="EUR", rate_num=5, rate_den=10
        )
        s_rounding = _seed_settlement(
            session,
            store_eur,
            external_id="STL-ROUND-TAIL",
            total=Decimal("0.0010"),
            period_end=end_dt,
            lines=(
                ("Order", "ItemPrice", "Principal", Decimal("0.0005")),
                ("Order", "ItemPrice", "Principal", Decimal("0.0005")),
            ),
        )
        s_ok = _seed_settlement(
            session,
            store,
            external_id="STL-OK-1",
            total=Decimal("65.0000"),
            period_end=end_dt,
            lines=(
                ("Order", "ItemPrice", "Principal", Decimal("100.0000")),
                ("Order", "ItemFees", "Commission", Decimal("-15.0000")),
                ("Order", "ItemFees", "FBAPerUnit", Decimal("-10.0000")),
                ("AdvertisingFee", "CostOfAdvertising", "AdSpend", Decimal("-5.0000")),
                ("Reserve", "Reserve", "Hold", Decimal("-5.0000")),
            ),
        )
        unmapped_id = s_unmapped.id
        rounding_id = s_rounding.id
        ok_id = s_ok.id
        unconfirmed_id = str(unconfirmed_rule.id)

    # 1. 未确认映射在 split 中进入 unmapped 且拦截 draft-voucher
    res_unmapped = json_client.get(f"/api/v1/finance/settlements/{unmapped_id}/split")
    assert res_unmapped.status_code == 200
    body_u = res_unmapped.json()
    assert body_u["unmappedCount"] == 1
    assert unconfirmed_id in body_u["unconfirmedRuleIds"]
    assert body_u["canDraftVoucher"] is False
    assert body_u["fxSource"] == "fx_rate_daily"
    assert body_u["fxRate"] == "7.2"
    buckets_u = {item["bucket"]: item for item in body_u["items"]}
    assert buckets_u["unmapped"]["status"] == "suspended"

    reject_u = json_client.post(
        f"/api/v1/finance/settlements/{unmapped_id}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers={"Idempotency-Key": "split-unmapped"},
    )
    assert reject_u.status_code == 422
    assert reject_u.json()["code"] == "VALIDATION_FAILED"

    # 2. 1 万分位尾差拦截
    reject_tail = json_client.post(
        f"/api/v1/finance/settlements/{rounding_id}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers={"Idempotency-Key": "split-tail"},
    )
    assert reject_tail.status_code == 422
    assert reject_tail.json()["code"] == "VALIDATION_FAILED"

    # 3. 合法清分生单 (无审批人 auto_effective)
    res_ok = json_client.get(f"/api/v1/finance/settlements/{ok_id}/split")
    assert res_ok.status_code == 200
    assert res_ok.json()["canDraftVoucher"] is True
    assert res_ok.json()["payoutAmountCny"] == {
        "amountMinor": to_amount_minor(Decimal("65.0000") * Decimal("7.2")),
        "currency": "CNY",
    }

    draft_ok = json_client.post(
        f"/api/v1/finance/settlements/{ok_id}/split/draft-voucher",
        json={"comment": "确认清分生单", "expectedVersion": 0},
        headers={"Idempotency-Key": "split-ok-1"},
    )
    assert draft_ok.status_code == 200, draft_ok.text
    draft_body = draft_ok.json()
    assert draft_body["applied"] is True
    assert draft_body["status"] == "vouchered"
    voucher_id = UUID(draft_body["voucherId"])

    # 幂等重放
    replay = json_client.post(
        f"/api/v1/finance/settlements/{ok_id}/split/draft-voucher",
        json={"comment": "确认清分生单", "expectedVersion": 0},
        headers={"Idempotency-Key": "split-ok-1"},
    )
    assert replay.status_code == 200
    assert replay.json() == draft_body

    # 重复生单被 409 拦截
    dup = json_client.post(
        f"/api/v1/finance/settlements/{ok_id}/split/draft-voucher",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "split-ok-dup"},
    )
    assert dup.status_code == 409
    assert dup.json()["code"] == "ILLEGAL_TRANSITION"

    # 新鲜 Session 查验凭证与 SettlementSplitLine
    with Session(api_engine) as fresh:
        settle_row = fresh.get(Settlement, ok_id)
        assert settle_row is not None
        assert settle_row.status == "vouchered"
        assert settle_row.voucher_id == voucher_id
        voucher = fresh.get(Voucher, voucher_id)
        assert voucher is not None
        assert voucher.state == "draft"
        assert voucher.source_type == "settlement_split"
        assert voucher.total_debit == voucher.total_credit == Decimal("720.0000")
        vlines = list(
            fresh.scalars(select(VoucherLine).where(VoucherLine.voucher_id == voucher.id))
        )
        assert sum((ln.debit for ln in vlines), Decimal("0")) == Decimal("720.0000")
        assert sum((ln.credit for ln in vlines), Decimal("0")) == Decimal("720.0000")
        splits = list(
            fresh.scalars(
                select(SettlementSplitLine).where(SettlementSplitLine.settlement_id == ok_id)
            )
        )
        assert len(splits) == 5


def test_settlement_split_missing_fx_and_approval_flow_and_agent(
    json_client: TestClient, api_engine
) -> None:
    human_id = _setup_user(api_engine, role=Role.ADMIN.value, grant_amount=True)
    approver_id = _setup_user(api_engine, role=Role.FINANCE.value, grant_amount=True)

    with Session(api_engine) as session, session.begin():
        store = _store(session, "审批清分店", "GBP")
        _fee_rule(
            session,
            amount_type="ItemPrice",
            amount_description="Principal",
            fee_category="principal",
            verified=True,
        )
        s_nofx = _seed_settlement(
            session,
            store,
            external_id="STL-NOFX",
            total=Decimal("50.0000"),
            period_end=datetime(2026, 11, 10, tzinfo=UTC),
            lines=(("Order", "ItemPrice", "Principal", Decimal("50.0000")),),
        )
        s_appr = _seed_settlement(
            session,
            store,
            external_id="STL-APPR",
            total=Decimal("50.0000"),
            period_end=datetime(2026, 10, 15, tzinfo=UTC),
            lines=(("Order", "ItemPrice", "Principal", Decimal("50.0000")),),
        )
        s_agent = _seed_settlement(
            session,
            store,
            external_id="STL-AGENT",
            total=Decimal("40.0000"),
            period_end=datetime(2026, 10, 16, tzinfo=UTC),
            lines=(("Order", "ItemPrice", "Principal", Decimal("40.0000")),),
        )
        # 月汇率降级
        _seed_monthly_rate(session, period="2026-10", from_ccy="GBP", rate=Decimal("9.1000"))
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="settlement",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )
        nofx_id = s_nofx.id
        appr_id = s_appr.id
        agent_settle_id = s_agent.id

    _use_principal(json_client, human_id)
    # 缺汇率 422
    no_fx_resp = json_client.post(
        f"/api/v1/finance/settlements/{nofx_id}/split/draft-voucher",
        json={},
        headers={"Idempotency-Key": "split-nofx"},
    )
    assert no_fx_resp.status_code == 422

    # 人工提交进入 pending
    pending = json_client.post(
        f"/api/v1/finance/settlements/{appr_id}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers={"Idempotency-Key": "split-pending"},
    )
    assert pending.status_code == 200
    assert pending.json()["state"] == "pending"
    assert pending.json()["applied"] is False
    approval_id = pending.json()["approvalId"]

    with Session(api_engine) as fresh:
        assert fresh.get(Settlement, appr_id).voucher_id is None
        assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0

    # 审批通过后生成凭证
    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    decide = json_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "同意清分生单"},
        headers={"Idempotency-Key": "split-approve-1"},
    )
    assert decide.status_code == 200
    assert decide.json()["status"] == "approved"

    with Session(api_engine) as fresh:
        settle = fresh.get(Settlement, appr_id)
        assert settle is not None
        assert settle.status == "vouchered"
        assert settle.voucher_id is not None

    # AI agent (关闭 WorkflowRule -> awaiting_initiator -> initiator-confirm)
    with Session(api_engine) as session, session.begin():
        wf = session.scalar(select(WorkflowRule))
        assert wf is not None
        wf.enabled = False

    _use_principal(json_client, human_id, agent=True)
    agent_res = json_client.post(
        f"/api/v1/finance/settlements/{agent_settle_id}/split/draft-voucher",
        json={},
        headers={"Idempotency-Key": "split-agent-1"},
    )
    assert agent_res.status_code == 200
    assert agent_res.json()["state"] == "awaiting_initiator"
    assert agent_res.json()["applied"] is False
    agent_app_id = agent_res.json()["approvalId"]

    _use_principal(json_client, human_id, agent=False)
    confirm = json_client.post(
        f"/api/v1/approvals/{agent_app_id}/initiator-confirm",
        json={"confirmed": True},
        headers={"Idempotency-Key": "split-agent-confirm"},
    )
    assert confirm.status_code == 200
    assert confirm.json()["status"] == "initiator_confirmed"
    with Session(api_engine) as fresh:
        assert fresh.get(Settlement, agent_settle_id).status == "vouchered"


def test_issue_tag_whitelist_transition_agent_and_scope(
    json_client: TestClient, api_engine
) -> None:
    user_id = _setup_user(api_engine, role=Role.ADMIN.value, grant_amount=True)
    with Session(api_engine) as session, session.begin():
        visible_store = _store(session, "异常可见店")
        hidden_store = _store(session, "异常范围外店")
        open_issue = Issue(
            kind="AMOUNT_MISMATCH",
            severity="warning",
            detail_json={"store_id": str(visible_store.id), "period": "2026-10"},
            status="open",
            created_at=datetime.now(UTC),
        )
        resolved_issue = Issue(
            kind="AMOUNT_MISMATCH",
            severity="info",
            detail_json={"store_id": str(visible_store.id), "period": "2026-10"},
            status="resolved",
            created_at=datetime.now(UTC),
        )
        hidden_issue = Issue(
            kind="AMOUNT_MISMATCH",
            severity="error",
            detail_json={"store_id": str(hidden_store.id), "period": "2026-10"},
            status="open",
            created_at=datetime.now(UTC),
        )
        session.add_all([open_issue, resolved_issue, hidden_issue])
        session.add(
            IamDataScopeRule(
                name="tag-scope",
                entity="ReconIssue",
                scope_type="storeIds",
                values=[str(visible_store.id)],
                updated_by=user_id,
                updated_at=datetime.now(UTC),
            )
        )
        session.flush()
        open_id = open_issue.id
        resolved_id = resolved_issue.id
        hidden_id = hidden_issue.id

    _use_principal(json_client, user_id, agent=True)

    # 非法标签 422
    bad_tag = json_client.post(
        f"/api/v1/finance/issues/{open_id}/tag",
        json={"tags": ["arbitrary_invalid_tag"]},
        headers={"Idempotency-Key": "tag-bad"},
    )
    assert bad_tag.status_code == 422
    assert bad_tag.json()["code"] == "VALIDATION_FAILED"

    # 范围外写 403
    denied = json_client.post(
        f"/api/v1/finance/issues/{hidden_id}/tag",
        json={"tags": ["fee_spike"]},
        headers={"Idempotency-Key": "tag-scope-deny"},
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "DATA_SCOPE_DENIED"

    # 已 resolved 409
    resolved_resp = json_client.post(
        f"/api/v1/finance/issues/{resolved_id}/tag",
        json={"tags": ["fx_gap"]},
        headers={"Idempotency-Key": "tag-resolved"},
    )
    assert resolved_resp.status_code == 409
    assert resolved_resp.json()["code"] == "ILLEGAL_TRANSITION"

    # AI (low risk) 自动打标成功并写 tags_json + 审计
    ok = json_client.post(
        f"/api/v1/finance/issues/{open_id}/tag",
        json={"tags": ["fee_spike", "fx_gap"], "expectedVersion": 0},
        headers={"Idempotency-Key": "tag-ok-1"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "tagged"
    assert ok.json()["tags"] == ["fee_spike", "fx_gap"]
    assert ok.json()["version"] == 1

    # 幂等重放 & 冲突
    replay = json_client.post(
        f"/api/v1/finance/issues/{open_id}/tag",
        json={"tags": ["fee_spike", "fx_gap"], "expectedVersion": 0},
        headers={"Idempotency-Key": "tag-ok-1"},
    )
    assert replay.status_code == 200
    assert replay.json() == ok.json()

    conflict_idem = json_client.post(
        f"/api/v1/finance/issues/{open_id}/tag",
        json={"tags": ["tax_memo"], "expectedVersion": 0},
        headers={"Idempotency-Key": "tag-ok-1"},
    )
    assert conflict_idem.status_code == 409

    conflict_ver = json_client.post(
        f"/api/v1/finance/issues/{open_id}/tag",
        json={"tags": ["tax_memo"], "expectedVersion": 0},
        headers={"Idempotency-Key": "tag-ok-2"},
    )
    assert conflict_ver.status_code == 409
    assert conflict_ver.json()["code"] == "CONFLICT_VERSION"

    with Session(api_engine) as fresh:
        stored = fresh.get(Issue, open_id)
        assert stored is not None
        assert stored.status == "tagged"
        assert stored.tags_json == ["fee_spike", "fx_gap"]
        audit = fresh.scalar(select(AuditLog).where(AuditLog.action == "ReconIssue.tag"))
        assert audit is not None
        assert audit.actor_type == "agent"
        assert str(audit.on_behalf_of) == str(user_id)


def test_ar_ap_aging_and_scope_and_masking(json_client: TestClient, api_engine) -> None:
    user_id = _setup_user(api_engine, role=Role.ADMIN.value, grant_amount=True)
    no_amt_id = _setup_user(
        api_engine,
        role=Role.VIEWER.value,
        grant_amount=False,
        extra_permissions=("accounts_payable:read",),
    )
    today = datetime.now(UTC)

    with Session(api_engine) as session, session.begin():
        s1 = _store(session, "AR主店", "USD")
        s2 = _store(session, "AR隐藏店", "EUR")
        wh1 = Warehouse(
            id=uuid4(), name="主仓", kind="fba", country="US", created_at=today, updated_at=today
        )
        wh2 = Warehouse(
            id=uuid4(), name="外仓", kind="fba", country="US", created_at=today, updated_at=today
        )
        sup1 = Supplier(
            id=uuid4(),
            name="深圳供应商A",
            currency="CNY",
            status="active",
            created_at=today,
            updated_at=today,
        )
        sup2 = Supplier(
            id=uuid4(),
            name="宁波供应商B",
            currency="CNY",
            status="active",
            created_at=today,
            updated_at=today,
        )
        session.add_all([wh1, wh2, sup1, sup2])
        session.flush()

        # AR: 0-30, 31-60, 90+ 三个未清结算单, 外加一个已核销结算单
        ar_15 = _seed_settlement(
            session,
            s1,
            external_id="AR-15D",
            total=Decimal("100.0000"),
            period_end=today - timedelta(days=15),
            lines=(),
        )
        _seed_settlement(
            session,
            s1,
            external_id="AR-45D",
            total=Decimal("200.0000"),
            period_end=today - timedelta(days=45),
            lines=(),
        )
        _seed_settlement(
            session,
            s2,
            external_id="AR-HIDDEN-100D",
            total=Decimal("999.0000"),
            period_end=today - timedelta(days=100),
            lines=(),
        )
        ar_cleared = _seed_settlement(
            session,
            s1,
            external_id="AR-CLEARED",
            total=Decimal("50.0000"),
            period_end=today - timedelta(days=10),
            lines=(),
        )
        session.add(
            Clearing(
                id=uuid4(),
                store_id=s1.id,
                settlement_id=ar_cleared.id,
                cash_txn_id=None,
                currency="USD",
                amount=Decimal("50.0000"),
                bank_charge=Decimal("0"),
                fx_diff=Decimal("0"),
                rule_id="rule_1_external_id",
                queue_status="auto",
                status="posted",
                items_json=[],
                voucher_id=None,
                version=1,
                created_by=user_id,
                created_at=today,
                updated_at=today,
                provenance_json={},
            )
        )

        # AP: 一个已确认 SupplierStatement 与一个无对账单 PurchaseReceipt
        po1 = PurchaseOrder(
            id=uuid4(),
            supplier_id=sup1.id,
            warehouse_id=wh1.id,
            status="approved",
            currency="CNY",
            total_amount=Decimal("500.0000"),
            base_total_amount=Decimal("500.0000"),
            provenance_json={},
            version=1,
            created_at=today,
            updated_at=today,
        )
        po2 = PurchaseOrder(
            id=uuid4(),
            supplier_id=sup2.id,
            warehouse_id=wh2.id,
            status="approved",
            currency="CNY",
            total_amount=Decimal("800.0000"),
            base_total_amount=Decimal("800.0000"),
            provenance_json={},
            version=1,
            created_at=today,
            updated_at=today,
        )
        session.add_all([po1, po2])
        session.flush()
        rcpt1 = PurchaseReceipt(
            id=uuid4(),
            po_id=po1.id,
            supplier_id=sup1.id,
            warehouse_id=wh1.id,
            status="confirmed",
            occurred_at=today - timedelta(days=5),
            currency="CNY",
            total_amount=Decimal("500.0000"),
            base_total_amount=Decimal("500.0000"),
            provenance_json={},
            version=1,
            created_at=today,
            updated_at=today,
        )
        rcpt2_hidden = PurchaseReceipt(
            id=uuid4(),
            po_id=po2.id,
            supplier_id=sup2.id,
            warehouse_id=wh2.id,
            status="confirmed",
            occurred_at=today - timedelta(days=120),
            currency="CNY",
            total_amount=Decimal("800.0000"),
            base_total_amount=Decimal("800.0000"),
            provenance_json={},
            version=1,
            created_at=today,
            updated_at=today,
        )
        old_month = (today - timedelta(days=130)).strftime("%Y-%m")
        stmt1 = SupplierStatement(
            id=uuid4(),
            supplier_id=sup1.id,
            period=old_month,
            balance_amount=Decimal("300.0000"),
            currency="CNY",
            status="confirmed",
            provenance_json={},
            version=1,
            created_at=today,
            updated_at=today,
        )
        session.add_all([rcpt1, rcpt2_hidden, stmt1])
        session.add_all(
            [
                IamDataScopeRule(
                    name="ar-scope",
                    entity="ReceivableView",
                    scope_type="storeIds",
                    values=[str(s1.id)],
                    updated_by=user_id,
                    updated_at=today,
                ),
                IamDataScopeRule(
                    name="ap-scope-store",
                    entity="PayableView",
                    scope_type="storeIds",
                    values=[str(s1.id)],
                    updated_by=user_id,
                    updated_at=today,
                ),
                IamDataScopeRule(
                    name="ap-scope-wh",
                    entity="PayableView",
                    scope_type="warehouseIds",
                    values=[str(wh1.id)],
                    updated_by=user_id,
                    updated_at=today,
                ),
            ]
        )
        session.flush()
        ar15_id = str(ar_15.id)

    _use_principal(json_client, user_id)
    ar_res = json_client.get("/api/v1/finance/ar")
    assert ar_res.status_code == 200
    assert ar_res.json()["total"] == 2
    assert {item["externalId"] for item in ar_res.json()["items"]} == {"AR-15D", "AR-45D"}

    # UUID q 查询支持带连字符和去连字符
    ar_q = json_client.get("/api/v1/finance/ar", params={"q": ar15_id.replace("-", "")[:12]})
    assert ar_q.status_code == 200
    assert ar_q.json()["total"] == 1
    assert ar_q.json()["items"][0]["id"] == ar15_id

    ar_aging = json_client.get("/api/v1/finance/ar/aging")
    assert ar_aging.status_code == 200
    buckets = {item["bucket"]: item for item in ar_aging.json()["items"]}
    assert buckets["0-30"]["count"] == 1
    assert buckets["31-60"]["count"] == 1
    assert buckets["90+"]["count"] == 0

    ap_res = json_client.get("/api/v1/finance/ap")
    assert ap_res.status_code == 200
    assert ap_res.json()["total"] == 2
    assert {item["supplierName"] for item in ap_res.json()["items"]} == {"深圳供应商A"}

    ap_aging = json_client.get("/api/v1/finance/ap/aging")
    assert ap_aging.status_code == 200
    ap_buckets = {item["bucket"]: item for item in ap_aging.json()["items"]}
    assert ap_buckets["0-30"]["count"] == 1
    assert ap_buckets["90+"]["count"] == 1

    # 无 sku.cost:read 时金额字段脱敏
    _use_principal(json_client, no_amt_id, roles=frozenset({Role.VIEWER.value}))
    ar_masked = json_client.get("/api/v1/finance/ar")
    assert ar_masked.status_code == 200
    assert "amount" not in ar_masked.json()["items"][0]
    ap_masked = json_client.get("/api/v1/finance/ap")
    assert ap_masked.status_code == 200
    assert "amount" not in ap_masked.json()["items"][0]

    # 未实现范围维度在 PayableView 拦截 403 DATA_SCOPE_DENIED
    unimpl_id = _setup_user(
        api_engine,
        role=None,
        grant_amount=False,
        extra_permissions=("accounts_payable:read",),
    )
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=unimpl_id,
                permission="accounts_payable:read",
                effect="allow",
                reason="unimplemented scope test",
                data_scopes=["department"],
                created_at=datetime.now(UTC),
            )
        )
    _use_principal(json_client, unimpl_id, roles=frozenset())
    ap_unimpl = json_client.get("/api/v1/finance/ap")
    assert ap_unimpl.status_code == 403
    assert ap_unimpl.json()["code"] == "DATA_SCOPE_DENIED"


def test_clearing_matching_rules_and_submit_posting_and_cash_list(
    json_client: TestClient, api_engine
) -> None:
    human_id = _setup_user(api_engine, role=Role.ADMIN.value, grant_amount=True)
    approver_id = _setup_user(api_engine, role=Role.FINANCE.value, grant_amount=True)

    with Session(api_engine) as session, session.begin():
        store = _store(session, "核销测试店", "USD")
        _fee_rule(
            session,
            amount_type="ItemPrice",
            amount_description="Principal",
            fee_category="principal",
            verified=True,
        )
        d1 = datetime(2026, 10, 10, tzinfo=UTC)
        # 结算日汇率 7.10, 到账日汇率 7.20 -> 产生汇兑收益 -10.00 CNY (100*7.10 - 100*7.20 = -10.00)
        _seed_daily_rate(
            session, rate_date=date(2026, 10, 10), from_ccy="USD", rate_num=71, rate_den=10
        )
        _seed_daily_rate(
            session, rate_date=date(2026, 10, 12), from_ccy="USD", rate_num=72, rate_den=10
        )
        _seed_monthly_rate(session, period="2026-10", from_ccy="USD", rate=Decimal("7.1000"))

        # 规则 1: 外部单号 + 原币相等
        s_r1 = _seed_settlement(
            session,
            store,
            external_id="EXT-R1",
            total=Decimal("100.0000"),
            period_end=d1,
            lines=(("Order", "ItemPrice", "Principal", Decimal("100.0000")),),
        )
        c_r1 = _seed_cash(
            session,
            store_id=store.id,
            currency="USD",
            amount=Decimal("100.0000"),
            base_amount=Decimal("720.0000"),
            value_date=date(2026, 10, 12),
            reference_no="PAYOUT-EXT-R1",
            counterparty="Amazon R1",
        )

        # 规则 2: 同店 15 天窗口 + 原币相等 (无外部单号匹配)
        s_r2 = _seed_settlement(
            session,
            store,
            external_id="EXT-R2",
            total=Decimal("80.0000"),
            period_end=d1,
            lines=(("Order", "ItemPrice", "Principal", Decimal("80.0000")),),
        )
        c_r2 = _seed_cash(
            session,
            store_id=store.id,
            currency="USD",
            amount=Decimal("80.0000"),
            base_amount=Decimal("576.0000"),
            value_date=date(2026, 10, 12),
            reference_no="WIRE-999",
            counterparty="Amazon R2",
        )

        # 规则 3: 一对多 (两笔 30 + 20 == 50)
        s_r3 = _seed_settlement(
            session,
            store,
            external_id="EXT-R3",
            total=Decimal("50.0000"),
            period_end=d1,
            lines=(("Order", "ItemPrice", "Principal", Decimal("50.0000")),),
        )
        c_r3_a = _seed_cash(
            session,
            store_id=store.id,
            currency="USD",
            amount=Decimal("30.0000"),
            base_amount=Decimal("216.0000"),
            value_date=date(2026, 10, 12),
            reference_no="SPLIT-1",
            counterparty="Amazon R3A",
        )
        c_r3_b = _seed_cash(
            session,
            store_id=store.id,
            currency="USD",
            amount=Decimal("20.0000"),
            base_amount=Decimal("144.0000"),
            value_date=date(2026, 10, 12),
            reference_no="SPLIT-2",
            counterparty="Amazon R3B",
        )

        # 规则 4: 差额 0.01 进人工队列
        s_r4 = _seed_settlement(
            session,
            store,
            external_id="EXT-R4",
            total=Decimal("60.0000"),
            period_end=d1,
            lines=(("Order", "ItemPrice", "Principal", Decimal("60.0000")),),
        )
        c_r4 = _seed_cash(
            session,
            store_id=store.id,
            currency="USD",
            amount=Decimal("59.9900"),
            base_amount=Decimal("431.9280"),
            value_date=date(2026, 10, 12),
            reference_no="EXT-R4",
            counterparty="Amazon R4",
        )

        store_id = store.id
        s_r1_id, c_r1_id = s_r1.id, c_r1.id
        s_r2_id = s_r2.id
        s_r3_id, c_r3_a_id, c_r3_b_id = s_r3.id, c_r3_a.id, c_r3_b.id
        s_r4_id, c_r4_id = s_r4.id, c_r4.id
        _ = c_r2

    _use_principal(json_client, human_id)

    # 先给 s_r1 生成清分凭证草稿 (留下一笔 710.0000 CNY 账面应收)
    split_r1 = json_client.post(
        f"/api/v1/finance/settlements/{s_r1_id}/split/draft-voucher",
        json={},
        headers={"Idempotency-Key": "clr-prep-r1"},
    )
    assert split_r1.status_code == 200

    # 查询现金流水及 uuid_text_match
    cash_res = json_client.get("/api/v1/finance/cash", params={"q": str(c_r1_id)[:8]})
    assert cash_res.status_code == 200
    assert cash_res.json()["total"] == 1
    assert cash_res.json()["items"][0]["id"] == str(c_r1_id)

    # 查询核销候选, 校验规则 1 / 2 / 3 / 4
    clr_list = json_client.get("/api/v1/finance/clearing")
    assert clr_list.status_code == 200
    by_settle = {item["settlementId"]: item for item in clr_list.json()["items"]}
    assert by_settle[str(s_r1_id)]["ruleId"] == "rule_1_external_id"
    assert by_settle[str(s_r1_id)]["queueStatus"] == "auto"
    assert by_settle[str(s_r2_id)]["ruleId"] == "rule_2_store_window"
    assert by_settle[str(s_r2_id)]["queueStatus"] == "auto"
    assert by_settle[str(s_r3_id)]["ruleId"] == "rule_3_one_to_many"
    assert by_settle[str(s_r3_id)]["queueStatus"] == "auto"
    assert set(by_settle[str(s_r3_id)]["cashTxnIds"]) == {str(c_r3_a_id), str(c_r3_b_id)}
    assert by_settle[str(s_r4_id)]["ruleId"] == "rule_4_manual"
    assert by_settle[str(s_r4_id)]["queueStatus"] == "manual"
    assert by_settle[str(s_r4_id)]["difference"]["amountMinor"] == 100

    # 0.01 差额直接提交 (无手续费与无 manual 草稿) -> 422 拦截
    reject_diff = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"settlementId": str(s_r4_id), "cashTxnIds": [str(c_r4_id)]},
        headers={"Idempotency-Key": "clr-reject-001"},
    )
    assert reject_diff.status_code == 422

    # 配置审批流, 测试人工提交 pending -> 审批过账 -> 借贷平衡 + 汇差 + CashTransaction matched
    with Session(api_engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="clearing",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )

    submit_r1 = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"settlementId": str(s_r1_id), "cashTxnIds": [str(c_r1_id)], "bankChargeMinor": 50000},
        headers={"Idempotency-Key": "clr-submit-r1"},
    )
    assert submit_r1.status_code == 200
    assert submit_r1.json()["state"] == "pending"
    assert submit_r1.json()["applied"] is False
    clr_app_id = submit_r1.json()["approvalId"]

    with Session(api_engine) as fresh:
        assert fresh.get(CashTransaction, c_r1_id).status == "unmatched"
        assert fresh.scalar(select(func.count()).select_from(Clearing)) == 0

    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    decide_clr = json_client.post(
        f"/api/v1/approvals/{clr_app_id}/decide",
        json={"decision": "approve", "comment": "核销过账"},
        headers={"Idempotency-Key": "clr-approve-r1"},
    )
    assert decide_clr.status_code == 200
    assert decide_clr.json()["status"] == "approved"

    # 账面应收 710.00, 实收 720.00, 手续费 5.00 -> 已实现汇差 -15.00 (贷 fx_diff 15)
    with Session(api_engine) as fresh:
        clr_row = fresh.scalar(select(Clearing).where(Clearing.settlement_id == s_r1_id))
        assert clr_row is not None
        assert clr_row.status == "posted"
        assert clr_row.voucher_id is not None
        assert clr_row.bank_charge == Decimal("5.0000")
        assert clr_row.fx_diff == Decimal("-15.0000")
        vch = fresh.get(Voucher, clr_row.voucher_id)
        assert vch is not None
        assert vch.state == "posted"
        assert vch.docstatus == 1
        assert vch.total_debit == vch.total_credit == Decimal("725.0000")
        cash_row = fresh.get(CashTransaction, c_r1_id)
        assert cash_row is not None
        assert cash_row.status == "matched"
        assert cash_row.matched_ref == clr_row.id

    # 测试仅传 ActionInput (空 {}) 提交唯一 draft Clearing 草稿 + 一对多过账
    with Session(api_engine) as session, session.begin():
        wf = session.scalar(select(WorkflowRule))
        assert wf is not None
        wf.enabled = False
        draft_clr = Clearing(
            id=uuid4(),
            store_id=store_id,
            settlement_id=s_r3_id,
            cash_txn_id=c_r3_a_id,
            currency="USD",
            amount=Decimal("50.0000"),
            bank_charge=Decimal("0"),
            fx_diff=Decimal("0"),
            rule_id="rule_3_one_to_many",
            queue_status="auto",
            status="draft",
            items_json=[{"cashTxnId": str(c_r3_a_id)}, {"cashTxnId": str(c_r3_b_id)}],
            voucher_id=None,
            version=1,
            created_by=human_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            provenance_json={},
        )
        session.add(draft_clr)
        draft_clr_id = draft_clr.id

    _use_principal(json_client, human_id)
    action_only = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"comment": "仅传 ActionInput 提交唯一草稿", "expectedVersion": 1},
        headers={"Idempotency-Key": "clr-action-input-only"},
    )
    assert action_only.status_code == 200, action_only.text
    assert action_only.json()["status"] == "posted"
    assert action_only.json()["clearingId"] == str(draft_clr_id)
    assert action_only.json()["voucherState"] == "posted"
    with Session(api_engine) as fresh:
        assert fresh.get(CashTransaction, c_r3_a_id).status == "matched"
        assert fresh.get(CashTransaction, c_r3_b_id).status == "matched"
        assert fresh.get(Clearing, draft_clr_id).status == "posted"
        # 回收权限后回放返回 404
        fresh.execute(UserRole.__table__.delete().where(UserRole.user_id == human_id))
        fresh.commit()

    revoked_replay = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"comment": "仅传 ActionInput 提交唯一草稿", "expectedVersion": 1},
        headers={"Idempotency-Key": "clr-action-input-only"},
    )
    assert revoked_replay.status_code == 404
