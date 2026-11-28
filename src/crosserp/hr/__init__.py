"""人事与薪资模块共享范围与字段脱敏助手."""

from crosserp.hr.scope import (
    DEFAULT_DEPARTMENT,
    HrScope,
    apply_field_redaction,
    apply_hr_scope,
    ensure_hr_record_visible,
    ensure_hr_record_writable,
    filter_hr_records,
    hr_scope_allows_row,
    resolve_hr_scope,
)

__all__ = [
    "DEFAULT_DEPARTMENT",
    "HrScope",
    "apply_field_redaction",
    "apply_hr_scope",
    "ensure_hr_record_visible",
    "ensure_hr_record_writable",
    "filter_hr_records",
    "hr_scope_allows_row",
    "resolve_hr_scope",
]
