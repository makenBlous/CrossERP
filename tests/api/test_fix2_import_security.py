"""FIX-2: 导入写入必须按产出店铺验范围. 重复文件不得交出他人批次."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.repo.imports import insert_import_batch
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    Issue,
    OrderLine,
    RawRow,
    Settlement,
    Store,
    UserStoreGrant,
)

_REPO = Path(__file__).resolve().parents[2]
_SAMPLE = _REPO / "samples" / "synthetic" / "amazon_us_2026-10-01_2026-10-14.tsv"
_PASSWORD = "test-password-123"
_HEADER = (
    "settlement-id\tsettlement-start-date\tsettlement-end-date\tdeposit-date\t"
    "total-amount\tcurrency\ttransaction-type\torder-id\tmerchant-order-id\t"
    "adjustment-id\tshipment-id\tmarketplace-name\tamount-type\tamount-description\t"
    "amount\tfulfillment-id\tposted-date\tposted-date-time\torder-item-code\t"
    "merchant-order-item-id\tmerchant-adjustment-item-id\tsku\tquantity-purchased\t"
    "promotion-id"
)


def _login(client: TestClient, username: str) -> str:
    response = client.post("/api/v1/auth/login", json={"username": username, "password": _PASSWORD})
    assert response.status_code == 200, response.text
    return str(client.cookies["crosserp_csrf"])


def _user(session: Session, username: str, *roles: Role):
    return create_user(session, username=username, password=_PASSWORD, roles=roles)


def _allow(session: Session, user_id: UUID, *permissions: str) -> None:
    now = datetime.now(UTC)
    session.add_all(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect="allow",
            reason="fix-2 import security",
            data_scopes=[],
            created_at=now,
        )
        for permission in permissions
    )


def _scope(user_id: UUID, store_ids: list[UUID]) -> IamDataScopeRule:
    return IamDataScopeRule(
        name=f"fix2-{user_id}",
        entity="*",
        scope_type="storeIds",
        values=[str(store_id) for store_id in store_ids],
        updated_by=user_id,
        updated_at=datetime.now(UTC),
    )


def _store(name: str, marketplace: str, currency: str) -> Store:
    return Store(
        id=uuid4(),
        platform="amazon",
        marketplace=marketplace,
        name=name,
        currency=currency,
    )


def _upload(
    client: TestClient,
    csrf: str,
    *,
    sample: Path = _SAMPLE,
    content: bytes | None = None,
    filename: str = "upload.tsv",
    idempotency_key: str | None = None,
):
    headers = {"X-CSRF-Token": csrf}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if content is None:
        payload = sample.read_bytes()
        filename = sample.name
    else:
        payload = content
    return client.post(
        "/api/v1/finance/imports",
        files={"file": (filename, payload, "text/tab-separated-values")},
        headers=headers,
    )


def _mixed_file() -> bytes:
    us = "SYN-MIX-US\t2026-10-01\t2026-10-14\t2026-10-16\t10.00\tUSD\t\t\t\t\t\tAmazon.com"
    de = "SYN-MIX-DE\t2026-10-01\t2026-10-14\t2026-10-16\t10,00\tEUR\t\t\t\t\t\tAmazon.de"
    padding = "\t" * 12
    return f"{_HEADER}\n{us}{padding}\n{de}{padding}\n".encode()


def _residue(session: Session) -> dict[str, int]:
    tables = (ImportBatch, Settlement, Store, AuditLog, AgentUndo, EntityVersion, RawRow, Issue)
    return {
        table.__tablename__: int(session.scalar(select(func.count()).select_from(table)) or 0)
        for table in tables
    }


def _importer(session: Session, username: str, store: Store) -> UUID:
    user = _user(session, username, Role.OPERATOR)
    _allow(
        session,
        user.id,
        "integration:import",
        "integration:read",
        "agent_suggestion:create",
    )
    session.add(store)
    session.add(_scope(user.id, [store.id]))
    return user.id


def test_import_rejects_file_whose_stores_are_outside_scope(
    json_client: TestClient, api_engine
) -> None:
    """只有店铺 A 时产出 Amazon.com 的文件必须 403, 且不留部分数据."""
    own = _store("自有店铺", "US", "USD")
    with Session(api_engine) as session, session.begin():
        _importer(session, "scope-a", own)
    csrf = _login(json_client, "scope-a")
    with Session(api_engine) as session:
        before = _residue(session)

    response = _upload(json_client, csrf)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "DATA_SCOPE_DENIED"

    with Session(api_engine) as session:
        assert _residue(session) == before
        assert session.scalar(select(Store).where(Store.name == "Amazon.com")) is None


def test_import_rejects_mixed_file_when_any_store_is_outside_scope(
    json_client: TestClient, api_engine
) -> None:
    allowed = _store("Amazon.com", "Amazon.com", "USD")
    with Session(api_engine) as session, session.begin():
        _importer(session, "scope-mixed", allowed)
        allowed_id = allowed.id
    csrf = _login(json_client, "scope-mixed")
    with Session(api_engine) as session:
        before = _residue(session)

    response = _upload(json_client, csrf, content=_mixed_file(), filename="mixed.tsv")
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "DATA_SCOPE_DENIED"

    with Session(api_engine) as session:
        assert _residue(session) == before
        assert session.get(Store, allowed_id) is not None
        assert session.scalar(select(Store).where(Store.name == "Amazon.de")) is None


def test_import_allows_file_when_every_produced_store_is_in_scope(
    json_client: TestClient, api_engine
) -> None:
    amazon = _store("Amazon.com", "Amazon.com", "USD")
    with Session(api_engine) as session, session.begin():
        _importer(session, "scope-hit", amazon)
        amazon_id = amazon.id
    csrf = _login(json_client, "scope-hit")

    response = _upload(json_client, csrf)
    assert response.status_code == 201, response.text
    batch_id = UUID(response.json()["batchId"])
    with Session(api_engine) as session:
        stores = set(
            session.scalars(
                select(Settlement.store_id).where(Settlement.source_batch_id == batch_id)
            )
        )
        assert stores == {amazon_id}


def test_other_user_cannot_take_or_undo_duplicate_file(json_client: TestClient, api_engine) -> None:
    own = _store("Amazon.com", "Amazon.com", "USD")
    other = _store("别人的店", "US", "USD")
    with Session(api_engine) as session, session.begin():
        owner = _user(session, "dup-owner", Role.OPERATOR)
        peer = _user(session, "dup-peer", Role.OPERATOR)
        for user in (owner, peer):
            _allow(
                session,
                user.id,
                "integration:import",
                "integration:read",
                "agent_suggestion:create",
            )
        session.add_all([own, other])
        now = datetime.now(UTC)
        session.add(
            IamDataScopeRule(
                name="owned-stores",
                entity="*",
                scope_type="ownedStores",
                values=[],
                updated_by=owner.id,
                updated_at=now,
            )
        )
        session.add_all(
            [
                UserStoreGrant(
                    user_id=owner.id,
                    store_id=own.id,
                    granted_by=owner.id,
                    granted_at=now,
                ),
                UserStoreGrant(
                    user_id=peer.id,
                    store_id=other.id,
                    granted_by=peer.id,
                    granted_at=now,
                ),
            ]
        )
    csrf1 = _login(json_client, "dup-owner")
    created = _upload(json_client, csrf1)
    assert created.status_code == 201, created.text
    body = created.json()
    batch_id = UUID(body["batchId"])
    undo_id = body["undoId"]
    with Session(api_engine) as session:
        original = session.get(ImportBatch, batch_id)
        assert original is not None
        status = original.status
        version = original.version
        audit_count = session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.target_id == str(batch_id))
        )
        version_count = int(
            session.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(EntityVersion.entity_id == str(batch_id))
            )
            or 0
        )

    csrf2 = _login(json_client, "dup-peer")
    repeated = _upload(json_client, csrf2)
    assert repeated.status_code == 404, repeated.text
    assert repeated.json()["code"] == "NOT_FOUND"
    assert str(batch_id) not in repeated.text
    assert undo_id not in repeated.text

    hidden = json_client.get(f"/api/v1/finance/imports/{batch_id}")
    assert hidden.status_code == 404, hidden.text
    undone = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undone.status_code == 404, undone.text

    with Session(api_engine) as session:
        batch = session.get(ImportBatch, batch_id)
        assert batch is not None
        assert batch.status == status
        assert batch.version == version
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.target_id == str(batch_id))
            )
            == audit_count
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(EntityVersion.entity_id == str(batch_id))
            )
            == version_count
        )
        undo = session.get(AgentUndo, UUID(undo_id))
        assert undo is not None
        assert undo.undone_at is None
        assert session.scalar(select(func.count()).select_from(ImportBatch)) == 1


def test_other_user_with_same_scope_still_cannot_undo(json_client: TestClient, api_engine) -> None:
    with Session(api_engine) as session, session.begin():
        owner = _user(session, "undo-owner", Role.OPERATOR)
        peer = _user(session, "undo-peer", Role.OPERATOR)
        for user in (owner, peer):
            _allow(
                session,
                user.id,
                "integration:import",
                "integration:read",
                "agent_suggestion:create",
            )
            session.add(
                IamDataScopeRule(
                    name=f"all-{user.id}",
                    entity="*",
                    scope_type="all",
                    values=[],
                    updated_by=user.id,
                    updated_at=datetime.now(UTC),
                )
            )
    csrf = _login(json_client, "undo-owner")
    created = _upload(json_client, csrf)
    assert created.status_code == 201, created.text
    batch_id = UUID(created.json()["batchId"])
    undo_id = created.json()["undoId"]

    _login(json_client, "undo-peer")
    undone = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undone.status_code == 404, undone.text
    with Session(api_engine) as session:
        batch = session.get(ImportBatch, batch_id)
        assert batch is not None
        assert batch.status == "done"
        assert batch.version == 1
        undo = session.get(AgentUndo, UUID(undo_id))
        assert undo is not None
        assert undo.undone_at is None


def test_create_records_real_before_and_catalog_reverse(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        user = _user(session, "before-real", Role.OPERATOR)
        _allow(
            session,
            user.id,
            "integration:import",
            "integration:read",
            "agent_suggestion:create",
        )
        session.add(
            IamDataScopeRule(
                name="all-before",
                entity="*",
                scope_type="all",
                values=[],
                updated_by=user.id,
                updated_at=datetime.now(UTC),
            )
        )
    csrf = _login(json_client, "before-real")
    created = _upload(json_client, csrf)
    assert created.status_code == 201, created.text
    body = created.json()
    batch_id = body["batchId"]
    with Session(api_engine) as session:
        version = session.scalar(select(EntityVersion).where(EntityVersion.entity_id == batch_id))
        undo = session.get(AgentUndo, UUID(body["undoId"]))
        assert version is not None
        assert undo is not None
        assert version.before_json != {"status": "superseded"}
        assert undo.undo_payload_json["before"] != {"status": "superseded"}
        assert undo.undo_payload_json["reverseAction"] == "IngestBatch.supersede"
        assert "IngestBatch.import" not in str(undo.undo_payload_json)

    undone = json_client.post(f"/api/v1/agent/suggestions/{body['undoId']}/undo")
    assert undone.status_code == 200, undone.text
    with Session(api_engine) as session:
        batch = session.get(ImportBatch, UUID(batch_id))
        assert batch is not None
        assert batch.status == "superseded"


def test_permission_failure_leaves_no_import_rows(json_client: TestClient, api_engine) -> None:
    with Session(api_engine) as session, session.begin():
        user = _user(session, "no-import-perm", Role.VIEWER)
        session.add(_scope(user.id, [uuid4()]))
    csrf = _login(json_client, "no-import-perm")
    with Session(api_engine) as session:
        before = _residue(session)
    response = _upload(json_client, csrf)
    assert response.status_code == 404, response.text
    with Session(api_engine) as session:
        assert _residue(session) == before


def test_replay_rechecks_permission(json_client: TestClient, api_engine) -> None:
    with Session(api_engine) as session, session.begin():
        user = _user(session, "replay-auth", Role.VIEWER)
        _allow(session, user.id, "integration:import", "integration:read")
        session.add(
            IamDataScopeRule(
                name="all-replay",
                entity="*",
                scope_type="all",
                values=[],
                updated_by=user.id,
                updated_at=datetime.now(UTC),
            )
        )
        user_id = user.id
    csrf = _login(json_client, "replay-auth")
    first = _upload(json_client, csrf, idempotency_key="replay-auth-key")
    assert first.status_code == 201, first.text
    with Session(api_engine) as session, session.begin():
        overrides = session.scalars(
            select(IamPermissionOverride).where(IamPermissionOverride.user_id == user_id)
        )
        for row in overrides:
            session.delete(row)
    again = _upload(json_client, csrf, idempotency_key="replay-auth-key")
    assert again.status_code == 404, again.text


def test_same_user_repeat_file_does_not_create_second_batch(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        user = _user(session, "dedup-owner", Role.OPERATOR)
        _allow(session, user.id, "integration:import", "integration:read")
        session.add(
            IamDataScopeRule(
                name="all-dedup",
                entity="*",
                scope_type="all",
                values=[],
                updated_by=user.id,
                updated_at=datetime.now(UTC),
            )
        )
    csrf = _login(json_client, "dedup-owner")
    first = _upload(json_client, csrf)
    assert first.status_code == 201, first.text
    second = _upload(json_client, csrf)
    assert second.status_code == 201, second.text
    assert second.json()["batchId"] == first.json()["batchId"]
    with Session(api_engine) as session:
        assert session.scalar(select(func.count()).select_from(ImportBatch)) == 1


def test_list_includes_batch_linked_only_by_order_line(json_client: TestClient, api_engine) -> None:
    visible = _store("订单店", "US", "USD")
    hidden = _store("隐藏订单店", "DE", "EUR")
    with Session(api_engine) as session, session.begin():
        user = _user(session, "list-order", Role.OPERATOR)
        _allow(session, user.id, "integration:read")
        session.add_all([visible, hidden])
        visible_batch = insert_import_batch(
            session,
            connector_id="test",
            connector_version="1",
            file_name="orders.tsv",
            file_sha256="a" * 64,
            imported_at=datetime.now(UTC),
        )
        hidden_batch = insert_import_batch(
            session,
            connector_id="test",
            connector_version="1",
            file_name="hidden-orders.tsv",
            file_sha256="b" * 64,
            imported_at=datetime.now(UTC),
        )
        visible_batch.status = "done"
        hidden_batch.status = "done"
        session.add(
            OrderLine(
                store_id=visible.id,
                platform_order_id="ORD-VISIBLE",
                order_item_id=None,
                platform_sku="SKU-V",
                qty=1,
                order_date=datetime.now(UTC),
                item_price=None,
                currency="USD",
                source_batch_id=visible_batch.id,
                raw_row_id=None,
            )
        )
        session.add(
            OrderLine(
                store_id=hidden.id,
                platform_order_id="ORD-HIDDEN",
                order_item_id=None,
                platform_sku="SKU-H",
                qty=1,
                order_date=datetime.now(UTC),
                item_price=None,
                currency="EUR",
                source_batch_id=hidden_batch.id,
                raw_row_id=None,
            )
        )
        session.add(_scope(user.id, [visible.id]))
        visible_id = str(visible_batch.id)
    _login(json_client, "list-order")
    response = json_client.get("/api/v1/finance/imports")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == visible_id


def test_unauthenticated_import_is_401(json_client: TestClient) -> None:
    with _SAMPLE.open("rb") as handle:
        response = json_client.post(
            "/api/v1/finance/imports",
            files={"file": (_SAMPLE.name, handle, "text/tab-separated-values")},
        )
    assert response.status_code == 401
    assert response.json()["code"] == "AUTH_REQUIRED"
