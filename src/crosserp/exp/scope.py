"""费用报销、借款、差旅与预算域的数据范围解析与校验助手.

严格基于 ``permission_service.data_scope_filter(principal, entity)`` 解析
``all`` / ``department`` / ``self`` / ``paymentAccount`` 四个维度并执行失败关闭:
不调用 ``warehouse_scope``, 不直接修改或绕过 ``src/crosserp/iam/*``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import false, or_

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

DEFAULT_DEPARTMENT = "dept_default"

_ENTITY_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "ExpenseClaim": (
        "expense_claim:read",
        "expense_claim:create",
        "expense_claim:write",
        "expense_claim:submit",
        "payment_entry:submit",
    ),
    "EmployeeAdvance": (
        "employee_advance:read",
        "employee_advance:create",
        "employee_advance:write",
        "employee_advance:submit",
    ),
    "TravelRequest": (
        "travel_request:read",
        "travel_request:create",
        "travel_request:write",
        "travel_request:submit",
    ),
    "Budget": (
        "budget:read",
        "budget:write",
        "budget:submit",
    ),
    "ExpensePolicy": (
        "expense_claim_type:read",
        "expense_claim_type:write",
    ),
}


@dataclass(frozen=True, slots=True)
class ExpScope:
    """费用域解析后的数据范围结果(失败关闭, 默认全部拒绝)."""

    entity: str
    effective_user_id: UUID
    allow_all: bool
    allow_self: bool
    departments: frozenset[str]
    allow_payment_account: bool
    has_payment_account_filter: bool = False
    payment_accounts: frozenset[str] = frozenset()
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


def resolve_exp_scope(
    permission_service: PermissionService,
    principal: Principal,
    entity: str,
    *,
    permission: str = "",
) -> ExpScope:
    """基于 ``permission_service.data_scope_filter`` 解析费用域数据范围.

    解析规则(失败关闭):
    - ``all``: 允许访问与写入全部记录;
    - ``department``: 允许规则 ``filters["department"]``(缺省为 ``{"dept_default"}``)
      内部门单据以及本人单据(``employee_id == effective_user_id``);
    - ``self``: 仅允许本人单据(``employee_id == effective_user_id``);
    - ``paymentAccount``: 仅给 ``ensure_claim_pay_scope`` 放行出纳打款, 不授予普通读写范围;
    - 其余维度令牌(如 ``ownedStores``, ``warehouse``, ``employees`` 等)或空集均拒绝.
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
    allow_payment_account = "paymentAccount" in scopes

    if "department" in filters:
        departments = _parse_string_list(filters["department"], field_label="部门数据范围")
    elif "department" in scopes:
        departments = frozenset({DEFAULT_DEPARTMENT})
    else:
        departments = frozenset()

    has_payment_account_filter = "paymentAccount" in filters
    if has_payment_account_filter:
        payment_accounts = _parse_string_list(
            filters["paymentAccount"], field_label="打款账户数据范围"
        )
    else:
        payment_accounts = frozenset()

    return ExpScope(
        entity=entity,
        effective_user_id=effective_user_id,
        allow_all=allow_all,
        allow_self=allow_self,
        departments=departments,
        allow_payment_account=allow_payment_account,
        has_payment_account_filter=has_payment_account_filter,
        payment_accounts=payment_accounts,
        raw_scopes=frozenset(scopes),
    )


def exp_scope_allows_row(
    scope: ExpScope,
    *,
    employee_id: UUID | None,
    department: str = "",
) -> bool:
    """判断单条记录是否落在可读/可写费用数据范围内(``paymentAccount`` 不放行)."""
    if scope.allow_all:
        return True
    if department != "" and department in scope.departments:
        return True
    return bool(
        scope.allow_self and employee_id is not None and employee_id == scope.effective_user_id
    )


def apply_exp_scope(
    statement: Any,
    scope: ExpScope,
    *,
    employee_col: Any,
    department_col: Any,
) -> Any:
    """将费用数据范围条件应用到 SQLAlchemy 查询语句; 无可见范围时生成恒假条件."""
    if scope.allow_all:
        return statement
    conditions: list[Any] = []
    allowed_departments = scope.departments
    if allowed_departments and department_col is not None:
        conditions.append(department_col.in_(allowed_departments))
    if scope.allow_self and employee_col is not None:
        conditions.append(employee_col == scope.effective_user_id)
    if not conditions:
        return statement.where(false())
    return statement.where(or_(*conditions))


def ensure_exp_record_visible(
    scope: ExpScope,
    *,
    employee_id: UUID | None,
    department: str = "",
) -> None:
    """详情/单条读取范围校验: 无权时统一抛出 404 ``NOT_FOUND`` 避免泄露存在性."""
    if not exp_scope_allows_row(scope, employee_id=employee_id, department=department):
        raise not_found()


def ensure_exp_record_writable(
    scope: ExpScope,
    *,
    employee_id: UUID | None,
    department: str = "",
) -> None:
    """写入/状态流转范围校验: 越权时抛出 403 ``DATA_SCOPE_DENIED``."""
    if not exp_scope_allows_row(scope, employee_id=employee_id, department=department):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出费用数据范围", status_code=403)


def ensure_claim_pay_scope(
    scope: ExpScope,
    *,
    payment_account: str = "",
) -> None:
    """出纳打款范围校验: 仅允许 ``all`` 或 ``paymentAccount``; 其余角色拒绝 403."""
    if scope.allow_all:
        return
    if not scope.allow_payment_account:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出打款数据范围", status_code=403)
    if scope.has_payment_account_filter and (
        payment_account == "" or payment_account not in scope.payment_accounts
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出打款账户数据范围", status_code=403)


def filter_exp_records(
    scope: ExpScope,
    rows: Sequence[Any],
    *,
    employee_attr: str = "employee_id",
    department_attr: str = "department",
) -> list[Any]:
    """在内存中按费用数据范围过滤行序列(失败关闭)."""
    if scope.allow_all:
        return list(rows)
    return [
        row
        for row in rows
        if exp_scope_allows_row(
            scope,
            employee_id=getattr(row, employee_attr) if employee_attr != "" else None,
            department=getattr(row, department_attr) if department_attr != "" else "",
        )
    ]


__all__ = [
    "DEFAULT_DEPARTMENT",
    "ExpScope",
    "apply_exp_scope",
    "ensure_claim_pay_scope",
    "ensure_exp_record_visible",
    "ensure_exp_record_writable",
    "exp_scope_allows_row",
    "filter_exp_records",
    "resolve_exp_scope",
]
