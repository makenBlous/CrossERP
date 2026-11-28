"""P5-02a CRM 客户、线索、商机、联系人、跟进与售后工单 24 接口 JSON API 路由."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.crm.service import (
    ActivityCreateBody,
    CustomerCreateBody,
    CustomerDeactivateBody,
    LeadConvertBody,
    LeadCreateBody,
    LeadStageBody,
    OpportunityLoseBody,
    OpportunityWinBody,
    TicketCreateBody,
    TicketReplyBody,
    TicketStatusBody,
    convert_lead,
    create_activity,
    create_customer,
    create_lead,
    create_ticket,
    deactivate_customer,
    get_contact,
    get_crm_dashboard,
    get_customer,
    get_lead,
    get_opportunity,
    get_ticket,
    list_activities,
    list_contacts,
    list_customers,
    list_leads,
    list_opportunities,
    list_reviews,
    list_tickets,
    lose_opportunity,
    set_lead_stage,
    set_ticket_status,
    submit_ticket_reply,
    win_opportunity,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["CRM与客服"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/crm/dashboard")
@api_endpoint(
    entity="CrmDashboard",
    action="CrmDashboard.list",
    permission="customer:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_dashboard_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    store_id: str | None = Query(default=None, alias="storeId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """1. 查询 CRM 看板汇总."""
    with Session(_engine(request)) as session:
        return get_crm_dashboard(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            store_id=store_id,
        )


@router.get("/crm/accounts")
@api_endpoint(
    entity="Customer",
    action="Customer.list",
    permission="customer:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_accounts_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    status: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """2. 分页查询 CRM 客户列表."""
    with Session(_engine(request)) as session:
        return list_customers(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            status=status,
        )


@router.post("/crm/accounts", status_code=201)
@api_endpoint(
    entity="Customer",
    action="Customer.create",
    permission="customer:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_accounts_route(
    request: Request,
    body: CustomerCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """3. 新建 CRM 客户(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_customer(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/accounts/{id}")
@api_endpoint(
    entity="Customer",
    action="Customer.get",
    permission="customer:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_account_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """4. 获取 CRM 客户详情."""
    with Session(_engine(request)) as session:
        return get_customer(
            session,
            principal=principal,
            permission_service=permission_service,
            customer_id_raw=id,
        )


@router.post("/crm/accounts/{id}/deactivate")
@api_endpoint(
    entity="Customer",
    action="Customer.deactivate",
    permission="customer:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_account_deactivate_route(
    id: str,
    request: Request,
    body: CustomerDeactivateBody = Body(default_factory=CustomerDeactivateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """5. 停用客户不删除(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return deactivate_customer(
            session,
            principal=principal,
            permission_service=permission_service,
            customer_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/leads")
@api_endpoint(
    entity="Lead",
    action="Lead.list",
    permission="lead:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_leads_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """6. 分页查询销售线索列表."""
    with Session(_engine(request)) as session:
        return list_leads(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            stage=stage,
        )


@router.post("/crm/leads", status_code=201)
@api_endpoint(
    entity="Lead",
    action="Lead.create",
    permission="lead:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_leads_route(
    request: Request,
    body: LeadCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """7. 新建销售线索(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_lead(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/leads/{id}")
@api_endpoint(
    entity="Lead",
    action="Lead.get",
    permission="lead:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_lead_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """8. 获取销售线索详情."""
    with Session(_engine(request)) as session:
        return get_lead(
            session,
            principal=principal,
            permission_service=permission_service,
            lead_id_raw=id,
        )


@router.patch("/crm/leads/{id}/stage")
@api_endpoint(
    entity="Lead",
    action="Lead.set_stage",
    permission="lead:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def patch_crm_lead_stage_route(
    id: str,
    request: Request,
    body: LeadStageBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """9. 修改线索阶段(看板拖拽, 低风险)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return set_lead_stage(
            session,
            principal=principal,
            permission_service=permission_service,
            lead_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/crm/leads/{id}/convert")
@api_endpoint(
    entity="Lead",
    action="Lead.convert",
    permission="lead:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_lead_convert_route(
    id: str,
    request: Request,
    body: LeadConvertBody = Body(default_factory=LeadConvertBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """10. 线索转为客户与商机(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return convert_lead(
            session,
            principal=principal,
            permission_service=permission_service,
            lead_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/opportunities")
@api_endpoint(
    entity="Opportunity",
    action="Opportunity.list",
    permission="lead:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_opportunities_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    store_id: str | None = Query(default=None, alias="storeId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """11. 分页查询商机列表(按店铺范围隔离)."""
    with Session(_engine(request)) as session:
        return list_opportunities(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            stage=stage,
            store_id=store_id,
        )


@router.get("/crm/opportunities/{id}")
@api_endpoint(
    entity="Opportunity",
    action="Opportunity.get",
    permission="lead:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_opportunity_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """12. 获取商机详情."""
    with Session(_engine(request)) as session:
        return get_opportunity(
            session,
            principal=principal,
            permission_service=permission_service,
            opportunity_id_raw=id,
        )


@router.post("/crm/opportunities/{id}/win")
@api_endpoint(
    entity="Opportunity",
    action="Opportunity.win",
    permission="customer:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_opportunity_win_route(
    id: str,
    request: Request,
    body: OpportunityWinBody = Body(default_factory=OpportunityWinBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """13. 商机赢单并生成销售订单草稿(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return win_opportunity(
            session,
            principal=principal,
            permission_service=permission_service,
            opportunity_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/crm/opportunities/{id}/lose")
@api_endpoint(
    entity="Opportunity",
    action="Opportunity.lose",
    permission="customer:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_crm_opportunity_lose_route(
    id: str,
    request: Request,
    body: OpportunityLoseBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """14. 商机输单并记录输单原因(中风险 24h 可撤销)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return lose_opportunity(
            session,
            principal=principal,
            permission_service=permission_service,
            opportunity_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/contacts")
@api_endpoint(
    entity="Contact",
    action="Contact.list",
    permission="contact:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_contacts_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    customer_id: str | None = Query(default=None, alias="customerId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """15. 分页查询联系人列表(联系方式按字段权限脱敏)."""
    with Session(_engine(request)) as session:
        return list_contacts(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            customer_id=customer_id,
        )


@router.get("/crm/contacts/{id}")
@api_endpoint(
    entity="Contact",
    action="Contact.get",
    permission="contact:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_contact_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """16. 获取联系人详情(联系方式按字段权限脱敏)."""
    with Session(_engine(request)) as session:
        return get_contact(
            session,
            principal=principal,
            permission_service=permission_service,
            contact_id_raw=id,
        )


@router.get("/crm/activities")
@api_endpoint(
    entity="Activity",
    action="Activity.list",
    permission="contact:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_activities_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    customer_id: str | None = Query(default=None, alias="customerId"),
    lead_id: str | None = Query(default=None, alias="leadId"),
    opportunity_id: str | None = Query(default=None, alias="opportunityId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """17. 分页查询跟进日历."""
    with Session(_engine(request)) as session:
        return list_activities(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            customer_id=customer_id,
            lead_id=lead_id,
            opportunity_id=opportunity_id,
        )


@router.post("/crm/activities", status_code=201)
@api_endpoint(
    entity="Activity",
    action="Activity.create",
    permission="customer:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_crm_activities_route(
    request: Request,
    body: ActivityCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """18. 新建跟进提醒(低风险 L3)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_activity(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/tickets")
@api_endpoint(
    entity="Ticket",
    action="Ticket.list",
    permission="ticket:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_tickets_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    status: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    category: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """19. 分页查询售后工单列表."""
    with Session(_engine(request)) as session:
        return list_tickets(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            status=status,
            priority=priority,
            category=category,
        )


@router.post("/crm/tickets", status_code=201)
@api_endpoint(
    entity="Ticket",
    action="Ticket.create",
    permission="ticket:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_crm_tickets_route(
    request: Request,
    body: TicketCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """20. 新建内部售后工单(低风险 L3)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_ticket(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/tickets/{id}")
@api_endpoint(
    entity="Ticket",
    action="Ticket.get",
    permission="ticket:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_ticket_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """21. 获取售后工单详情."""
    with Session(_engine(request)) as session:
        return get_ticket(
            session,
            principal=principal,
            permission_service=permission_service,
            ticket_id_raw=id,
        )


@router.patch("/crm/tickets/{id}/status")
@api_endpoint(
    entity="Ticket",
    action="Ticket.set_status",
    permission="ticket:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def patch_crm_ticket_status_route(
    id: str,
    request: Request,
    body: TicketStatusBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """22. 修改工单状态或分类(低风险)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return set_ticket_status(
            session,
            principal=principal,
            permission_service=permission_service,
            ticket_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/crm/tickets/{id}/replies", status_code=201)
@api_endpoint(
    entity="Ticket",
    action="Ticket.replies",
    permission="ticket:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_crm_ticket_replies_route(
    id: str,
    request: Request,
    body: TicketReplyBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """23. 工单对外回复买家(L2 高风险, 审批生效后写入)."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return submit_ticket_reply(
            session,
            principal=principal,
            permission_service=permission_service,
            ticket_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/crm/reviews")
@api_endpoint(
    entity="CustomerReview",
    action="CustomerReview.list",
    permission="ticket:read",
    risk_tier="none",
    idempotency="none",
)
def get_crm_reviews_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    store_id: str | None = Query(default=None, alias="storeId"),
    rating: int | None = Query(default=None, ge=1, le=5),
    internal_sku: str | None = Query(default=None, alias="internalSku"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """24. 分页查询平台客户评价(按店铺范围隔离)."""
    with Session(_engine(request)) as session:
        return list_reviews(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            store_id=store_id,
            rating=rating,
            internal_sku=internal_sku,
        )


__all__ = [
    "get_crm_account_by_id_route",
    "get_crm_accounts_route",
    "get_crm_activities_route",
    "get_crm_contact_by_id_route",
    "get_crm_contacts_route",
    "get_crm_dashboard_route",
    "get_crm_lead_by_id_route",
    "get_crm_leads_route",
    "get_crm_opportunities_route",
    "get_crm_opportunity_by_id_route",
    "get_crm_reviews_route",
    "get_crm_ticket_by_id_route",
    "get_crm_tickets_route",
    "patch_crm_lead_stage_route",
    "patch_crm_ticket_status_route",
    "post_crm_account_deactivate_route",
    "post_crm_accounts_route",
    "post_crm_activities_route",
    "post_crm_lead_convert_route",
    "post_crm_leads_route",
    "post_crm_opportunity_lose_route",
    "post_crm_opportunity_win_route",
    "post_crm_ticket_replies_route",
    "post_crm_tickets_route",
    "router",
]
