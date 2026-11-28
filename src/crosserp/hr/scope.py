"""人事与薪资域的数据范围解析、校验及字段脱敏共享助手.

严格基于 ``permission_service.data_scope_filter(principal, entity)`` 解析
``all`` / ``department`` / ``self`` 维度并执行失败关闭;
字段脱敏统一通过 ``iam_service.serialize(principal.effective_user_id, record, field_permissions)``
执行.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import false, or_

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

DEFAULT_DEPARTMENT = "dept_default"

_ENTITY_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "Department": (
        "employee_record:read",
        "employee_record:write",
    ),
    "Employee": (
        "employee_record:read",
        "employee_record:write",
    ),
    "AttendanceRecord": (
        "attendance:read",
        "attendance:write",
    ),
    "LeaveRequest": (
        "leave_application:read",
        "leave_application:create",
    ),
    "PayrollRun": (
        "salary_slip:read",
        "salary_slip:create",
        "salary_slip:review",
        "salary_slip:submit",
        "salary_slip:approve",
    ),
    "PayrollRule": (
        "salary_structure:read",
        "salary_structure:write",
        "salary_structure:approve",
    ),
    "TaxDeduction": (
        "employee_tax_exemption_declaration:read",
        "employee_tax_exemption_declaration:write",
    ),
    "Payslip": (
        "salary_slip:read",
        "salary_slip:read_own",
    ),
}


class FieldSerializer(Protocol):
    """提供按用户生效权限裁剪字典字段的 IAM 服务协议."""

    def serialize(
        self,
        user_id: UUID,
        record: dict[str, Any],
        field_permissions: dict[str, str],
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class HrScope:
    """人事与薪资域解析后的数据范围结果(失败关闭, 默认全部拒绝)."""

    entity: str
    effective_user_id: UUID
    allow_all: bool
    allow_self: bool
    departments: frozenset[str]
    raw_scopes: frozenset[str] = frozenset()


def _parse_string_list(values: Any, *, field_label: str) -> frozenset[str]:
    if type(values) is not list:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, f"{field_label}规则格式无效", status_code=403)
    parsed: set[str] = set()
    for item in values:
        if type(item) is not str or item == "":
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED, f"{field_label}规则元素无效", status_code=403
            )
        parsed.add(item)
    return frozenset(parsed)


def _merge_scope_result(
    result: Mapping[str, Any], scopes: set[str], filters: dict[str, Any]
) -> None:
    if "scopes" in result and result["scopes"] is not None:
        raw_scopes = result["scopes"]
        if type(raw_scopes) not in {list, tuple, set, frozenset}:
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "数据范围 scopes 格式无效", status_code=403)
        for token in raw_scopes:
            if type(token) is str and token != "":
                scopes.add(token)
    if "filters" in result and result["filters"] is not None:
        raw_filters = result["filters"]
        if type(raw_filters) is not dict:
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED, "数据范围 filters 格式无效", status_code=403
            )
        for key, value in raw_filters.items():
            filters[str(key)] = value


def resolve_hr_scope(
    permission_service: PermissionService,
    principal: Principal,
    entity: str,
    *,
    permission: str = "",
) -> HrScope:
    """基于 ``permission_service.data_scope_filter`` 解析人事域数据范围.

    解析规则(失败关闭):
    - ``all``: 允许访问与操作全部记录;
    - ``department``: 允许 ``filters["department"]``(缺省为 ``{"dept_default"}``)
      内部门记录以及本人记录(``employee_user_id == effective_user_id``);
    - ``self``: 仅允许本人记录(``employee_user_id == effective_user_id``);
    - 其余未知维度令牌或空集均拒绝。
    """
    effective_user_id = principal.effective_user_id
    if effective_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)

    targets: list[str] = [entity]
    if permission != "":
        if permission != entity:
            targets.append(permission)
    elif entity in _ENTITY_PERMISSIONS:
        for perm in _ENTITY_PERMISSIONS[entity]:
            if (
                principal.represented_permissions is None
                or perm in principal.represented_permissions
            ):
                targets.append(perm)

    scopes: set[str] = set()
    filters: dict[str, Any] = {}
    for target in targets:
        result = permission_service.data_scope_filter(principal, target)
        _merge_scope_result(result, scopes, filters)

    allow_all = "all" in scopes
    allow_self = "self" in scopes or "department" in scopes

    if "department" in filters:
        departments = _parse_string_list(filters["department"], field_label="部门数据范围")
    elif "department" in scopes:
        departments = frozenset({DEFAULT_DEPARTMENT})
    else:
        departments = frozenset()

    return HrScope(
        entity=entity,
        effective_user_id=effective_user_id,
        allow_all=allow_all,
        allow_self=allow_self,
        departments=departments,
        raw_scopes=frozenset(scopes),
    )


def hr_scope_allows_row(
    scope: HrScope,
    *,
    employee_user_id: UUID | None,
    department_code: str = "",
) -> bool:
    """判断单条人事记录是否落在可读/可写数据范围内(失败关闭)."""
    if scope.allow_all:
        return True
    if department_code != "" and department_code in scope.departments:
        return True
    return bool(
        scope.allow_self
        and employee_user_id is not None
        and employee_user_id == scope.effective_user_id
    )


def apply_hr_scope(
    statement: Any,
    scope: HrScope,
    *,
    user_id_col: Any,
    department_col: Any,
) -> Any:
    """将人事数据范围条件应用到 SQLAlchemy 查询语句; 无可见范围时生成恒假条件."""
    if scope.allow_all:
        return statement
    conditions: list[Any] = []
    allowed_departments = scope.departments
    if allowed_departments and department_col is not None:
        conditions.append(department_col.in_(allowed_departments))
    if scope.allow_self and user_id_col is not None:
        conditions.append(user_id_col == scope.effective_user_id)
    if not conditions:
        return statement.where(false())
    return statement.where(or_(*conditions))


def ensure_hr_record_visible(
    scope: HrScope,
    *,
    employee_user_id: UUID | None,
    department_code: str = "",
) -> None:
    """详情/单条读取范围校验: 无权时统一抛出 404 ``NOT_FOUND`` 避免泄露存在性."""
    if not hr_scope_allows_row(
        scope, employee_user_id=employee_user_id, department_code=department_code
    ):
        raise not_found()


def ensure_hr_record_writable(
    scope: HrScope,
    *,
    employee_user_id: UUID | None,
    department_code: str = "",
) -> None:
    """写入/状态流转范围校验: 越权时抛出 403 ``DATA_SCOPE_DENIED``."""
    if not hr_scope_allows_row(
        scope, employee_user_id=employee_user_id, department_code=department_code
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出人事数据范围", status_code=403)


def filter_hr_records(
    scope: HrScope,
    rows: Sequence[Any],
    *,
    user_id_attr: str = "employee_user_id",
    department_attr: str = "department_code",
) -> list[Any]:
    """在内存中按人事数据范围过滤行序列(失败关闭)."""
    if scope.allow_all:
        return list(rows)
    return [
        row
        for row in rows
        if hr_scope_allows_row(
            scope,
            employee_user_id=getattr(row, user_id_attr) if user_id_attr != "" else None,
            department_code=getattr(row, department_attr) if department_attr != "" else "",
        )
    ]


def apply_field_redaction(
    iam_service: FieldSerializer,
    principal: Principal,
    record: dict[str, Any],
    field_permissions: dict[str, str],
) -> dict[str, Any]:
    """调用 ``iam_service.serialize`` 按有效用户与委托收窄权限裁剪敏感字段."""
    effective_user_id = principal.effective_user_id
    if effective_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    serialized = iam_service.serialize(effective_user_id, record, field_permissions)
    if principal.represented_permissions is None:
        return serialized
    represented = principal.represented_permissions
    return {
        key: value
        for key, value in serialized.items()
        if key not in field_permissions or field_permissions[key] in represented
    }


__all__ = [
    "DEFAULT_DEPARTMENT",
    "FieldSerializer",
    "HrScope",
    "apply_field_redaction",
    "apply_hr_scope",
    "ensure_hr_record_visible",
    "ensure_hr_record_writable",
    "filter_hr_records",
    "hr_scope_allows_row",
    "resolve_hr_scope",
]
