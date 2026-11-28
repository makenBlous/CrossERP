"""工作台只读聚合视图服务包 (P2-02-dash)."""

from crosserp.dash.views import (
    list_dashboard_calendar,
    list_dashboard_periods,
    list_dashboard_todos,
    read_dashboard_home,
    read_dashboard_summary,
)

__all__ = [
    "list_dashboard_calendar",
    "list_dashboard_periods",
    "list_dashboard_todos",
    "read_dashboard_home",
    "read_dashboard_summary",
]
