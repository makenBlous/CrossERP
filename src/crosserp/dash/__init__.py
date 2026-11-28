"""工作台只读聚合视图与自定义报表服务包 (P2-02-dash & P2-02-reports)."""

from crosserp.dash.reports import (
    create_report,
    export_report_run,
    get_report,
    list_reports,
    run_report,
)
from crosserp.dash.views import (
    list_dashboard_calendar,
    list_dashboard_periods,
    list_dashboard_todos,
    read_dashboard_home,
    read_dashboard_summary,
)

__all__ = [
    "create_report",
    "export_report_run",
    "get_report",
    "list_dashboard_calendar",
    "list_dashboard_periods",
    "list_dashboard_todos",
    "list_reports",
    "read_dashboard_home",
    "read_dashboard_summary",
    "run_report",
]
