"""映射规则版本服务。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.catalog.ingest import MappingRuleBody
from crosserp.db.schema import MappingRule
from crosserp.iam.scope import AllStores, store_contains
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import action_audit
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal


def apply_mapping_rule_update(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    rule_id = UUID(effect["entityId"])
    row = session.get(MappingRule, rule_id)
    if row is None:
        raise not_found()
    if row.version != effect["boundVersion"]:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": effect["boundVersion"], "actualVersion": row.version},
        )
    _require_rule_scope(permission_service, principal, row.body_json)
    body = MappingRuleBody.model_validate(effect["payload"]["body"])
    return save_mapping_rule_version(session, rule_id, body=body, principal=principal)


def mapping_rule_version(session: Session, entity_id: str) -> int:
    row = session.get(MappingRule, UUID(entity_id))
    if row is None:
        raise not_found()
    return row.version


def _require_rule_scope(
    permission_service: PermissionService, principal: Principal, body: Any
) -> None:
    scope = permission_service.store_scope(principal, "MappingRule")
    if "storeId" in body:
        allowed = store_contains(scope, UUID(str(body["storeId"])))
    else:
        allowed = isinstance(scope, AllStores)
    if not allowed:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围")


def save_mapping_rule_version(
    session: Session,
    rule_id: UUID,
    *,
    body: MappingRuleBody,
    principal: Principal,
) -> dict[str, Any]:
    """保存规则的新版本，并将旧版本标记为 superseded。"""  # noqa: RUF002
    current = session.get(MappingRule, rule_id)
    if current is None:
        raise not_found()
    if current.status != "active":
        raise APIError(ErrorCode.CONFLICT_VERSION, "映射规则版本已失效")

    now = datetime.now(UTC)
    before = {
        "id": str(current.id),
        "status": current.status,
        "ruleVersion": current.rule_version,
        "version": current.version,
    }
    next_version = _next_rule_version(session, current.rule_key)
    row = MappingRule(
        id=uuid4(),
        rule_key=current.rule_key,
        rule_version=next_version,
        kind=current.kind,
        body_json=body.model_dump(by_alias=True),
        status="active",
        verified=False,
        version=1,
        created_at=now,
        updated_at=now,
        created_by=principal.effective_user_id,
        on_behalf_of=principal.on_behalf_of,
    )
    current.status = "superseded"
    current.updated_at = now
    session.add(row)
    session.flush()
    after = {
        "id": str(current.id),
        "status": current.status,
        "ruleVersion": current.rule_version,
        "version": current.version,
        "successorId": str(row.id),
    }
    return {
        "id": str(row.id),
        "ruleKey": row.rule_key,
        "kind": row.kind,
        "ruleVersion": row.rule_version,
        "version": row.version,
        "body": row.body_json,
        "status": row.status,
        "verified": row.verified,
        "previousId": str(current.id),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": None if row.updated_at is None else row.updated_at.isoformat(),
        **action_audit(before=before, after=after),
    }


register_effect("MappingRule.update", apply_mapping_rule_update, mapping_rule_version)


def _next_rule_version(session: Session, rule_key: str) -> str:
    versions = session.scalars(
        select(MappingRule.rule_version).where(MappingRule.rule_key == rule_key)
    )
    numbers = [
        int(match.group(1)) for value in versions if (match := re.fullmatch(r"v(\d+)", value))
    ]
    return f"v{max(numbers, default=1) + 1}"


__all__ = ["save_mapping_rule_version"]
