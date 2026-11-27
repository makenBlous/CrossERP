"""FIX-5: 业务动作审计 before/after/diff 必须显式. 缺键不能补齐成成功审计."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.audit.diff import diff_json
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Brand,
    Bundle,
    Category,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    Store,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.platform.dispatcher import RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


class _Permissions:
    def require(self, principal: Principal, permission: str, _resource: object = None) -> None:
        if (
            permission not in {"public", "authenticated"}
            and permission not in principal.permissions
        ):
            raise APIError(ErrorCode.FORBIDDEN, "无权执行该操作")

    def data_scope_filter(self, _principal: Principal, _entity: str) -> dict[str, object]:
        return {}

    def current_permissions(self, principal: Principal) -> frozenset[str]:
        return principal.permissions

    def store_scope(self, _principal: Principal, _entity: str) -> object:
        from crosserp.iam.scope import AllStores

        return AllStores()

    def warehouse_scope(self, _principal: Principal, _entity: str) -> object:
        from crosserp.iam.scope import ALL_WAREHOUSES

        return ALL_WAREHOUSES


def _engine():
    directory = TemporaryDirectory()
    root = Path(directory.name)
    url = sqlite_file_url(root / "fix5.db")
    upgrade_head(url)
    return directory, make_engine(url)


def _dispatch_missing(
    session: Session, result: dict[str, object], *, payload: dict[str, object]
) -> None:
    entity_id = uuid4()

    def business_action() -> dict[str, object]:
        session.add(
            Store(
                id=entity_id,
                platform="amazon",
                marketplace="US",
                name="不应提交",
                currency="USD",
            )
        )
        session.flush()
        return result

    make_action_dispatcher(session, _Permissions(), undo_restore=CATALOG_UNDO_RESTORE).dispatch(
        principal=Principal(user_id=uuid4(), permissions=frozenset({"store:write"})),
        permission="store:write",
        risk_tier=RiskTier.HIGH,
        action="Store.update",
        entity="Store",
        entity_id=entity_id,
        payload=payload,
        request_id="fix5-missing",
        business_action=business_action,
    )


@pytest.mark.parametrize(
    ("result", "missing"),
    [
        ({"after": {"name": "new"}, "diff": []}, "before"),
        ({"before": {"name": "old"}, "diff": []}, "after"),
        ({"before": {"name": "old"}, "after": {"name": "new"}}, "diff"),
    ],
)
def test_missing_audit_field_errors_and_rolls_back(result: dict[str, object], missing: str) -> None:
    directory, engine = _engine()
    try:
        session = Session(engine)
        with pytest.raises(APIError) as caught, session.begin():
            _dispatch_missing(session, result, payload={"before": {"stolen": True}})
        assert caught.value.code is ErrorCode.VALIDATION_FAILED
        assert caught.value.details["missing"] == [missing]
        session.close()
        with Session(engine) as check:
            assert check.scalar(select(func.count()).select_from(Store)) == 0
            assert check.scalar(select(func.count()).select_from(EntityVersion)) == 0
            assert check.scalar(select(func.count()).select_from(AuditLog)) == 0
    finally:
        engine.dispose()
        directory.cleanup()


def test_explicit_none_before_is_not_filled_from_payload() -> None:
    directory, engine = _engine()
    try:
        session = Session(engine)
        entity_id = uuid4()
        after = {"name": "新建"}
        diff = diff_json(None, after)
        with session.begin():
            make_action_dispatcher(
                session, _Permissions(), undo_restore=CATALOG_UNDO_RESTORE
            ).dispatch(
                principal=Principal(user_id=uuid4(), permissions=frozenset({"store:write"})),
                permission="store:write",
                risk_tier=RiskTier.HIGH,
                action="Store.create",
                entity="Store",
                entity_id=entity_id,
                payload={"before": {"stolen": True}},
                request_id="fix5-none",
                business_action=lambda: {"before": None, "after": after, "diff": diff},
            )
        with Session(engine) as check:
            version = check.scalar(select(EntityVersion))
            assert version is not None
            assert version.before_json is None
            assert version.after_json == after
            assert version.diff_json == diff
            assert "stolen" not in str(version.before_json)
    finally:
        engine.dispose()
        directory.cleanup()


def _user(app, username: str, permissions: tuple[str, ...], *, agent: bool) -> Principal:
    with Session(app.state.database_engine) as session, session.begin():
        user = create_user(session, username=username, password="Fix5-test-password-123")
        now = datetime.now(UTC)
        session.add_all(
            IamPermissionOverride(
                user_id=user.id,
                permission=permission,
                effect="allow",
                reason="fix5",
                data_scopes=[],
                created_at=now,
            )
            for permission in permissions
        )
        session.add(
            IamDataScopeRule(
                name=f"{username}-stores",
                entity="*",
                scope_type="all",
                values=[],
                updated_by=user.id,
                updated_at=now,
            )
        )
        user_id = user.id
    if agent:
        return Principal(
            user_id=user_id,
            permissions=frozenset(permissions),
            actor_type=ActorType.AGENT,
            agent_id="fix5-agent",
            on_behalf_of=user_id,
            channel="mcp",
        )
    return Principal(user_id=user_id, permissions=frozenset(permissions))


def _version(engine, entity_id: str, action: str) -> EntityVersion:
    with Session(engine) as session:
        row = session.scalar(
            select(EntityVersion).where(
                EntityVersion.entity_id == entity_id,
                EntityVersion.action_id == action,
            )
        )
        assert row is not None
        session.expunge(row)
        return row


def _app(directory: Path):
    database = sqlite_file_url(directory / "routes.db")
    files = directory / "files"
    files.mkdir()
    return create_app(database, file_storage_dir=files)


def test_routes_write_real_create_update_status_and_delete_snapshots() -> None:
    with TemporaryDirectory() as raw:
        directory = Path(raw)
        app = _app(directory)
        principal = _user(
            app,
            "fix5-routes",
            (
                "brand:create",
                "brand:write",
                "brand:read",
                "item_group:create",
                "item:write",
                "item:delete",
                "agent_suggestion:create",
            ),
            agent=False,
        )
        app.dependency_overrides[get_principal] = lambda: principal
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/catalog/brands",
                json={"name": "旧名"},
                headers={
                    "X-Request-ID": "fix5-human-request",
                    "Idempotency-Key": "fix5-brand-create",
                },
            )
            assert created.status_code == 201, created.text
            brand_id = created.json()["id"]
            updated = client.patch(
                f"/api/v1/catalog/brands/{brand_id}",
                json={"name": "新名", "expectedVersion": 1},
                headers={
                    "X-Request-ID": "fix5-human-request",
                    "Idempotency-Key": "fix5-brand-update",
                },
            )
            assert updated.status_code == 200, updated.text
            undone = client.post(
                f"/api/v1/agent/suggestions/{updated.json()['undoId']}/undo",
                headers={"X-Request-ID": "fix5-undo-request"},
            )
            assert undone.status_code == 200, undone.text
            status = client.post(
                "/api/v1/catalog/brands/status",
                json={"ids": [brand_id], "active": False, "expectedVersion": 3},
                headers={
                    "X-Request-ID": "fix5-human-request",
                    "Idempotency-Key": "fix5-brand-status",
                },
            )
            assert status.status_code == 200, status.text
            category = client.post(
                "/api/v1/catalog/categories",
                json={"name": "类目甲"},
                headers={"X-Request-ID": "fix5-human-request", "Idempotency-Key": "fix5-category"},
            )
            assert category.status_code == 201, category.text
            bundle = client.post(
                "/api/v1/catalog/bundles",
                json={
                    "bundleSku": "FIX5-BUNDLE",
                    "components": [{"internalSku": "SKU-1", "qty": 1}],
                },
                headers={"X-Request-ID": "fix5-human-request", "Idempotency-Key": "fix5-bundle"},
            )
            assert bundle.status_code == 201, bundle.text
            deleted = client.post(
                "/api/v1/catalog/bundles/deactivate",
                json={"ids": [bundle.json()["id"]], "expectedVersion": 1},
                headers={
                    "X-Request-ID": "fix5-human-request",
                    "Idempotency-Key": "fix5-bundle-delete",
                },
            )
            assert deleted.status_code == 200, deleted.text
        engine = app.state.database_engine
        try:
            create_version = _version(engine, brand_id, "Brand.create")
            update_version = _version(engine, brand_id, "Brand.update")
            status_version = _version(engine, brand_id, "Brand.status")
            category_version = _version(engine, category.json()["id"], "Category.create")
            delete_version = _version(engine, bundle.json()["id"], "Bundle.deactivate")
            undo_version = _version(engine, brand_id, "AgentSuggestion.undo")

            assert create_version.before_json == {}
            assert create_version.after_json["name"] == "旧名"
            assert "undo" not in create_version.after_json
            assert create_version.diff_json == diff_json({}, create_version.after_json)
            assert update_version.before_json["name"] == "旧名"
            assert update_version.after_json["name"] == "新名"
            assert "undo" not in update_version.after_json
            assert any(
                item["path"] == "name" and item["change"] == "modified"
                for item in update_version.diff_json
            )
            assert status_version.before_json["active"] is True
            assert status_version.after_json["active"] is False
            assert status_version.diff_json == diff_json(
                status_version.before_json, status_version.after_json
            )
            assert category_version.before_json == {}
            assert category_version.after_json["name"] == "类目甲"
            assert "undo" not in category_version.after_json
            assert category_version.after_json != category.json()
            assert delete_version.before_json["active"] is True
            assert delete_version.after_json["active"] is False
            assert "status" not in delete_version.after_json
            assert undo_version.after_json["name"] == "旧名"
            assert undo_version.before_json["name"] == "新名"

            with Session(engine) as session:
                brand = session.get(Brand, UUID(brand_id))
                assert brand is not None and brand.name == "旧名" and brand.active is False
                assert session.get(Category, UUID(category.json()["id"])) is not None
                assert session.get(Bundle, UUID(bundle.json()["id"])).active is False
        finally:
            engine.dispose()


def test_route_audit_keeps_actor_on_behalf_of_and_request_id() -> None:
    with TemporaryDirectory() as raw:
        app = _app(Path(raw))
        principal = _user(
            app,
            "fix5-agent",
            ("brand:create", "brand:read"),
            agent=True,
        )
        app.dependency_overrides[get_principal] = lambda: principal
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/catalog/brands",
                json={"name": "代理品牌"},
                headers={
                    "X-Request-ID": "fix5-agent-request",
                    "Idempotency-Key": "fix5-agent-create",
                },
            )
            assert created.status_code == 201, created.text
        with Session(app.state.database_engine) as session:
            audit = session.scalar(select(AuditLog).where(AuditLog.action == "Brand.create"))
            version = session.scalar(
                select(EntityVersion).where(EntityVersion.action_id == "Brand.create")
            )
            assert audit is not None and version is not None
            assert audit.actor_type == "agent"
            assert version.actor_type == "agent"
            assert audit.on_behalf_of == str(principal.on_behalf_of)
            assert version.on_behalf_of == principal.on_behalf_of
            assert audit.request_id == "fix5-agent-request"
        app.state.database_engine.dispose()
