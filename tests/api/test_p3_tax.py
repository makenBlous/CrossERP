"""P3-01 税务跟踪与出口退税单证 6 接口完整集成与安全测试."""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.tax import (
    get_tax_export_rebates,
    get_tax_vat_returns,
    post_tax_export_rebates_documents,
    post_tax_export_rebates_file,
    post_tax_export_rebates_validate,
    post_tax_vat_returns_submit,
)
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    ActionExecution,
    AgentUndo,
    AuditLog,
    ExportRebateCase,
    FileObject,
    IamDataScopeRule,
    IamPermissionOverride,
    Store,
    TaxSiteConfig,
    UserStoreGrant,
    VatMemoLine,
    VatReturn,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal


def _login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


def _seed_user(session: Session, username: str, *roles: Role) -> UUID:
    user = create_user(
        session,
        username=username,
        password="Tax-test-password-123",
        roles=roles,
    )
    return user.id


def _seed_store(session: Session, name: str, marketplace: str, currency: str) -> Store:
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace=marketplace,
        name=name,
        currency=currency,
        legal_entity="跨境税务主体",
    )
    session.add(store)
    session.flush()
    return store


def _seed_vat_return(
    session: Session,
    *,
    store_id: UUID | None,
    country: str,
    period: str,
    currency: str,
    amount: Decimal,
    platform_collected: bool,
) -> VatReturn:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    row = VatReturn(
        id=uuid4(),
        store_id=store_id,
        country=country,
        period=period,
        currency=currency,
        amount=amount,
        platform_collected=platform_collected,
        accrual_only=True,
        status="draft",
        voucher_id=None,
        submitted_by=None,
        submitted_at=None,
        details_json={},
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _seed_rebate_case(
    session: Session,
    *,
    store_id: UUID | None,
    case_no: str,
    period: str = "2026-10",
    rebate_amount: Decimal = Decimal("1500.0000"),
) -> ExportRebateCase:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    row = ExportRebateCase(
        id=uuid4(),
        case_no=case_no,
        store_id=store_id,
        purchase_order_id=None,
        sales_order_id=None,
        period=period,
        currency="CNY",
        rebate_amount=rebate_amount,
        docs_json=[],
        completeness="incomplete",
        status="collecting",
        validation_summary_json={},
        filed_by=None,
        filed_at=None,
        filing_ref=None,
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def test_tax_openapi_metadata_alignment() -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected = [
        (
            get_tax_vat_returns,
            "/api/v1/tax/vat-returns",
            "get",
            "VatReturn",
            "VatReturn.list",
            "vat_return:read",
            "none",
            "none",
        ),
        (
            post_tax_vat_returns_submit,
            "/api/v1/tax/vat-returns/{id}/submit",
            "post",
            "VatReturn",
            "VatReturn.submit",
            "vat_return:write",
            "high",
            "dispatcher",
        ),
        (
            get_tax_export_rebates,
            "/api/v1/tax/export-rebates",
            "get",
            "ExportRebateCase",
            "ExportRebateCase.list",
            "export_tax_rebate:read",
            "none",
            "none",
        ),
        (
            post_tax_export_rebates_documents,
            "/api/v1/tax/export-rebates/{id}/documents",
            "post",
            "ExportRebateCase",
            "ExportRebateCase.documents",
            "export_tax_rebate:write",
            "medium",
            "dispatcher",
        ),
        (
            post_tax_export_rebates_validate,
            "/api/v1/tax/export-rebates/{id}/validate",
            "post",
            "ExportRebateCase",
            "ExportRebateCase.validate",
            "export_tax_rebate:write",
            "low",
            "dispatcher",
        ),
        (
            post_tax_export_rebates_file,
            "/api/v1/tax/export-rebates/{id}/file",
            "post",
            "ExportRebateCase",
            "ExportRebateCase.file",
            "export_tax_rebate:submit",
            "critical",
            "dispatcher",
        ),
    ]
    for fn, path, method, entity, action, permission, risk_tier, idem in expected:
        meta = ENDPOINT_METADATA[fn]
        draft_x = paths[path][method]["x-crosserp"]
        assert meta.entity == entity == draft_x["entity"]
        assert meta.action == action == draft_x["action"]
        assert meta.permission == permission == draft_x["permission"]
        assert meta.risk_tier == risk_tier == draft_x["riskTier"]
        assert meta.idempotency == idem


def test_tax_auth_401_and_permission_404_matrix(json_client: TestClient, api_engine: Any) -> None:
    rid = uuid4()
    # 1. 未登录全部 401
    assert json_client.get("/api/v1/tax/vat-returns").status_code == 401
    assert json_client.post(f"/api/v1/tax/vat-returns/{rid}/submit", json={}).status_code == 401
    assert json_client.get("/api/v1/tax/export-rebates").status_code == 401
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{rid}/documents",
            files={"file": ("doc.pdf", b"pdf-content", "application/pdf")},
        ).status_code
        == 401
    )
    assert (
        json_client.post(f"/api/v1/tax/export-rebates/{rid}/validate", json={}).status_code == 401
    )
    assert json_client.post(f"/api/v1/tax/export-rebates/{rid}/file", json={}).status_code == 401

    # 2. 无权限用户全部 404 隐匿
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "tax-nobody")
        store = _seed_store(session, "无权限测试店", "amazon.co.uk", "GBP")
        vat = _seed_vat_return(
            session,
            store_id=store.id,
            country="GB",
            period="2026-10",
            currency="GBP",
            amount=Decimal("20.0000"),
            platform_collected=True,
        )
        case = _seed_rebate_case(session, store_id=store.id, case_no="REB-404")
        vat_id = str(vat.id)
        case_id = str(case.id)

    csrf = _login(json_client, "tax-nobody", "Tax-test-password-123")
    assert json_client.get("/api/v1/tax/vat-returns").status_code == 404
    assert (
        json_client.post(
            f"/api/v1/tax/vat-returns/{vat_id}/submit",
            json={},
            headers=_headers(csrf, "nobody-vat-sub"),
        ).status_code
        == 404
    )
    assert json_client.get("/api/v1/tax/export-rebates").status_code == 404
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/documents",
            files={"file": ("doc.pdf", b"pdf-content", "application/pdf")},
            headers=_headers(csrf, "nobody-doc"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/validate",
            json={},
            headers=_headers(csrf, "nobody-val"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/file",
            json={},
            headers=_headers(csrf, "nobody-file"),
        ).status_code
        == 404
    )


def test_tax_store_scope_filtering_and_cross_store_write_403(
    json_client: TestClient, api_engine: Any
) -> None:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(api_engine) as session, session.begin():
        uid = _seed_user(session, "tax-scoped", Role.ADMIN)
        s1 = _seed_store(session, "税务范围店A", "amazon.co.uk", "GBP")
        s2 = _seed_store(session, "税务范围店B", "amazon.de", "EUR")
        session.add(
            IamDataScopeRule(
                name="tax-scope-a",
                entity="*",
                scope_type="storeIds",
                values=[str(s1.id)],
                updated_by=uid,
                updated_at=now,
            )
        )
        session.add(UserStoreGrant(user_id=uid, store_id=s1.id, granted_by=uid, granted_at=now))

        v1 = _seed_vat_return(
            session,
            store_id=s1.id,
            country="GB",
            period="2026-10",
            currency="GBP",
            amount=Decimal("20.0000"),
            platform_collected=True,
        )
        v2 = _seed_vat_return(
            session,
            store_id=s2.id,
            country="DE",
            period="2026-10",
            currency="EUR",
            amount=Decimal("30.0000"),
            platform_collected=True,
        )
        v_corp = _seed_vat_return(
            session,
            store_id=None,
            country="FR",
            period="2026-10",
            currency="EUR",
            amount=Decimal("40.0000"),
            platform_collected=True,
        )
        c1 = _seed_rebate_case(session, store_id=s1.id, case_no="REB-S1")
        c2 = _seed_rebate_case(session, store_id=s2.id, case_no="REB-S2")
        v1_id, v2_id, v_corp_id = str(v1.id), str(v2.id), str(v_corp.id)
        c1_id, c2_id = str(c1.id), str(c2.id)

    csrf = _login(json_client, "tax-scoped", "Tax-test-password-123")
    vat_list = json_client.get("/api/v1/tax/vat-returns")
    assert vat_list.status_code == 200
    assert vat_list.json()["total"] == 1
    assert vat_list.json()["items"][0]["id"] == v1_id

    reb_list = json_client.get("/api/v1/tax/export-rebates")
    assert reb_list.status_code == 200
    assert reb_list.json()["total"] == 1
    assert reb_list.json()["items"][0]["id"] == c1_id

    # 不存在返回 404
    missing = uuid4()
    assert (
        json_client.post(
            f"/api/v1/tax/vat-returns/{missing}/submit",
            json={},
            headers=_headers(csrf, "miss-vat"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{missing}/validate",
            json={},
            headers=_headers(csrf, "miss-reb"),
        ).status_code
        == 404
    )

    # 跨店写入与越权无店记录返回 403 DATA_SCOPE_DENIED
    for method, path, kwargs in (
        ("POST", f"/api/v1/tax/vat-returns/{v2_id}/submit", {"json": {}}),
        ("POST", f"/api/v1/tax/vat-returns/{v_corp_id}/submit", {"json": {}}),
        (
            "POST",
            f"/api/v1/tax/export-rebates/{c2_id}/documents",
            {"files": {"file": ("cd.pdf", b"content", "application/pdf")}},
        ),
        ("POST", f"/api/v1/tax/export-rebates/{c2_id}/validate", {"json": {}}),
        ("POST", f"/api/v1/tax/export-rebates/{c2_id}/file", {"json": {}}),
    ):
        resp = json_client.request(method, path, headers=_headers(csrf, f"cross-{path}"), **kwargs)
        assert resp.status_code == 403, (path, resp.text)
        assert resp.json()["code"] == "DATA_SCOPE_DENIED"


def test_vat_return_marketplace_collects_no_voucher_and_seller_self_accrual_draft(
    json_client: TestClient, api_engine: Any
) -> None:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "vat-initiator", Role.ADMIN)
        approver_id = _seed_user(session, "vat-approver", Role.ADMIN)
        store_uk = _seed_store(session, "英国平台店", "amazon.co.uk", "GBP")
        store_indie = _seed_store(session, "英国独立站", "shopify", "GBP")
        session.add(
            TaxSiteConfig(
                id=uuid4(),
                company_id=None,
                store_id=store_uk.id,
                site="GB",
                liability="marketplace_collects",
                vat_rate_num=20,
                vat_rate_den=100,
                cn_export_mode="none",
                effective_from=date(2026, 1, 1),
                approved_by=None,
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            TaxSiteConfig(
                id=uuid4(),
                company_id=None,
                store_id=store_indie.id,
                site="GB",
                liability="seller_self",
                vat_rate_num=20,
                vat_rate_den=100,
                cn_export_mode="none",
                effective_from=date(2026, 1, 1),
                approved_by=None,
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="vatreturn",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=now,
            )
        )
        vat_mp = _seed_vat_return(
            session,
            store_id=store_uk.id,
            country="GB",
            period="2026-10",
            currency="GBP",
            amount=Decimal("20.0000"),
            platform_collected=True,
        )
        vat_self = _seed_vat_return(
            session,
            store_id=store_indie.id,
            country="GB",
            period="2026-10",
            currency="GBP",
            amount=Decimal("120.0000"),
            platform_collected=False,
        )
        vat_mp_id = str(vat_mp.id)
        vat_self_id = str(vat_self.id)

    # 1. 提交平台代扣 VAT 审核 -> 审批前状态为 pending 且 DB 仍为 draft, 无 VatMemoLine/Voucher
    csrf = _login(json_client, "vat-initiator", "Tax-test-password-123")
    sub_mp = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_mp_id}/submit",
        json={"expectedVersion": 1, "comment": "平台代扣英国站"},
        headers=_headers(csrf, "vat-mp-sub"),
    )
    assert sub_mp.status_code == 200, sub_mp.text
    assert sub_mp.json()["state"] == "pending"
    assert sub_mp.json()["applied"] is False
    mp_approval_id = sub_mp.json()["approvalId"]

    with Session(api_engine) as verify:
        row = verify.get(VatReturn, UUID(vat_mp_id))
        assert row is not None
        assert row.status == "draft"
        assert row.voucher_id is None
        assert verify.scalar(select(func.count()).select_from(VatMemoLine)) == 0
        assert verify.scalar(select(func.count()).select_from(Voucher)) == 0

    # 版本冲突 409 与重复提交 409
    dup_sub = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_mp_id}/submit",
        json={"expectedVersion": 1},
        headers=_headers(csrf, "vat-mp-dup"),
    )
    assert dup_sub.status_code == 409

    # 2. 审批人批准平台代扣 -> filed + 写入 VatMemoLine + 严禁生成任何凭证
    _login(json_client, "vat-approver", "Tax-test-password-123")
    decide_mp = json_client.post(
        f"/api/v1/approvals/{mp_approval_id}/decide",
        json={"decision": "approve", "comment": "确认代扣仅备查"},
    )
    assert decide_mp.status_code == 200, decide_mp.text
    assert decide_mp.json()["status"] == "approved"

    with Session(api_engine) as verify:
        row = verify.get(VatReturn, UUID(vat_mp_id))
        assert row is not None
        assert row.status == "filed"
        assert row.accrual_only is True
        assert row.voucher_id is None
        assert row.version == 2
        memo_lines = list(
            verify.scalars(select(VatMemoLine).where(VatMemoLine.store_id == row.store_id))
        )
        assert len(memo_lines) == 1
        assert memo_lines[0].amount_fc == Decimal("20.0000")
        assert verify.scalar(select(func.count()).select_from(Voucher)) == 0
        assert verify.scalar(select(func.count()).select_from(VoucherLine)) == 0

    # 3. 提交卖家自负 VAT (120.0000 GBP, 20/100 -> 销项税 = round_half_up(120*20/120) = 20.0000)
    csrf = _login(json_client, "vat-initiator", "Tax-test-password-123")
    bad_ver = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_self_id}/submit",
        json={"expectedVersion": 99},
        headers=_headers(csrf, "vat-self-badver"),
    )
    assert bad_ver.status_code == 409
    assert bad_ver.json()["code"] == "CONFLICT_VERSION"

    sub_self = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_self_id}/submit",
        json={"expectedVersion": 1, "comment": "独立站自负计提"},
        headers=_headers(csrf, "vat-self-sub"),
    )
    assert sub_self.status_code == 200, sub_self.text
    self_approval_id = sub_self.json()["approvalId"]

    _login(json_client, "vat-approver", "Tax-test-password-123")
    decide_self = json_client.post(
        f"/api/v1/approvals/{self_approval_id}/decide",
        json={"decision": "approve", "comment": "核准自负销项计提"},
    )
    assert decide_self.status_code == 200, decide_self.text

    with Session(api_engine) as verify:
        row = verify.get(VatReturn, UUID(vat_self_id))
        assert row is not None
        assert row.status == "filed"
        assert row.accrual_only is True
        assert row.voucher_id is not None
        voucher = verify.get(Voucher, row.voucher_id)
        assert voucher is not None
        assert voucher.state == "draft"
        assert voucher.source_type == "vat_return"
        assert voucher.total_debit == Decimal("120.0000")
        assert voucher.total_credit == Decimal("120.0000")
        vlines = list(
            verify.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == voucher.id)
                .order_by(VoucherLine.line_no.asc())
            )
        )
        assert len(vlines) == 3
        assert vlines[0].account_key == "platform_receivable"
        assert vlines[0].debit == Decimal("120.0000")
        assert vlines[1].account_key == "sales_revenue"
        assert vlines[1].credit == Decimal("100.0000")
        assert vlines[2].account_key == "vat_output"
        assert vlines[2].credit == Decimal("20.0000")


def test_export_rebate_lifecycle_ai_risk_tiers_and_24h_undo(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        human_id = _seed_user(session, "rebate-operator", Role.ADMIN)
        store = _seed_store(session, "退税测试店", "amazon.com", "USD")
        case = _seed_rebate_case(session, store_id=store.id, case_no="REB-2026-001")
        store_id = store.id
        case_id = str(case.id)

    agent_principal = Principal(
        user_id=human_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="tax-assistant",
        on_behalf_of=human_id,
        channel="mcp",
    )

    # 1. AI 调用 medium 风险上传报关单: 直接生效 + 落盘 FileObject + 写 24h AgentUndo + 审计留痕
    json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        customs_bytes = b"%PDF-1.4 customs declaration content"
        up1 = json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/documents",
            files={"file": ("customs_001.pdf", customs_bytes, "application/pdf")},
            data={"meta": json.dumps({"docType": "customs_declaration", "expectedVersion": 1})},
            headers={"Idempotency-Key": "reb-doc-1"},
        )
        assert up1.status_code == 200, up1.text
        up1_data = up1.json()
        assert up1_data["version"] == 2
        assert up1_data["sha256"] == hashlib.sha256(customs_bytes).hexdigest()
        assert len(up1_data["docs"]) == 1
        undo_id = up1_data["undoId"]

        # 2. AI 调用 critical 动作 /file 必须被严格拦截 403 AI_AUTONOMY_CAPPED
        ai_file = json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/file",
            json={"filingRef": "TAX-AI-BLOCK"},
            headers={"Idempotency-Key": "reb-ai-file"},
        )
        assert ai_file.status_code == 403, ai_file.text
        assert ai_file.json()["code"] == ErrorCode.AI_AUTONOMY_CAPPED.value

        # 3. AI 调用 low 风险齐套校验 -> 缺发票, 保留 collecting
        val1 = json_client.post(
            f"/api/v1/tax/export-rebates/{case_id}/validate",
            json={"expectedVersion": 2, "note": "首次检查"},
            headers={"Idempotency-Key": "reb-val-1"},
        )
        assert val1.status_code == 200, val1.text
        assert val1.json()["status"] == "collecting"
        assert val1.json()["completeness"] == "incomplete"
        assert val1.json()["validationSummary"]["missingTypes"] == ["invoice"]
        assert val1.json()["version"] == 3
    finally:
        json_client.app.dependency_overrides.clear()

    # 4. 补传发票与再次校验之前先验证新开一张案卷做 24h 撤销闭环
    with Session(api_engine) as session, session.begin():
        undo_case = _seed_rebate_case(session, store_id=store_id, case_no="REB-UNDO-001")
        undo_case_id = str(undo_case.id)

    json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        up_undo = json_client.post(
            f"/api/v1/tax/export-rebates/{undo_case_id}/documents",
            files={"file": ("temp.pdf", b"temp-undo-doc", "application/pdf")},
            data={"meta": json.dumps({"docType": "customs_declaration"})},
            headers={"Idempotency-Key": "reb-undo-up"},
        )
        assert up_undo.status_code == 200, up_undo.text
        target_undo_id = up_undo.json()["undoId"]
    finally:
        json_client.app.dependency_overrides.clear()

    csrf = _login(json_client, "rebate-operator", "Tax-test-password-123")
    undo_resp = json_client.post(
        f"/api/v1/agent/suggestions/{target_undo_id}/undo",
        headers=_headers(csrf, "reb-undo-exec"),
    )
    assert undo_resp.status_code == 200, undo_resp.text
    assert undo_resp.json()["undone"] is True

    with Session(api_engine) as verify:
        restored = verify.get(ExportRebateCase, UUID(undo_case_id))
        assert restored is not None
        assert restored.docs_json == []
        assert restored.completeness == "incomplete"
        assert restored.status == "collecting"
        assert restored.version == 3
        undo_row = verify.get(AgentUndo, UUID(target_undo_id))
        assert undo_row is not None
        assert undo_row.undone_at is not None

    # 5. 真人上传发票并校验通过 -> 未齐套前 file 409, 齐套后 file 成功 -> filed
    # 先测试未齐套状态调用 file 409
    early_file = json_client.post(
        f"/api/v1/tax/export-rebates/{case_id}/file",
        json={"filingRef": "TAX-EARLY"},
        headers=_headers(csrf, "reb-early-file"),
    )
    assert early_file.status_code == 409
    assert early_file.json()["code"] == "ILLEGAL_TRANSITION"

    # 上传发票
    inv_bytes = b"%PDF-1.4 commercial invoice content"
    up2 = json_client.post(
        f"/api/v1/tax/export-rebates/{case_id}/documents",
        files={"file": ("invoice_001.pdf", inv_bytes, "application/pdf")},
        data={"meta": json.dumps({"docType": "invoice", "expectedVersion": 3})},
        headers=_headers(csrf, "reb-doc-2"),
    )
    assert up2.status_code == 200, up2.text
    assert up2.json()["version"] == 4
    assert len(up2.json()["docs"]) == 2

    # 再次校验 -> complete
    val2 = json_client.post(
        f"/api/v1/tax/export-rebates/{case_id}/validate",
        json={"expectedVersion": 4},
        headers=_headers(csrf, "reb-val-2"),
    )
    assert val2.status_code == 200, val2.text
    assert val2.json()["status"] == "complete"
    assert val2.json()["completeness"] == "complete"
    assert val2.json()["validationSummary"]["missingTypes"] == []
    assert val2.json()["version"] == 5

    # 申报登记 -> filed
    filed = json_client.post(
        f"/api/v1/tax/export-rebates/{case_id}/file",
        json={"expectedVersion": 5, "filingRef": "TAX-202610-001"},
        headers=_headers(csrf, "reb-file-ok"),
    )
    assert filed.status_code == 200, filed.text
    assert filed.json()["status"] == "filed"
    assert filed.json()["filingRef"] == "TAX-202610-001"
    assert filed.json()["version"] == 6

    # 已 filed 案卷禁止再撤销 (409 ILLEGAL_TRANSITION)
    undo_after_file = json_client.post(
        f"/api/v1/agent/suggestions/{undo_id}/undo",
        headers=_headers(csrf, "reb-undo-after-file"),
    )
    assert undo_after_file.status_code == 409

    # 全新 Session 查库验证 FileObject、ExportRebateCase 与审计链
    with Session(api_engine) as verify:
        final_case = verify.get(ExportRebateCase, UUID(case_id))
        assert final_case is not None
        assert final_case.status == "filed"
        assert final_case.completeness == "complete"
        assert final_case.filing_ref == "TAX-202610-001"
        assert final_case.filed_by == human_id
        assert len(final_case.docs_json) == 2

        fo = verify.scalar(
            select(FileObject).where(FileObject.sha256 == hashlib.sha256(customs_bytes).hexdigest())
        )
        assert fo is not None
        assert Path(fo.storage_path).is_file()

        logs = list(
            verify.scalars(
                select(AuditLog)
                .where(AuditLog.entity_type == "ExportRebateCase")
                .order_by(AuditLog.seq.asc())
            )
        )
        assert any(log.actor_type == "agent" and log.on_behalf_of == str(human_id) for log in logs)
        assert any(log.action == "ExportRebateCase.file" for log in logs)


def test_tax_idempotency_isolation_revocation_and_ai_mode_off(
    json_client: TestClient, api_engine: Any
) -> None:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(api_engine) as session, session.begin():
        u1 = _seed_user(session, "tax-user-a", Role.ADMIN)
        _seed_user(session, "tax-user-b", Role.ADMIN)
        store = _seed_store(session, "幂等测试店", "amazon.com", "USD")
        case_a = _seed_rebate_case(session, store_id=store.id, case_no="REB-IDEM-A")
        case_b = _seed_rebate_case(session, store_id=store.id, case_no="REB-IDEM-B")
        case_a_id = str(case_a.id)
        case_b_id = str(case_b.id)

    csrf_a = _login(json_client, "tax-user-a", "Tax-test-password-123")
    # 1. 同人同键同体回放
    first = json_client.post(
        f"/api/v1/tax/export-rebates/{case_a_id}/validate",
        json={"note": "幂等检查"},
        headers=_headers(csrf_a, "shared-tax-key"),
    )
    assert first.status_code == 200, first.text
    replay = json_client.post(
        f"/api/v1/tax/export-rebates/{case_a_id}/validate",
        json={"note": "幂等检查"},
        headers=_headers(csrf_a, "shared-tax-key"),
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()

    # 2. 同人同键不同体 -> 409 IDEMPOTENCY_CONFLICT
    mismatch = json_client.post(
        f"/api/v1/tax/export-rebates/{case_a_id}/validate",
        json={"note": "不同请求体"},
        headers=_headers(csrf_a, "shared-tax-key"),
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 3. 他人用同一键独立执行, 互不可见
    csrf_b = _login(json_client, "tax-user-b", "Tax-test-password-123")
    other = json_client.post(
        f"/api/v1/tax/export-rebates/{case_b_id}/validate",
        json={"note": "用户B检查"},
        headers=_headers(csrf_b, "shared-tax-key"),
    )
    assert other.status_code == 200, other.text
    assert other.json()["id"] == case_b_id

    # 4. 权限收回后同键回放 -> 404
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=u1,
                permission="export_tax_rebate:write",
                effect="deny",
                reason="撤销写权限",
                data_scopes=[],
                created_at=now,
            )
        )
    csrf_a = _login(json_client, "tax-user-a", "Tax-test-password-123")
    revoked = json_client.post(
        f"/api/v1/tax/export-rebates/{case_a_id}/validate",
        json={"note": "幂等检查"},
        headers=_headers(csrf_a, "shared-tax-key"),
    )
    assert revoked.status_code == 404

    # 5. AI 关闭 (ai_mode="off") 时非只读 AI 动作被拦截 409 AI_MODE_OFF
    with Session(api_engine) as session, session.begin():
        # 先提交恢复 u1 的写权限覆盖以便 iam_service 新事务可见
        session.execute(delete(IamPermissionOverride).where(IamPermissionOverride.user_id == u1))

    with Session(api_engine) as session, session.begin():
        perm_svc = DefaultPermissionService(json_client.app.state.iam_service)
        dispatcher_off = ActionDispatcher(
            session=session,
            permission_service=perm_svc,
            audit_recorder=DefaultAuditRecorder(session),
            approval_gateway=ApprovalGatewayImpl(session),
            undo_restore=CATALOG_UNDO_RESTORE,
            ai_enabled=False,
            ai_mode="off",
        )
        agent_b = Principal(
            user_id=u1,
            roles=frozenset({Role.ADMIN.value}),
            actor_type=ActorType.AGENT,
            agent_id="tax-off-agent",
            on_behalf_of=u1,
            channel="mcp",
        )
        try:
            dispatcher_off.dispatch(
                principal=agent_b,
                permission="export_tax_rebate:write",
                risk_tier="low",
                action="ExportRebateCase.validate",
                entity="ExportRebateCase",
                entity_id=UUID(case_b_id),
                payload={},
                business_action=lambda: {},
            )
            raise AssertionError("预期抛出 AI_MODE_OFF")
        except APIError as exc:
            assert exc.code == ErrorCode.AI_MODE_OFF
            assert exc.status_code == 409
        finally:
            # 清理跨用户共享键生成的 ActionExecution, 避免 0031 降级建唯一索引冲突
            session.execute(delete(ActionExecution))


def test_vat_return_ai_awaiting_initiator_and_config_driven_marketplace_collects(
    json_client: TestClient, api_engine: Any
) -> None:
    """无审批规则时 AI 提交 high 风险 VatReturn.submit 退回本人确认, 且按 TaxSiteConfig 判定代扣."""
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(api_engine) as session, session.begin():
        human_id = _seed_user(session, "vat-ai-owner", Role.ADMIN)
        store = _seed_store(session, "德国平台配置店", "amazon.de", "EUR")
        session.add(
            TaxSiteConfig(
                id=uuid4(),
                company_id=None,
                store_id=store.id,
                site="DE",
                liability="marketplace_collects",
                vat_rate_num=19,
                vat_rate_den=100,
                cn_export_mode="none",
                effective_from=date(2026, 1, 1),
                approved_by=None,
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        vat = _seed_vat_return(
            session,
            store_id=store.id,
            country="DE",
            period="2026-10",
            currency="EUR",
            amount=Decimal("55.0000"),
            platform_collected=False,
        )
        store_id = store.id
        vat_id = str(vat.id)

    agent_principal = Principal(
        user_id=human_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="tax-vat-agent",
        on_behalf_of=human_id,
        channel="mcp",
    )
    json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        ai_sub = json_client.post(
            f"/api/v1/tax/vat-returns/{vat_id}/submit",
            json={"expectedVersion": 1, "comment": "AI 起草提交"},
            headers={"Idempotency-Key": "ai-vat-init"},
        )
        assert ai_sub.status_code == 200, ai_sub.text
        assert ai_sub.json()["state"] == "awaiting_initiator"
        assert ai_sub.json()["applied"] is False
        approval_id = ai_sub.json()["approvalId"]

        # AI 不能自替真人执行 initiator-confirm
        ai_confirm = json_client.post(
            f"/api/v1/approvals/{approval_id}/initiator-confirm",
            json={"comment": "AI 越权确认"},
        )
        assert ai_confirm.status_code == 403
    finally:
        json_client.app.dependency_overrides.clear()

    # 审批前业务数据完全不变
    with Session(api_engine) as verify:
        pre = verify.get(VatReturn, UUID(vat_id))
        assert pre is not None
        assert pre.status == "draft"
        assert verify.scalar(select(func.count()).select_from(VatMemoLine)) == 0

    # 真人本人确认后生效: 依 TaxSiteConfig.liability="marketplace_collects" 仅写备查不生凭证
    csrf = _login(json_client, "vat-ai-owner", "Tax-test-password-123")
    confirmed = json_client.post(
        f"/api/v1/approvals/{approval_id}/initiator-confirm",
        json={"comment": "本人确认生效"},
        headers={"X-CSRF-Token": csrf},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "initiator_confirmed"

    with Session(api_engine) as verify:
        post = verify.get(VatReturn, UUID(vat_id))
        assert post is not None
        assert post.status == "filed"
        assert post.voucher_id is None
        memos = list(verify.scalars(select(VatMemoLine).where(VatMemoLine.store_id == store_id)))
        assert len(memos) == 1
        assert memos[0].amount_fc == Decimal("55.0000")
        assert verify.scalar(select(func.count()).select_from(Voucher)) == 0
        logs = list(verify.scalars(select(AuditLog).order_by(AuditLog.seq.asc())))
        assert len(logs) >= 2
        for prev, curr in itertools.pairwise(logs):
            assert curr.prev_hash == prev.hash
