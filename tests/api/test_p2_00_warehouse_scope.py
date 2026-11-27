"""P2-00 仓库数据范围集成测试: 数据库授权、智能体收窄、未实现维度拒绝与正交性."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentWarehouseScope,
    IamDataScopeRule,
    IamRole,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.iam.scope import ALL_WAREHOUSES, AllStores, AllWarehouses
from crosserp.iam.service import IAMService
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal


@pytest.fixture
def scope_engine(tmp_path):
    url = sqlite_file_url(tmp_path / "p2_00_whscope.db")
    upgrade_head(url)
    engine = make_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()
        downgrade_base(url)


def _grant_warehouse(session: Session, user_id: UUID, warehouse_id: UUID, granted_by: UUID) -> None:
    session.add(
        UserWarehouseGrant(
            user_id=user_id,
            warehouse_id=warehouse_id,
            granted_by=granted_by,
            granted_at=datetime.now(UTC),
        )
    )


def test_warehouse_logistics_resolves_granted_warehouses_and_persists(scope_engine) -> None:
    wh_a, wh_b = uuid4(), uuid4()
    with Session(scope_engine) as session, session.begin():
        granter = create_user(session, username="wh-granter", password="Wh-test-password-123")
        user = create_user(session, username="wh-worker", password="Wh-test-password-123")
        session.add(
            UserRole(user_id=user.id, role="warehouse_logistics", granted_at=datetime.now(UTC))
        )
        _grant_warehouse(session, user.id, wh_a, granter.id)
        user_id = user.id

    with Session(scope_engine) as fresh:
        rows = list(
            fresh.scalars(
                select(UserWarehouseGrant.warehouse_id).where(UserWarehouseGrant.user_id == user_id)
            )
        )
        assert rows == [wh_a]

    perm = DefaultPermissionService(IAMService(scope_engine))
    principal = Principal(user_id=user_id, roles=frozenset({"warehouse_logistics"}))
    assert perm.warehouse_scope(principal, "Warehouse") == frozenset({wh_a})

    # 与 agent_warehouse_scope 交集收窄; 未写入 wh_b 不会越权返回
    with Session(scope_engine) as session, session.begin():
        session.add(AgentWarehouseScope(agent_id="wh-agent-narrow", warehouse_id=wh_a))
        session.add(AgentWarehouseScope(agent_id="wh-agent-narrow", warehouse_id=wh_b))
    agent_principal = Principal(
        user_id=user_id,
        roles=frozenset({"warehouse_logistics"}),
        actor_type=ActorType.AGENT,
        agent_id="wh-agent-narrow",
        on_behalf_of=user_id,
        channel="mcp",
    )
    assert perm.warehouse_scope(agent_principal, "Warehouse") == frozenset({wh_a})


def test_agent_warehouse_scope_without_rows_does_not_narrow_but_with_rows_intersects(
    scope_engine,
) -> None:
    wh_1, wh_2 = uuid4(), uuid4()
    with Session(scope_engine) as session, session.begin():
        owner = create_user(session, username="wh-owner", password="Wh-test-password-123")
        session.add(UserRole(user_id=owner.id, role="owner_manager", granted_at=datetime.now(UTC)))
        session.add(AgentWarehouseScope(agent_id="wh-agent-subset", warehouse_id=wh_1))
        owner_id = owner.id

    perm = DefaultPermissionService(IAMService(scope_engine))
    unrestricted_agent = Principal(
        user_id=owner_id,
        roles=frozenset({"owner_manager"}),
        actor_type=ActorType.AGENT,
        agent_id="wh-agent-no-rows",
        on_behalf_of=owner_id,
        channel="mcp",
    )
    subset_agent = Principal(
        user_id=owner_id,
        roles=frozenset({"owner_manager"}),
        actor_type=ActorType.AGENT,
        agent_id="wh-agent-subset",
        on_behalf_of=owner_id,
        channel="mcp",
    )
    restricted_human = Principal(user_id=owner_id, roles=frozenset({"owner_manager"}))

    assert perm.warehouse_scope(restricted_human, "InventoryDoc") == ALL_WAREHOUSES
    assert isinstance(perm.warehouse_scope(unrestricted_agent, "InventoryDoc"), AllWarehouses)
    assert perm.warehouse_scope(subset_agent, "InventoryDoc") == frozenset({wh_1})
    assert wh_2 not in perm.warehouse_scope(subset_agent, "InventoryDoc")  # type: ignore[operator]


def test_purchaser_hits_scope_dimension_unimplemented_403(scope_engine) -> None:
    wh = uuid4()
    with Session(scope_engine) as session, session.begin():
        granter = create_user(session, username="po-granter", password="Wh-test-password-123")
        purchaser = create_user(session, username="po-buyer", password="Wh-test-password-123")
        session.add(UserRole(user_id=purchaser.id, role="purchaser", granted_at=datetime.now(UTC)))
        _grant_warehouse(session, purchaser.id, wh, granter.id)
        purchaser_id = purchaser.id

    perm = DefaultPermissionService(IAMService(scope_engine))
    principal = Principal(user_id=purchaser_id, roles=frozenset({"purchaser"}))
    with pytest.raises(APIError) as exc_info:
        perm.warehouse_scope(principal, "PurchaseReceipt")
    assert exc_info.value.code is ErrorCode.DATA_SCOPE_DENIED
    assert exc_info.value.status_code == 403
    assert exc_info.value.details == {
        "rule": "SCOPE_DIMENSION_UNIMPLEMENTED",
        "dimensions": ["purchaseOrder"],
    }


def test_warehouse_scope_and_store_scope_are_orthogonal(scope_engine) -> None:
    wh_id = uuid4()
    with Session(scope_engine) as session, session.begin():
        granter = create_user(session, username="orth-granter", password="Wh-test-password-123")
        op = create_user(session, username="orth-op", password="Wh-test-password-123")
        wh_user = create_user(session, username="orth-wh", password="Wh-test-password-123")
        store = Store(
            id=uuid4(), platform="amazon", marketplace="US", name="orth-s", currency="USD"
        )
        session.add(store)
        session.flush()
        session.add(UserRole(user_id=op.id, role="store_operator", granted_at=datetime.now(UTC)))
        session.add(
            UserStoreGrant(
                user_id=op.id,
                store_id=store.id,
                granted_by=granter.id,
                granted_at=datetime.now(UTC),
            )
        )
        session.add(
            UserRole(user_id=wh_user.id, role="warehouse_logistics", granted_at=datetime.now(UTC))
        )
        _grant_warehouse(session, wh_user.id, wh_id, granter.id)
        op_id = op.id
        wh_user_id = wh_user.id
        store_id = store.id

    perm = DefaultPermissionService(IAMService(scope_engine))
    op_principal = Principal(user_id=op_id, roles=frozenset({"store_operator"}))
    wh_principal = Principal(user_id=wh_user_id, roles=frozenset({"warehouse_logistics"}))

    # store_operator 有店铺范围, 但仓库范围为空(不退化为 AllWarehouses)
    assert perm.store_scope(op_principal, "Sku") == frozenset({store_id})
    assert perm.warehouse_scope(op_principal, "Warehouse") == frozenset()

    # warehouse_logistics 有仓库范围, 但店铺范围仍为空(不退化为 AllStores, 也不报错)
    assert perm.warehouse_scope(wh_principal, "Warehouse") == frozenset({wh_id})
    assert perm.store_scope(wh_principal, "Sku") == frozenset()
    assert not isinstance(perm.store_scope(wh_principal, "Sku"), AllStores)


def test_role_warehouse_ids_rule_and_wildcard_fallback(scope_engine) -> None:
    wh_1, wh_2 = uuid4(), uuid4()
    with Session(scope_engine) as session, session.begin():
        user = create_user(session, username="rule-wh", password="Wh-test-password-123")
        role = IamRole(
            slug="custom_wh_role",
            name="自定义仓库角色",
            parent_ids=[],
            permissions={"warehouse:read": "allow"},
            data_scopes=[],
            is_active=True,
            is_template=False,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        session.add(role)
        session.flush()
        session.add_all(
            [
                IamDataScopeRule(
                    name="custom-wh-wildcard",
                    entity="*",
                    scope_type="warehouseIds",
                    values=[str(wh_1)],
                    role_id=role.id,
                    updated_at=datetime.now(UTC),
                ),
                IamDataScopeRule(
                    name="custom-wh-shipment",
                    entity="Shipment",
                    scope_type="warehouseIds",
                    values=[str(wh_2)],
                    role_id=role.id,
                    updated_at=datetime.now(UTC),
                ),
            ]
        )
        session.add(UserRole(user_id=user.id, role="custom_wh_role", granted_at=datetime.now(UTC)))
        user_id = user.id

    perm = DefaultPermissionService(IAMService(scope_engine))
    principal = Principal(user_id=user_id, roles=frozenset({"custom_wh_role"}))
    assert perm.warehouse_scope(principal, "Warehouse") == frozenset({wh_1})
    assert perm.warehouse_scope(principal, "Shipment") == frozenset({wh_2})
