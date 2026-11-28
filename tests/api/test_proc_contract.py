"""P2-02-contract 采购合同 4 接口、范围拦截、中风险撤销、高风险审批与审计测试。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.proc_contracts import (
    get_procurement_contracts,
    get_procurement_contracts_by_id,
    post_procurement_contracts,
    post_procurement_contracts_by_id_submit,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    FileObject,
    IamPermissionOverride,
    PurchaseContract,
    Supplier,
    UserRole,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Contract-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="contract api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Contract-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_supplier(
    engine: Any,
    *,
    name: str,
    status: str = "active",
) -> UUID:
    now = datetime.now(UTC)
    supplier_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Supplier(
                id=supplier_id,
                name=name,
                currency="CNY",
                status=status,
                tax_id=None,
                bank_account=None,
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return supplier_id


def _seed_file(engine: Any, *, uploaded_by: UUID) -> UUID:
    file_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            FileObject(
                id=file_id,
                sha256=uuid4().hex + uuid4().hex,
                filename="contract.pdf",
                content_type="application/pdf",
                size=1024,
                storage_path=f"contracts/{file_id}.pdf",
                uploaded_by=uploaded_by,
                created_at=now,
            )
        )
    return file_id


def test_contract_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/contracts",
            "get",
            get_procurement_contracts,
            "PurchaseContract",
            "PurchaseContract.list",
            "contract:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/contracts",
            "post",
            post_procurement_contracts,
            "PurchaseContract",
            "PurchaseContract.create",
            "contract:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/contracts/{id}",
            "get",
            get_procurement_contracts_by_id,
            "PurchaseContract",
            "PurchaseContract.get",
            "contract:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/contracts/{id}/submit",
            "post",
            post_procurement_contracts_by_id_submit,
            "PurchaseContract",
            "PurchaseContract.submit",
            "contract:submit",
            "high",
            "dispatcher",
        ),
    ]
    for path, method, endpoint, entity, action, permission, risk_tier, idem in expected:
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem
    app.state.database_engine.dispose()


def test_contract_auth_csrf_permissions_validation_and_detail_schema(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin_name = f"ctr-admin-{uuid4().hex[:8]}"
    viewer_name = f"ctr-view-{uuid4().hex[:8]}"
    admin = _make_user(engine, admin_name, roles=("owner_manager",))
    assert admin.user_id is not None
    _make_user(engine, viewer_name, roles=("external_viewer",))

    sup_active = _seed_supplier(engine, name="华南合同供应商", status="active")
    sup_blocked = _seed_supplier(engine, name="停用供应商", status="blocked")
    file_id = _seed_file(engine, uploaded_by=admin.user_id)
    missing_id = str(uuid4())

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/procurement/contracts").status_code == 401
        assert client.get(f"/api/v1/procurement/contracts/{missing_id}").status_code == 401
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                json={
                    "supplierId": str(sup_active),
                    "title": "未登录合同",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-31",
                },
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/procurement/contracts/{missing_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )

        # 2. CSRF 校验
        csrf = _login(client, admin_name)
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                json={
                    "supplierId": str(sup_active),
                    "title": "无CSRF合同",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-31",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/procurement/contracts/{missing_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 403
        )

        # 3. 无附件创建合同草稿 (201), 且返回/详情不含 fileId
        created = client.post(
            "/api/v1/procurement/contracts",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "ctr-create-1"},
            json={
                "supplierId": str(sup_active),
                "title": "  2027年度框架合同  ",
                "validFrom": "2026-11-01",
                "validTo": "2027-11-01",
            },
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        ctr1_id = created_body["id"]
        assert created_body["title"] == "2027年度框架合同"
        assert created_body["status"] == "draft"
        assert created_body["version"] == 1
        assert "fileId" not in created_body

        detail1 = client.get(f"/api/v1/procurement/contracts/{ctr1_id}")
        assert detail1.status_code == 200, detail1.text
        d1 = detail1.json()
        assert set(d1.keys()) == {
            "id",
            "version",
            "supplierId",
            "title",
            "status",
            "validFrom",
            "validTo",
            "updatedAt",
        }
        assert d1["id"] == ctr1_id
        assert d1["supplierId"] == str(sup_active)
        assert d1["validFrom"] == "2026-11-01"
        assert d1["validTo"] == "2027-11-01"
        assert datetime.fromisoformat(d1["updatedAt"]).tzinfo is not None

        # 4. 带附件创建合同 (201), 且返回/详情含 fileId
        created_with_file = client.post(
            "/api/v1/procurement/contracts",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "ctr-create-2"},
            json={
                "supplierId": str(sup_active),
                "title": "附件合同",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-01",
                "fileId": str(file_id),
            },
        )
        assert created_with_file.status_code == 201, created_with_file.text
        ctr2_id = created_with_file.json()["id"]
        detail2 = client.get(f"/api/v1/procurement/contracts/{ctr2_id}")
        assert detail2.status_code == 200
        assert set(detail2.json().keys()) == {
            "id",
            "version",
            "supplierId",
            "title",
            "status",
            "validFrom",
            "validTo",
            "fileId",
            "updatedAt",
        }
        assert detail2.json()["fileId"] == str(file_id)

        # 5. 列表分页、搜索、排序
        list_resp = client.get("/api/v1/procurement/contracts?q=附件&sort=-validFrom")
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1
        assert list_resp.json()["items"][0]["id"] == ctr2_id

        assert client.get("/api/v1/procurement/contracts?sort=badField").status_code == 422

        # 6. 校验失败: extra="forbid" / 空白 title / bool|int 日期 / 日期倒挂 / blocked -> 422
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": str(sup_active),
                    "title": "多余字段",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                    "extraField": "forbidden",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": str(sup_active),
                    "title": "   ",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 422
        )
        for bad_date in (True, 1700000000):
            assert (
                client.post(
                    "/api/v1/procurement/contracts",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "supplierId": str(sup_active),
                        "title": "非法日期类型",
                        "validFrom": bad_date,
                        "validTo": "2026-12-01",
                    },
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/v1/procurement/contracts",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "supplierId": str(sup_active),
                        "title": "非法结束日期类型",
                        "validFrom": "2026-11-01",
                        "validTo": bad_date,
                    },
                ).status_code
                == 422
            )
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": str(sup_active),
                    "title": "日期倒挂",
                    "validFrom": "2026-12-10",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": str(sup_blocked),
                    "title": "停用供应商合同",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/procurement/contracts/{ctr1_id}/submit",
                headers={"X-CSRF-Token": csrf},
                json={"expectedVersion": 1, "unknownField": 123},
            ).status_code
            == 422
        )

        # 7. 不存在的供应商 / 不存在的附件 / 不存在的合同 -> 404
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": missing_id,
                    "title": "无供应商",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "supplierId": str(sup_active),
                    "title": "无附件文件",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                    "fileId": missing_id,
                },
            ).status_code
            == 404
        )
        assert client.get(f"/api/v1/procurement/contracts/{missing_id}").status_code == 404
        assert client.get("/api/v1/procurement/contracts/not-a-uuid").status_code == 404
        assert (
            client.post(
                f"/api/v1/procurement/contracts/{missing_id}/submit",
                headers={"X-CSRF-Token": csrf},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 校验前置在 find_action_replay 之前: 复用已执行的键但指向不存在供应商仍返 404
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "ctr-create-1"},
                json={
                    "supplierId": missing_id,
                    "title": "前置校验优先",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 404
        )

        # 8. 无权用户全部 404
        viewer_csrf = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/contracts").status_code == 404
        assert client.get(f"/api/v1/procurement/contracts/{ctr1_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/contracts",
                headers={"X-CSRF-Token": viewer_csrf},
                json={
                    "supplierId": str(sup_active),
                    "title": "越权新建",
                    "validFrom": "2026-11-01",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/contracts/{ctr1_id}/submit",
                headers={"X-CSRF-Token": viewer_csrf},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

    engine.dispose()


def test_contract_unimplemented_scope_dimensions_blocked(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    sup_id = _seed_supplier(engine, name="范围测试供应商", status="active")
    ctr_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            PurchaseContract(
                id=ctr_id,
                supplier_id=sup_id,
                title="范围校验合同",
                status="draft",
                valid_from=date(2026, 11, 1),
                valid_to=date(2026, 12, 31),
                file_id=None,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    # purchaser 角色模板带 purchaseOrder 未实现维度; 补全权限确保拦截来自 scope
    purchaser = _make_user(
        engine,
        f"ctr-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=("contract:read", "contract:create", "contract:submit"),
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: purchaser
        r_list = client.get("/api/v1/procurement/contracts")
        assert r_list.status_code == 403
        assert r_list.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_list.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_get = client.get(f"/api/v1/procurement/contracts/{ctr_id}")
        assert r_get.status_code == 403
        assert r_get.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_get.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_create = client.post(
            "/api/v1/procurement/contracts",
            json={
                "supplierId": str(sup_id),
                "title": "未实现维度新建",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-01",
            },
        )
        assert r_create.status_code == 403
        assert r_create.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_create.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_submit = client.post(
            f"/api/v1/procurement/contracts/{ctr_id}/submit",
            json={"expectedVersion": 1},
        )
        assert r_submit.status_code == 403
        assert r_submit.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_submit.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_contract_medium_undo_high_approval_idempotency_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    sup_id = _seed_supplier(engine, name="生命周期供应商", status="active")

    initiator = _make_user(
        engine,
        f"ctr-init-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=(
            "contract:read",
            "contract:create",
            "contract:submit",
            "approval:create",
            "agent_suggestion:create",
            "agent_suggestion:read",
        ),
    )
    approver = _make_user(
        engine,
        f"ctr-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=("contract:read",),
    )
    other_user = _make_user(
        engine,
        f"ctr-other-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=("contract:read", "contract:create", "contract:submit"),
    )
    agent_initiator = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-contract-agent",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-ctr-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Agent 中风险 PurchaseContract.create -> 直接创建草稿并返回 undoId
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c1", "X-Request-ID": "req-ai-ctr-c1"},
            json={
                "supplierId": str(sup_id),
                "title": "AI草稿合同-可撤销",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-31",
            },
        )
        assert ai_create.status_code == 201, ai_create.text
        ai_ctr_id = ai_create.json()["id"]
        undo_id = ai_create.json()["undoId"]
        assert ai_create.json()["status"] == "draft"
        assert ai_create.json()["version"] == 1

        # 幂等: 同人同键同体回放; 同键不同体 409; 他人同键独立执行
        ai_replay = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c1"},
            json={
                "supplierId": str(sup_id),
                "title": "AI草稿合同-可撤销",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-31",
            },
        )
        assert ai_replay.status_code == 201
        assert ai_replay.json() == ai_create.json()

        ai_conflict = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c1"},
            json={
                "supplierId": str(sup_id),
                "title": "篡改标题",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-31",
            },
        )
        assert ai_conflict.status_code == 409
        assert ai_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: other_user
        other_create = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c1", "X-Request-ID": "req-other-ctr-c1"},
            json={
                "supplierId": str(sup_id),
                "title": "他人独立合同",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-31",
            },
        )
        assert other_create.status_code == 201
        other_ctr_id = other_create.json()["id"]
        assert other_ctr_id != ai_ctr_id

        # 2. 人类发起 24h 撤销删除 AI 创建的草稿合同
        app.dependency_overrides[get_principal] = lambda: initiator
        undo_resp = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"X-Request-ID": "req-undo-ctr-c1"},
        )
        assert undo_resp.status_code == 200, undo_resp.text
        assert undo_resp.json()["undone"] is True
        assert client.get(f"/api/v1/procurement/contracts/{ai_ctr_id}").status_code == 404
        with Session(engine) as fresh:
            assert fresh.get(PurchaseContract, UUID(ai_ctr_id)) is None

        # 3. 验证已绑定未决审批的草稿不可撤销 (先 Agent 创建再提交高风险审批 -> awaiting_initiator)
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create2 = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c2", "X-Request-ID": "req-ai-ctr-c2"},
            json={
                "supplierId": str(sup_id),
                "title": "AI合同-提交审批流",
                "validFrom": "2026-11-10",
                "validTo": "2027-05-10",
            },
        )
        assert ai_create2.status_code == 201
        ctr_flow_id = ai_create2.json()["id"]
        undo2_id = ai_create2.json()["undoId"]

        # 版本冲突 409
        bad_ver_submit = client.post(
            f"/api/v1/procurement/contracts/{ctr_flow_id}/submit",
            headers={"Idempotency-Key": "ai-sub-bad-ver"},
            json={"expectedVersion": 99},
        )
        assert bad_ver_submit.status_code == 409
        assert bad_ver_submit.json()["code"] == "CONFLICT_VERSION"

        # Agent 提交审批 (无审批人 -> awaiting_initiator), 合同保持 draft 与 version=1
        ai_submit = client.post(
            f"/api/v1/procurement/contracts/{ctr_flow_id}/submit",
            headers={"Idempotency-Key": "ai-ctr-sub1", "X-Request-ID": "req-ai-ctr-sub1"},
            json={"expectedVersion": 1, "comment": "AI提请审批"},
        )
        assert ai_submit.status_code == 200, ai_submit.text
        assert ai_submit.json()["state"] == "awaiting_initiator"
        assert ai_submit.json()["applied"] is False
        ai_sub_app_id = ai_submit.json()["approvalId"]

        with Session(engine) as fresh:
            row = fresh.get(PurchaseContract, UUID(ctr_flow_id))
            assert row is not None and row.status == "draft" and row.version == 1

        # 存在未决审批时禁止撤销删除草稿 (409)
        app.dependency_overrides[get_principal] = lambda: initiator
        undo_blocked = client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo")
        assert undo_blocked.status_code == 409
        assert undo_blocked.json()["code"] == "ILLEGAL_TRANSITION"

        # 发起人确认后合同生效 -> status="active", version=2
        confirm = client.post(
            f"/api/v1/approvals/{ai_sub_app_id}/initiator-confirm",
            json={"expectedVersion": 1, "id": ctr_flow_id},
        )
        assert confirm.status_code == 200, confirm.text
        with Session(engine) as fresh:
            row = fresh.get(PurchaseContract, UUID(ctr_flow_id))
            assert row is not None and row.status == "active" and row.version == 2

        # 已激活合同再次 submit -> 409 ILLEGAL_TRANSITION
        resubmit_active = client.post(
            f"/api/v1/procurement/contracts/{ctr_flow_id}/submit",
            headers={"Idempotency-Key": "ctr-resubmit-active"},
            json={"expectedVersion": 2},
        )
        assert resubmit_active.status_code == 409
        assert resubmit_active.json()["code"] == "ILLEGAL_TRANSITION"

        # 4. 配置 WorkflowRule 后, 人类提交 submit -> pending -> 驳回保持 draft -> 重提并批准生效
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="purchasecontract",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        # 手工插入一条缺 EntityVersion 基线的草稿合同, 验证 submit 前置补齐基线与版本连贯性
        manual_ctr_id = uuid4()
        now = datetime.now(UTC)
        with Session(engine) as session, session.begin():
            session.add(
                PurchaseContract(
                    id=manual_ctr_id,
                    supplier_id=sup_id,
                    title="手工基线合同",
                    status="draft",
                    valid_from=date(2026, 11, 1),
                    valid_to=date(2027, 1, 31),
                    file_id=None,
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        app.dependency_overrides[get_principal] = lambda: initiator
        hum_submit = client.post(
            f"/api/v1/procurement/contracts/{manual_ctr_id}/submit",
            headers={"Idempotency-Key": "hum-ctr-sub1", "X-Request-ID": "req-hum-ctr-sub1"},
            json={"expectedVersion": 1, "reason": "年度续签"},
        )
        assert hum_submit.status_code == 200, hum_submit.text
        assert hum_submit.json()["state"] == "pending"
        assert hum_submit.json()["applied"] is False
        hum_app_id = hum_submit.json()["approvalId"]

        # 审批前保持 draft 与 version=1
        with Session(engine) as fresh:
            row = fresh.get(PurchaseContract, manual_ctr_id)
            assert row is not None and row.status == "draft" and row.version == 1

        # 驳回后仍为 draft 与 version=1
        app.dependency_overrides[get_principal] = lambda: approver
        reject_resp = client.post(
            f"/api/v1/approvals/{hum_app_id}/decide",
            json={"decision": "reject", "comment": "补充条款"},
        )
        assert reject_resp.status_code == 200, reject_resp.text
        assert reject_resp.json()["status"] == "rejected"
        with Session(engine) as fresh:
            row = fresh.get(PurchaseContract, manual_ctr_id)
            assert row is not None and row.status == "draft" and row.version == 1

        # 再次提交并审批通过 -> active, version=2, EntityVersion 版本连贯为 2
        app.dependency_overrides[get_principal] = lambda: initiator
        hum_submit2 = client.post(
            f"/api/v1/procurement/contracts/{manual_ctr_id}/submit",
            headers={"Idempotency-Key": "hum-ctr-sub2", "X-Request-ID": "req-hum-ctr-sub2"},
            json={"expectedVersion": 1, "reason": "已补充条款"},
        )
        assert hum_submit2.status_code == 200
        hum_app_id2 = hum_submit2.json()["approvalId"]

        app.dependency_overrides[get_principal] = lambda: approver
        approve_resp = client.post(
            f"/api/v1/approvals/{hum_app_id2}/decide",
            json={"decision": "approve", "comment": "同意生效"},
        )
        assert approve_resp.status_code == 200, approve_resp.text
        assert approve_resp.json()["status"] == "approved"
        with Session(engine) as fresh:
            row = fresh.get(PurchaseContract, manual_ctr_id)
            assert row is not None and row.status == "active" and row.version == 2
            max_ev = fresh.scalar(
                select(func.max(EntityVersion.version)).where(
                    EntityVersion.entity_type == "PurchaseContract",
                    EntityVersion.entity_id == str(manual_ctr_id),
                )
            )
            assert max_ev == 2

        # 5. 权限收回后回放返 404
        with Session(engine) as session, session.begin():
            for override in session.scalars(
                select(IamPermissionOverride).where(
                    IamPermissionOverride.user_id == initiator.user_id
                )
            ):
                session.delete(override)

        app.dependency_overrides[get_principal] = lambda: agent_initiator
        revoked_replay = client.post(
            "/api/v1/procurement/contracts",
            headers={"Idempotency-Key": "ai-ctr-c1"},
            json={
                "supplierId": str(sup_id),
                "title": "AI草稿合同-可撤销",
                "validFrom": "2026-11-01",
                "validTo": "2026-12-31",
            },
        )
        assert revoked_replay.status_code == 404

    # 6. 全新 Session 核验 AuditLog 与 EntityEvent
    with Session(engine) as fresh:
        ai_audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.target_type == "PurchaseContract",
                    AuditLog.action.in_(("PurchaseContract.create", "PurchaseContract.submit")),
                    AuditLog.request_id.in_(("req-ai-ctr-c1", "req-ai-ctr-sub1")),
                )
            )
        )
        assert len(ai_audits) == 2
        for audit in ai_audits:
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(initiator.user_id)

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "PurchaseContract")
            )
        )
        assert "purchase_contract.created" in events
        assert "purchase_contract.submitted" in events
        assert "notification.daily_summary" in events
        assert "approval.decided" in events

        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "PurchaseContract",
                Approval.state.in_(("approved", "initiator_confirmed")),
            )
        )
        assert approved_count == 2

    engine.dispose()
