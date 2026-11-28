from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from crosserp.api import install_api
from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.schemas import Money, PageParams
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.iam.service import IAMService
from crosserp.platform.dispatcher import (
    AutonomyDecision,
    RiskTier,
    can_ai_execute,
)
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import DefaultPermissionService, PermissionDenied
from crosserp.platform.principal import ActorType, Principal, get_principal
from tests.api.idempotency_support import replay_ad_hoc_write


class _UnitPermissionService:
    def require(self, principal, permission, _resource=None) -> None:
        if (
            permission not in {"public", "authenticated"}
            and permission not in principal.permissions
        ):
            raise APIError(ErrorCode.FORBIDDEN, "无权执行该操作")

    def data_scope_filter(self, _principal, _entity):
        return {}

    def warehouse_scope(self, _principal, _entity):
        from crosserp.iam.scope import ALL_WAREHOUSES

        return ALL_WAREHOUSES

    def current_permissions(self, principal):
        return principal.permissions


def test_money_and_pagination_use_camel_case() -> None:
    assert Money(amountMinor=12300, currency="CNY").model_dump(by_alias=True) == {
        "amountMinor": 12300,
        "currency": "CNY",
    }
    assert PageParams(pageSize=200).page_size == 200


def test_ai_risk_cap_and_dispatch_stage_order(api_engine) -> None:
    assert can_ai_execute(RiskTier.MEDIUM) is AutonomyDecision.EXECUTE
    assert can_ai_execute(RiskTier.HIGH) is AutonomyDecision.DRAFT_OR_APPROVAL
    assert can_ai_execute(RiskTier.CRITICAL) is AutonomyDecision.REJECT
    calls: list[str] = []
    session = Session(api_engine)
    dispatcher = make_action_dispatcher(
        session, _UnitPermissionService(), undo_restore=CATALOG_UNDO_RESTORE
    )
    dispatcher.hooks = {
        name: (lambda name=name, **_: calls.append(name)) for name in dispatcher.STAGES
    }
    dispatcher.dispatch(
        principal=Principal(user_id=None),
        permission="public",
        risk_tier=RiskTier.NONE,
        action="Health.read",
        business_action=lambda: calls.append("business"),
    )
    assert calls == [*dispatcher.STAGES[:5], "business", dispatcher.STAGES[6]]


def test_permission_denial_uses_not_found_status(engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    try:
        service = DefaultPermissionService(IAMService(engine))
        service.require(Principal(user_id=uuid4(), roles=frozenset({"viewer"})), "user:write")
    except PermissionDenied as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("permission check unexpectedly passed")
    finally:
        downgrade_base(url)


def test_permission_denied_by_iam_is_not_granted_by_role_name(engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    try:
        service = DefaultPermissionService(IAMService(engine))
        with pytest.raises(PermissionDenied) as denied:
            service.require(Principal(user_id=uuid4(), roles=frozenset({"viewer"})), "user:read")
        assert denied.value.status_code == 404
    finally:
        downgrade_base(url)


def test_idempotency_replays_and_rejects_different_body() -> None:
    with TemporaryDirectory(prefix="crosserp-api-") as directory:
        url = sqlite_file_url(Path(directory) / "api.db")
        upgrade_head(url)
        engine = make_engine(url)
        app = FastAPI()
        install_api(app, engine, file_storage=FileStorage(Path(directory) / "files"))
        router = APIRouter()
        caller = Principal(user_id=uuid4(), permissions=frozenset({"authenticated"}))

        @router.post("/echo")
        def echo(payload: dict[str, Any]) -> dict[str, Any]:
            return payload

        app.dependency_overrides[get_principal] = lambda: caller
        app.include_router(router, prefix="/api/v1", dependencies=[Depends(replay_ad_hoc_write)])
        with TestClient(app) as client:
            headers = {"Idempotency-Key": "api-test-key"}
            first = client.post("/api/v1/echo", json={"value": 1}, headers=headers)
            replay = client.post("/api/v1/echo", json={"value": 1}, headers=headers)
            conflict = client.post("/api/v1/echo", json={"value": 2}, headers=headers)
        engine.dispose()
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json() == {"value": 1}
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert conflict.json()["requestId"]


def test_agent_principal_keeps_human_identity() -> None:
    principal = Principal(
        user_id=None,
        actor_type=ActorType.AGENT,
        agent_id="agent-1",
        on_behalf_of=None,
    )
    assert principal.is_agent


def test_ai_mode_off_error_status_is_409() -> None:
    err = APIError(ErrorCode.AI_MODE_OFF, "off")
    assert err.status_code == 409


def test_permission_service_require_enforces_represented_permissions(engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    try:
        with Session(engine) as session, session.begin():
            admin_user = create_user(
                session,
                username=f"plat-{uuid4().hex[:10]}",
                password="Platform-test-password-123",
                roles=("admin",),
            )
            user_id = admin_user.id
        service = DefaultPermissionService(IAMService(engine))
        narrowed = Principal(
            user_id=uuid4(),
            actor_type=ActorType.AGENT,
            agent_id="agent-narrowed",
            on_behalf_of=user_id,
            represented_permissions=frozenset({"sales_order:read", "report:read"}),
        )
        service.require(narrowed, "sales_order:read")
        service.require(narrowed, "report.read")
        with pytest.raises(PermissionDenied) as denied:
            service.require(narrowed, "purchase_order:read")
        assert denied.value.status_code == 404
    finally:
        downgrade_base(url)
