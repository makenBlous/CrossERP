"""P4-02b 知识检索、编译、体检、实体页、图谱、个人档案与新人上手 19 接口 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _engine, _write_guard
from crosserp.api.schemas import PageParams
from crosserp.kb.compile_onboarding_service import (
    CompileRunCreateInput,
    IndexRebuildInput,
    LintDismissInput,
    LintRunCreateInput,
    OnboardingAskInput,
    OnboardingChecklistUpdateInput,
    PersonalFileDownloadInput,
    PersonalFileJsonInput,
    QaSuggestInput,
    ask_onboarding,
    create_compile_run,
    dismiss_lint_finding,
    download_personal_file,
    get_compile_run,
    get_entity_pages,
    get_kb_doc_sources,
    get_kb_graph,
    get_onboarding_me,
    get_personal_files,
    list_expiring_kb,
    list_kb_qa,
    list_lint_findings,
    rebuild_kb_index,
    run_kb_lint,
    search_kb,
    suggest_kb_qa,
    update_onboarding_checklist,
    upload_personal_file_json,
    upload_personal_file_multipart,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["知识库与新人上手"])


@router.get("/kb/search")
@api_endpoint(
    entity="KbIndex",
    action="KbIndex.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_search(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """检索（关键词+段落，按权限过滤，带引用）."""
    params = PageParams(page=page, pageSize=page_size)
    with Session(_engine(request)) as session:
        return search_kb(session, principal, permission_service, params, q, sort)


@router.get("/kb/qa")
@api_endpoint(
    entity="KnowledgeQa",
    action="KnowledgeQa.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_qa(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """沉淀问答与经验列表."""
    params = PageParams(page=page, pageSize=page_size)
    with Session(_engine(request)) as session:
        return list_kb_qa(session, principal, permission_service, params, q, sort)


@router.post("/kb/qa/suggest", status_code=200)
@api_endpoint(
    entity="KnowledgeQa",
    action="KnowledgeQa.suggest",
    permission="document:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_kb_qa_suggest(
    request: Request,
    body: QaSuggestInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """AI 由已解决工单提炼问答草稿（进审核，支持 24h 撤销）."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return suggest_kb_qa(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/kb/expiring")
@api_endpoint(
    entity="KbIndex",
    action="KbIndex.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_expiring(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    days: int = Query(default=30, ge=0, le=3650),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """列出所属可见空间下已过期或 days 天内即将到期的知识页."""
    params = PageParams(page=page, pageSize=page_size)
    with Session(_engine(request)) as session:
        return list_expiring_kb(session, principal, permission_service, params, q, sort, days)


@router.post("/kb/index/rebuild", status_code=200)
@api_endpoint(
    entity="KbIndex",
    action="KbIndex.rebuild",
    permission="document:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_kb_index_rebuild(
    request: Request,
    body: IndexRebuildInput = Body(default_factory=IndexRebuildInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确定性统计重建可见空间检索索引."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return rebuild_kb_index(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/kb/docs/{id}/sources")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.read_sources",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_docs_sources(
    request: Request,
    id: str = Path(...),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询知识页引用来源; 不可见来源仅返回 '无权查看'."""
    params = PageParams(page=page, pageSize=page_size)
    with Session(_engine(request)) as session:
        return get_kb_doc_sources(session, principal, permission_service, id, params, q, sort)


@router.post("/kb/compile-runs", status_code=200)
@api_endpoint(
    entity="KbCompileRun",
    action="KbCompileRun.create",
    permission="document:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_kb_compile_runs(
    request: Request,
    body: CompileRunCreateInput = Body(default_factory=CompileRunCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """增量编译当前可见空间下已发布知识页."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_compile_run(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/kb/compile-runs/{id}")
@api_endpoint(
    entity="KbCompileRun",
    action="KbCompileRun.get",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_compile_run_detail(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询编译运行详情."""
    with Session(_engine(request)) as session:
        return get_compile_run(session, principal, permission_service, id)


@router.get("/kb/lint-findings")
@api_endpoint(
    entity="KbLintFinding",
    action="KbLintFinding.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_lint_findings(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询当前可见空间下的知识体检问题列表."""
    params = PageParams(page=page, pageSize=page_size)
    with Session(_engine(request)) as session:
        return list_lint_findings(session, principal, permission_service, params, q, sort)


@router.post("/kb/lint-runs", status_code=200)
@api_endpoint(
    entity="KbLintFinding",
    action="KbLintFinding.create",
    permission="document:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_kb_lint_runs(
    request: Request,
    body: LintRunCreateInput = Body(default_factory=LintRunCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发起确定性知识体检."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return run_kb_lint(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/kb/lint-findings/{id}/dismiss", status_code=200)
@api_endpoint(
    entity="KbLintFinding",
    action="KbLintFinding.dismiss",
    permission="document:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_kb_lint_finding_dismiss(
    request: Request,
    id: str = Path(...),
    body: LintDismissInput = Body(default_factory=LintDismissInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """忽略知识体检问题."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return dismiss_lint_finding(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/kb/entity-pages/{type}/{id}")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.get",
    permission="authenticated",
    risk_tier="none",
    idempotency="none",
)
def get_kb_entity_pages(
    request: Request,
    type: str = Path(...),
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询业务实体关联知识页（先验目标实体读权限，再按空间 ACL 过滤）."""
    with Session(_engine(request)) as session:
        return get_entity_pages(session, principal, permission_service, type, id)


@router.get("/kb/graph")
@api_endpoint(
    entity="KbIndex",
    action="KbIndex.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_graph_view(
    request: Request,
    q: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询知识关联图（仅含调用人可见空间下页面和实体）."""
    with Session(_engine(request)) as session:
        return get_kb_graph(session, principal, permission_service, q)


@router.get("/kb/personal/{employeeId}")
@api_endpoint(
    entity="PersonalFile",
    action="PersonalFile.get",
    permission="employee_record:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_personal_files(
    request: Request,
    employeeId: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询员工个人档案（仅本人或人事可读并记敏感读审计）."""
    with Session(_engine(request)) as session, session.begin():
        return get_personal_files(
            session,
            principal,
            permission_service,
            employeeId,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/kb/personal/{employeeId}/files", status_code=201)
@api_endpoint(
    entity="PersonalFile",
    action="PersonalFile.files",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
async def post_kb_personal_files(
    request: Request,
    employeeId: str = Path(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """上传员工个人档案文件（支持 multipart 上传或 JSON 元数据落库）."""
    _write_guard(request, principal, csrf)
    content_type_header = request.headers.get("content-type")
    content_type_folded = content_type_header.casefold() if content_type_header is not None else ""
    tool_call_id = request.headers.get("X-Tool-Call-ID")

    if "multipart/form-data" in content_type_folded:
        form_data = await request.form()
        if "file" not in form_data:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "multipart 请求必须包含 file 字段",
                details={"field": "file"},
                status_code=422,
            )
        raw_uploaded = form_data["file"]
        if isinstance(raw_uploaded, StarletteUploadFile):
            uploaded = raw_uploaded
        else:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "file 必须是上传文件",
                details={"field": "file"},
                status_code=422,
            )
        meta_text: str | None
        if "meta" in form_data:
            raw_meta = form_data["meta"]
            if isinstance(raw_meta, StarletteUploadFile):
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "meta 字段必须是字符串",
                    details={"field": "meta"},
                    status_code=422,
                )
            meta_text = str(raw_meta)
        else:
            meta_text = None

        filename = uploaded.filename
        if filename is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "文件名不能为空",
                details={"field": "file"},
                status_code=422,
            )
        content = await uploaded.read()
        with Session(_engine(request)) as session, session.begin():
            return upload_personal_file_multipart(
                session,
                principal,
                permission_service,
                employeeId,
                filename=filename,
                content_type=uploaded.content_type,
                content=content,
                meta_raw=meta_text,
                file_storage=request.app.state.file_storage,
                idempotency_key=idempotency_key,
                request_id=request.state.request_id,
                tool_call_id=tool_call_id,
            )

    raw_bytes = await request.body()
    if not raw_bytes.strip():
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "请求体不能为空; 请提供 JSON 或 multipart/form-data 文件",
            status_code=422,
        )
    try:
        loaded_json = json.loads(raw_bytes)
    except json.JSONDecodeError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "请求体不是合法 JSON",
            status_code=422,
        ) from exc
    if type(loaded_json) is not dict:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "JSON 请求体必须是对象",
            status_code=422,
        )
    try:
        parsed_body = PersonalFileJsonInput.model_validate(loaded_json)
    except ValidationError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "个人档案入参校验失败",
            details={"errors": str(exc)},
            status_code=422,
        ) from exc

    with Session(_engine(request)) as session, session.begin():
        return upload_personal_file_json(
            session,
            principal,
            permission_service,
            employeeId,
            parsed_body,
            file_storage=request.app.state.file_storage,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/kb/personal/{employeeId}/files/{id}/download", status_code=200)
@api_endpoint(
    entity="PersonalFile",
    action="PersonalFile.files_download",
    permission="employee_record:read",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_kb_personal_file_download(
    request: Request,
    employeeId: str = Path(...),
    id: str = Path(...),
    body: PersonalFileDownloadInput = Body(default_factory=PersonalFileDownloadInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """下载员工个人档案文件（校验本人/人事范围并记敏感下载审计）."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return download_personal_file(
            session,
            principal,
            permission_service,
            employeeId,
            id,
            body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/onboarding/me")
@api_endpoint(
    entity="OnboardingChecklist",
    action="OnboardingChecklist.read_me",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_onboarding_me_view(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询我的上手清单与可读入门文档推荐."""
    with Session(_engine(request)) as session:
        return get_onboarding_me(session, principal, permission_service)


@router.put("/onboarding/checklists/{id}", status_code=200)
@api_endpoint(
    entity="OnboardingChecklist",
    action="OnboardingChecklist.set_checklists",
    permission="document:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_onboarding_checklist(
    request: Request,
    id: str = Path(...),
    body: OnboardingChecklistUpdateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """维护分角色上手清单与页面引导."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_onboarding_checklist(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/onboarding/ask", status_code=200)
@api_endpoint(
    entity="OnboardingChecklist",
    action="OnboardingChecklist.ask",
    permission="document:read",
    risk_tier="none",
    idempotency="dispatcher",
)
def post_onboarding_ask(
    request: Request,
    body: OnboardingAskInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """上手问答（只读，基于当前用户可见空间与上手清单返回带引用回答）."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return ask_onboarding(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
