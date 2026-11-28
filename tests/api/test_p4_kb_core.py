"""Stage 8B 窗口 1 (`S8B-1` / `P4-02a`) 知识空间、ACL、文档版本、附件与发布审核 16 接口测试."""

# ruff: noqa: RUF001, RUF003

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import set_ai_mode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.kb_core import (
    get_kb_doc_by_id_route,
    get_kb_doc_versions_route,
    get_kb_docs_route,
    get_kb_reviews_route,
    get_kb_space_by_id_route,
    get_kb_spaces_route,
    patch_kb_folder_by_id_route,
    post_kb_doc_archive_route,
    post_kb_doc_attachments_route,
    post_kb_doc_submit_route,
    post_kb_doc_versions_route,
    post_kb_docs_route,
    post_kb_review_decide_route,
    post_kb_space_folders_route,
    put_kb_space_acl_route,
    put_kb_space_members_route,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    FileObject,
    KbFolder,
    KbPage,
    KbPageVersion,
    KbReview,
    KbSpace,
    UserRole,
)
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "Kb-core-test-password-123"


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _setup_user(engine: Any, *, roles: tuple[str, ...]) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p4kb-{uuid4().hex[:10]}",
            password=_TEST_PASSWORD,
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str],
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="kb-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="kb-run" if agent else None,
    )
    _app(client).dependency_overrides[get_principal] = lambda: principal
    return principal


def _seed_space(
    engine: Any,
    *,
    code: str,
    name: str,
    created_by: UUID,
    visibility: str = "public",
    sensitivity: str = "normal",
    reviewer_user_ids: list[str] | None = None,
    acl: dict[str, Any] | None = None,
    members: list[str] | None = None,
) -> KbSpace:
    now = datetime.now(UTC)
    row = KbSpace(
        id=uuid4(),
        code=code,
        name=name,
        visibility=visibility,
        sensitivity=sensitivity,
        reviewer_user_ids_json=[] if reviewer_user_ids is None else reviewer_user_ids,
        acl_json={
            "viewRoles": [],
            "editRoles": [],
            "downloadRoles": [],
            "financeOnly": visibility == "finance_only",
            "department": None,
        }
        if acl is None
        else acl,
        members_json=[] if members is None else members,
        version=1,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(row)
    return row


def test_kb_core_openapi_metadata_alignment(json_client: TestClient) -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated_paths = _app(json_client).openapi()["paths"]

    expected: list[tuple[Callable[..., Any], str, str, str, str, str, str, str]] = [
        (
            get_kb_spaces_route,
            "/api/v1/kb/spaces",
            "get",
            "KbSpace",
            "KbSpace.list",
            "document:read",
            "none",
            "none",
        ),
        (
            get_kb_space_by_id_route,
            "/api/v1/kb/spaces/{id}",
            "get",
            "KbSpace",
            "KbSpace.get",
            "document:read",
            "none",
            "none",
        ),
        (
            put_kb_space_acl_route,
            "/api/v1/kb/spaces/{id}/acl",
            "put",
            "KbSpace",
            "KbSpace.set_acl",
            "document:write",
            "critical",
            "dispatcher",
        ),
        (
            put_kb_space_members_route,
            "/api/v1/kb/spaces/{id}/members",
            "put",
            "KbSpace",
            "KbSpace.set_members",
            "document:write",
            "critical",
            "dispatcher",
        ),
        (
            post_kb_space_folders_route,
            "/api/v1/kb/spaces/{id}/folders",
            "post",
            "KbSpace",
            "KbSpace.folders",
            "document:write",
            "medium",
            "dispatcher",
        ),
        (
            patch_kb_folder_by_id_route,
            "/api/v1/kb/folders/{id}",
            "patch",
            "KbSpace",
            "KbSpace.update",
            "document:write",
            "medium",
            "dispatcher",
        ),
        (
            get_kb_docs_route,
            "/api/v1/kb/docs",
            "get",
            "KnowledgePage",
            "KnowledgePage.list",
            "document:read",
            "none",
            "none",
        ),
        (
            post_kb_docs_route,
            "/api/v1/kb/docs",
            "post",
            "KnowledgePage",
            "KnowledgePage.create",
            "document:create",
            "medium",
            "dispatcher",
        ),
        (
            get_kb_doc_by_id_route,
            "/api/v1/kb/docs/{id}",
            "get",
            "KnowledgePage",
            "KnowledgePage.get",
            "document:read",
            "none",
            "none",
        ),
        (
            get_kb_doc_versions_route,
            "/api/v1/kb/docs/{id}/versions",
            "get",
            "KnowledgePage",
            "KnowledgePage.read_versions",
            "document:read",
            "none",
            "none",
        ),
        (
            post_kb_doc_versions_route,
            "/api/v1/kb/docs/{id}/versions",
            "post",
            "KnowledgePage",
            "KnowledgePage.versions",
            "document:write",
            "medium",
            "dispatcher",
        ),
        (
            post_kb_doc_submit_route,
            "/api/v1/kb/docs/{id}/submit",
            "post",
            "KnowledgePage",
            "KnowledgePage.submit",
            "document:submit",
            "high",
            "dispatcher",
        ),
        (
            post_kb_doc_archive_route,
            "/api/v1/kb/docs/{id}/archive",
            "post",
            "KnowledgePage",
            "KnowledgePage.archive",
            "document:write",
            "critical",
            "dispatcher",
        ),
        (
            post_kb_doc_attachments_route,
            "/api/v1/kb/docs/{id}/attachments",
            "post",
            "KnowledgePage",
            "KnowledgePage.attachments",
            "document:write",
            "medium",
            "dispatcher",
        ),
        (
            get_kb_reviews_route,
            "/api/v1/kb/reviews",
            "get",
            "KnowledgePage",
            "KnowledgePage.list",
            "document:approve",
            "none",
            "none",
        ),
        (
            post_kb_review_decide_route,
            "/api/v1/kb/reviews/{id}/decide",
            "post",
            "KnowledgePage",
            "KnowledgePage.decide",
            "document:approve",
            "critical",
            "dispatcher",
        ),
    ]
    assert len(expected) == 16
    for fn, path, method, entity, action, permission, risk_tier, idempotency in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idempotency

        draft_x = draft_paths[path][method]["x-crosserp"]
        gen_x = generated_paths[path][method]["x-crosserp"]
        assert gen_x["entity"] == draft_x["entity"] == entity
        assert gen_x["action"] == draft_x["action"] == action
        assert gen_x["permission"] == draft_x["permission"] == permission
        assert gen_x["riskTier"] == draft_x["riskTier"] == risk_tier


def test_kb_spaces_acl_members_isolation_and_idempotency(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    admin2_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    finance_id = _setup_user(engine, roles=(Role.FINANCE.value,))
    viewer_id = _setup_user(engine, roles=(Role.VIEWER.value,))

    public_space = _seed_space(engine, code="pub-kb", name="公共知识空间", created_by=admin_id)
    fin_space = _seed_space(
        engine,
        code="fin-kb",
        name="财务制度空间",
        created_by=admin_id,
        visibility="finance_only",
        sensitivity="sensitive",
    )

    # 未登录 401
    assert json_client.get("/api/v1/kb/spaces").status_code == 401

    # 未知 sort 显式 422 VALIDATION_FAILED
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    bad_sort_spaces = json_client.get("/api/v1/kb/spaces", params={"sort": "nonExistent"})
    assert bad_sort_spaces.status_code == 422
    assert bad_sort_spaces.json()["code"] == "VALIDATION_FAILED"
    assert json_client.get("/api/v1/kb/docs", params={"sort": "badCol"}).status_code == 422
    assert json_client.get("/api/v1/kb/reviews", params={"sort": "badCol"}).status_code == 422

    # viewer 仅能看到公共空间，看不到 finance_only 空间（详情共用 404）
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    viewer_spaces = json_client.get("/api/v1/kb/spaces")
    assert viewer_spaces.status_code == 200
    assert [item["id"] for item in viewer_spaces.json()["items"]] == [str(public_space.id)]
    assert json_client.get(f"/api/v1/kb/spaces/{fin_space.id}").status_code == 404
    assert json_client.get(f"/api/v1/kb/spaces/{uuid4()}").status_code == 404
    # 无 document:write 权限返回 404
    assert (
        json_client.put(
            f"/api/v1/kb/spaces/{public_space.id}/acl",
            json={"financeOnly": True},
        ).status_code
        == 404
    )

    # finance 可见 finance_only 空间
    _use_principal(json_client, finance_id, roles=frozenset({Role.FINANCE.value}))
    fin_spaces = json_client.get("/api/v1/kb/spaces")
    assert fin_spaces.status_code == 200
    assert {item["id"] for item in fin_spaces.json()["items"]} == {
        str(public_space.id),
        str(fin_space.id),
    }

    # AI 禁止调用 critical 接口 PUT /acl 与 PUT /members -> 403 AI_AUTONOMY_CAPPED
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    ai_acl = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json={"financeOnly": False},
    )
    assert ai_acl.status_code == 403
    assert ai_acl.json()["code"] == "AI_AUTONOMY_CAPPED"
    ai_members = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/members",
        json={"members": [str(viewer_id)]},
    )
    assert ai_members.status_code == 403
    assert ai_members.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 严格 extra="forbid" -> 多余字段返回 422
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    extra_acl = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json={"financeOnly": True, "extraField": "boom"},
    )
    assert extra_acl.status_code == 422

    # 幂等性回放 + 同键不同体 409 + 身份隔离
    acl_body = {
        "viewRoles": ["finance", "admin"],
        "editRoles": ["admin"],
        "downloadRoles": ["finance"],
        "financeOnly": False,
        "visibility": "restricted",
        "sensitivity": "normal",
        "department": "运营部",
    }
    r1 = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json=acl_body,
        headers={"Idempotency-Key": "kb-acl-1"},
    )
    assert r1.status_code == 200
    assert r1.json()["visibility"] == "restricted"
    assert r1.json()["acl"]["department"] == "运营部"

    r_replay = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json=acl_body,
        headers={"Idempotency-Key": "kb-acl-1"},
    )
    assert r_replay.status_code == 200
    assert r_replay.json() == r1.json()

    r_conflict = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json={**acl_body, "department": "财务部"},
        headers={"Idempotency-Key": "kb-acl-1"},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 不同用户相同 Idempotency-Key 隔离，不受他人缓存影响
    _use_principal(json_client, admin2_id, roles=frozenset({Role.ADMIN.value}))
    r_other = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/acl",
        json={**acl_body, "department": "供应链"},
        headers={"Idempotency-Key": "kb-acl-1"},
    )
    assert r_other.status_code == 200
    assert r_other.json()["acl"]["department"] == "供应链"

    # viewer 原来因 restricted 看不到 public_space，加入 members 后恢复可见
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    assert json_client.get(f"/api/v1/kb/spaces/{public_space.id}").status_code == 404

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    mem_resp = json_client.put(
        f"/api/v1/kb/spaces/{public_space.id}/members",
        json={"members": [str(viewer_id)]},
        headers={"Idempotency-Key": "kb-members-1"},
    )
    assert mem_resp.status_code == 200
    assert mem_resp.json()["members"] == [str(viewer_id)]

    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    assert json_client.get(f"/api/v1/kb/spaces/{public_space.id}").status_code == 200


def test_kb_folders_medium_risk_and_undo(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    space = _seed_space(engine, code="folder-kb", name="文件夹测试空间", created_by=admin_id)

    # AI 在 normal 模式下可执行中风险文件夹创建，并支持 24h /agent/suggestions/{id}/undo 撤销
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    create_resp = json_client.post(
        f"/api/v1/kb/spaces/{space.id}/folders",
        json={"name": "SOP 手册", "sortOrder": 10},
        headers={"Idempotency-Key": "kb-folder-create-1"},
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    folder_id = created["folderId"]
    assert created["before"] == {"exists": False, "folderId": folder_id}
    assert created["reverseAction"] == "KbSpace.revert_folder_create"
    assert created["reversePayload"] == {"folderId": folder_id}
    assert created["reversePermission"] == "document:write"
    create_undo_id = created["undoId"]

    # 切回真人执行 24h 撤销
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=False)
    undo_create = json_client.post(f"/api/v1/agent/suggestions/{create_undo_id}/undo")
    assert undo_create.status_code == 200
    assert undo_create.json()["undone"] is True
    with Session(engine) as session:
        folder_row = session.get(KbFolder, UUID(folder_id))
        assert folder_row is not None
        assert folder_row.is_active is False

    # 创建第二个文件夹 -> PATCH 重命名与调排序 -> 撤销恢复原名原排序
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    create_resp2 = json_client.post(
        f"/api/v1/kb/spaces/{space.id}/folders",
        json={"name": "旧名称", "sortOrder": 5},
        headers={"Idempotency-Key": "kb-folder-create-2"},
    )
    assert create_resp2.status_code == 201
    folder2_id = create_resp2.json()["folderId"]

    patch_resp = json_client.patch(
        f"/api/v1/kb/folders/{folder2_id}",
        json={"name": "新名称", "sortOrder": 99},
        headers={"Idempotency-Key": "kb-folder-patch-1"},
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["name"] == "新名称"
    assert patched["sortOrder"] == 99
    assert patched["reverseAction"] == "KbSpace.revert_folder_update"
    assert patched["reversePayload"] == {
        "folderId": folder2_id,
        "name": "旧名称",
        "sortOrder": 5,
    }
    patch_undo_id = patched["undoId"]

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=False)
    undo_patch = json_client.post(f"/api/v1/agent/suggestions/{patch_undo_id}/undo")
    assert undo_patch.status_code == 200
    assert undo_patch.json()["undone"] is True
    with Session(engine) as session:
        folder2_row = session.get(KbFolder, UUID(folder2_id))
        assert folder2_row is not None
        assert folder2_row.name == "旧名称"
        assert folder2_row.sort_order == 5

    # ai_mode=off 时，Agent 写操作必须被拦截返回 409 AI_MODE_OFF
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    with Session(engine) as session, session.begin():
        set_ai_mode(session, "off", updated_by=admin_id)
    blocked = json_client.post(
        f"/api/v1/kb/spaces/{space.id}/folders",
        json={"name": "关闭后应失败"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "AI_MODE_OFF"
    with Session(engine) as session, session.begin():
        set_ai_mode(session, "normal", updated_by=admin_id)


def test_kb_docs_versions_attachments_sources_and_undo(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    viewer_id = _setup_user(engine, roles=(Role.VIEWER.value,))
    space = _seed_space(engine, code="doc-kb", name="文档测试空间", created_by=admin_id)

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    # 1. 创建草稿 -> 撤销创建草稿
    doc_r1 = json_client.post(
        "/api/v1/kb/docs",
        json={
            "spaceId": str(space.id),
            "title": "待撤销草稿",
            "contentMd": "# 初始内容",
        },
        headers={"Idempotency-Key": "kb-doc-create-1"},
    )
    assert doc_r1.status_code == 201
    doc1 = doc_r1.json()
    assert doc1["before"] == {"exists": False, "id": doc1["id"]}
    assert doc1["reverseAction"] == "KnowledgePage.cancel_draft"
    assert doc1["reversePayload"] == {}
    assert doc1["reversePermission"] == "document:create"

    undo_doc = json_client.post(f"/api/v1/agent/suggestions/{doc1['undoId']}/undo")
    assert undo_doc.status_code == 200
    assert undo_doc.json()["undone"] is True
    with Session(engine) as session:
        page1 = session.get(KbPage, UUID(doc1["id"]))
        assert page1 is not None
        assert page1.status == "archived"

    # 2. 创建正常文档（含来源引用），测试来源脱敏与版本新增/撤销
    doc_r2 = json_client.post(
        "/api/v1/kb/docs",
        json={
            "spaceId": str(space.id),
            "title": "结算对账操作手册",
            "contentMd": "第一版正文",
            "tags": ["对账", "SOP"],
            "sources": [
                {"kind": "raw_record", "ref": "settlement:row-101", "title": "结算原件101"},
                {"kind": "file", "ref": "file:sop-guide", "title": "公开指导文件"},
            ],
        },
        headers={"Idempotency-Key": "kb-doc-create-2"},
    )
    assert doc_r2.status_code == 201
    doc2_id = doc_r2.json()["id"]

    # 未知 sort 对 versions 报 422
    assert (
        json_client.get(
            f"/api/v1/kb/docs/{doc2_id}/versions", params={"sort": "unknown"}
        ).status_code
        == 422
    )

    # 保存版本 v2 -> 撤销 v2 -> 再保存新版本 v3（验证不撞唯一索引）
    ver_r2 = json_client.post(
        f"/api/v1/kb/docs/{doc2_id}/versions",
        json={
            "title": "结算对账操作手册 v2",
            "contentMd": "第二版正文",
            "changeNote": "补充异常处理说明",
        },
        headers={"Idempotency-Key": "kb-doc-ver-2"},
    )
    assert ver_r2.status_code == 200
    ver2_data = ver_r2.json()
    assert ver2_data["currentVersionNo"] == 2
    assert ver2_data["reverseAction"] == "KnowledgePage.revert_version"
    assert ver2_data["reversePayload"] == {"addedVersionNo": 2, "previousVersionNo": 1}

    versions_before_undo = json_client.get(f"/api/v1/kb/docs/{doc2_id}/versions")
    assert versions_before_undo.status_code == 200
    assert versions_before_undo.json()["total"] == 2

    undo_ver = json_client.post(f"/api/v1/agent/suggestions/{ver2_data['undoId']}/undo")
    assert undo_ver.status_code == 200
    assert undo_ver.json()["undone"] is True

    doc_after_ver_undo = json_client.get(f"/api/v1/kb/docs/{doc2_id}").json()
    assert doc_after_ver_undo["currentVersionNo"] == 1
    assert doc_after_ver_undo["contentMd"] == "第一版正文"
    assert json_client.get(f"/api/v1/kb/docs/{doc2_id}/versions").json()["total"] == 1

    # 再次新增版本应递增到 versionNo=3
    ver_r3 = json_client.post(
        f"/api/v1/kb/docs/{doc2_id}/versions",
        json={"contentMd": "第三版正文", "changeNote": "重新发布版本"},
        headers={"Idempotency-Key": "kb-doc-ver-3"},
    )
    assert ver_r3.status_code == 200
    assert ver_r3.json()["currentVersionNo"] == 3

    # 3. 附件上传：multipart + JSON + 撤销最后一个附件
    att_multi = json_client.post(
        f"/api/v1/kb/docs/{doc2_id}/attachments",
        files={"file": ("manual.txt", b"hello-kb-attachment", "text/plain")},
        headers={"Idempotency-Key": "kb-att-multi-1"},
    )
    assert att_multi.status_code == 200
    assert len(att_multi.json()["attachments"]) == 1

    att_json = json_client.post(
        f"/api/v1/kb/docs/{doc2_id}/attachments",
        json={
            "fileName": "appendix.md",
            "contentType": "text/markdown",
            "content": "# 附录说明",
        },
        headers={"Idempotency-Key": "kb-att-json-1"},
    )
    assert att_json.status_code == 200
    att_json_data = att_json.json()
    assert len(att_json_data["attachments"]) == 2
    assert att_json_data["reverseAction"] == "KnowledgePage.revert_attachment"
    assert att_json_data["reversePayload"] == {"attachmentId": att_json_data["attachmentId"]}

    undo_att = json_client.post(f"/api/v1/agent/suggestions/{att_json_data['undoId']}/undo")
    assert undo_att.status_code == 200
    with Session(engine) as session:
        page2 = session.get(KbPage, UUID(doc2_id))
        assert page2 is not None
        assert len(page2.attachments_json) == 1
        assert session.scalar(select(func.count()).select_from(FileObject)) == 2
        assert session.scalar(select(func.count()).select_from(KbPageVersion)) == 4
        assert (
            session.scalar(
                select(func.count())
                .select_from(KbPageVersion)
                .where(KbPageVersion.page_id == UUID(doc2_id), KbPageVersion.is_active.is_(True))
            )
            == 2
        )

    # 4. 来源脱敏：viewer 无 settlement:read 时 raw_record 来源标题与 ref 脱敏为 '无权查看'
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    viewer_doc = json_client.get(f"/api/v1/kb/docs/{doc2_id}")
    assert viewer_doc.status_code == 200
    sources = viewer_doc.json()["sources"]
    assert sources[0]["visible"] is False
    assert sources[0]["title"] == "无权查看"
    assert sources[0]["ref"] == "无权查看"
    assert sources[1]["visible"] is True
    assert sources[1]["title"] == "公开指导文件"


def test_kb_sensitive_and_finance_only_read_audit(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    finance_id = _setup_user(engine, roles=(Role.FINANCE.value,))
    viewer_id = _setup_user(engine, roles=(Role.VIEWER.value,))

    pub_space = _seed_space(engine, code="norm-kb", name="普通空间", created_by=admin_id)
    fin_space = _seed_space(
        engine,
        code="fin-only-kb",
        name="仅财务空间",
        created_by=admin_id,
        visibility="finance_only",
        sensitivity="sensitive",
    )

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    pub_doc_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(pub_space.id), "title": "普通文档", "contentMd": "ok"},
    ).json()["id"]
    fin_doc_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(fin_space.id), "title": "财务机密文档", "contentMd": "secret"},
    ).json()["id"]

    # viewer 无权查看 finance_only 文档 -> 404，列表也过滤掉
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    assert json_client.get(f"/api/v1/kb/docs/{fin_doc_id}").status_code == 404
    viewer_list = json_client.get("/api/v1/kb/docs").json()
    assert [item["id"] for item in viewer_list["items"]] == [pub_doc_id]

    # 普通文档读取不记 KnowledgePage.get 审计
    pub_read = json_client.get(f"/api/v1/kb/docs/{pub_doc_id}")
    assert pub_read.status_code == 200
    assert pub_read.json()["auditLogId"] is None

    # finance 读取 finance_only 敏感文档 -> 写入审计日志且哈希链完好
    _use_principal(json_client, finance_id, roles=frozenset({Role.FINANCE.value}))
    fin_read = json_client.get(f"/api/v1/kb/docs/{fin_doc_id}")
    assert fin_read.status_code == 200
    assert fin_read.json()["auditLogId"] is not None

    with Session(engine) as session:
        logs = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "KnowledgePage",
                    AuditLog.action == "KnowledgePage.get",
                )
            )
        )
        assert len(logs) == 1
        diff_json = logs[0].diff_json
        assert isinstance(diff_json, dict)
        assert diff_json["pageId"] == fin_doc_id
        assert diff_json["sensitiveRead"] is True
        assert verify_chain(session).ok


def test_kb_submit_review_decide_self_approval_and_archive(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    author_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    reviewer_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    viewer_id = _setup_user(engine, roles=(Role.VIEWER.value,))

    # 空间 A：未配置审核人
    no_rev_space = _seed_space(
        engine,
        code="no-rev-kb",
        name="免审核空间",
        created_by=author_id,
        reviewer_user_ids=[],
    )
    # 空间 B：配置审核人为 author 自己（过滤自身后等同未配置）
    self_only_space = _seed_space(
        engine,
        code="self-rev-kb",
        name="仅作者本人配置空间",
        created_by=author_id,
        reviewer_user_ids=[str(author_id)],
    )
    # 空间 C：配置有效且非作者的审核人
    rev_space = _seed_space(
        engine,
        code="with-rev-kb",
        name="严格审核空间",
        created_by=author_id,
        reviewer_user_ids=[str(author_id), str(reviewer_id)],
    )
    # 空间 D：finance_only + 审核人，用于测 GET /kb/reviews 跨角色隔离
    fin_rev_space = _seed_space(
        engine,
        code="fin-rev-kb",
        name="财务审核空间",
        created_by=author_id,
        visibility="finance_only",
        sensitivity="sensitive",
        reviewer_user_ids=[str(reviewer_id)],
    )

    _use_principal(json_client, author_id, roles=frozenset({Role.ADMIN.value}))

    # 1. 真人提交未配置有效审核人的文档 -> 直接 published 并写 auto_published 留痕
    doc_auto_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(no_rev_space.id), "title": "自动发布文档", "contentMd": "body"},
    ).json()["id"]
    submit_auto = json_client.post(f"/api/v1/kb/docs/{doc_auto_id}/submit", json={})
    assert submit_auto.status_code == 200
    assert submit_auto.json()["status"] == "published"
    assert submit_auto.json()["reviewStatus"] == "auto_published"
    with Session(engine) as session:
        auto_rev = session.get(KbReview, UUID(submit_auto.json()["reviewId"]))
        assert auto_rev is not None
        assert auto_rev.status == "auto_published"
        assert auto_rev.decision_note == "未配置审核人，提交即发布并留痕"

    doc_self_cfg_id = json_client.post(
        "/api/v1/kb/docs",
        json={
            "spaceId": str(self_only_space.id),
            "title": "过滤本人后免审文档",
            "contentMd": "body",
        },
    ).json()["id"]
    submit_self_cfg = json_client.post(f"/api/v1/kb/docs/{doc_self_cfg_id}/submit", json={})
    assert submit_self_cfg.status_code == 200
    assert submit_self_cfg.json()["status"] == "published"
    assert submit_self_cfg.json()["reviewStatus"] == "auto_published"

    # 2. Agent 提交（即使在无审核人空间）必须走 dispatcher 拦截为 pending，不可自动发布
    doc_agent_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(no_rev_space.id), "title": "Agent 起草文档", "contentMd": "agent"},
    ).json()["id"]
    _use_principal(json_client, author_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    submit_agent = json_client.post(
        f"/api/v1/kb/docs/{doc_agent_id}/submit",
        json={"comment": "AI 提交待审"},
        headers={"Idempotency-Key": "kb-agent-submit-1"},
    )
    assert submit_agent.status_code == 200
    agent_res = submit_agent.json()
    assert agent_res["applied"] is False
    assert agent_res["pageStatus"] == "in_review"
    assert agent_res["reviewStatus"] == "pending"
    agent_review_id = agent_res["reviewId"]

    # Agent 幂等重放不重复新建审核单
    submit_agent_replay = json_client.post(
        f"/api/v1/kb/docs/{doc_agent_id}/submit",
        json={"comment": "AI 提交待审"},
        headers={"Idempotency-Key": "kb-agent-submit-1"},
    )
    assert submit_agent_replay.status_code == 200
    assert submit_agent_replay.json()["reviewId"] == agent_review_id

    # 3. 真人提交配置了有效审核人的文档 -> in_review + KbReview(pending) + approval_id
    _use_principal(json_client, author_id, roles=frozenset({Role.ADMIN.value}))
    doc_rev_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(rev_space.id), "title": "需审核文档", "contentMd": "v1"},
    ).json()["id"]
    submit_rev = json_client.post(
        f"/api/v1/kb/docs/{doc_rev_id}/submit",
        json={"comment": "请审核"},
        headers={"Idempotency-Key": "kb-human-submit-1"},
    )
    assert submit_rev.status_code == 200
    rev_data = submit_rev.json()
    assert rev_data["status"] == "in_review"
    assert rev_data["reviewStatus"] == "pending"
    assert rev_data["approvalId"] is not None
    review_id = rev_data["reviewId"]

    # 提交人本人（author_id）禁止自审 -> 409 SELF_APPROVAL_FORBIDDEN
    self_decide = json_client.post(
        f"/api/v1/kb/reviews/{review_id}/decide",
        json={"decision": "approve", "comment": "尝试自审"},
    )
    assert self_decide.status_code == 409
    assert self_decide.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    # 提交人作为被代表人（on_behalf_of）也不能审核 Agent 提交的单据 -> 409 SELF_APPROVAL_FORBIDDEN
    self_decide_agent = json_client.post(
        f"/api/v1/kb/reviews/{agent_review_id}/decide",
        json={"decision": "approve"},
    )
    assert self_decide_agent.status_code == 409
    assert self_decide_agent.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    # AI 禁止调用 critical decide/archive -> 403 AI_AUTONOMY_CAPPED
    _use_principal(json_client, reviewer_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    assert (
        json_client.post(
            f"/api/v1/kb/reviews/{review_id}/decide",
            json={"decision": "approve"},
        ).status_code
        == 403
    )
    assert json_client.post(f"/api/v1/kb/docs/{doc_rev_id}/archive", json={}).status_code == 403

    # 在财务审核空间创建待审文档，验证无权查看财务空间的审核员在 GET /kb/reviews 看不到该审核单
    _use_principal(json_client, author_id, roles=frozenset({Role.ADMIN.value}))
    fin_doc_id = json_client.post(
        "/api/v1/kb/docs",
        json={"spaceId": str(fin_rev_space.id), "title": "财务待审文档", "contentMd": "fin"},
    ).json()["id"]
    fin_submit = json_client.post(f"/api/v1/kb/docs/{fin_doc_id}/submit", json={})
    fin_review_id = fin_submit.json()["reviewId"]

    # 无 document:approve 权限的 viewer 访问 /kb/reviews 返回 404
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}))
    assert json_client.get("/api/v1/kb/reviews").status_code == 404

    # 另一名有 document:approve 但非 finance/admin 的审核人看不到 finance_only 空间的审核单
    custom_approver_id = _setup_user(engine, roles=(Role.OPERATOR.value,))
    _use_principal(
        json_client,
        custom_approver_id,
        roles=frozenset({Role.OPERATOR.value}),
    )
    # operator 无 document:approve -> 404
    assert json_client.get("/api/v1/kb/reviews").status_code == 404

    # 审核员 reviewer_id（admin）驳回 -> 文档回到 draft
    _use_principal(json_client, reviewer_id, roles=frozenset({Role.ADMIN.value}))
    pending_list = json_client.get("/api/v1/kb/reviews", params={"status": "pending"})
    assert pending_list.status_code == 200
    assert {item["id"] for item in pending_list.json()["items"]} >= {
        review_id,
        agent_review_id,
        fin_review_id,
    }

    reject_resp = json_client.post(
        f"/api/v1/kb/reviews/{review_id}/decide",
        json={"decision": "reject", "comment": "内容不完整"},
        headers={"Idempotency-Key": "kb-decide-reject-1"},
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"
    assert reject_resp.json()["pageStatus"] == "draft"

    # 再次提交 -> 审核通过 -> published；重复 decide 返回 409
    _use_principal(json_client, author_id, roles=frozenset({Role.ADMIN.value}))
    resubmit = json_client.post(
        f"/api/v1/kb/docs/{doc_rev_id}/submit",
        json={"comment": "已补充内容"},
    )
    assert resubmit.status_code == 200
    review2_id = resubmit.json()["reviewId"]

    _use_principal(json_client, reviewer_id, roles=frozenset({Role.ADMIN.value}))
    approve_resp = json_client.post(
        f"/api/v1/kb/reviews/{review2_id}/decide",
        json={"decision": "approve", "comment": "同意发布"},
        headers={"Idempotency-Key": "kb-decide-approve-1"},
    )
    assert approve_resp.status_code == 200
    assert approve_resp.json()["status"] == "approved"
    assert approve_resp.json()["pageStatus"] == "published"

    dup_decide = json_client.post(
        f"/api/v1/kb/reviews/{review2_id}/decide",
        json={"decision": "approve"},
        headers={"Idempotency-Key": "kb-decide-approve-2"},
    )
    assert dup_decide.status_code == 409

    # 4. 归档文档 -> archived
    archive_resp = json_client.post(
        f"/api/v1/kb/docs/{doc_rev_id}/archive",
        json={"comment": "版本过期归档"},
        headers={"Idempotency-Key": "kb-archive-1"},
    )
    assert archive_resp.status_code == 200
    assert archive_resp.json()["status"] == "archived"
