from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.schema import AppUser, UserRole, UserWarehouseGrant
from crosserp.iam.scope import AllWarehouses
from crosserp.iam.service import IAMService
from crosserp.platform.principal import ActorType, Principal

DATA = json.loads(
    (Path(__file__).parent / "data" / "iam_route_matrix.json").read_text(encoding="utf8")
)


def test_all_21_roles_cover_all_35_routes_and_ai_cap(engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    service = IAMService(engine)
    rows = DATA["rows"]
    try:
        assert len({row["role"] for row in rows}) == 21
        assert len({(row["method"], row["path"]) for row in rows}) == 35
        for row in rows:
            user_id = uuid4()
            with Session(engine) as session, session.begin():
                session.add(
                    AppUser(
                        id=user_id,
                        username=f"matrix-{user_id.hex[:12]}",
                        display_name="IAM matrix",
                        password_hash="x",
                        is_active=True,
                        failed_logins=0,
                        locked_until=None,
                        password_changed_at=datetime.now(UTC),
                        must_change_password=False,
                        created_at=datetime.now(UTC),
                        permission_version=0,
                    )
                )
                session.add(
                    UserRole(user_id=user_id, role=row["role"], granted_at=datetime.now(UTC))
                )
            human = Principal(user_id=user_id, roles=frozenset({row["role"]}))
            allowed = service.effective_permission(
                user_id, row["permission"], principal=human
            ).allowed
            assert row["human"] == (200 if allowed else 404), row
            agent = Principal(
                user_id=user_id,
                roles=frozenset({row["role"]}),
                actor_type=ActorType.AGENT,
                agent_id="matrix",
                on_behalf_of=user_id,
            )
            if row["riskTier"] == "critical":
                assert row["aiOn"] == 403
            else:
                ai_allowed = service.effective_permission(
                    user_id, row["permission"], principal=agent
                ).allowed
                assert row["aiOn"] == (200 if ai_allowed else 404)
            assert row["aiOff"] == row["aiOn"]
    finally:
        downgrade_base(url)


_ALL_WAREHOUSE_ROLES = frozenset(
    {
        "owner_manager",
        "accountant",
        "finance_manager",
        "auditor_template",
        "admin",
        "operator",
        "finance",
        "viewer",
        "auditor",
    }
)
_EMPTY_WAREHOUSE_ROLES = frozenset(
    {"store_operator", "advertising", "customer_service", "external_viewer"}
)
_UNIMPLEMENTED_WAREHOUSE_ROLES: dict[str, list[str]] = {
    "purchaser": ["purchaseOrder"],
    "operations_manager": ["department"],
    "product_developer": ["skuCategory"],
    "cashier": ["paymentAccount"],
    "hr_admin": ["employees"],
    "employee": ["self"],
    "department_manager": ["department", "self"],
}


def test_all_21_roles_warehouse_scope_expectations(engine) -> None:
    """P2-00: 21 个角色模板与兼容角色的仓库范围、未实现维度拒绝逐个断言。"""
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    service = IAMService(engine)
    roles = sorted({row["role"] for row in DATA["rows"]})
    assert len(roles) == 21
    granted_wh = uuid4()
    try:
        for role_slug in roles:
            user_id = uuid4()
            with Session(engine) as session, session.begin():
                session.add(
                    AppUser(
                        id=user_id,
                        username=f"wh-matrix-{user_id.hex[:12]}",
                        display_name="IAM WH matrix",
                        password_hash="x",
                        is_active=True,
                        failed_logins=0,
                        locked_until=None,
                        password_changed_at=datetime.now(UTC),
                        must_change_password=False,
                        created_at=datetime.now(UTC),
                        permission_version=0,
                    )
                )
                session.add(UserRole(user_id=user_id, role=role_slug, granted_at=datetime.now(UTC)))
            principal = Principal(user_id=user_id, roles=frozenset({role_slug}))
            if role_slug in _ALL_WAREHOUSE_ROLES:
                assert isinstance(service.warehouse_scope(principal, "Warehouse"), AllWarehouses)
            elif role_slug in _EMPTY_WAREHOUSE_ROLES:
                assert service.warehouse_scope(principal, "Warehouse") == frozenset()
            elif role_slug == "warehouse_logistics":
                assert service.warehouse_scope(principal, "Warehouse") == frozenset()
                with Session(engine) as session, session.begin():
                    session.add(
                        UserWarehouseGrant(
                            user_id=user_id,
                            warehouse_id=granted_wh,
                            granted_by=user_id,
                            granted_at=datetime.now(UTC),
                        )
                    )
                assert service.warehouse_scope(principal, "Warehouse") == frozenset({granted_wh})
            elif role_slug in _UNIMPLEMENTED_WAREHOUSE_ROLES:
                with pytest.raises(APIError) as exc_info:
                    service.warehouse_scope(principal, "Warehouse")
                assert exc_info.value.code is ErrorCode.DATA_SCOPE_DENIED
                assert exc_info.value.status_code == 403
                assert exc_info.value.details == {
                    "rule": "SCOPE_DIMENSION_UNIMPLEMENTED",
                    "dimensions": _UNIMPLEMENTED_WAREHOUSE_ROLES[role_slug],
                }
            else:
                raise AssertionError(f"未覆盖的角色仓库范围断言: {role_slug}")
    finally:
        downgrade_base(url)
