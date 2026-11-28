"""P3-01 期初导入试算启用与期末结账/反结账 8 接口完整集成与安全测试."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.gl_periods_opening import (
    get_accounting_opening,
    get_accounting_period_reopen_requests,
    get_accounting_periods,
    post_accounting_opening_activate,
    post_accounting_opening_imports,
    post_accounting_opening_trial,
    post_accounting_periods_by_period_close,
    post_accounting_periods_by_period_reopen_requests,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    EntityVersion,
    FxRevaluation,
    IamPermissionOverride,
    OpeningBatch,
    PeriodReopenRequest,
    ProfitSnapshot,
    Settlement,
    StockBalance,
    StockMovement,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Gl-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="gl periods opening test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if store_ids is not None:
            for st_id in store_ids:
                session.add(
                    UserStoreGrant(
                        user_id=user.id,
                        store_id=st_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _seed_store_and_warehouse(engine: Any) -> dict[str, UUID]:
    now = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
    store = Store(
        id=uuid4(),
        name="Amazon US",
        platform="amazon",
        marketplace="amazon.com",
        currency="USD",
        legal_entity="CrossERP Demo",
    )
    wh = Warehouse(
        id=uuid4(),
        name="华南总仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([store, wh])
    return {"store_id": store.id, "warehouse_id": wh.id}


def _opening_json_bytes(
    *,
    warehouse_id: UUID,
    store_id: UUID,
    as_of: str = "2026-10-31",
    period: str = "2026-10",
    inventory_minor: int = 8_000_000,
    equity_minor: int = 8_000_000,
    stock_qty: int = 100,
    stock_amount_minor: int = 8_000_000,
) -> bytes:
    payload = {
        "asOf": as_of,
        "period": period,
        "balances": [
            {
                "accountKey": "inventory",
                "side": "debit",
                "amountMinor": inventory_minor,
                "currency": "CNY",
            },
            {
                "accountKey": "opening_equity",
                "side": "credit",
                "amountMinor": equity_minor,
                "currency": "CNY",
            },
        ],
        "stockLines": [
            {
                "warehouseId": str(warehouse_id),
                "internalSku": "SKU-OPEN-01",
                "qty": stock_qty,
                "amountMinor": stock_amount_minor,
                "lotNo": "LOT-OPEN-01",
            }
        ],
        "invoiceLines": [
            {
                "storeId": str(store_id),
                "side": "ar",
                "partnerRef": "AMAZON-US",
                "docNo": "AR-OPEN-001",
                "currency": "USD",
                "amountFc": "100.00",
                "amountCny": "720.00",
                "dueOn": "2026-11-15",
            }
        ],
    }
    return json.dumps(payload).encode("utf-8")


def _post_manual_voucher(
    engine: Any,
    *,
    period: str,
    source_id: str,
    lines: list[VoucherLineDraft],
    state: str = "posted",
) -> UUID:
    with Session(engine, expire_on_commit=False) as session, session.begin():
        draft = create_balanced_voucher_draft(
            session,
            store_id=None,
            period=period,
            source_type="manual_test",
            source_id=source_id,
            currency="CNY",
            origin="human",
            created_by="test-seed",
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json={"test": True},
        )
        if state == "posted":
            ap = Approval(
                id=uuid4(),
                target_type="Voucher",
                target_id=str(draft.id),
                state="auto_effective",
                payload_hash=draft.inputs_hash,
                requested_by="test-seed",
                requested_at=datetime.now(UTC),
                approver="test-seed",
                decided_at=datetime.now(UTC),
                version=1,
                approval_type="voucher",
                risk_tier="high",
                actor_type="human",
                resolution={"mode": "auto_effective"},
                content_hash=draft.inputs_hash,
                approver_ids=[],
                current_step=0,
            )
            session.add(ap)
            session.flush()
            post_approved_voucher(
                session,
                voucher_id=draft.id,
                approval=ap,
                allow_closed_period=False,
            )
        return draft.id


def test_gl_periods_opening_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/accounting/opening",
            "get",
            get_accounting_opening,
            "OpeningBatch",
            "OpeningBatch.list",
            "journal_entry:create",
            "none",
            "none",
        ),
        (
            "/api/v1/accounting/opening/imports",
            "post",
            post_accounting_opening_imports,
            "IngestBatch",
            "IngestBatch.create",
            "journal_entry:create",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/accounting/opening/trial",
            "post",
            post_accounting_opening_trial,
            "OpeningBatch",
            "OpeningBatch.trial",
            "journal_entry:create",
            "low",
            "dispatcher",
        ),
        (
            "/api/v1/accounting/opening/activate",
            "post",
            post_accounting_opening_activate,
            "OpeningBatch",
            "OpeningBatch.activate",
            "journal_entry:submit",
            "critical",
            "dispatcher",
        ),
        (
            "/api/v1/accounting/periods",
            "get",
            get_accounting_periods,
            "AccountingPeriod",
            "AccountingPeriod.list",
            "period_closing_voucher:read",
            "none",
            "none",
        ),
        (
            "/api/v1/accounting/periods/{period}/close",
            "post",
            post_accounting_periods_by_period_close,
            "AccountingPeriod",
            "AccountingPeriod.close",
            "period_closing_voucher:approve",
            "critical",
            "dispatcher",
        ),
        (
            "/api/v1/accounting/period-reopen-requests",
            "get",
            get_accounting_period_reopen_requests,
            "AccountingPeriod",
            "AccountingPeriod.list",
            "period_closing_voucher:cancel",
            "none",
            "none",
        ),
        (
            "/api/v1/accounting/periods/{period}/reopen-requests",
            "post",
            post_accounting_periods_by_period_reopen_requests,
            "AccountingPeriod",
            "AccountingPeriod.reopen_requests",
            "period_closing_voucher:cancel",
            "critical",
            "dispatcher",
        ),
    ]
    for path, method, fn, entity, action, perm, risk, idem in expected:
        assert path in generated and method in generated[path]
        assert path in draft_paths and method in draft_paths[path]
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        assert actual_x["entity"] == draft_x["entity"] == entity
        assert actual_x["action"] == draft_x["action"] == action
        assert actual_x["permission"] == draft_x["permission"] == perm
        assert actual_x["riskTier"] == draft_x["riskTier"] == risk
        meta = ENDPOINT_METADATA[fn]
        assert meta.idempotency == idem


def test_opening_import_trial_activate_and_validation_guards(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_store_and_warehouse(engine)
    finance = _make_user(
        engine,
        "gl-fin-open",
        roles=("finance", "finance_manager"),
        permissions=(("journal_entry:submit", "allow"),),
    )
    operator = _make_user(
        engine,
        "gl-op-denied",
        roles=("store_operator",),
        store_ids=[seeded["store_id"]],
    )
    unimpl = _make_user(
        engine,
        "gl-unimpl",
        roles=("purchaser",),
        permissions=(("journal_entry:create", "allow"),),
    )

    with TestClient(app) as client:
        # 未登录 401
        assert client.get("/api/v1/accounting/opening").status_code == 401

        # 无权限角色 404
        app.dependency_overrides[get_principal] = lambda: operator
        assert client.get("/api/v1/accounting/opening").status_code == 404

        # 未实现维度角色 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: unimpl
        assert client.get("/api/v1/accounting/opening").status_code == 403

        app.dependency_overrides[get_principal] = lambda: finance

        # 空文件 422
        empty_resp = client.post(
            "/api/v1/accounting/opening/imports",
            files={"file": ("empty.json", b"", "application/json")},
        )
        assert empty_resp.status_code == 422

        # 1. 借贷差 1 万分位 (0.0001) -> trial 拒 422 TRIAL_UNBALANCED
        unbalanced_bytes = _opening_json_bytes(
            warehouse_id=seeded["warehouse_id"],
            store_id=seeded["store_id"],
            inventory_minor=8_000_001,
            equity_minor=8_000_000,
            stock_amount_minor=8_000_001,
        )
        imp_unbal = client.post(
            "/api/v1/accounting/opening/imports",
            headers={"Idempotency-Key": "imp-unbal-1"},
            files={"file": ("unbalanced.json", unbalanced_bytes, "application/json")},
        )
        assert imp_unbal.status_code == 201, imp_unbal.text
        unbal_id = imp_unbal.json()["openingId"]

        trial_unbal = client.post(
            "/api/v1/accounting/opening/trial",
            json={"openingId": unbal_id},
        )
        assert trial_unbal.status_code == 422
        assert trial_unbal.json()["code"] == "LEDGER_UNBALANCED"
        assert trial_unbal.json()["details"]["rule"] == "TRIAL_UNBALANCED"

        # 2. 有数量但零金额库存行 -> trial 拒 422 INVENTORY_MISMATCH
        zero_amt_bytes = _opening_json_bytes(
            warehouse_id=seeded["warehouse_id"],
            store_id=seeded["store_id"],
            inventory_minor=8_000_000,
            equity_minor=8_000_000,
            stock_qty=10,
            stock_amount_minor=0,
        )
        imp_zero = client.post(
            "/api/v1/accounting/opening/imports",
            files={"file": ("zero_amt.json", zero_amt_bytes, "application/json")},
        )
        assert imp_zero.status_code == 201
        trial_zero = client.post(
            "/api/v1/accounting/opening/trial",
            json={"openingId": imp_zero.json()["openingId"]},
        )
        assert trial_zero.status_code == 422
        assert trial_zero.json()["details"]["rule"] == "INVENTORY_MISMATCH"

        # 3. 库存期初合计与 inventory 科目差 1 万分位 -> trial 拒 422 INVENTORY_MISMATCH
        inv_mismatch_bytes = _opening_json_bytes(
            warehouse_id=seeded["warehouse_id"],
            store_id=seeded["store_id"],
            inventory_minor=8_000_000,
            equity_minor=8_000_000,
            stock_amount_minor=7_999_999,
        )
        imp_mis = client.post(
            "/api/v1/accounting/opening/imports",
            files={"file": ("inv_mis.json", inv_mismatch_bytes, "application/json")},
        )
        assert imp_mis.status_code == 201
        mis_id = imp_mis.json()["openingId"]

        trial_mis = client.post(
            "/api/v1/accounting/opening/trial",
            json={"openingId": mis_id},
        )
        assert trial_mis.status_code == 422
        assert trial_mis.json()["details"]["rule"] == "INVENTORY_MISMATCH"

        # 未试算平衡禁止 activate -> 409 ILLEGAL_TRANSITION
        act_before_trial = client.post(
            "/api/v1/accounting/opening/activate",
            json={"openingId": mis_id},
        )
        assert act_before_trial.status_code == 409
        assert act_before_trial.json()["code"] == "ILLEGAL_TRANSITION"

        # 4. 合法 CSV 导入 -> trial 通过 -> AI 启用被拒 403 -> 真人启用锁定并双边记账
        csv_content = (
            "rowType,accountKey,side,amount,currency,warehouseId,internalSku,qty,lotNo\n"
            "balance,inventory,debit,500.0000,CNY,,,,\n"
            "balance,platform_receivable,debit,200.0000,CNY,,,,\n"
            "balance,opening_equity,credit,700.0000,CNY,,,,\n"
            f"stock,,,,,{seeded['warehouse_id']},SKU-CSV-01,25,LOT-CSV-01\n"
        ).replace(
            f"stock,,,,,{seeded['warehouse_id']},SKU-CSV-01,25,LOT-CSV-01",
            f"stock,,,500.0000,,{seeded['warehouse_id']},SKU-CSV-01,25,LOT-CSV-01",
        )
        imp_ok = client.post(
            "/api/v1/accounting/opening/imports",
            data={"meta": json.dumps({"asOf": "2026-10-31", "period": "2026-10"})},
            files={"file": ("opening.csv", csv_content.encode("utf-8"), "text/csv")},
        )
        assert imp_ok.status_code == 201, imp_ok.text
        ok_id = imp_ok.json()["openingId"]

        # 列表查询
        list_resp = client.get("/api/v1/accounting/opening?period=2026-10")
        assert list_resp.status_code == 200
        assert any(item["id"] == ok_id for item in list_resp.json()["items"])

        # AI 试算 (low) 允许
        ai_finance = Principal(
            user_id=finance.user_id,
            roles=finance.roles,
            actor_type=ActorType.AGENT,
            agent_id="ai-fin",
            on_behalf_of=finance.user_id,
            channel="mcp",
        )
        app.dependency_overrides[get_principal] = lambda: ai_finance
        trial_ok = client.post(
            "/api/v1/accounting/opening/trial",
            headers={"Idempotency-Key": "trial-ok-1"},
            json={"openingId": ok_id},
        )
        assert trial_ok.status_code == 200, trial_ok.text
        assert trial_ok.json()["status"] == "balanced"
        assert trial_ok.json()["balanced"] is True

        # AI 启用 (critical) 必拒 403 AI_AUTONOMY_CAPPED
        ai_act = client.post(
            "/api/v1/accounting/opening/activate",
            json={"openingId": ok_id},
        )
        assert ai_act.status_code == 403
        assert ai_act.json()["code"] == "AI_AUTONOMY_CAPPED"

        # 真人启用 -> 生成并过账期初凭证 + 写入期初库存结存与流水 + 锁定批次
        app.dependency_overrides[get_principal] = lambda: finance
        act_ok = client.post(
            "/api/v1/accounting/opening/activate",
            headers={"Idempotency-Key": "act-ok-1"},
            json={"openingId": ok_id},
        )
        assert act_ok.status_code == 200, act_ok.text
        assert act_ok.json()["status"] == "activated"
        assert act_ok.json()["applied"] is True
        voucher_id = UUID(act_ok.json()["voucherId"])

        # 幂等重放
        act_replay = client.post(
            "/api/v1/accounting/opening/activate",
            headers={"Idempotency-Key": "act-ok-1"},
            json={"openingId": ok_id},
        )
        assert act_replay.status_code == 200
        assert act_replay.json()["voucherId"] == str(voucher_id)

        # 已启用锁定后不可再次试算或启用
        assert (
            client.post("/api/v1/accounting/opening/trial", json={"openingId": ok_id}).status_code
            == 409
        )
        assert (
            client.post(
                "/api/v1/accounting/opening/activate", json={"openingId": ok_id}
            ).status_code
            == 409
        )

    with Session(engine) as fresh:
        batch_row = fresh.get(OpeningBatch, UUID(ok_id))
        assert batch_row is not None and batch_row.status == "activated"
        voucher = fresh.get(Voucher, voucher_id)
        assert voucher is not None and voucher.state == "posted"
        assert to_amount_minor(voucher.total_debit) == 7_000_000
        assert to_amount_minor(voucher.total_credit) == 7_000_000
        bal = fresh.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == seeded["warehouse_id"],
                StockBalance.internal_sku == "SKU-CSV-01",
            )
        )
        assert bal is not None and bal.on_hand == 25
        assert to_amount_minor(bal.balance_amount_minor) == 5_000_000
        mv = fresh.scalar(
            select(StockMovement).where(
                StockMovement.source_type == "opening_batch",
                StockMovement.source_id == UUID(ok_id),
            )
        )
        assert mv is not None and mv.qty_delta == 25


def test_period_close_checklist_and_reopen_double_sod(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_store_and_warehouse(engine)

    # 创建 3 位财务人员用于测试双重职责分离: 原结账人 / 反结账申请人 / 第三合资格审批人
    closer = _make_user(
        engine,
        "gl-closer",
        roles=("finance", "finance_manager"),
        permissions=(("period_closing_voucher:read", "allow"),),
    )
    requester = _make_user(
        engine,
        "gl-requester",
        roles=("finance", "finance_manager"),
        permissions=(("period_closing_voucher:read", "allow"),),
    )
    third_approver = _make_user(
        engine,
        "gl-third",
        roles=("finance", "finance_manager"),
        permissions=(("period_closing_voucher:read", "allow"),),
    )

    period = "2026-11"
    accounts = resolve_posting_accounts(allow_placeholder=False)

    with Session(engine, expire_on_commit=False) as session, session.begin():
        # 配置审批规则: finance 角色可审批 AccountingPeriod
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="accountingperiod",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=closer.user_id,
                updated_at=datetime.now(UTC),
            )
        )
        # 种子一笔未过账草稿凭证 (阻止结账 B-ACC-05)
        draft_id = create_balanced_voucher_draft(
            session,
            store_id=None,
            period=period,
            source_type="manual_test",
            source_id="pending-check",
            currency="CNY",
            origin="human",
            created_by="seed",
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    "bank_deposit",
                    accounts["bank_deposit"].code,
                    accounts["bank_deposit"].name,
                    Decimal("100.0000"),
                    Decimal("0"),
                    "测试草稿",
                    "p1",
                ),
                VoucherLineDraft(
                    2,
                    "sales_revenue",
                    accounts["sales_revenue"].code,
                    accounts["sales_revenue"].name,
                    Decimal("0"),
                    Decimal("100.0000"),
                    "测试草稿",
                    "p1",
                ),
            ),
            allow_closed_period=False,
            provenance_json={},
        ).id

        # 种子库存余额 300.0000 但未记 1405 总账 -> 制造库存台账差异 (A-ACC-11)
        post_stock_movement(
            session,
            warehouse_id=seeded["warehouse_id"],
            internal_sku="SKU-CLOSE-01",
            batch_id=None,
            qty_delta=10,
            value_delta_minor=3_000_000,
            source_type="manual_test",
            source_id=uuid4(),
            posted_at=datetime(2026, 11, 10, 10, 0, tzinfo=UTC),
            currency="CNY",
            is_sellable=True,
        )
        # 种子一条利润快照, 验证反结账后标记 stale 且不删除
        session.add(
            ProfitSnapshot(
                id=uuid4(),
                period=period,
                internal_sku="SKU-CLOSE-01",
                store_id=seeded["store_id"],
                revenue=Decimal("500.0000"),
                fees=Decimal("50.0000"),
                refunds=Decimal("0"),
                cogs=Decimal("100.0000"),
                freight=Decimal("0"),
                ads=Decimal("0"),
                profit=Decimal("350.0000"),
                currency="CNY",
                calc_version="v1",
                inputs_hash="hash-close-01",
                qty_sold=5,
                qty_refunded=0,
                qty_net=5,
                status="ok",
            )
        )

    with TestClient(app) as client:
        # AI 对 critical 接口 close 与 reopen-requests 均返回 403 AI_AUTONOMY_CAPPED
        ai_closer = Principal(
            user_id=closer.user_id,
            roles=closer.roles,
            actor_type=ActorType.AGENT,
            agent_id="ai-closer",
            on_behalf_of=closer.user_id,
            channel="mcp",
        )
        app.dependency_overrides[get_principal] = lambda: ai_closer
        assert client.post(f"/api/v1/accounting/periods/{period}/close", json={}).status_code == 403
        assert (
            client.post(
                f"/api/v1/accounting/periods/{period}/reopen-requests",
                json={"reason": "AI尝试反结账", "impact": "测试"},
            ).status_code
            == 403
        )

        # 1. 真人检查清单: unposted_docs 与 inventory_gl_reconcile 均为 False
        app.dependency_overrides[get_principal] = lambda: closer
        periods_resp = client.get(f"/api/v1/accounting/periods?period={period}")
        assert periods_resp.status_code == 200
        checklist = {item["key"]: item for item in periods_resp.json()["checklist"]}
        assert checklist["unposted_docs"]["passed"] is False
        assert checklist["inventory_gl_reconcile"]["passed"] is False

        # 存在未过账凭证与台账差异时结账拒 409, 期间保持 open
        close_fail = client.post(f"/api/v1/accounting/periods/{period}/close", json={})
        assert close_fail.status_code == 409
        assert "unposted_docs" in close_fail.json()["details"]["failedItems"]
        assert "inventory_gl_reconcile" in close_fail.json()["details"]["failedItems"]

        # 2. 过账草稿凭证并补齐 1405 库存借方凭证使台账与总账一致
        with Session(engine, expire_on_commit=False) as session, session.begin():
            v_row = session.get(Voucher, draft_id)
            assert v_row is not None
            ap = Approval(
                id=uuid4(),
                target_type="Voucher",
                target_id=str(v_row.id),
                state="auto_effective",
                payload_hash=v_row.inputs_hash,
                requested_by="seed",
                requested_at=datetime.now(UTC),
                approver="seed",
                decided_at=datetime.now(UTC),
                version=1,
                approval_type="voucher",
                risk_tier="high",
                actor_type="human",
                resolution={"mode": "auto_effective"},
                content_hash=v_row.inputs_hash,
                approver_ids=[],
                current_step=0,
            )
            session.add(ap)
            session.flush()
            post_approved_voucher(
                session, voucher_id=v_row.id, approval=ap, allow_closed_period=False
            )

        _post_manual_voucher(
            engine,
            period=period,
            source_id="inv-gl-sync",
            lines=[
                VoucherLineDraft(
                    1,
                    "inventory",
                    accounts["inventory"].code,
                    accounts["inventory"].name,
                    Decimal("300.0000"),
                    Decimal("0"),
                    "库存入账",
                    "inv-sync",
                ),
                VoucherLineDraft(
                    2,
                    "ap",
                    accounts["ap"].code,
                    accounts["ap"].name,
                    Decimal("0"),
                    Decimal("300.0000"),
                    "应付入账",
                    "inv-sync",
                ),
            ],
        )

        # 3. 7 项清单全通过 -> 结账成功, 生成并过账损益结转凭证
        close_ok = client.post(
            f"/api/v1/accounting/periods/{period}/close",
            headers={"Idempotency-Key": "close-2026-11"},
            json={"comment": "11月正常结账"},
        )
        assert close_ok.status_code == 200, close_ok.text
        assert close_ok.json()["status"] == "closed"
        closing_voucher_id = UUID(close_ok.json()["closingVoucherId"])

        # 已结账期间普通记账被 write_service 拦截 409 PERIOD_CLOSED
        with Session(engine) as session:
            try:
                create_balanced_voucher_draft(
                    session,
                    store_id=None,
                    period=period,
                    source_type="manual_test",
                    source_id="after-close-blocked",
                    currency="CNY",
                    origin="human",
                    created_by="seed",
                    on_behalf_of=None,
                    reverses_voucher_id=None,
                    adjusts_voucher_id=None,
                    lines=(
                        VoucherLineDraft(
                            1,
                            "bank_deposit",
                            accounts["bank_deposit"].code,
                            accounts["bank_deposit"].name,
                            Decimal("10.0000"),
                            Decimal("0"),
                            "超期",
                            "x",
                        ),
                        VoucherLineDraft(
                            2,
                            "sales_revenue",
                            accounts["sales_revenue"].code,
                            accounts["sales_revenue"].name,
                            Decimal("0"),
                            Decimal("10.0000"),
                            "超期",
                            "x",
                        ),
                    ),
                    allow_closed_period=False,
                    provenance_json={},
                )
                raise AssertionError("已结账期间普通记账应当被拦截")
            except Exception as exc:
                assert getattr(exc, "code", None) == "PERIOD_CLOSED"
                assert getattr(exc, "status_code", None) == 409

        # 4. 申请人提交反结账申请
        app.dependency_overrides[get_principal] = lambda: requester
        reopen_resp = client.post(
            f"/api/v1/accounting/periods/{period}/reopen-requests",
            headers={"Idempotency-Key": "reopen-2026-11"},
            json={
                "period": period,
                "reason": "补录头程账单",
                "impact": "影响11月结转损益及利润快照",
            },
        )
        assert reopen_resp.status_code == 200, reopen_resp.text
        reopen_id = reopen_resp.json()["id"]
        approval_id = UUID(reopen_resp.json()["approvalId"])

        # 分页查询反结账申请 + uuid_text_match
        q_hex = reopen_id.replace("-", "")[:12]
        list_req = client.get(
            f"/api/v1/accounting/period-reopen-requests?q={q_hex}&sort=-createdAt"
        )
        assert list_req.status_code == 200
        assert list_req.json()["total"] == 1
        assert list_req.json()["items"][0]["id"] == reopen_id

        # 校验审批候选人中已剔除申请人与原结账人
        with Session(engine) as fresh:
            ap_row = fresh.get(Approval, approval_id)
            assert ap_row is not None and ap_row.state == "pending"
            assert str(requester.user_id) not in ap_row.approver_ids
            assert str(closer.user_id) not in ap_row.approver_ids
            assert str(third_approver.user_id) in ap_row.approver_ids

        # 申请人自批 -> 被拒
        app.dependency_overrides[get_principal] = lambda: requester
        self_decide = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "自批测试"},
        )
        assert self_decide.status_code in {403, 404}

        # 原结账人审批 -> 被拒 (第一层由审批人列表剔除拦截)
        app.dependency_overrides[get_principal] = lambda: closer
        closer_decide = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "原结账人越权审批"},
        )
        assert closer_decide.status_code in {403, 404}

        # 即使绕过网关候选集 (approver_ids 置空), 回调仍必须抛 403 SOD_VIOLATION 回滚
        with Session(engine) as session, session.begin():
            ap_row = session.get(Approval, approval_id)
            assert ap_row is not None
            saved_approvers = list(ap_row.approver_ids)
            ap_row.approver_ids = []

        app.dependency_overrides[get_principal] = lambda: closer
        closer_sod = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "直击回调SOD校验"},
        )
        assert closer_sod.status_code == 403
        assert closer_sod.json()["code"] == "SOD_VIOLATION"

        # 恢复第三合资格审批人并由其批准 -> 期间变为 reopened, 保留原结转凭证并生成红字草稿
        with Session(engine) as session, session.begin():
            ap_row = session.get(Approval, approval_id)
            assert ap_row is not None and ap_row.state == "pending"
            ap_row.approver_ids = saved_approvers

        app.dependency_overrides[get_principal] = lambda: third_approver
        third_decide = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "第三合资格审批人批准反结账"},
        )
        assert third_decide.status_code == 200, third_decide.text
        assert third_decide.json()["status"] == "approved"

    with Session(engine) as fresh:
        period_row = fresh.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
        assert period_row is not None and period_row.status == "reopened"
        reopen_row = fresh.get(PeriodReopenRequest, UUID(reopen_id))
        assert reopen_row is not None and reopen_row.status == "approved"
        assert reopen_row.approved_by == third_approver.user_id
        assert reopen_row.closed_by_snapshot == closer.user_id
        assert reopen_row.reversal_voucher_id is not None

        # 原结转凭证仍保留且处于 posted
        orig_closing = fresh.get(Voucher, closing_voucher_id)
        assert orig_closing is not None and orig_closing.state == "posted"

        # 红字冲销草稿已生成且借贷方向对调
        rev_voucher = fresh.get(Voucher, reopen_row.reversal_voucher_id)
        assert rev_voucher is not None
        assert rev_voucher.state == "draft"
        assert rev_voucher.reverses_voucher_id == closing_voucher_id
        assert to_amount_minor(rev_voucher.total_debit) == to_amount_minor(
            orig_closing.total_credit
        )

        # 利润快照标记 stale, 不删除
        snap = fresh.scalar(select(ProfitSnapshot).where(ProfitSnapshot.period == period))
        assert snap is not None and snap.status == "stale"

        # 反结账记录有 EntityVersion 留痕
        versions = list(
            fresh.scalars(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "AccountingPeriod",
                    EntityVersion.entity_id == str(period_row.id),
                )
            )
        )
        assert len(versions) >= 3


def test_period_close_blocks_unrevalued_fx_and_incomplete_settlement(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_store_and_warehouse(engine)
    closer = _make_user(
        engine,
        "gl-closer-2",
        roles=("finance", "finance_manager"),
        permissions=(("period_closing_voucher:read", "allow"),),
    )
    period = "2026-12"
    accounts = resolve_posting_accounts(allow_placeholder=False)

    with Session(engine, expire_on_commit=False) as session, session.begin():
        # 1. 未完成的 FxRevaluation (status="draft") 与未入账 Settlement
        session.add(
            FxRevaluation(
                id=uuid4(),
                period=period,
                currency="USD",
                base_currency="CNY",
                base_cny=Decimal("700.0000"),
                revalued_cny=Decimal("710.0000"),
                diff_cny=Decimal("10.0000"),
                rate_text="7.10",
                reversal_policy="none",
                status="draft",
                details_json={},
                version=1,
                created_by=closer.user_id,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                provenance_json={},
            )
        )
        # 需要一个 ImportBatch 外键供 Settlement 使用
        from crosserp.db.schema import ImportBatch

        imp = ImportBatch(
            id=uuid4(),
            connector_id="amazon_settlement",
            connector_version="1.0",
            file_name="settle.csv",
            imported_at=datetime.now(UTC),
            row_count=1,
            status="done",
            error_count=0,
        )
        session.add(imp)
        session.flush()
        session.add(
            Settlement(
                id=uuid4(),
                store_id=seeded["store_id"],
                platform="amazon",
                external_id="SET-2026-12-01",
                period_start=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
                period_end=datetime(2026, 12, 15, 0, 0, tzinfo=UTC),
                total=Decimal("100.0000"),
                currency="USD",
                source_batch_id=imp.id,
                source="file",
                status="imported",
                voucher_id=None,
            )
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: closer
        resp = client.post(f"/api/v1/accounting/periods/{period}/close", json={})
        assert resp.status_code == 409
        failed = set(resp.json()["details"]["failedItems"])
        assert "fx_revaluation" in failed
        assert "settlement_completeness" in failed

        # 修复 FxRevaluation 为 posted 且将 Settlement 标记为 ignored -> 结账成功
        with Session(engine, expire_on_commit=False) as session, session.begin():
            fx = session.scalar(select(FxRevaluation).where(FxRevaluation.period == period))
            assert fx is not None
            fx.status = "posted"
            st = session.scalar(
                select(Settlement).where(Settlement.external_id == "SET-2026-12-01")
            )
            assert st is not None
            st.status = "ignored"

        ok_resp = client.post(f"/api/v1/accounting/periods/{period}/close", json={})
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()["status"] == "closed"
        assert ok_resp.json()["closingVoucherId"] is None

    # 验证无损益科目时凭证表未产生空凭证
    with Session(engine) as fresh:
        assert (
            fresh.scalar(
                select(VoucherLine)
                .join(Voucher, VoucherLine.voucher_id == Voucher.id)
                .where(
                    Voucher.period == period,
                    Voucher.source_type == "period_closing",
                )
            )
            is None
        )
    _ = accounts
