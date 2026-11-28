"""P3-01-statements-fx 总账、试算平衡、三大报表与汇兑重估 5 接口完整测试."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.gl_statements_fx import (
    get_accounting_fx_revaluations,
    get_accounting_gl,
    get_accounting_statements_by_kind,
    get_accounting_trial_balance,
    post_accounting_fx_revaluations_by_id_draft,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    FxRateDaily,
    FxRevaluation,
    IamPermissionOverride,
    ProfitSnapshot,
    Store,
    UserRole,
    UserStoreGrant,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.db.session import sqlite_file_url
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    create_reversal_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    store_ids: tuple[UUID, ...] = (),
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Statements-fx-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="p3 statements fx test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for sid in store_ids:
            session.add(
                UserStoreGrant(user_id=user.id, store_id=sid, granted_by=user.id, granted_at=now)
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _seed_store(engine: Any, name: str) -> UUID:
    sid = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=sid,
                platform="amazon",
                marketplace="US",
                name=name,
                currency="USD",
            )
        )
    return sid


def _seed_approval(session: Session, target_id: str) -> Approval:
    approval = Approval(
        target_type="Voucher",
        target_id=target_id,
        state="approved",
        requested_by="finance",
        requested_at=datetime.now(UTC),
        actor_type="human",
    )
    session.add(approval)
    session.flush()
    return approval


def _seed_voucher(
    engine: Any,
    *,
    store_id: UUID | None,
    period: str,
    source_type: str,
    source_id: str,
    lines: tuple[VoucherLineDraft, ...],
    post: bool,
    state_override: str = "draft",
) -> UUID:
    with Session(engine) as session, session.begin():
        voucher = create_balanced_voucher_draft(
            session,
            store_id=store_id,
            period=period,
            source_type=source_type,
            source_id=source_id,
            currency="CNY",
            origin="human",
            created_by="finance",
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        if post:
            approval = _seed_approval(session, str(voucher.id))
            post_approved_voucher(
                session,
                voucher_id=voucher.id,
                approval=approval,
                allow_closed_period=False,
            )
        elif state_override != "draft":
            voucher.state = state_override
        return voucher.id


def _seed_fx_rate_daily(
    engine: Any,
    *,
    rate_date: date,
    from_ccy: str,
    to_ccy: str,
    rate_num: int,
    rate_den: int,
    status: str = "approved",
) -> UUID:
    now = datetime.now(UTC)
    rid = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            FxRateDaily(
                id=rid,
                rate_date=rate_date,
                from_ccy=from_ccy,
                to_ccy=to_ccy,
                rate_num=rate_num,
                rate_den=rate_den,
                source="中国货币网中间价",
                status=status,
                requested_by=None,
                approved_by=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return rid


def _seed_fx_revaluation(
    engine: Any,
    *,
    period: str,
    currency: str,
    details_json: dict[str, Any],
    base_cny: Decimal = Decimal("0.0000"),
    revalued_cny: Decimal = Decimal("0.0000"),
    diff_cny: Decimal = Decimal("0.0000"),
    rate_text: str = "0.0000",
    reversal_policy: str = "no_reversal",
    status: str = "draft",
) -> UUID:
    now = datetime.now(UTC)
    reval_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            FxRevaluation(
                id=reval_id,
                period=period,
                currency=currency,
                base_currency="CNY",
                base_cny=base_cny,
                revalued_cny=revalued_cny,
                diff_cny=diff_cny,
                rate_text=rate_text,
                reversal_policy=reversal_policy,
                status=status,
                voucher_id=None,
                reversal_voucher_id=None,
                details_json=details_json,
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
    return reval_id


def test_p3_statements_fx_contract_metadata_matches_openapi() -> None:
    """5 个接口的 api_endpoint 元数据必须与 OpenAPI 草案完全一致."""
    draft_path = Path("docs/design/08/openapi-draft.yaml")
    spec = yaml.safe_load(draft_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected = [
        (get_accounting_gl, "get", "/api/v1/accounting/gl"),
        (get_accounting_trial_balance, "get", "/api/v1/accounting/trial-balance"),
        (get_accounting_statements_by_kind, "get", "/api/v1/accounting/statements/{kind}"),
        (get_accounting_fx_revaluations, "get", "/api/v1/accounting/fx-revaluations"),
        (
            post_accounting_fx_revaluations_by_id_draft,
            "post",
            "/api/v1/accounting/fx-revaluations/{id}/draft",
        ),
    ]
    for fn, method, path in expected:
        meta = ENDPOINT_METADATA[fn].as_openapi()
        draft_meta = paths[path][method]["x-crosserp"]
        for key in ("entity", "action", "permission", "riskTier"):
            assert meta[key] == draft_meta[key], f"{method} {path} {key} mismatch"


def test_gl_trial_balance_and_three_statements_posted_only_and_bridge(tmp_path: Path) -> None:
    """验证草稿/待审/驳回凭证不入 GL 与报表, 已过账/红字与利润桥准确计算, 及脱敏/范围."""
    app = create_app(sqlite_file_url(tmp_path / "gl-statements.db"))
    engine = app.state.database_engine
    accounts = resolve_posting_accounts()

    store_a = _seed_store(engine, "Store-A")
    store_b = _seed_store(engine, "Store-B")

    finance = _make_user(engine, "fin_gl", roles=("accountant",))
    viewer = _make_user(engine, "viewer_gl", roles=("viewer",))
    store_op_a = _make_user(
        engine,
        "op_store_a",
        roles=("store_operator",),
        permissions=("report:read", "sku.cost:read"),
        store_ids=(store_a,),
    )
    store_op_empty = _make_user(
        engine,
        "op_empty",
        roles=("store_operator",),
        permissions=("report:read",),
    )
    no_perm = _make_user(engine, "no_perm_gl", roles=("employee",))

    # 1. 构造 Store-A 2026-09 期初已过账凭证 (用于期初余额验证)
    v_sep = _seed_voucher(
        engine,
        store_id=store_a,
        period="2026-09",
        source_type="opening",
        source_id="op-sep-1",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "bank_deposit",
                accounts["bank_deposit"].code,
                accounts["bank_deposit"].name,
                Decimal("500.0000"),
                Decimal("0"),
                "9月银行期初",
                "op-1",
            ),
            VoucherLineDraft(
                2,
                "opening_equity",
                accounts["opening_equity"].code,
                accounts["opening_equity"].name,
                Decimal("0"),
                Decimal("500.0000"),
                "9月期初权益",
                "op-1",
            ),
        ),
    )

    # 2. 构造 Store-A 2026-10 已过账销售、COGS、收款(含手续费与已实现汇兑)凭证
    v_rev = _seed_voucher(
        engine,
        store_id=store_a,
        period="2026-10",
        source_type="settlement",
        source_id="stl-oct-1",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "platform_receivable",
                accounts["platform_receivable"].code,
                accounts["platform_receivable"].name,
                Decimal("1000.0000"),
                Decimal("0"),
                "10月应收收入",
                "stl-oct-1",
            ),
            VoucherLineDraft(
                2,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("0"),
                Decimal("1000.0000"),
                "10月主营业务收入",
                "stl-oct-1",
            ),
            VoucherLineDraft(
                3,
                "platform_fee",
                accounts["platform_fee"].code,
                accounts["platform_fee"].name,
                Decimal("150.0000"),
                Decimal("0"),
                "10月平台佣金",
                "stl-oct-1",
            ),
            VoucherLineDraft(
                4,
                "platform_receivable",
                accounts["platform_receivable"].code,
                accounts["platform_receivable"].name,
                Decimal("0"),
                Decimal("150.0000"),
                "扣平台佣金",
                "stl-oct-1",
            ),
        ),
    )
    _seed_voucher(
        engine,
        store_id=store_a,
        period="2026-10",
        source_type="cogs",
        source_id="cogs-oct-1",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "cogs",
                accounts["cogs"].code,
                accounts["cogs"].name,
                Decimal("400.0000"),
                Decimal("0"),
                "10月结转成本",
                "cogs-oct-1",
            ),
            VoucherLineDraft(
                2,
                "inventory",
                accounts["inventory"].code,
                accounts["inventory"].name,
                Decimal("0"),
                Decimal("400.0000"),
                "10月发出库存",
                "cogs-oct-1",
            ),
        ),
    )
    _seed_voucher(
        engine,
        store_id=store_a,
        period="2026-10",
        source_type="clearing",
        source_id="clr-oct-1",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "bank_deposit",
                accounts["bank_deposit"].code,
                accounts["bank_deposit"].name,
                Decimal("800.0000"),
                Decimal("0"),
                "回款入银行",
                "clr-oct-1",
            ),
            VoucherLineDraft(
                2,
                "bank_charge",
                accounts["bank_charge"].code,
                accounts["bank_charge"].name,
                Decimal("10.0000"),
                Decimal("0"),
                "银行手续费",
                "clr-oct-1",
            ),
            VoucherLineDraft(
                3,
                "fx_diff",
                accounts["fx_diff"].code,
                accounts["fx_diff"].name,
                Decimal("0"),
                Decimal("20.0000"),
                "已实现汇兑收益",
                "clr-oct-1",
            ),
            VoucherLineDraft(
                4,
                "platform_receivable",
                accounts["platform_receivable"].code,
                accounts["platform_receivable"].name,
                Decimal("0"),
                Decimal("790.0000"),
                "核销平台应收",
                "clr-oct-1",
            ),
        ),
    )

    # 3. 构造 Store-A 一张会被红字冲销的已过账凭证 + 红字凭证
    v_to_reverse = _seed_voucher(
        engine,
        store_id=store_a,
        period="2026-10",
        source_type="manual",
        source_id="man-rev-target",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "ad_cost",
                accounts["ad_cost"].code,
                accounts["ad_cost"].name,
                Decimal("50.0000"),
                Decimal("0"),
                "误记广告费",
                "man-rev-target",
            ),
            VoucherLineDraft(
                2,
                "ap",
                accounts["ap"].code,
                accounts["ap"].name,
                Decimal("0"),
                Decimal("50.0000"),
                "误记应付",
                "man-rev-target",
            ),
        ),
    )
    with Session(engine) as session, session.begin():
        rev_draft = create_reversal_voucher_draft(
            session,
            voucher_id=v_to_reverse,
            target_period="2026-10",
            origin="human",
            created_by="finance",
            on_behalf_of=None,
            reason="测试红字冲销",
            allow_closed_period=False,
        )
        rev_app = _seed_approval(session, str(rev_draft.id))
        post_approved_voucher(
            session,
            voucher_id=rev_draft.id,
            approval=rev_app,
            allow_closed_period=False,
        )

    # 4. 构造 Store-A 草稿、待审、驳回凭证 (绝不能进入 GL/试算平衡/三大报表)
    for bad_state in ("draft", "pending", "rejected"):
        _seed_voucher(
            engine,
            store_id=store_a,
            period="2026-10",
            source_type="manual",
            source_id=f"excluded-{bad_state}",
            post=False,
            state_override=bad_state,
            lines=(
                VoucherLineDraft(
                    1,
                    "sales_revenue",
                    accounts["sales_revenue"].code,
                    accounts["sales_revenue"].name,
                    Decimal("0"),
                    Decimal("99999.0000"),
                    f"未过账-{bad_state}",
                    bad_state,
                ),
                VoucherLineDraft(
                    2,
                    "platform_receivable",
                    accounts["platform_receivable"].code,
                    accounts["platform_receivable"].name,
                    Decimal("99999.0000"),
                    Decimal("0"),
                    f"未过账-{bad_state}",
                    bad_state,
                ),
            ),
        )

    # 5. 构造 Store-B 已过账凭证 (用于 store_scope 隔离测试)
    _seed_voucher(
        engine,
        store_id=store_b,
        period="2026-10",
        source_type="settlement",
        source_id="stl-b-1",
        post=True,
        lines=(
            VoucherLineDraft(
                1,
                "platform_receivable",
                accounts["platform_receivable"].code,
                accounts["platform_receivable"].name,
                Decimal("300.0000"),
                Decimal("0"),
                "StoreB应收",
                "stl-b-1",
            ),
            VoucherLineDraft(
                2,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("0"),
                Decimal("300.0000"),
                "StoreB收入",
                "stl-b-1",
            ),
        ),
    )

    # 6. 写入管理利润快照 ProfitSnapshot (Store-A 2026-10, 420.0000 元)
    with Session(engine) as session, session.begin():
        session.add(
            ProfitSnapshot(
                id=uuid4(),
                period="2026-10",
                internal_sku="SKU-BRIDGE-1",
                store_id=store_a,
                revenue=Decimal("1000.0000"),
                fees=Decimal("150.0000"),
                refunds=Decimal("0"),
                cogs=Decimal("430.0000"),
                freight=Decimal("0"),
                ads=Decimal("0"),
                profit=Decimal("420.0000"),
                currency="USD",
                calc_version="v1",
                inputs_hash="hash-bridge-1",
                qty_sold=10,
                qty_refunded=0,
                qty_net=10,
                promotion=Decimal("0"),
                fx_rate=Decimal("1.0000"),
                profit_cny=Decimal("420.0000"),
                ads_included=False,
                status="ok",
                recon_run_id=None,
            )
        )

    with TestClient(app) as client:
        # 未登录 -> 401
        assert client.get("/api/v1/accounting/gl").status_code == 401
        assert client.get("/api/v1/accounting/trial-balance").status_code == 401
        assert client.get("/api/v1/accounting/statements/income").status_code == 401

        # 无权限 -> 404
        app.dependency_overrides[get_principal] = lambda: no_perm
        assert client.get("/api/v1/accounting/gl").status_code == 404
        assert client.get("/api/v1/accounting/trial-balance").status_code == 404
        assert client.get("/api/v1/accounting/statements/income").status_code == 404

        # 空店铺范围 -> 返回空集
        app.dependency_overrides[get_principal] = lambda: store_op_empty
        empty_gl = client.get("/api/v1/accounting/gl?period=2026-10")
        assert empty_gl.status_code == 200
        assert empty_gl.json()["total"] == 0
        assert empty_gl.json()["items"] == []

        # Store-A 运营仅看 Store-A 数据 (排除 Store-B 和未过账凭证)
        app.dependency_overrides[get_principal] = lambda: store_op_a
        gl_a = client.get("/api/v1/accounting/gl?period=2026-10&pageSize=100")
        assert gl_a.status_code == 200
        gl_items_a = gl_a.json()["items"]
        assert all(item["storeId"] == str(store_a) for item in gl_items_a)
        assert all(item["voucherState"] == "posted" for item in gl_items_a)
        assert not any("99999" in str(item["summary"]) for item in gl_items_a)

        # 按 voucherId 过滤与 uuid_text_match q 搜索 (含不带连字符 UUID)
        app.dependency_overrides[get_principal] = lambda: finance
        gl_v = client.get(f"/api/v1/accounting/gl?voucherId={v_rev}")
        assert gl_v.status_code == 200
        assert gl_v.json()["total"] == 4
        compact_uuid = str(v_sep).replace("-", "")
        gl_q = client.get(f"/api/v1/accounting/gl?q={compact_uuid}")
        assert gl_q.status_code == 200
        assert gl_q.json()["total"] == 2

        # 按 accountKey 查询并校验逐笔 runningBalance
        gl_bank = client.get("/api/v1/accounting/gl?accountKey=bank_deposit")
        assert gl_bank.status_code == 200
        bank_items = gl_bank.json()["items"]
        assert len(bank_items) == 2
        assert bank_items[0]["runningBalance"]["amountMinor"] == 500_0000
        assert bank_items[1]["runningBalance"]["amountMinor"] == 1300_0000

        # viewer 无 sku.cost:read 权限 -> 脱敏裁剪敏感金额字段
        app.dependency_overrides[get_principal] = lambda: viewer
        gl_viewer = client.get("/api/v1/accounting/gl?period=2026-10")
        assert gl_viewer.status_code == 200
        assert gl_viewer.json()["total"] > 0
        assert "debit" not in gl_viewer.json()["items"][0]
        assert "runningBalance" not in gl_viewer.json()["items"][0]

        tb_viewer = client.get("/api/v1/accounting/trial-balance?period=2026-10")
        assert tb_viewer.status_code == 200
        assert tb_viewer.json()["balanced"] is True
        assert "totalDebit" not in tb_viewer.json()
        assert "closing" not in tb_viewer.json()["items"][0]

        # 财务视角试算平衡 (Store-A 范围内验证期初、本期、期末与总借贷平衡)
        app.dependency_overrides[get_principal] = lambda: store_op_a
        tb_a = client.get("/api/v1/accounting/trial-balance?period=2026-10&pageSize=100")
        assert tb_a.status_code == 200, tb_a.text
        tb_body = tb_a.json()
        assert tb_body["balanced"] is True
        assert tb_body["totalDebit"]["amountMinor"] == tb_body["totalCredit"]["amountMinor"]
        # 2026-10 发生额: 1150(v_rev) + 400(cogs) + 810(clearing) + 50(rev_draft) = 2410 元
        assert tb_body["totalDebit"]["amountMinor"] == 2410_0000
        by_key = {row["accountKey"]: row for row in tb_body["items"]}
        assert by_key["bank_deposit"]["opening"]["amountMinor"] == 500_0000
        assert by_key["bank_deposit"]["debit"]["amountMinor"] == 800_0000
        assert by_key["bank_deposit"]["closing"]["amountMinor"] == 1300_0000
        assert by_key["sales_revenue"]["credit"]["amountMinor"] == 1000_0000
        # 原误记凭证已被冲销置为 reversed, 仅保留红字凭证借方 -50 (贷方在 2026-10 净发生 0?
        # 注意: post_approved_voucher 将原凭证 state 改为 reversed, 故 posted 仅含红字凭证)
        assert by_key["ad_cost"]["credit"]["amountMinor"] == 50_0000

        # 非法 statement kind -> 404
        assert client.get("/api/v1/accounting/statements/unknown").status_code == 404

        # income 报表 + profitBridge 差异桥闭合校验
        inc_resp = client.get("/api/v1/accounting/statements/income?period=2026-10")
        assert inc_resp.status_code == 200, inc_resp.text
        inc_data = inc_resp.json()
        assert inc_data["kind"] == "income"
        summary = inc_data["summary"]
        assert summary["revenue"]["amountMinor"] == 1000_0000
        assert summary["cogs"]["amountMinor"] == 400_0000
        assert summary["operatingExpense"]["amountMinor"] == 100_0000
        assert summary["operatingProfit"]["amountMinor"] == 500_0000
        assert summary["fxRealized"]["amountMinor"] == 20_0000
        assert summary["bankCharge"]["amountMinor"] == 10_0000
        assert summary["netProfit"]["amountMinor"] == 510_0000
        assert summary["managementProfit"]["amountMinor"] == 420_0000

        bridge_by_code = {
            node["code"]: node["amount"]["amountMinor"] for node in inc_data["profitBridge"]
        }
        assert bridge_by_code["management_profit"] == 420_0000
        assert bridge_by_code["cost_and_method_diff"] == 80_0000
        assert bridge_by_code["financial_operating_profit"] == 500_0000
        assert (
            bridge_by_code["management_profit"]
            + bridge_by_code["cost_and_method_diff"]
            + bridge_by_code["fx_realized_diff"]
            + bridge_by_code["fx_unrealized_diff"]
            + bridge_by_code["bank_charge_diff"]
            + bridge_by_code["other_gain_loss"]
            == bridge_by_code["financial_profit"]
        )

        # balance 资产负债表: 总资产 == 总负债 + 总权益
        bal_resp = client.get("/api/v1/accounting/statements/balance?period=2026-10")
        assert bal_resp.status_code == 200, bal_resp.text
        bal_summary = bal_resp.json()["summary"]
        assert bal_summary["balanced"] is True
        assert (
            bal_summary["totalAssets"]["amountMinor"]
            == bal_summary["totalLiabilities"]["amountMinor"]
            + bal_summary["totalEquity"]["amountMinor"]
        )

        # cashflow 现金流量表
        cf_resp = client.get("/api/v1/accounting/statements/cashflow?period=2026-10")
        assert cf_resp.status_code == 200, cf_resp.text
        cf_summary = cf_resp.json()["summary"]
        assert cf_summary["cashInflow"]["amountMinor"] == 800_0000
        assert cf_summary["cashOutflow"]["amountMinor"] == 0
        assert cf_summary["netCashflow"]["amountMinor"] == 800_0000

    engine.dispose()


def test_fx_revaluations_list_draft_approval_ai_idempotency_and_exclusions(tmp_path: Path) -> None:
    """验证汇兑重估列表、缺汇率拒绝、排除存货、默认 no_reversal、审批、AI、幂等与乐观锁."""
    app = create_app(sqlite_file_url(tmp_path / "fx-reval.db"))
    engine = app.state.database_engine

    initiator = _make_user(
        engine,
        "fx_initiator",
        roles=("accountant",),
        permissions=("exchange_rate_revaluation:read", "exchange_rate_revaluation:create"),
    )
    approver = _make_user(
        engine,
        "fx_approver",
        roles=("finance",),
        permissions=("approval:read", "approval:write"),
    )
    other_user = _make_user(
        engine,
        "fx_other",
        roles=("accountant",),
        permissions=("exchange_rate_revaluation:read", "exchange_rate_revaluation:create"),
    )
    no_perm = _make_user(engine, "fx_no_perm", roles=("employee",))

    agent_initiator = Principal(
        user_id=uuid4(),
        roles=frozenset({"accountant"}),
        actor_type=ActorType.AGENT,
        agent_id="fx-agent-1",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-fx-1",
        run_id="run-fx-1",
        is_subagent=False,
        channel="agent",
    )

    # 1. 种子待重估单:
    # - reval_missing_rate: 缺少 2026-09 EUR 汇率 (仅有一条 pending 汇率)
    # - reval_inventory_only: 仅含存货科目 inventory / inventory_in_transit -> 拒绝
    # - reval_mixed: platform_receivable (+100) + ap (+50) + inventory(排除)
    # - reval_closed: 所属期间已结账 -> 拒绝 409 PERIOD_CLOSED
    _seed_fx_rate_daily(
        engine,
        rate_date=date(2026, 9, 30),
        from_ccy="EUR",
        to_ccy="CNY",
        rate_num=78000,
        rate_den=10000,
        status="pending",
    )
    _seed_fx_rate_daily(
        engine,
        rate_date=date(2026, 10, 31),
        from_ccy="USD",
        to_ccy="CNY",
        rate_num=72000,
        rate_den=10000,
        status="approved",
    )

    reval_missing_rate = _seed_fx_revaluation(
        engine,
        period="2026-09",
        currency="EUR",
        details_json={
            "items": [
                {
                    "accountKey": "platform_receivable",
                    "balanceFc": "100.0000",
                    "baseCny": "770.0000",
                }
            ]
        },
    )
    reval_inventory_only = _seed_fx_revaluation(
        engine,
        period="2026-10",
        currency="USD",
        details_json={
            "items": [
                {"accountKey": "inventory", "balanceFc": "100.0000", "baseCny": "710.0000"},
                {
                    "accountKey": "inventory_in_transit",
                    "balanceFc": "50.0000",
                    "baseCny": "355.0000",
                },
            ]
        },
    )
    reval_mixed = _seed_fx_revaluation(
        engine,
        period="2026-10",
        currency="USD",
        details_json={
            "items": [
                {
                    "accountKey": "platform_receivable",
                    "balanceFc": "1000.0000",
                    "baseCny": "7100.0000",
                },
                {"accountKey": "ap", "balanceFc": "500.0000", "baseCny": "3650.0000"},
                {"accountKey": "inventory", "balanceFc": "999.0000", "baseCny": "7000.0000"},
            ]
        },
    )
    reval_closed = _seed_fx_revaluation(
        engine,
        period="2026-08",
        currency="USD",
        details_json={
            "items": [
                {"accountKey": "bank_deposit", "balanceFc": "100.0000", "baseCny": "710.0000"}
            ]
        },
    )
    _seed_fx_rate_daily(
        engine,
        rate_date=date(2026, 8, 31),
        from_ccy="USD",
        to_ccy="CNY",
        rate_num=72000,
        rate_den=10000,
        status="approved",
    )
    with Session(engine) as session, session.begin():
        session.add(
            AccountingPeriod(
                id=uuid4(),
                period="2026-08",
                status="closed",
                checklist_json=[],
                version=1,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                provenance_json={},
            )
        )

    with TestClient(app) as client:
        # 未登录 401
        assert client.get("/api/v1/accounting/fx-revaluations").status_code == 401
        assert (
            client.post(
                f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft", json={}
            ).status_code
            == 401
        )

        # 无权 404
        app.dependency_overrides[get_principal] = lambda: no_perm
        assert client.get("/api/v1/accounting/fx-revaluations").status_code == 404
        assert (
            client.post(
                f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
                headers={"Idempotency-Key": "fx-no-perm"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 不存在 404 & 非法请求体 extra="forbid" 422
        app.dependency_overrides[get_principal] = lambda: initiator
        assert (
            client.post(
                f"/api/v1/accounting/fx-revaluations/{uuid4()}/draft",
                headers={"Idempotency-Key": "fx-404"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
                headers={"Idempotency-Key": "fx-extra"},
                json={"expectedVersion": 1, "unknownField": "x"},
            ).status_code
            == 422
        )

        # 列表查询 + uuid_text_match 搜索
        compact_id = str(reval_mixed).replace("-", "")
        listed = client.get(f"/api/v1/accounting/fx-revaluations?q={compact_id}")
        assert listed.status_code == 200
        assert listed.json()["total"] == 1
        assert listed.json()["items"][0]["id"] == str(reval_mixed)

        # 缺已审批期末汇率 -> 422 FX_RATE_REQUIRED
        r_no_rate = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_missing_rate}/draft",
            headers={"Idempotency-Key": "fx-no-rate"},
            json={"expectedVersion": 1},
        )
        assert r_no_rate.status_code == 422
        assert r_no_rate.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        # 仅含存货 -> 422 拒绝
        r_inv_only = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_inventory_only}/draft",
            headers={"Idempotency-Key": "fx-inv-only"},
            json={"expectedVersion": 1},
        )
        assert r_inv_only.status_code == 422

        # 乐观锁版本冲突 -> 409 CONFLICT_VERSION
        r_bad_ver = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-bad-ver"},
            json={"expectedVersion": 9},
        )
        assert r_bad_ver.status_code == 409
        assert r_bad_ver.json()["code"] == "CONFLICT_VERSION"

        # 已结账期间 -> 409 PERIOD_CLOSED
        r_closed = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_closed}/draft",
            headers={"Idempotency-Key": "fx-closed"},
            json={"expectedVersion": 1},
        )
        assert r_closed.status_code == 409
        assert r_closed.json()["code"] == "PERIOD_CLOSED"

        # AI 关闭模式拦截 AI 写动作 -> 409 AI_MODE_OFF
        orig_init = ActionDispatcher.__init__

        def _ai_off_init(self: Any, *args: Any, **kwargs: Any) -> None:
            kwargs["ai_enabled"] = False
            kwargs["ai_mode"] = "off"
            orig_init(self, *args, **kwargs)

        ActionDispatcher.__init__ = _ai_off_init  # type: ignore[method-assign]
        try:
            app.dependency_overrides[get_principal] = lambda: agent_initiator
            r_ai_off = client.post(
                f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
                headers={"Idempotency-Key": "fx-ai-off"},
                json={"expectedVersion": 1},
            )
            assert r_ai_off.status_code == 409
            assert r_ai_off.json()["code"] == "AI_MODE_OFF"
        finally:
            ActionDispatcher.__init__ = orig_init  # type: ignore[method-assign]

        # 2. 配置审批规则后测试高风险审批流:
        # AI 提交 -> pending (不写 Voucher), 驳回不变, 再提交审批通过 -> vouchered
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="fxrevaluation",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        app.dependency_overrides[get_principal] = lambda: agent_initiator
        r_ai_submit = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-ai-sub-1", "X-Request-ID": "req-fx-ai-1"},
            json={"expectedVersion": 1, "reason": "AI 期末汇兑重估起草"},
        )
        assert r_ai_submit.status_code == 200, r_ai_submit.text
        ai_body = r_ai_submit.json()
        assert ai_body["state"] == "pending"
        assert ai_body["applied"] is False
        assert ai_body["id"] == str(reval_mixed)
        approval_id_1 = ai_body["approvalId"]

        # 幂等测试: 同人同键同体回放
        r_ai_replay = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-ai-sub-1"},
            json={"expectedVersion": 1, "reason": "AI 期末汇兑重估起草"},
        )
        assert r_ai_replay.status_code == 200
        assert r_ai_replay.json()["approvalId"] == approval_id_1

        # 同键不同体 -> 409 IDEMPOTENCY_CONFLICT
        r_ai_mismatch = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-ai-sub-1"},
            json={"expectedVersion": 1, "reason": "篡改原因"},
        )
        assert r_ai_mismatch.status_code == 409
        assert r_ai_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 审批前保持 draft, voucher_id 为 None
        with Session(engine) as fresh:
            row = fresh.get(FxRevaluation, reval_mixed)
            assert row is not None and row.status == "draft" and row.voucher_id is None

        # 审批驳回 -> 仍保持 draft
        app.dependency_overrides[get_principal] = lambda: approver
        r_reject = client.post(
            f"/api/v1/approvals/{approval_id_1}/decide",
            json={"decision": "reject", "comment": "退回核实"},
        )
        assert r_reject.status_code == 200
        with Session(engine) as fresh:
            row = fresh.get(FxRevaluation, reval_mixed)
            assert row is not None and row.status == "draft" and row.voucher_id is None

        # 他人使用同一 Idempotency-Key 独立执行, 看不到他人首次结果 (不返 404)
        app.dependency_overrides[get_principal] = lambda: other_user
        r_other = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-ai-sub-1", "X-Request-ID": "req-fx-other-1"},
            json={"expectedVersion": 1, "reason": "其他会计重新起草"},
        )
        assert r_other.status_code == 200, r_other.text
        approval_id_2 = r_other.json()["approvalId"]
        assert approval_id_2 != approval_id_1

        # 审批通过 -> register_effect("FxRevaluation.draft") 执行, 生成平衡凭证草稿并更新 vouchered
        app.dependency_overrides[get_principal] = lambda: approver
        r_approve = client.post(
            f"/api/v1/approvals/{approval_id_2}/decide",
            json={"decision": "approve", "comment": "核实无误"},
        )
        assert r_approve.status_code == 200, r_approve.text
        assert r_approve.json()["status"] == "approved"

        # 已 vouchered 不允许重复起草 -> 409 ILLEGAL_TRANSITION
        app.dependency_overrides[get_principal] = lambda: initiator
        r_again = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-after-vouchered"},
            json={"expectedVersion": 2},
        )
        assert r_again.status_code == 409
        assert r_again.json()["code"] == "ILLEGAL_TRANSITION"

        # 权限收回后回放返 404
        with Session(engine) as session, session.begin():
            for override in session.scalars(
                select(IamPermissionOverride).where(
                    IamPermissionOverride.user_id == initiator.user_id
                )
            ):
                session.delete(override)
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        r_revoked = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_mixed}/draft",
            headers={"Idempotency-Key": "fx-ai-sub-1"},
            json={"expectedVersion": 1, "reason": "AI 期末汇兑重估起草"},
        )
        assert r_revoked.status_code == 404

    # 3. 全新 Session 核验落库、分录方向、默认 no_reversal、排除存货、审计与事件
    with Session(engine) as fresh:
        row = fresh.get(FxRevaluation, reval_mixed)
        assert row is not None
        assert row.status == "vouchered"
        assert row.version == 2
        assert row.reversal_policy == "no_reversal"
        assert row.reversal_voucher_id is None
        assert row.voucher_id is not None
        assert row.base_cny == Decimal("10750.0000")
        assert row.revalued_cny == Decimal("10800.0000")
        # platform_receivable: 7200 - 7100 = +100; ap: 3650 - 3600 = +50 -> 总未实现汇兑收益 +150
        assert row.diff_cny == Decimal("150.0000")
        assert row.details_json["excludedAccounts"] == ["inventory"]
        assert row.details_json["nextBaseCny"] == "10800.0000"

        voucher = fresh.get(Voucher, row.voucher_id)
        assert voucher is not None
        assert voucher.state == "draft"
        assert voucher.source_type == "fx_revaluation"
        assert voucher.source_id == str(reval_mixed)
        assert voucher.total_debit == Decimal("150.0000")
        assert voucher.total_credit == Decimal("150.0000")

        # 确认只生成了一张草稿凭证, 没有自动生成冲回凭证
        reval_vouchers = list(
            fresh.scalars(
                select(Voucher).where(
                    Voucher.source_type == "fx_revaluation",
                    Voucher.source_id == str(reval_mixed),
                )
            )
        )
        assert len(reval_vouchers) == 1

        # 审计与版本事件校验
        ai_audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.target_type == "FxRevaluation",
                    AuditLog.request_id == "req-fx-ai-1",
                )
            )
        )
        assert len(ai_audits) >= 1
        assert ai_audits[0].actor_type == "agent"
        assert ai_audits[0].on_behalf_of == str(initiator.user_id)

        max_ev = fresh.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == "FxRevaluation",
                EntityVersion.entity_id == str(reval_mixed),
            )
        )
        assert max_ev == 2

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(
                    EntityEvent.entity_type == "FxRevaluation",
                    EntityEvent.entity_id == str(reval_mixed),
                )
            )
        )
        assert "fx_revaluation.draft.done" in events
        assert "approval.decided" in events

    engine.dispose()


def test_fx_revaluation_loss_auto_effective_and_initiator_confirm(tmp_path: Path) -> None:
    """无审批人时真人直接生效与 AI awaiting_initiator 确认生效, 并验证损失分录借贷方向."""
    app = create_app(sqlite_file_url(tmp_path / "fx-loss-auto.db"))
    engine = app.state.database_engine

    human = _make_user(
        engine,
        "fx_human_auto",
        roles=("accountant",),
        permissions=(
            "exchange_rate_revaluation:read",
            "exchange_rate_revaluation:create",
            "approval:create",
        ),
    )
    agent = Principal(
        user_id=uuid4(),
        roles=frozenset({"accountant"}),
        actor_type=ActorType.AGENT,
        agent_id="fx-agent-2",
        on_behalf_of=human.user_id,
        delegation_id="dlg-fx-2",
        run_id="run-fx-2",
        is_subagent=False,
        channel="agent",
    )

    _seed_fx_rate_daily(
        engine,
        rate_date=date(2026, 11, 30),
        from_ccy="USD",
        to_ccy="CNY",
        rate_num=70000,
        rate_den=10000,
        status="approved",
    )
    # 资产损失: 1000 USD 原账面 7200 -> 重估 7000, 损失 200
    reval_human_loss = _seed_fx_revaluation(
        engine,
        period="2026-11",
        currency="USD",
        details_json={
            "items": [
                {"accountKey": "bank_deposit", "balanceFc": "1000.0000", "baseCny": "7200.0000"}
            ]
        },
    )
    # 预留款收益: 200 USD 原账面 1380 -> 重估 1400, 收益 20
    reval_agent_gain = _seed_fx_revaluation(
        engine,
        period="2026-11",
        currency="USD",
        details_json={
            "items": [
                {"accountKey": "platform_reserve", "balanceFc": "200.0000", "baseCny": "1380.0000"}
            ]
        },
    )

    with TestClient(app) as client:
        # 1. 真人无审批配置 -> auto_effective 直接生成凭证草稿
        app.dependency_overrides[get_principal] = lambda: human
        r_human = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_human_loss}/draft",
            headers={"Idempotency-Key": "fx-hum-auto-1"},
            json={"expectedVersion": 1},
        )
        assert r_human.status_code == 200, r_human.text
        hum_data = r_human.json()
        assert hum_data["status"] == "vouchered"
        assert hum_data["reversalPolicy"] == "no_reversal"
        assert hum_data["diffCny"]["amountMinor"] == -200_0000

        # 2. AI 无审批配置 -> awaiting_initiator, 未确认前不变, 发起人确认后生效
        app.dependency_overrides[get_principal] = lambda: agent
        r_agent = client.post(
            f"/api/v1/accounting/fx-revaluations/{reval_agent_gain}/draft",
            headers={"Idempotency-Key": "fx-ai-init-1"},
            json={"expectedVersion": 1},
        )
        assert r_agent.status_code == 200, r_agent.text
        ai_data = r_agent.json()
        assert ai_data["state"] == "awaiting_initiator"
        assert ai_data["applied"] is False
        approval_id = ai_data["approvalId"]

        with Session(engine) as fresh:
            r2 = fresh.get(FxRevaluation, reval_agent_gain)
            assert r2 is not None and r2.status == "draft" and r2.voucher_id is None

        app.dependency_overrides[get_principal] = lambda: human
        r_confirm = client.post(
            f"/api/v1/approvals/{approval_id}/initiator-confirm",
            json={"comment": "发起人确认生成重估草稿"},
        )
        assert r_confirm.status_code == 200, r_confirm.text

    with Session(engine) as fresh:
        r1 = fresh.get(FxRevaluation, reval_human_loss)
        assert r1 is not None and r1.voucher_id is not None and r1.status == "vouchered"
        lines_1 = list(
            fresh.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == r1.voucher_id)
                .order_by(VoucherLine.line_no)
            )
        )
        assert len(lines_1) == 2
        by_key_1 = {line.account_key: line for line in lines_1}
        assert by_key_1["fx_unrealized"].debit == Decimal("200.0000")
        assert by_key_1["fx_unrealized"].credit == Decimal("0")
        assert by_key_1["bank_deposit"].debit == Decimal("0")
        assert by_key_1["bank_deposit"].credit == Decimal("200.0000")

        r2 = fresh.get(FxRevaluation, reval_agent_gain)
        assert r2 is not None and r2.voucher_id is not None and r2.status == "vouchered"
        lines_2 = list(
            fresh.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == r2.voucher_id)
                .order_by(VoucherLine.line_no)
            )
        )
        by_key_2 = {line.account_key: line for line in lines_2}
        assert by_key_2["platform_reserve"].debit == Decimal("20.0000")
        assert by_key_2["fx_unrealized"].credit == Decimal("20.0000")

    engine.dispose()
