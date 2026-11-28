"""P3 唯一写账底座原语单元测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine

from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.migrate import upgrade_head
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    EntityVersion,
    Store,
    VoucherLine,
)
from crosserp.db.session import session_scope
from crosserp.ledger.write_service import (
    P3_DEMO_ACCOUNTS,
    create_balanced_voucher_draft,
    create_reversal_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
    revise_voucher_draft,
)
from crosserp.vouchers.model import VoucherLineDraft


def _balanced_lines(
    *, debit_code: str = "1405", credit_code: str = "2202.01", amount: str = "100.0000"
) -> tuple[VoucherLineDraft, VoucherLineDraft]:
    val = Decimal(amount)
    return (
        VoucherLineDraft(
            1, "inventory", debit_code, "库存商品", val, Decimal("0"), "借方分录", "src-1"
        ),
        VoucherLineDraft(
            2, "grni", credit_code, "暂估应付", Decimal("0"), val, "贷方分录", "src-1"
        ),
    )


def _seed_store(session) -> Store:
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name=f"store-{uuid4().hex[:6]}",
        currency="USD",
    )
    session.add(store)
    session.flush()
    return store


def _seed_approval(session, *, target_id: str, state: str) -> Approval:
    approval = Approval(
        target_type="Voucher",
        target_id=target_id,
        state=state,
        requested_by="finance",
        requested_at=datetime.now(UTC),
        actor_type="human",
    )
    session.add(approval)
    session.flush()
    return approval


def test_resolve_posting_accounts_demo_and_placeholder_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CROSSERP_ACCOUNTS_FILE", raising=False)
    demo = resolve_posting_accounts()
    assert set(P3_DEMO_ACCOUNTS).issubset(demo)
    assert demo["inventory"].code == "1405"
    assert demo["bank_deposit"].direction == "either"

    placeholder_file = tmp_path / "accounts.yaml"
    placeholder_file.write_text(
        "accounts:\n"
        "  sales_revenue: {code: '待会计核实-销售收入', name: '销售收入', direction: credit}\n"
        "  platform_fee: {code: '6601', name: '平台费用', direction: debit}\n"
        "  ad_cost: {code: '6601.02', name: '广告费', direction: debit}\n"
        "  fx_diff: {code: '6603', name: '汇兑差', direction: either}\n"
        "  platform_receivable: {code: '1122', name: '平台应收', direction: either}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CROSSERP_ACCOUNTS_FILE", str(placeholder_file))
    with pytest.raises(APIError) as exc_info:
        resolve_posting_accounts()
    assert exc_info.value.code == ErrorCode.PLACEHOLDER_ACCOUNT_CODE
    assert exc_info.value.status_code == 422

    allowed = resolve_posting_accounts(allow_placeholder=True)
    assert allowed["sales_revenue"].code == "待会计核实-销售收入"


def test_create_balanced_voucher_draft_and_revise(engine: Engine) -> None:
    upgrade_head(engine.url.render_as_string(hide_password=False))
    with session_scope(engine) as session:
        store = _seed_store(session)
        # 1. 空分录或不平拒绝 422 LEDGER_UNBALANCED
        with pytest.raises(APIError) as empty_exc:
            create_balanced_voucher_draft(
                session,
                store_id=None,
                period="2026-11",
                source_type="opening",
                source_id="op-1",
                currency="CNY",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reverses_voucher_id=None,
                adjusts_voucher_id=None,
                lines=(),
                allow_closed_period=False,
                provenance_json=None,
            )
        assert empty_exc.value.code == ErrorCode.LEDGER_UNBALANCED
        assert empty_exc.value.status_code == 422

        unbalanced = (
            VoucherLineDraft(1, "inventory", "1405", "库存", Decimal("10"), Decimal("0"), "d", "s"),
            VoucherLineDraft(2, "grni", "2202.01", "暂估", Decimal("0"), Decimal("9"), "c", "s"),
        )
        with pytest.raises(APIError) as unbal_exc:
            create_balanced_voucher_draft(
                session,
                store_id=store.id,
                period="2026-11",
                source_type="cogs",
                source_id="c-1",
                currency="CNY",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reverses_voucher_id=None,
                adjusts_voucher_id=None,
                lines=unbalanced,
                allow_closed_period=False,
                provenance_json=None,
            )
        assert unbal_exc.value.code == ErrorCode.LEDGER_UNBALANCED

        # 2. 正常创建公司级草稿(store_id=None)与初始 EntityVersion
        draft = create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-11",
            source_type="cogs",
            source_id="cogs-run-1",
            currency="CNY",
            origin="human",
            created_by="finance",
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=_balanced_lines(),
            allow_closed_period=False,
            provenance_json={"source": "unit"},
        )
        assert draft.store_id is None
        assert draft.state == "draft"
        assert draft.docstatus == 0
        assert draft.voucher_no is not None and draft.voucher_no.startswith("VCH-202611-")
        ver = session.scalar(
            select(EntityVersion).where(
                EntityVersion.entity_type == "Voucher",
                EntityVersion.entity_id == str(draft.id),
            )
        )
        assert ver is not None and ver.version == 1

        # 3. 同来源重复拒绝
        with pytest.raises(APIError) as dup_exc:
            create_balanced_voucher_draft(
                session,
                store_id=None,
                period="2026-11",
                source_type="cogs",
                source_id="cogs-run-1",
                currency="CNY",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reverses_voucher_id=None,
                adjusts_voucher_id=None,
                lines=_balanced_lines(),
                allow_closed_period=False,
                provenance_json=None,
            )
        assert dup_exc.value.status_code == 409

        # 4. rejected -> revise -> draft
        draft.state = "rejected"
        session.flush()
        before_dict, revised = revise_voucher_draft(
            session,
            voucher_id=draft.id,
            period="2026-11",
            lines=_balanced_lines(amount="250.0000"),
            updated_by="finance",
        )
        assert before_dict["state"] == "rejected"
        assert before_dict["totalDebit"] == "100.0000"
        assert revised.state == "draft"
        assert revised.total_debit == Decimal("250.0000")
        assert revised.total_credit == Decimal("250.0000")


def test_post_approved_voucher_and_reversal_guards(engine: Engine) -> None:
    upgrade_head(engine.url.render_as_string(hide_password=False))
    with session_scope(engine) as session:
        store = _seed_store(session)
        now = datetime.now(UTC)
        # 关账期间拦截
        session.add(
            AccountingPeriod(
                period="2026-09",
                status="closed",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.flush()
        with pytest.raises(APIError) as closed_exc:
            create_balanced_voucher_draft(
                session,
                store_id=store.id,
                period="2026-09",
                source_type="cogs",
                source_id="closed-1",
                currency="CNY",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reverses_voucher_id=None,
                adjusts_voucher_id=None,
                lines=_balanced_lines(),
                allow_closed_period=False,
                provenance_json=None,
            )
        assert closed_exc.value.code == ErrorCode.PERIOD_CLOSED
        assert closed_exc.value.status_code == 409

        # 占位编码草稿允许创建但拒绝过账
        ph_voucher = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-10",
            source_type="issue",
            source_id="ph-1",
            currency="CNY",
            origin="human",
            created_by="finance",
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=_balanced_lines(debit_code="待会计核实-库存商品"),
            allow_closed_period=False,
            provenance_json=None,
        )
        ph_approval = _seed_approval(session, target_id=str(ph_voucher.id), state="approved")
        with pytest.raises(APIError) as ph_exc:
            post_approved_voucher(
                session, voucher_id=ph_voucher.id, approval=ph_approval, allow_closed_period=False
            )
        assert ph_exc.value.code == ErrorCode.PLACEHOLDER_ACCOUNT_CODE
        assert ph_exc.value.status_code == 422

        # 正常凭证: 未审批拦截 403 -> 审批通过过账 -> 不可修改/不可重复过账 -> 红字冲销
        voucher = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-10",
            source_type="settlement",
            source_id="settle-1",
            currency="USD",
            origin="agent",
            created_by="agent-1",
            on_behalf_of=uuid4(),
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=_balanced_lines(amount="88.5000"),
            allow_closed_period=False,
            provenance_json=None,
        )
        pending_app = _seed_approval(session, target_id=str(voucher.id), state="pending")
        with pytest.raises(APIError) as unapproved_exc:
            post_approved_voucher(
                session, voucher_id=voucher.id, approval=None, allow_closed_period=False
            )
        assert unapproved_exc.value.status_code == 403
        with pytest.raises(APIError) as pending_exc:
            post_approved_voucher(
                session, voucher_id=voucher.id, approval=pending_app, allow_closed_period=False
            )
        assert pending_exc.value.status_code == 403

        # 未过账凭证不允许红字冲销
        with pytest.raises(APIError) as rev_draft_exc:
            create_reversal_voucher_draft(
                session,
                voucher_id=voucher.id,
                target_period="2026-10",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reason="not posted",
                allow_closed_period=False,
            )
        assert rev_draft_exc.value.code == ErrorCode.ILLEGAL_TRANSITION

        # 审批通过后过账
        pending_app.state = "auto_effective"
        session.flush()
        posted = post_approved_voucher(
            session, voucher_id=voucher.id, approval=pending_app, allow_closed_period=False
        )
        assert posted.state == "posted"
        assert posted.docstatus == 1

        # 已过账禁止修改和重复过账
        with pytest.raises(APIError) as rev_err:
            revise_voucher_draft(
                session,
                voucher_id=posted.id,
                period="2026-10",
                lines=_balanced_lines(),
                updated_by="finance",
            )
        assert rev_err.value.code == ErrorCode.ILLEGAL_TRANSITION
        with pytest.raises(APIError) as repost_err:
            post_approved_voucher(
                session, voucher_id=posted.id, approval=pending_app, allow_closed_period=False
            )
        assert repost_err.value.code == ErrorCode.ILLEGAL_TRANSITION

        # 红字冲销草稿: 借贷对调, 金额相等
        rev_draft = create_reversal_voucher_draft(
            session,
            voucher_id=posted.id,
            target_period="2026-11",
            origin="human",
            created_by="finance",
            on_behalf_of=None,
            reason="录入错误",
            allow_closed_period=False,
        )
        assert rev_draft.reverses_voucher_id == posted.id
        assert rev_draft.state == "draft"
        rev_lines = list(
            session.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == rev_draft.id)
                .order_by(VoucherLine.line_no)
            )
        )
        assert len(rev_lines) == 2
        assert rev_lines[0].account_key == "inventory"
        assert rev_lines[0].debit == Decimal("0")
        assert rev_lines[0].credit == Decimal("88.5000")
        assert rev_lines[1].account_key == "grni"
        assert rev_lines[1].debit == Decimal("88.5000")
        assert rev_lines[1].credit == Decimal("0")

        # 红字过账同步把原凭证置为 reversed/docstatus=2
        rev_app = _seed_approval(session, target_id=str(rev_draft.id), state="initiator_confirmed")
        posted_rev = post_approved_voucher(
            session, voucher_id=rev_draft.id, approval=rev_app, allow_closed_period=False
        )
        assert posted_rev.state == "posted"
        assert posted.state == "reversed"
        assert posted.docstatus == 2
        assert posted.reversed_by_voucher_id == posted_rev.id

        # 已冲销凭证不可再次冲销
        with pytest.raises(APIError) as double_rev:
            create_reversal_voucher_draft(
                session,
                voucher_id=posted.id,
                target_period="2026-11",
                origin="human",
                created_by="finance",
                on_behalf_of=None,
                reason="再次冲销",
                allow_closed_period=False,
            )
        assert double_rev.value.code == ErrorCode.ILLEGAL_TRANSITION
