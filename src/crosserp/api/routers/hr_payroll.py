"""P5-01a 人事组织、考勤请假与算薪发薪 24 接口 JSON API 路由."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.hr.scope import FieldSerializer
from crosserp.hr.service import (
    DepartmentCreateBody,
    DepartmentDeactivateBody,
    EmployeeCreateBody,
    EmployeeStatusBody,
    EmployeeUpdateBody,
    LeaveRequestCreateBody,
    PayrollRuleCreateBody,
    PayrollRuleVerifyBody,
    PayrollRunActionBody,
    PayrollRunCalculateBody,
    PayrollRunReviewBody,
    TaxDeductionCreateBody,
    calculate_payroll_run,
    create_department,
    create_employee,
    create_leave_request,
    create_payroll_rule,
    create_tax_deduction,
    deactivate_department,
    get_employee,
    get_payroll_run,
    import_attendance_upload,
    list_attendance_records,
    list_departments,
    list_employees,
    list_leave_requests,
    list_my_payslips,
    list_payroll_rules,
    list_payroll_runs,
    list_tax_deductions,
    publish_payslips,
    review_payroll_run,
    submit_payroll_run,
    transition_employee_status,
    update_employee,
    verify_payroll_rule,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["人事与薪资"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


def _iam_service(request: Request) -> FieldSerializer:
    return cast(FieldSerializer, request.app.state.iam_service)


@router.get("/hr/departments")
@api_endpoint(
    entity="Department",
    action="Department.list",
    permission="employee_record:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_departments_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """1. 查询组织架构/部门列表."""
    with Session(_engine(request)) as session:
        return list_departments(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/hr/departments", status_code=201)
@api_endpoint(
    entity="Department",
    action="Department.create",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_departments_route(
    request: Request,
    body: DepartmentCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """2. 新建部门（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_department(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/departments/{id}/deactivate")
@api_endpoint(
    entity="Department",
    action="Department.deactivate",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_department_deactivate_route(
    id: str,
    request: Request,
    body: DepartmentDeactivateBody = Body(default_factory=DepartmentDeactivateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """3. 停用部门（存在未离职员工时拒绝，Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return deactivate_department(
            session,
            principal=principal,
            permission_service=permission_service,
            dept_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/employees")
@api_endpoint(
    entity="Employee",
    action="Employee.list",
    permission="employee_record:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_employees_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """4. 查询员工档案列表（按字段权限脱敏）."""
    with Session(_engine(request)) as session:
        return list_employees(
            session,
            principal=principal,
            permission_service=permission_service,
            iam_service=_iam_service(request),
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/hr/employees", status_code=201)
@api_endpoint(
    entity="Employee",
    action="Employee.create",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_employees_route(
    request: Request,
    body: EmployeeCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """5. 新建员工档案（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_employee(
            session,
            principal=principal,
            permission_service=permission_service,
            iam_service=_iam_service(request),
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/employees/{id}")
@api_endpoint(
    entity="Employee",
    action="Employee.get",
    permission="employee_record:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_employee_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """6. 查询员工详情（字段脱敏 + 敏感读审计）."""
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return get_employee(
            session,
            principal=principal,
            permission_service=permission_service,
            iam_service=_iam_service(request),
            emp_id_raw=id,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.patch("/hr/employees/{id}")
@api_endpoint(
    entity="Employee",
    action="Employee.update",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_hr_employee_by_id_route(
    id: str,
    request: Request,
    body: EmployeeUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """7. 修改员工信息（乐观锁，Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return update_employee(
            session,
            principal=principal,
            permission_service=permission_service,
            iam_service=_iam_service(request),
            emp_id_raw=id,
            body=body,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/employees/{id}/status")
@api_endpoint(
    entity="Employee",
    action="Employee.status",
    permission="employee_record:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_employee_status_route(
    id: str,
    request: Request,
    body: EmployeeStatusBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """8. 员工状态流转（离职同事务停用账号、吊销会话/委托、解绑 IM、回收资产）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return transition_employee_status(
            session,
            principal=principal,
            permission_service=permission_service,
            iam_service=_iam_service(request),
            emp_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/attendance")
@api_endpoint(
    entity="AttendanceRecord",
    action="AttendanceRecord.list",
    permission="attendance:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_attendance_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """9. 查询考勤记录列表."""
    with Session(_engine(request)) as session:
        return list_attendance_records(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/hr/attendance/imports", status_code=201)
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.create",
    permission="attendance:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
async def post_hr_attendance_imports_route(
    request: Request,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """10. 导入考勤文件（multipart/form-data: file + meta，按文件哈希去重）."""
    _write_guard(request, principal, csrf)
    content_type_header = request.headers.get("content-type")
    content_type_folded = content_type_header.casefold() if content_type_header is not None else ""
    if "multipart/form-data" not in content_type_folded:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "考勤导入必须使用 multipart/form-data 提交 file 与 meta",
            status_code=422,
        )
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
    if filename is None or filename.strip() == "":
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "文件名不能为空",
            details={"field": "file"},
            status_code=422,
        )
    content = await uploaded.read()
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return import_attendance_upload(
            session,
            principal=principal,
            permission_service=permission_service,
            filename=filename,
            content_type=uploaded.content_type,
            content=content,
            meta_raw=meta_text,
            file_storage=request.app.state.file_storage,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/leave-requests")
@api_endpoint(
    entity="LeaveRequest",
    action="LeaveRequest.list",
    permission="leave_application:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_leave_requests_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """11. 查询请假单列表."""
    with Session(_engine(request)) as session:
        return list_leave_requests(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/hr/leave-requests", status_code=201)
@api_endpoint(
    entity="LeaveRequest",
    action="LeaveRequest.create",
    permission="leave_application:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_hr_leave_requests_route(
    request: Request,
    body: LeaveRequestCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """12. 提交请假单（Medium 风险，L3 可执行并支持 24h LeaveRequest.cancel_draft）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_leave_request(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/payroll-runs")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.list",
    permission="salary_slip:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_payroll_runs_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """13. 查询薪资批次列表（敏感读审计）."""
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return list_payroll_runs(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/payroll-runs/calculate")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.calculate",
    permission="salary_slip:create",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_runs_calculate_route(
    request: Request,
    body: PayrollRunCalculateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """14. 发起确定性算薪（校验已核实规则版本，Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return calculate_payroll_run(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/payroll-runs/{id}")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.get",
    permission="salary_slip:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_payroll_run_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """15. 查询薪资批次详情（敏感读审计）."""
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return get_payroll_run(
            session,
            principal=principal,
            permission_service=permission_service,
            run_id_raw=id,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/payroll-runs/{id}/review")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.review",
    permission="salary_slip:review",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_run_review_route(
    id: str,
    request: Request,
    body: PayrollRunReviewBody = Body(default_factory=PayrollRunReviewBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """16. HR 复核薪资批次（调整须填原因并重算，Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return review_payroll_run(
            session,
            principal=principal,
            permission_service=permission_service,
            run_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/payroll-runs/{id}/submit")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.submit",
    permission="salary_slip:submit",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_run_submit_route(
    id: str,
    request: Request,
    body: PayrollRunActionBody = Body(default_factory=PayrollRunActionBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """17. 复核后提交审批（算薪人/复核人不得自审，Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return submit_payroll_run(
            session,
            principal=principal,
            permission_service=permission_service,
            run_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/payroll-runs/{id}/publish-payslips")
@api_endpoint(
    entity="PayrollRun",
    action="PayrollRun.publish_payslips",
    permission="salary_slip:approve",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_run_publish_route(
    id: str,
    request: Request,
    body: PayrollRunActionBody = Body(default_factory=PayrollRunActionBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """18. 审批通过后发布工资条并生成借贷平衡工资凭证草稿（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return publish_payslips(
            session,
            principal=principal,
            permission_service=permission_service,
            run_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/payroll-rules")
@api_endpoint(
    entity="PayrollRule",
    action="PayrollRule.list",
    permission="salary_structure:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_payroll_rules_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """19. 查询社保公积金与个税规则版本列表."""
    with Session(_engine(request)) as session:
        return list_payroll_rules(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/hr/payroll-rules", status_code=201)
@api_endpoint(
    entity="PayrollRule",
    action="PayrollRule.create",
    permission="salary_structure:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_rules_route(
    request: Request,
    body: PayrollRuleCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """20. 新建薪资规则版本（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_payroll_rule(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/payroll-rules/{id}/verify")
@api_endpoint(
    entity="PayrollRule",
    action="PayrollRule.verify",
    permission="salary_structure:approve",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_payroll_rule_verify_route(
    id: str,
    request: Request,
    body: PayrollRuleVerifyBody = Body(default_factory=PayrollRuleVerifyBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """21. 标记薪资规则版本为已核实（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return verify_payroll_rule(
            session,
            principal=principal,
            permission_service=permission_service,
            rule_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/tax-deductions")
@api_endpoint(
    entity="TaxDeduction",
    action="TaxDeduction.list",
    permission="employee_tax_exemption_declaration:read",
    risk_tier="none",
    idempotency="none",
)
def get_hr_tax_deductions_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """22. 查询专项附加扣除列表（敏感读审计）."""
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return list_tax_deductions(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/hr/tax-deductions", status_code=201)
@api_endpoint(
    entity="TaxDeduction",
    action="TaxDeduction.create",
    permission="employee_tax_exemption_declaration:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_hr_tax_deductions_route(
    request: Request,
    body: TaxDeductionCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """23. 登记专项附加扣除（Critical，仅真人）."""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_tax_deduction(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/hr/payslips/mine")
@api_endpoint(
    entity="Payslip",
    action="Payslip.read_mine",
    permission="salary_slip:read_own",
    risk_tier="none",
    idempotency="none",
)
def get_hr_payslips_mine_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """24. 查询本人已发布工资条（仅本人记录 + 敏感读审计）."""
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return list_my_payslips(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


__all__ = ["router"]
