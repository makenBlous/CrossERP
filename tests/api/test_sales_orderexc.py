"""P2-01-orderexc: 订单异常列表、打标签(low)、关闭处置(medium)、双维范围与撤销测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import ErrorCode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.sales_exceptions import (
    get_sales_exceptions,
    post_sales_exceptions_by_id_resolve,
    post_sales_exceptions_by_id_tag,
)
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    OrderException,
    SalesOrder,
    Store,
    UserRole,
    UserStoreGrant,
    Warehouse,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _seed_store(engine: Any, name: str) -> UUID:
    store_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                platform="amazon",
                marketplace="Amazon.com",
                name=name,
                currency="USD",
                version=1,
            )
        )
    return store_id


def _seed_warehouse(engine: Any, name: str, *, kind: str = "domestic") -> UUID:
    warehouse_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            Warehouse(
                id=warehouse_id,
                name=name,
                kind=kind,
                country="US",
                owner="ops",
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return warehouse_id


def _seed_order_and_exception(
    engine: Any,
    *,
    store_id: UUID,
    warehouse_id: UUID | None = None,
    order_no: str | None = None,
    kind: str = "sku_unmapped",
    status: str = "open",
    tags: list[str] | None = None,
    resolution_note: str | None = None,
    created_at: datetime | None = None,
) -> tuple[UUID, UUID]:
    now = created_at or datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    order_id = uuid4()
    exc_id = uuid4()
    resolved_order_no = f"ORD-EXC-{uuid4().hex[:8]}" if order_no is None else order_no
    with Session(engine) as session, session.begin():
        session.add(
            SalesOrder(
                id=order_id,
                store_id=store_id,
                order_no=resolved_order_no,
                ordered_at=now,
                status="pending",
                fulfillment="Merchant" if warehouse_id is None else "FBM",
                warehouse_id=warehouse_id,
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        session.add(
            OrderException(
                id=exc_id,
                order_id=order_id,
                store_id=store_id,
                warehouse_id=warehouse_id,
                kind=kind,
                status=status,
                tags_json=[] if tags is None else list(tags),
                resolution_note=resolution_note,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return order_id, exc_id


def _create_user_principal(
    engine: Any,
    *,
    role: str = Role.ADMIN.value,
    permissions: tuple[tuple[str, str], ...] = (),
    agent: bool = False,
) -> tuple[Principal, str]:
    username = f"orderexc-{uuid4().hex[:10]}"
    password = "Orderexc-test-password-123"
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password=password, roles=())
        session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for perm, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect=effect,
                    reason="orderexc test",
                    created_by=user.id,
                    created_at=now,
                )
            )
        user_id = user.id
    if agent:
        return (
            Principal(
                user_id=user_id,
                roles=frozenset({role}),
                actor_type=ActorType.AGENT,
                agent_id="orderexc-agent",
                on_behalf_of=user_id,
                channel="mcp",
            ),
            username,
        )
    return Principal(user_id=user_id, roles=frozenset({role})), username


def _switch_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _set_scope_rule(
    engine: Any,
    *,
    name: str,
    entity: str,
    scope_type: str,
    values: list[str],
    updated_by: UUID,
) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name=name,
                entity=entity,
                scope_type=scope_type,
                values=values,
                updated_by=updated_by,
                updated_at=datetime.now(UTC),
            )
        )


def test_sales_exception_openapi_metadata_and_schema_guards(
    json_client: TestClient, api_engine
) -> None:
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    generated = json_client.app.openapi()["paths"]
    targets = (
        (
            "get",
            "/api/v1/sales/exceptions",
            get_sales_exceptions,
            "OrderException",
            "OrderException.list",
            "sales_order:read",
            "none",
            "none",
        ),
        (
            "post",
            "/api/v1/sales/exceptions/{id}/tag",
            post_sales_exceptions_by_id_tag,
            "OrderException",
            "OrderException.tag",
            "sales_order:write",
            "low",
            "dispatcher",
        ),
        (
            "post",
            "/api/v1/sales/exceptions/{id}/resolve",
            post_sales_exceptions_by_id_resolve,
            "OrderException",
            "OrderException.resolve",
            "sales_order:write",
            "medium",
            "dispatcher",
        ),
    )
    for method, path, endpoint, entity, action, permission, risk_tier, idem in targets:
        actual = generated[path][method]["x-crosserp"]
        draft = spec["paths"][path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual["entity"] == draft["entity"] == entity == meta.entity
        assert actual["action"] == draft["action"] == action == meta.action
        assert actual["permission"] == draft["permission"] == permission == meta.permission
        assert actual["riskTier"] == draft["riskTier"] == risk_tier == meta.risk_tier
        assert meta.idempotency == idem

    # Cookie 登录下未带 / 错误 CSRF Token -> 403 CSRF_INVALID; extra="forbid" -> 422
    store_id = _seed_store(api_engine, "CSRF测试店")
    _, exc_id = _seed_order_and_exception(api_engine, store_id=store_id)
    _, username = _create_user_principal(api_engine, role=Role.ADMIN.value)
    login_resp = json_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "Orderexc-test-password-123"},
    )
    assert login_resp.status_code == 200
    csrf_token = str(login_resp.json()["csrfToken"])

    no_csrf_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        json={"tags": ["delay"]},
    )
    assert no_csrf_tag.status_code == 403
    assert no_csrf_tag.json()["code"] == ErrorCode.CSRF_INVALID

    bad_csrf_resolve = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        headers={"X-CSRF-Token": "wrong-token"},
        json={"expectedVersion": 1, "reason": "处理完毕"},
    )
    assert bad_csrf_resolve.status_code == 403
    assert bad_csrf_resolve.json()["code"] == ErrorCode.CSRF_INVALID

    extra_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        headers={"X-CSRF-Token": csrf_token},
        json={"tags": ["delay"], "unknownField": "x"},
    )
    assert extra_tag.status_code == 422

    extra_resolve = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        headers={"X-CSRF-Token": csrf_token},
        json={"expectedVersion": 1, "reason": "处理完毕", "extraProp": 1},
    )
    assert extra_resolve.status_code == 422


def test_sales_exception_auth_permission_and_not_found(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    missing_id = uuid4()
    # 1. 未登录 401
    assert json_client.get("/api/v1/sales/exceptions").status_code == 401
    assert (
        json_client.post(f"/api/v1/sales/exceptions/{missing_id}/tag", json={}).status_code == 401
    )
    assert (
        json_client.post(f"/api/v1/sales/exceptions/{missing_id}/resolve", json={}).status_code
        == 401
    )

    # 2. 无权限 404 FORBIDDEN
    no_perm, _ = _create_user_principal(
        api_engine,
        role=Role.ADMIN.value,
        permissions=(("sales_order:read", "deny"), ("sales_order:write", "deny")),
    )
    _switch_principal(json_client, monkeypatch, no_perm)
    for method, path in (
        ("get", "/api/v1/sales/exceptions"),
        ("post", f"/api/v1/sales/exceptions/{missing_id}/tag"),
        ("post", f"/api/v1/sales/exceptions/{missing_id}/resolve"),
    ):
        resp = getattr(json_client, method)(path)
        assert resp.status_code == 404, (method, path)
        assert resp.json()["code"] == ErrorCode.FORBIDDEN

    # 3. 有权但资源不存在 / 非 UUID -> 404 NOT_FOUND
    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)
    for raw_id in (str(missing_id), "not-a-uuid"):
        r_tag = json_client.post(
            f"/api/v1/sales/exceptions/{raw_id}/tag",
            json={"tags": ["delay"]},
        )
        assert r_tag.status_code == 404
        assert r_tag.json()["code"] == ErrorCode.NOT_FOUND

        r_res = json_client.post(
            f"/api/v1/sales/exceptions/{raw_id}/resolve",
            json={"expectedVersion": 1, "reason": "不存在测试"},
        )
        assert r_res.status_code == 404
        assert r_res.json()["code"] == ErrorCode.NOT_FOUND


def test_sales_exception_dual_scope_matrix_empty_and_unimplemented(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_ok = _seed_store(api_engine, "允许店")
    store_bad = _seed_store(api_engine, "禁止店")
    wh_ok = _seed_warehouse(api_engine, "允许仓")
    wh_bad = _seed_warehouse(api_engine, "禁止仓")

    operator, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _set_scope_rule(
        api_engine,
        name="exc-store-ok",
        entity="OrderException",
        scope_type="storeIds",
        values=[str(store_ok)],
        updated_by=operator.user_id,
    )
    _set_scope_rule(
        api_engine,
        name="exc-wh-ok",
        entity="OrderException",
        scope_type="warehouseIds",
        values=[str(wh_ok)],
        updated_by=operator.user_id,
    )

    _, exc_store_only = _seed_order_and_exception(
        api_engine, store_id=store_ok, warehouse_id=None, order_no="EXC-S-ONLY"
    )
    _, exc_both_ok = _seed_order_and_exception(
        api_engine, store_id=store_ok, warehouse_id=wh_ok, order_no="EXC-BOTH-OK"
    )
    _, exc_wh_denied = _seed_order_and_exception(
        api_engine, store_id=store_ok, warehouse_id=wh_bad, order_no="EXC-WH-BAD"
    )
    _, exc_store_denied = _seed_order_and_exception(
        api_engine, store_id=store_bad, warehouse_id=wh_ok, order_no="EXC-S-BAD"
    )

    _switch_principal(json_client, monkeypatch, operator)
    listed = json_client.get("/api/v1/sales/exceptions")
    assert listed.status_code == 200, listed.text
    assert {item["id"] for item in listed.json()["items"]} == {
        str(exc_store_only),
        str(exc_both_ok),
    }

    # 范围外写 -> 403 DATA_SCOPE_DENIED
    for oob_id in (exc_wh_denied, exc_store_denied):
        r_tag = json_client.post(f"/api/v1/sales/exceptions/{oob_id}/tag", json={"tags": ["delay"]})
        assert r_tag.status_code == 403
        assert r_tag.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
        r_res = json_client.post(
            f"/api/v1/sales/exceptions/{oob_id}/resolve",
            json={"expectedVersion": 1, "reason": "越权处理"},
        )
        assert r_res.status_code == 403
        assert r_res.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

    # 空仓库范围(store_operator 仅授 store_ok、无仓库授权)-> 仅 warehouse_id is None 可见且可写
    store_op, _ = _create_user_principal(
        api_engine,
        role="store_operator",
        permissions=(("sales_order:read", "allow"), ("sales_order:write", "allow")),
    )
    with Session(api_engine) as session, session.begin():
        session.add(
            UserStoreGrant(
                user_id=store_op.user_id,
                store_id=store_ok,
                granted_by=store_op.user_id,
                granted_at=datetime.now(UTC),
            )
        )
    _switch_principal(json_client, monkeypatch, store_op)
    op_list = json_client.get("/api/v1/sales/exceptions")
    assert op_list.status_code == 200
    assert [item["id"] for item in op_list.json()["items"]] == [str(exc_store_only)]
    assert (
        json_client.post(
            f"/api/v1/sales/exceptions/{exc_both_ok}/tag",
            json={"tags": ["vip"]},
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            f"/api/v1/sales/exceptions/{exc_store_only}/tag",
            json={"tags": ["vip"]},
        ).status_code
        == 200
    )

    # 空店铺范围 -> 清理先前规则后设为 storeIds=[], 列表空 & 写入 403
    empty_admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    with Session(api_engine) as session, session.begin():
        session.execute(delete(IamDataScopeRule))
    _set_scope_rule(
        api_engine,
        name="exc-empty-store",
        entity="OrderException",
        scope_type="storeIds",
        values=[],
        updated_by=empty_admin.user_id,
    )
    _switch_principal(json_client, monkeypatch, empty_admin)
    empty_list = json_client.get("/api/v1/sales/exceptions")
    assert empty_list.status_code == 200
    assert empty_list.json()["items"] == []
    assert empty_list.json()["total"] == 0
    assert (
        json_client.post(
            f"/api/v1/sales/exceptions/{exc_store_only}/resolve",
            json={"expectedVersion": 2, "reason": "空范围写"},
        ).status_code
        == 403
    )

    # 未实现维度(purchaser 带 purchaseOrder)-> 3 个接口一律 403 SCOPE_DIMENSION_UNIMPLEMENTED
    purchaser, _ = _create_user_principal(
        api_engine,
        role="purchaser",
        permissions=(("sales_order:read", "allow"), ("sales_order:write", "allow")),
    )
    _switch_principal(json_client, monkeypatch, purchaser)
    for method, path, kwargs in (
        ("get", "/api/v1/sales/exceptions", {}),
        ("post", f"/api/v1/sales/exceptions/{exc_store_only}/tag", {"json": {"tags": ["x"]}}),
        (
            "post",
            f"/api/v1/sales/exceptions/{exc_store_only}/resolve",
            {"json": {"expectedVersion": 2, "reason": "x"}},
        ),
    ):
        resp = getattr(json_client, method)(path, **kwargs)
        assert resp.status_code == 403, (method, path)
        assert resp.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
        assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"


def test_sales_exception_list_query_sort_and_input_validation(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "查询排序店铺")
    t1 = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    _, exc1 = _seed_order_and_exception(
        api_engine,
        store_id=store_id,
        order_no="Q-1",
        kind="sku_unmapped",
        status="open",
        tags=[],
        created_at=t1,
    )
    _, exc2 = _seed_order_and_exception(
        api_engine,
        store_id=store_id,
        order_no="Q-2",
        kind="delay",
        status="tagged",
        tags=["高优先级", "vip"],
        created_at=t2,
    )
    _, exc3 = _seed_order_and_exception(
        api_engine,
        store_id=store_id,
        order_no="Q-3",
        kind="qty_mismatch",
        status="resolved",
        tags=["resolved-tag"],
        resolution_note="已核对补发",
        created_at=t3,
    )

    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)

    # 分页与排序
    sorted_asc = json_client.get("/api/v1/sales/exceptions?sort=createdAt&page=1&pageSize=2")
    assert sorted_asc.status_code == 200
    assert sorted_asc.json()["total"] == 3
    assert [item["id"] for item in sorted_asc.json()["items"]] == [str(exc1), str(exc2)]

    sorted_kind = json_client.get("/api/v1/sales/exceptions?sort=-kind")
    assert sorted_kind.status_code == 200
    assert [item["kind"] for item in sorted_kind.json()["items"]] == [
        "sku_unmapped",
        "qty_mismatch",
        "delay",
    ]
    assert json_client.get("/api/v1/sales/exceptions?sort=unknownField").status_code == 422

    # q 匹配 kind / 中英文 tags / resolution_note
    assert [
        item["id"]
        for item in json_client.get("/api/v1/sales/exceptions?q=sku_unmapped").json()["items"]
    ] == [str(exc1)]
    assert [
        item["id"]
        for item in json_client.get("/api/v1/sales/exceptions?q=高优先级").json()["items"]
    ] == [str(exc2)]
    assert [
        item["id"] for item in json_client.get("/api/v1/sales/exceptions?q=vip").json()["items"]
    ] == [str(exc2)]
    assert [
        item["id"] for item in json_client.get("/api/v1/sales/exceptions?q=补发").json()["items"]
    ] == [str(exc3)]

    # tag 参数校验: 空 tags=[]、空白标签、无有效标签均 422 VALIDATION_FAILED
    for bad_body in (
        {"tags": []},
        {"tags": ["  "]},
        {"tags": ["valid", ""]},
        {},
        {"comment": "   ", "reason": "  "},
    ):
        bad_resp = json_client.post(f"/api/v1/sales/exceptions/{exc1}/tag", json=bad_body)
        assert bad_resp.status_code == 422, bad_body
        assert bad_resp.json()["code"] == ErrorCode.VALIDATION_FAILED

    # tags 去空白去重 & comment/reason 回退标签
    dedup_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc1}/tag",
        json={"tags": [" delay ", "delay", "vip"]},
    )
    assert dedup_tag.status_code == 200, dedup_tag.text
    assert dedup_tag.json()["tags"] == ["delay", "vip"]

    comment_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc1}/tag",
        json={"comment": "  人工重点跟进  ", "expectedVersion": 2},
    )
    assert comment_tag.status_code == 200, comment_tag.text
    assert comment_tag.json()["tags"] == ["人工重点跟进"]

    # resolve 缺 expectedVersion 或缺有效说明 -> 422 VALIDATION_FAILED
    missing_ver = json_client.post(
        f"/api/v1/sales/exceptions/{exc1}/resolve",
        json={"reason": "缺少版本"},
    )
    assert missing_ver.status_code == 422
    assert missing_ver.json()["code"] == ErrorCode.VALIDATION_FAILED

    empty_note = json_client.post(
        f"/api/v1/sales/exceptions/{exc1}/resolve",
        json={"expectedVersion": 3, "reason": "   ", "comment": ""},
    )
    assert empty_note.status_code == 422
    assert empty_note.json()["code"] == ErrorCode.VALIDATION_FAILED


def test_sales_exception_state_machine_and_version_conflict(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "状态机测试店")
    _, exc_id = _seed_order_and_exception(api_engine, store_id=store_id)
    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)

    # 版本冲突 409 CONFLICT_VERSION
    conflict_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        json={"expectedVersion": 99, "tags": ["delay"]},
    )
    assert conflict_tag.status_code == 409
    assert conflict_tag.json()["code"] == ErrorCode.CONFLICT_VERSION

    conflict_res = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        json={"expectedVersion": 99, "reason": "错版本"},
    )
    assert conflict_res.status_code == 409
    assert conflict_res.json()["code"] == ErrorCode.CONFLICT_VERSION

    # open -> tagged (version 1 -> 2)
    tagged = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        json={"expectedVersion": 1, "tags": ["delay", "carrier"]},
    )
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["status"] == "tagged"
    assert tagged.json()["version"] == 2
    assert tagged.json()["tags"] == ["delay", "carrier"]

    # tagged -> resolved (version 2 -> 3)
    resolved = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        json={"expectedVersion": 2, "reason": "已联系物流重新派送"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["version"] == 3
    assert resolved.json()["resolutionNote"] == "已联系物流重新派送"

    # 已关闭异常重复 tag / resolve -> 409 ILLEGAL_TRANSITION
    re_tag = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        json={"expectedVersion": 3, "tags": ["another"]},
    )
    assert re_tag.status_code == 409
    assert re_tag.json()["code"] == ErrorCode.ILLEGAL_TRANSITION

    re_resolve = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        json={"expectedVersion": 3, "reason": "再次关闭"},
    )
    assert re_resolve.status_code == 409
    assert re_resolve.json()["code"] == ErrorCode.ILLEGAL_TRANSITION


def test_sales_exception_ai_risk_tiers_undo_and_daily_summary(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "AI撤销测试店")
    wh_id = _seed_warehouse(api_engine, "AI撤销测试仓")
    _, exc_id = _seed_order_and_exception(api_engine, store_id=store_id, warehouse_id=wh_id)

    human, _ = _create_user_principal(
        api_engine,
        role=Role.ADMIN.value,
        permissions=(("agent_suggestion:create", "allow"), ("agent_suggestion:read", "allow")),
    )
    agent = Principal(
        user_id=human.user_id,
        roles=human.roles,
        actor_type=ActorType.AGENT,
        agent_id="sales-exc-agent",
        on_behalf_of=human.user_id,
        delegation_id="dlg-exc-1",
        channel="mcp",
    )

    # 1. AI 直接执行 tag (low, version 1 -> 2)
    _switch_principal(json_client, monkeypatch, agent)
    tag_resp = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/tag",
        headers={"Idempotency-Key": "ag-exc-tag-1", "X-Request-ID": "req-exc-tag-1"},
        json={"expectedVersion": 1, "tags": ["lost", "high_value"]},
    )
    assert tag_resp.status_code == 200, tag_resp.text
    tag_undo_id = tag_resp.json()["undoId"]
    assert tag_resp.json()["status"] == "tagged"
    assert tag_resp.json()["version"] == 2

    # 2. AI 直接执行 resolve (medium, version 2 -> 3)
    res_resp = json_client.post(
        f"/api/v1/sales/exceptions/{exc_id}/resolve",
        headers={"Idempotency-Key": "ag-exc-res-1", "X-Request-ID": "req-exc-res-1"},
        json={"expectedVersion": 2, "comment": "AI 核实仓库已补发"},
    )
    assert res_resp.status_code == 200, res_resp.text
    res_undo_id = res_resp.json()["undoId"]
    assert res_resp.json()["status"] == "resolved"
    assert res_resp.json()["version"] == 3

    # 3. 真人查看每日摘要(medium 动作进每日摘要, low 不进)
    _switch_principal(json_client, monkeypatch, human)
    summary = json_client.get("/api/v1/agent/daily-summary")
    assert summary.status_code == 200
    assert summary.json()["count"] == 1
    assert summary.json()["items"][0]["action"] == "OrderException.resolve"

    # 4. 撤销 resolve (version 3 -> 4), 恢复 status="tagged", tags, resolutionNote=None
    undone_res = json_client.post(f"/api/v1/agent/suggestions/{res_undo_id}/undo")
    assert undone_res.status_code == 200, undone_res.text
    assert undone_res.json()["undone"] is True
    with Session(api_engine) as fresh:
        row = fresh.get(OrderException, exc_id)
        assert row is not None
        assert row.status == "tagged"
        assert row.tags_json == ["lost", "high_value"]
        assert row.resolution_note is None
        assert row.version == 4
        # tag_undo_id 因版本已推进到 4, 不可再撤销 -> 409 CONFLICT_VERSION
        assert json_client.post(f"/api/v1/agent/suggestions/{tag_undo_id}/undo").status_code == 409

    # 5. 新建异常仅做 AI tag 后撤销 -> 完整恢复 status="open", tags_json=[]
    _, exc2_id = _seed_order_and_exception(api_engine, store_id=store_id, warehouse_id=wh_id)
    _switch_principal(json_client, monkeypatch, agent)
    tag2 = json_client.post(
        f"/api/v1/sales/exceptions/{exc2_id}/tag",
        headers={"Idempotency-Key": "ag-exc-tag-2"},
        json={"expectedVersion": 1, "tags": ["delay"]},
    )
    assert tag2.status_code == 200
    tag2_undo_id = tag2.json()["undoId"]

    _switch_principal(json_client, monkeypatch, human)
    undone_tag2 = json_client.post(f"/api/v1/agent/suggestions/{tag2_undo_id}/undo")
    assert undone_tag2.status_code == 200, undone_tag2.text
    with Session(api_engine) as fresh:
        row2 = fresh.get(OrderException, exc2_id)
        assert row2 is not None
        assert row2.status == "open"
        assert row2.tags_json == []
        assert row2.resolution_note is None
        assert row2.version == 3

    # 撤销恢复为 open 后, 仍可按当前版本号继续正常 resolve
    re_resolve = json_client.post(
        f"/api/v1/sales/exceptions/{exc2_id}/resolve",
        json={"expectedVersion": 3, "reason": "撤销后人工二次确认关闭"},
    )
    assert re_resolve.status_code == 200, re_resolve.text
    assert re_resolve.json()["status"] == "resolved"
    assert re_resolve.json()["version"] == 4

    with Session(api_engine) as fresh:
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AgentUndo)
                .where(AgentUndo.entity_type == "OrderException")
            )
            == 4
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "OrderException",
                    EntityEvent.event_type == "order_exception.resolved",
                )
            )
            == 2
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "OrderException",
                    EntityEvent.event_type == "notification.daily_summary",
                )
            )
            == 2
        )


def test_sales_exception_idempotency_and_fresh_session_audit(
    api_database: str, monkeypatch
) -> None:
    app = create_app(api_database)
    api_engine = app.state.database_engine
    try:
        store_id = _seed_store(api_engine, "幂等审计测试店")
        _, exc_a = _seed_order_and_exception(api_engine, store_id=store_id, order_no="IDEM-A")
        _, exc_b = _seed_order_and_exception(api_engine, store_id=store_id, order_no="IDEM-B")

        user_a, _ = _create_user_principal(
            api_engine,
            role="store_operator",
            permissions=(("sales_order:read", "allow"), ("sales_order:write", "allow")),
        )
        user_b, _ = _create_user_principal(
            api_engine,
            role="store_operator",
            permissions=(("sales_order:read", "allow"), ("sales_order:write", "allow")),
        )
        with Session(api_engine) as session, session.begin():
            session.add_all(
                [
                    UserStoreGrant(
                        user_id=user_a.user_id,
                        store_id=store_id,
                        granted_by=user_a.user_id,
                        granted_at=datetime.now(UTC),
                    ),
                    UserStoreGrant(
                        user_id=user_b.user_id,
                        store_id=store_id,
                        granted_by=user_b.user_id,
                        granted_at=datetime.now(UTC),
                    ),
                ]
            )

        agent_a = Principal(
            user_id=user_a.user_id,
            roles=user_a.roles,
            actor_type=ActorType.AGENT,
            agent_id="exc-agent-a",
            on_behalf_of=user_a.user_id,
            channel="mcp",
        )
        agent_b = Principal(
            user_id=user_b.user_id,
            roles=user_b.roles,
            actor_type=ActorType.AGENT,
            agent_id="exc-agent-b",
            on_behalf_of=user_b.user_id,
            channel="mcp",
        )

        req_id = f"req-exc-{uuid4().hex[:8]}"
        body_a = {"expectedVersion": 1, "reason": "核验完结"}

        with TestClient(app) as json_client:
            # 1. 同人同键同体回放
            _switch_principal(json_client, monkeypatch, agent_a)
            first = json_client.post(
                f"/api/v1/sales/exceptions/{exc_a}/resolve",
                headers={"Idempotency-Key": "exc-idem-1", "X-Request-ID": req_id},
                json=body_a,
            )
            assert first.status_code == 200, first.text
            replay = json_client.post(
                f"/api/v1/sales/exceptions/{exc_a}/resolve",
                headers={"Idempotency-Key": "exc-idem-1"},
                json=body_a,
            )
            assert replay.status_code == 200
            assert replay.json() == first.json()

            # 2. 同人同键不同体 -> 409 冲突
            mismatch = json_client.post(
                f"/api/v1/sales/exceptions/{exc_a}/resolve",
                headers={"Idempotency-Key": "exc-idem-1"},
                json={"expectedVersion": 1, "reason": "另一个处理说明"},
            )
            assert mismatch.status_code == 409
            assert mismatch.json()["code"] in {
                ErrorCode.IDEMPOTENCY_CONFLICT,
                ErrorCode.IDEMPOTENCY_REPLAY_MISMATCH,
            }

            # 3. 他人同键各自独立执行
            _switch_principal(json_client, monkeypatch, agent_b)
            other = json_client.post(
                f"/api/v1/sales/exceptions/{exc_b}/resolve",
                headers={"Idempotency-Key": "exc-idem-1"},
                json=body_a,
            )
            assert other.status_code == 200, other.text
            assert other.json()["id"] == str(exc_b)
            assert other.json()["id"] != first.json()["id"]

            # 4. 撤权后同键回放 -> 404
            with Session(api_engine) as session, session.begin():
                overrides = list(
                    session.scalars(
                        select(IamPermissionOverride).where(
                            IamPermissionOverride.user_id == user_a.user_id
                        )
                    )
                )
                for ov in overrides:
                    session.delete(ov)
            _switch_principal(json_client, monkeypatch, agent_a)
            revoked = json_client.post(
                f"/api/v1/sales/exceptions/{exc_a}/resolve",
                headers={"Idempotency-Key": "exc-idem-1"},
                json=body_a,
            )
            assert revoked.status_code == 404

        # 5. 全新 Session 验证 AuditLog (actor_type / on_behalf_of / request_id) 与 EntityVersion
        with Session(api_engine) as fresh:
            audit = fresh.get(AuditLog, UUID(first.json()["auditLogId"]))
            assert audit is not None
            assert audit.action == "OrderException.resolve"
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(user_a.user_id)
            assert audit.request_id == req_id

            ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "OrderException",
                    EntityVersion.entity_id == str(exc_a),
                    EntityVersion.version == 2,
                )
            )
            assert ver is not None
            assert ver.actor_type == "agent"
            assert ver.on_behalf_of == user_a.user_id
            assert ver.before_json["status"] == "open"
            assert ver.after_json["status"] == "resolved"
            assert ver.after_json["resolutionNote"] == "核验完结"
    finally:
        api_engine.dispose()
