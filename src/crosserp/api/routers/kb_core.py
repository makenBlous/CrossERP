"""P4-02a 知识空间、ACL、文档版本、附件与发布审核 16 接口 JSON API 路由."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008, RUF001, RUF002

from __future__ import annotations

import json
from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.kb.space_doc_service import (
    DocActionInputBody,
    DocAttachmentJsonBody,
    DocCreateBody,
    DocVersionCreateBody,
    FolderCreateBody,
    FolderUpdateBody,
    ReviewDecideBody,
    SpaceAclUpdateBody,
    SpaceMembersUpdateBody,
    add_doc_attachment_json,
    add_doc_attachment_upload,
    archive_doc,
    create_doc,
    create_doc_version,
    create_space_folder,
    decide_review,
    get_doc,
    get_space,
    list_doc_versions,
    list_docs,
    list_reviews,
    list_spaces,
    set_space_acl,
    set_space_members,
    submit_doc,
    update_folder,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["知识库与新人上手"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/kb/spaces")
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_spaces_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """1. 查询当前调用人可见的知识空间列表."""
    with Session(_engine(request)) as session:
        return list_spaces(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/kb/spaces/{id}")
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.get",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_space_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """2. 获取知识空间详情."""
    with Session(_engine(request)) as session:
        return get_space(
            session,
            principal=principal,
            permission_service=permission_service,
            space_id_raw=id,
        )


@router.put("/kb/spaces/{id}/acl")
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.set_acl",
    permission="document:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_kb_space_acl_route(
    id: str,
    request: Request,
    body: SpaceAclUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """3. 更新知识空间可见/编辑/下载权限（仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return set_space_acl(
            session,
            principal=principal,
            permission_service=permission_service,
            space_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.put("/kb/spaces/{id}/members")
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.set_members",
    permission="document:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_kb_space_members_route(
    id: str,
    request: Request,
    body: SpaceMembersUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """4. 更新知识空间成员与可见角色（仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return set_space_members(
            session,
            principal=principal,
            permission_service=permission_service,
            space_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/kb/spaces/{id}/folders", status_code=201)
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.folders",
    permission="document:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_kb_space_folders_route(
    id: str,
    request: Request,
    body: FolderCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """5. 在知识空间下新建文件夹（中风险 24h 可撤销）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_space_folder(
            session,
            principal=principal,
            permission_service=permission_service,
            space_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.patch("/kb/folders/{id}")
@api_endpoint(
    entity="KbSpace",
    action="KbSpace.update",
    permission="document:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_kb_folder_by_id_route(
    id: str,
    request: Request,
    body: FolderUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """6. 重命名或调整文件夹排序（中风险 24h 可撤销）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return update_folder(
            session,
            principal=principal,
            permission_service=permission_service,
            folder_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/kb/docs")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.list",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_docs_route(
    request: Request,
    params: PageParams = Depends(),
    space_id: str | None = Query(default=None, alias="spaceId"),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """7. 分页查询当前调用人可见的文档列表."""
    with Session(_engine(request)) as session:
        return list_docs(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            space_id_raw=space_id,
            status=status,
            q=q,
            sort=sort,
        )


@router.post("/kb/docs", status_code=201)
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.create",
    permission="document:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_kb_docs_route(
    request: Request,
    body: DocCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """8. 新建知识库文档草稿及初始版本 v1（中风险 24h 可撤销）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_doc(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/kb/docs/{id}")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.get",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_doc_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """9. 获取文档详情（sensitive 或 finance_only 空间同步记录敏感读审计）."""
    with Session(_engine(request)) as session, session.begin():
        return get_doc(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            request_id=request.state.request_id,
        )


@router.get("/kb/docs/{id}/versions")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.read_versions",
    permission="document:read",
    risk_tier="none",
    idempotency="none",
)
def get_kb_doc_versions_route(
    id: str,
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """10. 获取文档版本历史."""
    with Session(_engine(request)) as session:
        return list_doc_versions(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/kb/docs/{id}/versions")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.versions",
    permission="document:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_kb_doc_versions_route(
    id: str,
    request: Request,
    body: DocVersionCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """11. 保存文档新版本（中风险 24h 可撤销）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_doc_version(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/kb/docs/{id}/submit")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.submit",
    permission="document:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_kb_doc_submit_route(
    id: str,
    request: Request,
    body: DocActionInputBody = Body(default_factory=DocActionInputBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """12. 提交文档发布审核（高风险，按空间审核人配置与智能体身份处理）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return submit_doc(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/kb/docs/{id}/archive")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.archive",
    permission="document:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_kb_doc_archive_route(
    id: str,
    request: Request,
    body: DocActionInputBody = Body(default_factory=DocActionInputBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """13. 撤回/归档文档（Critical, 仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return archive_doc(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/kb/docs/{id}/attachments")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.attachments",
    permission="document:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
async def post_kb_doc_attachments_route(
    id: str,
    request: Request,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """14. 上传文档附件（支持 multipart/form-data 或 JSON，中风险 24h 可撤销）."""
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
            return add_doc_attachment_upload(
                session,
                principal=principal,
                permission_service=permission_service,
                page_id_raw=id,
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
            "请求体不能为空，请提供 JSON 或 multipart/form-data 文件",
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
        parsed_body = DocAttachmentJsonBody.model_validate(loaded_json)
    except ValidationError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "附件上传入参校验失败",
            details={"errors": str(exc)},
            status_code=422,
        ) from exc

    with Session(_engine(request)) as session, session.begin():
        return add_doc_attachment_json(
            session,
            principal=principal,
            permission_service=permission_service,
            page_id_raw=id,
            body=parsed_body,
            file_storage=request.app.state.file_storage,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/kb/reviews")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.list",
    permission="document:approve",
    risk_tier="none",
    idempotency="none",
)
def get_kb_reviews_route(
    request: Request,
    params: PageParams = Depends(),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """15. 分页查询当前调用人可见空间下的发布审核记录."""
    with Session(_engine(request)) as session:
        return list_reviews(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            status=status,
            q=q,
            sort=sort,
        )


@router.post("/kb/reviews/{id}/decide")
@api_endpoint(
    entity="KnowledgePage",
    action="KnowledgePage.decide",
    permission="document:approve",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_kb_review_decide_route(
    id: str,
    request: Request,
    body: ReviewDecideBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """16. 发布审核通过或驳回（Critical, 仅真人, 禁止自审）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return decide_review(
            session,
            principal=principal,
            permission_service=permission_service,
            review_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


__all__ = ["router"]
