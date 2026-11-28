"""P4-02b 知识检索、编译、体检、实体页、图谱、个人档案与新人上手 19 接口集成测试."""

# ruff: noqa: RUF001, RUF003

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.agent.guard import set_ai_mode
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AuditLog,
    FileObject,
    IamPermissionOverride,
    KbCompileRun,
    KbLintFinding,
    KbPage,
    KbQaPair,
    KbSpace,
    OnboardingChecklist,
    PersonalFileRecord,
    Sku,
    Store,
    Supplier,
)
from crosserp.platform.principal import ActorType, Principal, get_principal


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _seed_user(
    client: TestClient,
    role: str,
    *,
    permissions: tuple[str, ...] = (),
    username_prefix: str = "kb2",
) -> Principal:
    engine = _app(client).state.database_engine
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"{username_prefix}-{uuid4().hex[:10]}",
            password="Kb2-test-password-123!",
            roles=(),
        )
        grant_role(session, user.id, role)
        if permissions:
            session.add_all(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p4-02b test override",
                    data_scopes=[],
                    created_at=now,
                )
                for perm in permissions
            )
        return Principal(user_id=user.id, roles=frozenset({role}))


def _as_agent(principal: Principal, *, agent_id: str = "kb2-agent") -> Principal:
    return Principal(
        user_id=principal.user_id,
        roles=principal.roles,
        actor_type=ActorType.AGENT,
        agent_id=agent_id,
        on_behalf_of=principal.user_id,
        channel="mcp",
    )


def _seed_space(
    client: TestClient,
    *,
    code: str,
    name: str,
    created_by: UUID,
    visibility: str = "public",
    acl: dict[str, object] | None = None,
    members: list[str] | None = None,
) -> UUID:
    engine = _app(client).state.database_engine
    now = datetime.now(UTC)
    space_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            KbSpace(
                id=space_id,
                code=f"{code}-{uuid4().hex[:6]}",
                name=name,
                visibility=visibility,
                sensitivity="sensitive" if visibility == "finance_only" else "normal",
                reviewer_user_ids_json=[],
                acl_json={} if acl is None else acl,
                members_json=[] if members is None else members,
                version=1,
                created_by=created_by,
                created_at=now,
                updated_at=now,
            )
        )
    return space_id


def _seed_page(
    client: TestClient,
    *,
    space_id: UUID,
    created_by: UUID,
    slug: str,
    title: str,
    content_md: str,
    status: str = "published",
    entity_type: str | None = None,
    entity_id: str | None = None,
    expires_at: datetime | None = None,
    sources: list[dict[str, object]] | None = None,
    tags: list[str] | None = None,
) -> UUID:
    engine = _app(client).state.database_engine
    now = datetime.now(UTC)
    page_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            KbPage(
                id=page_id,
                space_id=space_id,
                folder_id=None,
                slug=slug,
                title=title,
                status=status,
                current_version_no=1,
                content_md=content_md,
                entity_type=entity_type,
                entity_id=entity_id,
                expires_at=expires_at,
                sources_json=[] if sources is None else sources,
                tags_json=[] if tags is None else tags,
                attachments_json=[],
                approval_id=None,
                version=1,
                created_by=created_by,
                created_at=now,
                updated_at=now,
            )
        )
    return page_id


def test_unauthenticated_requests_rejected(json_client: TestClient) -> None:
    fake_id = str(uuid4())
    assert json_client.get("/api/v1/kb/search").status_code == 401
    assert json_client.get("/api/v1/kb/qa").status_code == 401
    assert json_client.post("/api/v1/kb/qa/suggest", json={"spaceId": fake_id}).status_code == 401
    assert json_client.get("/api/v1/kb/expiring").status_code == 401
    assert json_client.post("/api/v1/kb/index/rebuild", json={}).status_code == 401
    assert json_client.get(f"/api/v1/kb/docs/{fake_id}/sources").status_code == 401
    assert json_client.post("/api/v1/kb/compile-runs", json={}).status_code == 401
    assert json_client.get(f"/api/v1/kb/compile-runs/{fake_id}").status_code == 401
    assert json_client.get("/api/v1/kb/lint-findings").status_code == 401
    assert json_client.post("/api/v1/kb/lint-runs", json={}).status_code == 401
    assert (
        json_client.post(f"/api/v1/kb/lint-findings/{fake_id}/dismiss", json={}).status_code == 401
    )
    assert json_client.get(f"/api/v1/kb/entity-pages/Sku/{fake_id}").status_code == 401
    assert json_client.get("/api/v1/kb/graph").status_code == 401
    assert json_client.get(f"/api/v1/kb/personal/{fake_id}").status_code == 401
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{fake_id}/files",
            json={"title": "合同", "fileName": "c.pdf"},
        ).status_code
        == 401
    )
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{fake_id}/files/{fake_id}/download", json={}
        ).status_code
        == 401
    )
    assert json_client.get("/api/v1/onboarding/me").status_code == 401
    assert json_client.put(f"/api/v1/onboarding/checklists/{fake_id}", json={}).status_code == 401
    assert json_client.post("/api/v1/onboarding/ask", json={"question": "hi"}).status_code == 401


def test_kb_search_graph_qa_sources_and_acl_isolation(json_client: TestClient) -> None:
    admin_user = _seed_user(
        json_client,
        "admin",
        permissions=(
            "document:read",
            "document:create",
            "document:write",
            "agent_suggestion:create",
            "settlement:read",
        ),
    )
    op_user = _seed_user(
        json_client,
        "operator",
        permissions=("document:read", "document:create", "agent_suggestion:create"),
    )

    pub_space = _seed_space(
        json_client,
        code="pub",
        name="运营公共库",
        created_by=admin_user.user_id or uuid4(),
        visibility="public",
    )
    fin_space = _seed_space(
        json_client,
        code="fin",
        name="财务机密库",
        created_by=admin_user.user_id or uuid4(),
        visibility="finance_only",
        acl={"financeOnly": True},
    )

    secret_token = "SECRET_FINANCE_TAX_KEY_9981"
    pub_page = _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="op-sop",
        title="运营异常处理 SOP",
        content_md="遇到延迟物流时请核对订单标签。",
        sources=[
            {"kind": "file", "ref": "op-guide.pdf", "title": "运营指南"},
            {
                "kind": "raw_record",
                "ref": "settlement:row-88",
                "rowNo": 88,
                "sha256": "a" * 64,
                "title": "结算敏感原件",
                "permission": "settlement:read",
            },
        ],
    )
    fin_page = _seed_page(
        json_client,
        space_id=fin_space,
        created_by=admin_user.user_id or uuid4(),
        slug="fin-secret",
        title="财务机密政策",
        content_md=f"机密参数 {secret_token}，仅限财务查看。",
        sources=[{"kind": "page", "ref": str(pub_page), "title": "关联运营页"}],
    )

    with Session(_app(json_client).state.database_engine) as session, session.begin():
        now = datetime.now(UTC)
        session.add(
            KbQaPair(
                id=uuid4(),
                space_id=fin_space,
                question=f"财务机密问答 {secret_token}",
                answer_md="禁止对运营公开",
                page_id=fin_page,
                status="published",
                version=1,
                created_by=admin_user.user_id or uuid4(),
                created_at=now,
                updated_at=now,
            )
        )

    # 1. 运营用户与运营 Agent 检索：财务空间 0 召回，图谱 0 泄露，Web 与 Agent 结果一致
    for actor in (op_user, _as_agent(op_user)):
        _app(json_client).dependency_overrides[get_principal] = lambda a=actor: a
        search_resp = json_client.get("/api/v1/kb/search", params={"q": secret_token})
        assert search_resp.status_code == 200
        assert search_resp.json()["total"] == 0
        assert search_resp.json()["items"] == []

        pub_search = json_client.get("/api/v1/kb/search", params={"q": "运营异常"})
        assert pub_search.status_code == 200
        assert pub_search.json()["total"] == 1
        assert pub_search.json()["items"][0]["id"] == str(pub_page)

        graph_resp = json_client.get("/api/v1/kb/graph")
        assert graph_resp.status_code == 200
        node_ids = {n["id"] for n in graph_resp.json()["nodes"]}
        assert f"page:{pub_page}" in node_ids
        assert f"page:{fin_page}" not in node_ids
        assert f"space:{fin_space}" not in node_ids

        qa_resp = json_client.get("/api/v1/kb/qa")
        assert qa_resp.status_code == 200
        assert qa_resp.json()["total"] == 0

    # 2. 来源脱敏：无 settlement:read 权限查看 pub_page 来源时，敏感来源返 "无权查看"
    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    src_resp = json_client.get(f"/api/v1/kb/docs/{pub_page}/sources")
    assert src_resp.status_code == 200
    items = src_resp.json()["items"]
    assert len(items) == 2
    visible_items = [x for x in items if x["visible"]]
    redacted_items = [x for x in items if not x["visible"]]
    assert len(visible_items) == 1
    assert visible_items[0]["ref"] == "op-guide.pdf"
    assert len(redacted_items) == 1
    assert redacted_items[0]["ref"] == "无权查看"
    assert redacted_items[0]["title"] == "无权查看"
    assert redacted_items[0]["rowNo"] is None
    assert redacted_items[0]["sha256"] is None

    # 3. 运营读取财务机密页来源 -> 404
    assert json_client.get(f"/api/v1/kb/docs/{fin_page}/sources").status_code == 404

    # 4. 管理员读取同页来源 -> 两条来源全部可见
    _app(json_client).dependency_overrides[get_principal] = lambda: admin_user
    admin_src = json_client.get(f"/api/v1/kb/docs/{pub_page}/sources")
    assert admin_src.status_code == 200
    assert all(x["visible"] for x in admin_src.json()["items"])


def test_qa_suggest_24h_undo_and_ai_mode_off(json_client: TestClient) -> None:
    op_user = _seed_user(
        json_client,
        "operator",
        permissions=("document:read", "document:create", "agent_suggestion:create"),
    )
    other_user = _seed_user(
        json_client,
        "operator",
        permissions=("document:read", "document:create", "agent_suggestion:create"),
    )
    pub_space = _seed_space(
        json_client,
        code="qa-pub",
        name="问答公共空间",
        created_by=op_user.user_id or uuid4(),
        visibility="public",
    )
    priv_space = _seed_space(
        json_client,
        code="qa-priv",
        name="私有空间",
        created_by=other_user.user_id or uuid4(),
        visibility="private",
    )

    _app(json_client).dependency_overrides[get_principal] = lambda: _as_agent(op_user)
    # 1. 无权空间提炼问答 -> 404
    assert (
        json_client.post(
            "/api/v1/kb/qa/suggest",
            json={
                "spaceId": str(priv_space),
                "question": "越权问题",
                "answerMd": "越权回答",
            },
        ).status_code
        == 404
    )

    # 2. Agent 正常提炼问答草稿（medium 风险）：支持幂等键回放，返回 before/reverseAction/undoId
    suggest_payload = {
        "spaceId": str(pub_space),
        "question": "如何处理亚马逊退货单？",
        "answerMd": "先核对退货物流单号再入库。",
    }
    resp1 = json_client.post(
        "/api/v1/kb/qa/suggest",
        json=suggest_payload,
        headers={"Idempotency-Key": "qa-suggest-1"},
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["status"] == "suggested"
    assert body1["before"] == {"exists": False, "id": body1["id"]}
    assert body1["reverseAction"] == "KnowledgeQa.cancel_draft"
    assert body1["reversePayload"] == {}
    assert body1["reversePermission"] == "document:create"
    undo_id = body1["undoId"]
    qa_id = body1["id"]

    # 同一人同一 Idempotency-Key 幂等回放
    resp2 = json_client.post(
        "/api/v1/kb/qa/suggest",
        json=suggest_payload,
        headers={"Idempotency-Key": "qa-suggest-1"},
    )
    assert resp2.status_code == 200
    assert resp2.json()["id"] == qa_id

    # 异身份同键不共享回放，独立生成新记录
    _app(json_client).dependency_overrides[get_principal] = lambda: _as_agent(other_user)
    resp_other = json_client.post(
        "/api/v1/kb/qa/suggest",
        json=suggest_payload,
        headers={"Idempotency-Key": "qa-suggest-1"},
    )
    assert resp_other.status_code == 200
    assert resp_other.json()["id"] != qa_id

    # 3. 切回真人执行 24h 撤销：状态变为 archived
    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    undo_resp = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undo_resp.status_code == 200
    assert undo_resp.json()["undone"] is True
    with Session(_app(json_client).state.database_engine) as session:
        qa_row = session.get(KbQaPair, UUID(qa_id))
        assert qa_row is not None and qa_row.status == "archived"

    # 4. AI 总开关关闭时，Agent 调用中风险动作返 409 AI_MODE_OFF
    with Session(_app(json_client).state.database_engine) as session, session.begin():
        set_ai_mode(session, "off", updated_by=op_user.user_id)
    _app(json_client).dependency_overrides[get_principal] = lambda: _as_agent(op_user)
    off_resp = json_client.post(
        "/api/v1/kb/qa/suggest",
        json=suggest_payload,
        headers={"Idempotency-Key": "qa-suggest-off"},
    )
    assert off_resp.status_code == 409
    assert off_resp.json()["code"] == "AI_MODE_OFF"
    with Session(_app(json_client).state.database_engine) as session, session.begin():
        set_ai_mode(session, "normal", updated_by=op_user.user_id)


def test_expiring_index_compile_and_lint_flow(json_client: TestClient) -> None:
    admin_user = _seed_user(
        json_client,
        "admin",
        permissions=("document:read", "document:write"),
    )
    op_user = _seed_user(
        json_client,
        "operator",
        permissions=("document:read", "document:write"),
    )

    pub_space = _seed_space(
        json_client,
        code="lint-pub",
        name="体检公共空间",
        created_by=admin_user.user_id or uuid4(),
        visibility="public",
    )
    priv_space = _seed_space(
        json_client,
        code="lint-priv",
        name="体检私有空间",
        created_by=admin_user.user_id or uuid4(),
        visibility="private",
    )

    now = datetime.now(UTC)
    store_id = uuid4()
    bad_sku_id = uuid4()
    bad_sup_id = uuid4()
    with Session(_app(json_client).state.database_engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                platform="amazon",
                marketplace="US",
                name="测试美站",
                currency="USD",
                legal_entity=None,
                version=1,
            )
        )
        session.flush()
        session.add(
            Sku(
                id=bad_sku_id,
                store_id=store_id,
                platform_sku="PSKU-INACTIVE",
                internal_sku="ISKU-INACTIVE",
                title="停用测试 SKU",
                active=False,
                aliases_json=[],
                source_refs_json=[],
            )
        )
        session.add(
            Supplier(
                id=bad_sup_id,
                name="已封禁供应商",
                currency="CNY",
                status="blocked",
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    stale_page = _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="stale-cert",
        title="已过期证书",
        content_md="证书到期说明",
        expires_at=now - timedelta(days=2),
    )
    _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="broken-link-doc",
        title="断链页面",
        content_md=f"参见 /kb/docs/{uuid4()} 获取详情",
    )
    _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="sku-mismatch-doc",
        title="停用SKU页面",
        content_md="SKU 关联文档",
        entity_type="Sku",
        entity_id=str(bad_sku_id),
    )
    _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="sup-mismatch-doc",
        title="封禁供应商页面",
        content_md="供应商关联文档",
        entity_type="Supplier",
        entity_id=str(bad_sup_id),
    )
    _seed_page(
        json_client,
        space_id=priv_space,
        created_by=admin_user.user_id or uuid4(),
        slug="priv-expiring",
        title="私有即将过期文档",
        content_md="仅管理员可见",
        expires_at=now + timedelta(days=3),
    )

    # 1. 运营查看即将到期页面：只看得到公开空间，看不到私有空间
    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    exp_resp = json_client.get("/api/v1/kb/expiring", params={"days": 30})
    assert exp_resp.status_code == 200
    assert exp_resp.json()["total"] == 1
    assert exp_resp.json()["items"][0]["id"] == str(stale_page)
    assert exp_resp.json()["items"][0]["expiryStatus"] == "expired"

    # 2. 重建索引（low 风险，确定性统计可见空间）
    rebuild_resp = json_client.post("/api/v1/kb/index/rebuild", json={})
    assert rebuild_resp.status_code == 200
    assert rebuild_resp.json()["applied"] is True
    assert rebuild_resp.json()["rebuiltPages"] == 4

    # 3. 增量编译（仅编译可见空间 published 页）& 查询编译详情
    compile_resp = json_client.post(
        "/api/v1/kb/compile-runs",
        json={"spaceId": str(pub_space), "trigger": "manual"},
    )
    assert compile_resp.status_code == 200
    run_id = compile_resp.json()["runId"]
    assert compile_resp.json()["compiledCount"] == 4

    run_detail = json_client.get(f"/api/v1/kb/compile-runs/{run_id}")
    assert run_detail.status_code == 200
    assert run_detail.json()["id"] == run_id

    # 私有空间触发的编译运行对运营不可见 (404)
    _app(json_client).dependency_overrides[get_principal] = lambda: admin_user
    priv_compile = json_client.post(
        "/api/v1/kb/compile-runs",
        json={"spaceId": str(priv_space)},
    )
    assert priv_compile.status_code == 200
    priv_run_id = priv_compile.json()["runId"]

    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    assert json_client.get(f"/api/v1/kb/compile-runs/{priv_run_id}").status_code == 404

    # 4. 知识体检（检出 stale / broken_link / entity_mismatch）
    lint_resp = json_client.post("/api/v1/kb/lint-runs", json={"spaceId": str(pub_space)})
    assert lint_resp.status_code == 200
    kinds = {item["findingKind"] for item in lint_resp.json()["items"]}
    assert {"stale", "broken_link", "entity_mismatch"}.issubset(kinds)

    list_lint = json_client.get("/api/v1/kb/lint-findings")
    assert list_lint.status_code == 200
    assert list_lint.json()["total"] >= 4
    first_finding_id = list_lint.json()["items"][0]["id"]

    # 5. 忽略体检问题 + 重复忽略返 409
    dismiss_resp = json_client.post(
        f"/api/v1/kb/lint-findings/{first_finding_id}/dismiss",
        json={"reason": "已知历史归档计划"},
    )
    assert dismiss_resp.status_code == 200
    assert dismiss_resp.json()["status"] == "dismissed"

    dup_dismiss = json_client.post(
        f"/api/v1/kb/lint-findings/{first_finding_id}/dismiss",
        json={"reason": "再次忽略"},
    )
    assert dup_dismiss.status_code == 409

    with Session(_app(json_client).state.database_engine) as session:
        assert session.get(KbCompileRun, UUID(run_id)) is not None
        finding_row = session.get(KbLintFinding, UUID(first_finding_id))
        assert finding_row is not None and finding_row.status == "dismissed"


def test_entity_pages_two_layer_acl(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", permissions=("document:read", "item:read"))
    no_item_user = _seed_user(json_client, "viewer", permissions=("document:read",))
    op_user = _seed_user(json_client, "operator", permissions=("document:read", "item:read"))

    pub_space = _seed_space(
        json_client,
        code="ent-pub",
        name="实体公开库",
        created_by=admin_user.user_id or uuid4(),
        visibility="public",
    )
    fin_space = _seed_space(
        json_client,
        code="ent-fin",
        name="实体财务库",
        created_by=admin_user.user_id or uuid4(),
        visibility="finance_only",
        acl={"financeOnly": True},
    )

    store_id = uuid4()
    sku_id = uuid4()
    with Session(_app(json_client).state.database_engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                platform="amazon",
                marketplace="US",
                name="实体店铺",
                currency="USD",
                legal_entity=None,
                version=1,
            )
        )
        session.flush()
        session.add(
            Sku(
                id=sku_id,
                store_id=store_id,
                platform_sku="ENT-PSKU-1",
                internal_sku="ENT-ISKU-1",
                title="实体页测试 SKU",
                active=True,
                aliases_json=[],
                source_refs_json=[],
            )
        )

    pub_doc = _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="sku-pub-note",
        title="SKU 公共质检规则",
        content_md="公共规则内容",
        entity_type="Sku",
        entity_id=str(sku_id),
    )
    fin_doc = _seed_page(
        json_client,
        space_id=fin_space,
        created_by=admin_user.user_id or uuid4(),
        slug="sku-fin-note",
        title="SKU 财务毛利秘密分析",
        content_md="财务秘密",
        entity_type="Sku",
        entity_id=str(sku_id),
    )

    # 1. 第一层：无 item:read 权限用户访问 Sku 实体页必返 404
    _app(json_client).dependency_overrides[get_principal] = lambda: no_item_user
    assert json_client.get(f"/api/v1/kb/entity-pages/Sku/{sku_id}").status_code == 404

    # 2. 第二层：有 item:read 的运营用户仅看到 pub_doc，看不到 fin_doc
    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    op_resp = json_client.get(f"/api/v1/kb/entity-pages/Sku/{sku_id}")
    assert op_resp.status_code == 200
    assert op_resp.json()["total"] == 1
    assert [p["id"] for p in op_resp.json()["pages"]] == [str(pub_doc)]

    # 3. 管理员看到全部两个页面
    _app(json_client).dependency_overrides[get_principal] = lambda: admin_user
    adm_resp = json_client.get(f"/api/v1/kb/entity-pages/Sku/{sku_id}")
    assert adm_resp.status_code == 200
    assert {p["id"] for p in adm_resp.json()["pages"]} == {str(pub_doc), str(fin_doc)}


def test_personal_files_isolation_audit_and_upload_modes(json_client: TestClient) -> None:
    hr_user = _seed_user(
        json_client,
        "operator",
        permissions=("employee_record:read", "employee_record:write"),
    )
    emp_a = _seed_user(
        json_client,
        "viewer",
        permissions=("employee_record:read", "employee_record:read_own"),
    )
    emp_b = _seed_user(
        json_client,
        "viewer",
        permissions=("employee_record:read", "employee_record:read_own"),
    )
    mgr_only_read = _seed_user(
        json_client,
        "operator",
        permissions=("employee_record:read",),
    )

    emp_a_id = str(emp_a.user_id)
    emp_b_id = str(emp_b.user_id)

    # 1. HR 通过 multipart 上传个人档案 (201)
    _app(json_client).dependency_overrides[get_principal] = lambda: hr_user
    up_multipart = json_client.post(
        f"/api/v1/kb/personal/{emp_a_id}/files",
        files={"file": ("labor-contract.pdf", b"PDF-CONTENT-EMP-A", "application/pdf")},
        data={"meta": '{"title": "劳动合同原件", "category": "contract"}'},
    )
    assert up_multipart.status_code == 201
    rec1_id = up_multipart.json()["id"]

    # 2. HR 通过 JSON 上传个人档案 (201)
    up_json = json_client.post(
        f"/api/v1/kb/personal/{emp_a_id}/files",
        json={
            "title": "保密协议",
            "category": "certificate",
            "fileName": "nda.txt",
            "sizeBytes": 128,
        },
    )
    assert up_json.status_code == 201

    with Session(_app(json_client).state.database_engine) as session:
        records = list(
            session.scalars(
                select(PersonalFileRecord).where(
                    PersonalFileRecord.employee_user_id == emp_a.user_id
                )
            )
        )
        assert len(records) == 2
        assert session.get(FileObject, records[0].file_id) is not None

    # 3. 跨人访问与仅有 employee_record:read 的非 HR 经理访问 -> 404
    _app(json_client).dependency_overrides[get_principal] = lambda: emp_b
    assert json_client.get(f"/api/v1/kb/personal/{emp_a_id}").status_code == 404
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{emp_a_id}/files/{rec1_id}/download", json={}
        ).status_code
        == 404
    )

    _app(json_client).dependency_overrides[get_principal] = lambda: mgr_only_read
    assert json_client.get(f"/api/v1/kb/personal/{emp_a_id}").status_code == 404

    # 4. 本人可读并写入敏感读审计
    _app(json_client).dependency_overrides[get_principal] = lambda: emp_a
    self_get = json_client.get(f"/api/v1/kb/personal/{emp_a_id}")
    assert self_get.status_code == 200
    assert self_get.json()["total"] == 2

    dl_resp = json_client.post(
        f"/api/v1/kb/personal/{emp_a_id}/files/{rec1_id}/download",
        json={"reason": "核对合同条款"},
    )
    assert dl_resp.status_code == 200
    assert dl_resp.json()["sensitiveDownload"] is True

    with Session(_app(json_client).state.database_engine) as session:
        logs = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "PersonalFile",
                    AuditLog.action.in_(["PersonalFile.get", "PersonalFile.files_download"]),
                )
            )
        )
        actions = {log.action for log in logs}
        assert {"PersonalFile.get", "PersonalFile.files_download"}.issubset(actions)
        get_log = next(log for log in logs if log.action == "PersonalFile.get")
        assert get_log.diff_json is not None and get_log.diff_json["sensitiveRead"] is True
        assert get_log.diff_json["employeeId"] == emp_a_id

    # 5. Agent 调用 Critical 个人档案上传/下载必须被拦截 403 AI_AUTONOMY_CAPPED
    _app(json_client).dependency_overrides[get_principal] = lambda: _as_agent(hr_user)
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{emp_b_id}/files",
            json={"title": "AI越权档案", "fileName": "bad.txt"},
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{emp_a_id}/files/{rec1_id}/download", json={}
        ).status_code
        == 403
    )


def test_onboarding_me_update_and_ask_isolation(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", permissions=("document:read", "document:write"))
    op_user = _seed_user(json_client, "operator", permissions=("document:read",))

    pub_space = _seed_space(
        json_client,
        code="onb-pub",
        name="新人公共空间",
        created_by=admin_user.user_id or uuid4(),
        visibility="public",
    )
    fin_space = _seed_space(
        json_client,
        code="onb-fin",
        name="财务绝密空间",
        created_by=admin_user.user_id or uuid4(),
        visibility="finance_only",
        acl={"financeOnly": True},
    )

    pub_doc = _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="op-first-day",
        title="运营首日操作指南",
        content_md="首日请先完成店铺授权与 SKU 核对。",
    )
    _seed_page(
        json_client,
        space_id=fin_space,
        created_by=admin_user.user_id or uuid4(),
        slug="fin-secret-onb",
        title="财务核对银行密钥",
        content_md="BANK_SECRET_TOKEN_777 运营不可见",
    )

    checklist_id = uuid4()
    now = datetime.now(UTC)
    with Session(_app(json_client).state.database_engine) as session, session.begin():
        session.add(
            OnboardingChecklist(
                id=checklist_id,
                role_slug="operator",
                user_id=None,
                title="运营新人上手清单",
                items_json=[
                    {
                        "id": "step-1",
                        "title": "核对店铺授权与 SKU",
                        "description": "进入商品目录核对 SKU",
                        "route": "/catalog/skus",
                        "done": False,
                    }
                ],
                progress_json={"completed": 0, "total": 1},
                version=1,
                updated_by=admin_user.user_id,
                created_at=now,
                updated_at=now,
            )
        )

    # 1. 管理员维护上手清单 (PUT, Critical) + 乐观锁 409 + Agent 禁调 403
    _app(json_client).dependency_overrides[get_principal] = lambda: admin_user
    bad_ver = json_client.put(
        f"/api/v1/onboarding/checklists/{checklist_id}",
        json={"title": "新版清单", "expectedVersion": 99},
    )
    assert bad_ver.status_code == 409
    assert bad_ver.json()["code"] == "CONFLICT_VERSION"

    put_resp = json_client.put(
        f"/api/v1/onboarding/checklists/{checklist_id}",
        json={
            "title": "运营新人标准清单 V2",
            "items": [
                {
                    "id": "step-1",
                    "title": "核对店铺授权与 SKU",
                    "description": "进入商品目录核对 SKU",
                    "route": "/catalog/skus",
                    "done": True,
                }
            ],
            "expectedVersion": 1,
        },
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["title"] == "运营新人标准清单 V2"
    assert put_resp.json()["items"][0]["done"] is True
    with Session(_app(json_client).state.database_engine) as session:
        updated_cl = session.get(OnboardingChecklist, checklist_id)
        assert updated_cl is not None and updated_cl.version == 2

    _app(json_client).dependency_overrides[get_principal] = lambda: _as_agent(admin_user)
    assert (
        json_client.put(
            f"/api/v1/onboarding/checklists/{checklist_id}",
            json={"title": "AI篡改"},
        ).status_code
        == 403
    )

    # 2. 运营读取 /onboarding/me 与 POST /onboarding/ask（仅召回可见空间，严禁召回财务绝密文档）
    _app(json_client).dependency_overrides[get_principal] = lambda: op_user
    me_resp = json_client.get("/api/v1/onboarding/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["checklist"]["id"] == str(checklist_id)
    rec_ids = {d["id"] for d in me_resp.json()["recommendedDocs"]}
    assert str(pub_doc) in rec_ids
    assert all("财务核对银行密钥" not in d["title"] for d in me_resp.json()["recommendedDocs"])

    ask_pub = json_client.post("/api/v1/onboarding/ask", json={"question": "SKU 核对"})
    assert ask_pub.status_code == 200
    assert any(c["docId"] == str(pub_doc) for c in ask_pub.json()["citations"])
    assert any(r["route"] == "/catalog/skus" for r in ask_pub.json()["recommendedRoutes"])

    ask_secret = json_client.post(
        "/api/v1/onboarding/ask", json={"question": "BANK_SECRET_TOKEN_777"}
    )
    assert ask_secret.status_code == 200
    assert ask_secret.json()["citations"] == []
    assert "BANK_SECRET_TOKEN_777" not in ask_secret.json()["answer"]


def test_strict_schema_extra_forbid_and_invalid_sort(json_client: TestClient) -> None:
    admin_user = _seed_user(
        json_client,
        "admin",
        permissions=("document:read", "document:create", "document:write", "employee_record:write"),
    )
    _app(json_client).dependency_overrides[get_principal] = lambda: admin_user
    pub_space = _seed_space(
        json_client,
        code="strict-pub",
        name="严格校验空间",
        created_by=admin_user.user_id or uuid4(),
        visibility="public",
    )
    pub_doc = _seed_page(
        json_client,
        space_id=pub_space,
        created_by=admin_user.user_id or uuid4(),
        slug="strict-doc",
        title="严格校验文档",
        content_md="正文",
    )
    emp_id = str(admin_user.user_id)
    fake_id = str(uuid4())

    # 1. 多余未定义字段必须返回 422 (extra="forbid")
    assert (
        json_client.post(
            "/api/v1/kb/qa/suggest",
            json={"spaceId": str(pub_space), "question": "q", "answerMd": "a", "bogus": 1},
        ).status_code
        == 422
    )
    assert json_client.post("/api/v1/kb/index/rebuild", json={"bogus": 1}).status_code == 422
    assert json_client.post("/api/v1/kb/compile-runs", json={"bogus": 1}).status_code == 422
    assert json_client.post("/api/v1/kb/lint-runs", json={"bogus": 1}).status_code == 422
    assert (
        json_client.post(
            f"/api/v1/kb/lint-findings/{fake_id}/dismiss", json={"bogus": 1}
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{emp_id}/files",
            json={"title": "t", "fileName": "a.txt", "bogus": 1},
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            f"/api/v1/kb/personal/{emp_id}/files/{fake_id}/download", json={"bogus": 1}
        ).status_code
        == 422
    )
    assert (
        json_client.put(
            f"/api/v1/onboarding/checklists/{fake_id}", json={"title": "x", "bogus": 1}
        ).status_code
        == 422
    )
    assert (
        json_client.post("/api/v1/onboarding/ask", json={"question": "hi", "bogus": 1}).status_code
        == 422
    )

    # 2. 未知 sort 参数必须返回 422 VALIDATION_FAILED
    for bad_url in (
        "/api/v1/kb/search?sort=badSort",
        "/api/v1/kb/qa?sort=-unknownField",
        "/api/v1/kb/expiring?sort=noSuchCol",
        f"/api/v1/kb/docs/{pub_doc}/sources?sort=bogus",
        "/api/v1/kb/lint-findings?sort=illegalSort",
    ):
        resp = json_client.get(bad_url)
        assert resp.status_code == 422
        assert resp.json()["code"] == "VALIDATION_FAILED"
