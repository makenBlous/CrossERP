"""FIX-3: 目录风险前缀与权限列表契约. 旧加载器必须在这些断言上失败."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from crosserp.api import install_api
from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.migrate import upgrade_head
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.ontology.catalog import load_catalog, validate_catalog
from crosserp.platform.dispatcher import _catalog_permission
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.principal import ActorType, Principal, get_principal

_DESIGN = Path("docs/design/08/ontology-entities.yaml")
_COPY = Path("src/crosserp/ontology/catalog/ontology-entities.yaml")
_OPENAPI = Path("docs/design/08/openapi-draft.yaml")
_MEDIUM_TEXT = "中：自动执行，可撤销；不设次数限额；事后只进每日一条站内摘要，不弹窗不推送"  # noqa: RUF001

# 已核实错误样例: 加载结果必须等于 OpenAPI riskTier, 不能按自主等级兜底.
_VERIFIED_OPENAPI_RISK = {
    "Sku.create": "medium",
    "Warehouse.create": "medium",
    "IngestBatch.project": "medium",
    "ReplenishmentPlan.create": "low",
    "Notification.read": "low",
}

# 六个列表权限动作. 成员和顺序都要保留, 不能 str(list).
_LIST_PERMISSIONS = {
    "IngestBatch.list": ("advertisement:read", "integration:read"),
    "IngestBatch.create": (
        "advertisement:import",
        "attendance:write",
        "integration:import",
        "journal_entry:create",
    ),
    "LedgerView.list": ("purchase_receipt:read", "report:read", "stock_ledger:report"),
    "AccountingPeriod.list": ("period_closing_voucher:cancel", "period_closing_voucher:read"),
    "KnowledgePage.list": ("document:approve", "document:read"),
    "KnowledgePage.get": ("authenticated", "document:read"),
}

# D1 定稿: IngestBatch.create 多投影风险冲突, 目录定为 medium.
# 各投影仍按 OpenAPI 原值核对, 不许改成 medium 来掩盖冲突.
_INGEST_CREATE_OPENAPI_RISK = {
    ("POST", "/api/v1/finance/imports"): "medium",
    ("POST", "/api/v1/accounting/opening/imports"): "high",
    ("POST", "/api/v1/ads/imports"): "medium",
    ("POST", "/api/v1/hr/attendance/imports"): "critical",
    ("POST", "/api/v1/integrations/imports"): "medium",
}

# OpenAPI 有、目录无. 本块不补实体, 只显式记录, 不许在比对里跳过.
_MISSING_CATALOG_ACTION = ("GET", "/api/v1/health", "Health.read", "none", "public")


def _raw_action(action_id: str) -> dict[str, object]:
    payload = yaml.safe_load(_DESIGN.read_text(encoding="utf-8"))
    for entity in payload["entityTypes"]:
        for action in entity["actions"]:
            if action["id"] == action_id:
                return action
    raise AssertionError(action_id)


def _openapi_operations() -> list[tuple[str, str, str, str, str]]:
    spec = yaml.safe_load(_OPENAPI.read_text(encoding="utf-8"))
    rows: list[tuple[str, str, str, str, str]] = []
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            extra = operation["x-crosserp"]
            rows.append(
                (
                    method.upper(),
                    path,
                    extra["action"],
                    extra["riskTier"],
                    extra["permission"],
                )
            )
    return rows


def test_verified_samples_match_openapi_risk() -> None:
    catalog = load_catalog()
    for action_id, risk in _VERIFIED_OPENAPI_RISK.items():
        assert catalog.action_by_id[action_id].risk_tier == risk


def test_list_permissions_keep_each_member() -> None:
    catalog = load_catalog()
    assert len(_LIST_PERMISSIONS) == 6
    for action_id, members in _LIST_PERMISSIONS.items():
        permission = catalog.action_by_id[action_id].permission
        assert type(permission) is tuple
        assert permission == members
        assert catalog.action_by_id["Sku.create"].permission == "item:create"


def test_endpoint_permission_must_belong_to_catalog_set() -> None:
    for action_id, members in _LIST_PERMISSIONS.items():
        for member in members:
            assert _catalog_permission(action_id, member) == member
        with pytest.raises(APIError) as error:
            _catalog_permission(action_id, "item:create")
        assert error.value.code is ErrorCode.VALIDATION_FAILED
        assert error.value.details["permission"] == "item:create"
        assert error.value.details["action"] == action_id


def test_scalar_permission_stays_catalog_string() -> None:
    assert _catalog_permission("Sku.create", "item:create") == "item:create"
    assert _catalog_permission("Store.update", "store:write") == "system:write"


def test_missing_catalog_action_is_not_silently_allowed() -> None:
    with pytest.raises(APIError) as error:
        _catalog_permission("Health.read", "public")
    assert error.value.code is ErrorCode.VALIDATION_FAILED
    assert error.value.details["action"] == "Health.read"
    assert error.value.details["permission"] == "public"


def test_unknown_and_garbled_risk_fail_validation() -> None:
    payload = yaml.safe_load(_DESIGN.read_text(encoding="utf-8"))
    payload["entityTypes"][0]["actions"][0]["riskTier"] = "\ufffd中损坏前缀"
    with pytest.raises(ValueError, match="未知风险"):
        validate_catalog(payload)
    payload["entityTypes"][0]["actions"][0]["riskTier"] = "不存在的风险档"
    with pytest.raises(ValueError, match="未知风险"):
        validate_catalog(payload)


def test_ingest_batch_create_risk_is_medium_and_permissions_unchanged() -> None:
    assert _DESIGN.read_bytes() == _COPY.read_bytes()
    action = _raw_action("IngestBatch.create")
    assert action["riskTier"] == _MEDIUM_TEXT
    assert action["permission"] == list(_LIST_PERMISSIONS["IngestBatch.create"])
    assert load_catalog().action_by_id["IngestBatch.create"].risk_tier == "medium"


def test_openapi_risk_matches_catalog_and_records_shared_action_conflict() -> None:
    catalog = load_catalog()
    projection_risk: dict[tuple[str, str], str] = {}
    missing: list[tuple[str, str, str, str, str]] = []
    for method, path, action, risk, permission in _openapi_operations():
        if action == "IngestBatch.create":
            projection_risk[(method, path)] = risk
            continue
        action_def = catalog.action_by_id.get(action)
        if action_def is None:
            missing.append((method, path, action, risk, permission))
            continue
        assert action_def.risk_tier == risk, (method, path, action, action_def.risk_tier, risk)
        declared = action_def.permission
        if type(declared) is tuple:
            assert permission in declared, (action, permission, declared)
        else:
            assert type(declared) is str
            assert declared == permission, (action, declared, permission)
    assert missing == [_MISSING_CATALOG_ACTION]
    assert projection_risk == _INGEST_CREATE_OPENAPI_RISK
    assert set(projection_risk.values()) == {"medium", "high", "critical"}
    create = catalog.action_by_id["IngestBatch.create"]
    assert create.risk_tier == "medium"
    assert create.permission == _LIST_PERMISSIONS["IngestBatch.create"]


def _agent_client(tmp_path: Path) -> tuple[TestClient, object]:
    url = sqlite_file_url(tmp_path / "fix3.db")
    upgrade_head(url)
    engine = make_engine(url)
    app = FastAPI()
    install_api(app, engine, file_storage=FileStorage(tmp_path / "files"))
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id=uuid4(),
        actor_type=ActorType.AGENT,
        agent_id="fix3-agent",
        on_behalf_of=uuid4(),
        channel="agent",
    )
    return TestClient(app), engine


def _action_payload(client: TestClient, action_id: str) -> dict[str, object]:
    response = client.get("/api/v1/ontology/actions", params={"q": action_id, "pageSize": 200})
    assert response.status_code == 200, response.text
    matches = [item for item in response.json()["items"] if item["id"] == action_id]
    assert len(matches) == 1
    return matches[0]


def test_actions_and_dry_run_use_mapped_risk(tmp_path: Path) -> None:
    client, engine = _agent_client(tmp_path)
    try:
        with client:
            samples = {
                "Sku.create": "medium",
                "Warehouse.create": "medium",
                "IngestBatch.project": "medium",
                "ReplenishmentPlan.create": "low",
                "Notification.read": "low",
                "IngestBatch.create": "medium",
                "Role.update": "critical",
            }
            for action_id, risk in samples.items():
                assert _action_payload(client, action_id)["riskTier"] == risk
            created = _action_payload(client, "IngestBatch.create")
            assert created["permission"] == list(_LIST_PERMISSIONS["IngestBatch.create"])
            medium = client.post("/api/v1/ontology/actions/Sku.create/dry-run", json={})
            assert medium.status_code == 200, medium.text
            assert medium.json()["wouldExecute"] is True
            assert medium.json()["decision"] == "execute"
            assert medium.json()["riskTier"] == "medium"
            critical = client.post("/api/v1/ontology/actions/Role.update/dry-run", json={})
            assert critical.status_code == 200, critical.text
            body = critical.json()
            assert body["wouldExecute"] is False
            assert body["decision"] == "reject"
            assert body["reason"] == "AI_AUTONOMY_CAPPED"
    finally:
        engine.dispose()
