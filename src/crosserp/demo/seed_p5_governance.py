"""P5 广告、人事算薪、行政资产、知识库、审批通知、集成、数字孪生、AI 档案与安全治理规模化播种。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF001

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.db.schema import (
    AdAllocation,
    AdCampaign,
    AdSpendDaily,
    AgentDefinitionRecord,
    AgentInboxItem,
    AgentSuggestion,
    AgentTaskRecord,
    AgentToolReg,
    Approval,
    ApprovalType,
    AuditAlert,
    AutonomyPolicyRecord,
    EvalRun,
    ExpenseClaim,
    ExportArtifact,
    HrAttendanceRecord,
    HrDepartment,
    HrEmployee,
    HrLeaveRequest,
    HrPayrollRule,
    HrPayrollRun,
    HrPayslip,
    HrTaxDeduction,
    IamAccessReview,
    IamDataScopeRule,
    IamDictionary,
    IamFieldPolicy,
    IamSodRule,
    IamTemporaryGrant,
    ImApprovalSetting,
    ImBinding,
    ImportBatch,
    IntegrationImportStaging,
    IntegrationLog,
    IntegrationSyncJob,
    KbCompileRun,
    KbFolder,
    KbLintFinding,
    KbPage,
    KbPageVersion,
    KbQaPair,
    KbReview,
    KbSpace,
    LedgerTargetConfig,
    LlmBudget,
    LlmCall,
    LlmToolCall,
    McpServerRecord,
    Notification,
    NotifyChannel,
    NotifyRule,
    NotifySubscription,
    NotifySubscriptionSet,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeDepreciationRun,
    OfficeSupply,
    OfficeSupplyRequest,
    OnboardingChecklist,
    PersonalFileRecord,
    PlatformAuthRecord,
    PromptVersion,
    PurchaseOrder,
    Report,
    ReportRun,
    RetentionPolicy,
    Sku,
    Store,
    TwinDrift,
    TwinScenario,
    TwinSnapshot,
    Voucher,
    Warehouse,
    WorkflowRule,
)
from crosserp.demo.seed_helpers import demo_uuid, ensure_demo_file


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_ads_domain(
    session: Session,
    *,
    admin_id: UUID,
    stores_by_name: dict[str, Store],
    batches: list[ImportBatch],
    sku_by_code: dict[str, Sku],
    now: datetime,
    current_period: str,
) -> None:
    """播种广告活动、每日广告花费及按 SKU 的广告费分摊。"""
    us_store = stores_by_name["amazon-us"]
    de_store = stores_by_name["amazon-de"]
    sh_store = stores_by_name["shopify-main"]
    batch_id = batches[0].id if batches else None

    camp_specs = (
        (
            "CAMP-US-SP-CUP",
            "北美保温杯 SP 自动精准组",
            us_store,
            "amazon",
            "USD",
            Decimal("1840.0000"),
            Decimal("8920.0000"),
            142800,
            3210,
            "active",
            "INT-CUP-500",
        ),
        (
            "CAMP-US-SP-EAR",
            "北美降噪耳机主推关键词",
            us_store,
            "amazon",
            "USD",
            Decimal("2650.0000"),
            Decimal("12480.0000"),
            198400,
            4150,
            "active",
            "INT-EAR-PRO",
        ),
        (
            "CAMP-US-SBV-GAN",
            "北美氮化镓充电器品牌视频",
            us_store,
            "amazon",
            "USD",
            Decimal("1420.0000"),
            Decimal("6950.0000"),
            96500,
            2180,
            "active",
            "INT-GAN-100W",
        ),
        (
            "CAMP-US-SD-HUB",
            "北美扩展坞站内展示再营销",
            us_store,
            "amazon",
            "USD",
            Decimal("980.0000"),
            Decimal("4320.0000"),
            112000,
            1450,
            "active",
            "INT-HUB-7IN1",
        ),
        (
            "CAMP-DE-SP-THERM",
            "德国户外焖烧罐大词投放",
            de_store,
            "amazon",
            "EUR",
            Decimal("1290.0000"),
            Decimal("5840.0000"),
            88200,
            1890,
            "active",
            "INT-THERM-1L",
        ),
        (
            "CAMP-DE-SP-LAMP",
            "德国护眼屏幕挂灯德语长尾词",
            de_store,
            "amazon",
            "EUR",
            Decimal("860.0000"),
            Decimal("4120.0000"),
            64300,
            1320,
            "active",
            "INT-LAMP-02",
        ),
        (
            "CAMP-DE-SB-TENT",
            "德国双人轻量帐篷品牌橱窗",
            de_store,
            "amazon",
            "EUR",
            Decimal("740.0000"),
            Decimal("2980.0000"),
            52100,
            910,
            "paused",
            "INT-TENT-2P",
        ),
        (
            "CAMP-SH-META-PET",
            "独立站智能喂食器 Meta 转化广告",
            sh_store,
            "meta",
            "USD",
            Decimal("1560.0000"),
            Decimal("6480.0000"),
            215000,
            3680,
            "active",
            "INT-PET-FEED4L",
        ),
        (
            "CAMP-SH-GG-CAM",
            "独立站 4K 摄像头 Google Shopping",
            sh_store,
            "google_ads",
            "USD",
            Decimal("1380.0000"),
            Decimal("5910.0000"),
            134000,
            2490,
            "active",
            "INT-WEBCAM-4K",
        ),
        (
            "CAMP-SH-TT-BAG",
            "独立站旅行洗漱包 TikTok 短视频",
            sh_store,
            "tiktok",
            "USD",
            Decimal("620.0000"),
            Decimal("2140.0000"),
            318000,
            4120,
            "active",
            "INT-BAG-01",
        ),
        (
            "CAMP-US-SP-STAND",
            "北美笔记本支架精准防御组",
            us_store,
            "amazon",
            "USD",
            Decimal("710.0000"),
            Decimal("3650.0000"),
            59400,
            1180,
            "active",
            "INT-STAND-AL",
        ),
        (
            "CAMP-DE-SP-PAD",
            "德国商务笔记本 A5 关联流量",
            de_store,
            "amazon",
            "EUR",
            Decimal("410.0000"),
            Decimal("1690.0000"),
            41200,
            860,
            "archived",
            "INT-PAD-A5",
        ),
    )

    for idx, (ccode, cname, st_obj, plat, ccy, spend, sales, imp, clicks, st, sku_c) in enumerate(
        camp_specs
    ):
        cid = demo_uuid(f"ad_camp.{ccode}")
        session.add(
            AdCampaign(
                id=cid,
                store_id=st_obj.id,
                campaign_code=ccode,
                name=cname,
                platform=plat,
                currency=ccy,
                spend_amount=spend,
                sales_revenue_amount=sales,
                impressions=imp,
                clicks=clicks,
                status=st,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=25 - idx),
                updated_at=now - timedelta(hours=3),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.flush()
        for day_off in range(3):
            d_spend = (spend / Decimal("30") * Decimal(str(1 + day_off * 0.15))).quantize(
                Decimal("0.0001")
            )
            d_sales = (sales / Decimal("30") * Decimal(str(1 + day_off * 0.18))).quantize(
                Decimal("0.0001")
            )
            session.add(
                AdSpendDaily(
                    id=demo_uuid(f"ad_daily.{ccode}.{day_off}"),
                    campaign_id=cid,
                    store_id=st_obj.id,
                    import_batch_id=batch_id,
                    spend_date=(now - timedelta(days=day_off + 1)).date(),
                    currency=ccy,
                    spend_amount=d_spend,
                    sales_revenue_amount=d_sales,
                    impressions=imp // 30,
                    clicks=clicks // 30,
                    source_file="ads_daily_report.csv",
                    row_no=idx * 3 + day_off + 1,
                    version=1,
                    created_at=now - timedelta(days=day_off + 1),
                    updated_at=now - timedelta(days=day_off + 1),
                    provenance_json={"source": "realistic_seed"},
                )
            )
        if sku_c in sku_by_code:
            session.add(
                AdAllocation(
                    id=demo_uuid(f"ad_alloc.{ccode}.{current_period}"),
                    campaign_id=cid,
                    store_id=st_obj.id,
                    period=current_period,
                    internal_sku=sku_c,
                    ratio=Decimal("1.0000"),
                    currency=ccy,
                    allocated_spend_amount=spend,
                    source="auto_sku_match",
                    version=1,
                    created_by=admin_id,
                    created_at=now - timedelta(days=2),
                    updated_at=now - timedelta(hours=4),
                    provenance_json={"source": "realistic_seed"},
                )
            )
    session.flush()


def seed_hr_and_payroll(
    session: Session,
    *,
    admin_id: UUID,
    users_by_name: dict[str, UUID],
    vouchers: dict[str, Voucher],
    now: datetime,
    current_period: str,
) -> dict[str, Any]:
    """播种组织架构树、员工档案、考勤、请假、社保规则与薪资计算。"""
    dept_specs = (
        ("DEPT-HQ", "总经办与管理委员会", None, admin_id),
        ("DEPT-OPS", "跨境运营与品牌中心", "DEPT-HQ", users_by_name["ops"]),
        ("DEPT-SCM", "供应链与采购中心", "DEPT-HQ", users_by_name["buyer"]),
        ("DEPT-FIN", "财务核算与税务合规部", "DEPT-HQ", users_by_name["finance"]),
        ("DEPT-WH", "全球仓储与头程物流部", "DEPT-HQ", users_by_name["warehouse"]),
        ("DEPT-ADM", "人力行政与研发支持部", "DEPT-HQ", admin_id),
    )
    depts: dict[str, HrDepartment] = {}
    for code, name, parent_c, head_id in dept_specs:
        d_row = HrDepartment(
            id=demo_uuid(f"hr_dept.{code}"),
            code=code,
            name=name,
            parent_id=depts[parent_c].id if parent_c is not None else None,
            head_user_id=head_id,
            status="active",
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=120),
            updated_at=now - timedelta(days=10),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(d_row)
        depts[code] = d_row
    session.flush()

    emp_specs = (
        (
            "EMP-001",
            "admin",
            "陈思远",
            "DEPT-HQ",
            "总经理 / 系统负责人",
            Decimal("32000.0000"),
            "active",
        ),
        (
            "EMP-002",
            "ops",
            "林嘉琪",
            "DEPT-OPS",
            "北美亚马逊运营主管",
            Decimal("18500.0000"),
            "active",
        ),
        ("EMP-003", "buyer", "周文博", "DEPT-SCM", "资深采购经理", Decimal("17000.0000"), "active"),
        ("EMP-004", "finance", "吴佩珊", "DEPT-FIN", "财务主管", Decimal("21000.0000"), "active"),
        (
            "EMP-005",
            "warehouse",
            "张志强",
            "DEPT-WH",
            "全球仓配主管",
            Decimal("16500.0000"),
            "active",
        ),
        (
            "EMP-006",
            "support",
            "许诺",
            "DEPT-OPS",
            "海外客户支持主管",
            Decimal("13500.0000"),
            "active",
        ),
        ("EMP-007", "hr", "苏婉清", "DEPT-ADM", "人力资源经理", Decimal("16000.0000"), "active"),
        (
            "EMP-008",
            "approver",
            "顾明哲",
            "DEPT-HQ",
            "风控合规与内审总监",
            Decimal("25000.0000"),
            "active",
        ),
        ("EMP-009", None, "赵子轩", "DEPT-OPS", "德国站运营专员", Decimal("12800.0000"), "active"),
        ("EMP-010", None, "钱雨桐", "DEPT-OPS", "独立站投放专员", Decimal("14200.0000"), "active"),
        ("EMP-011", None, "孙浩然", "DEPT-OPS", "站内广告优化师", Decimal("14800.0000"), "active"),
        ("EMP-012", None, "李诗涵", "DEPT-SCM", "补货计划专员", Decimal("12500.0000"), "active"),
        ("EMP-013", None, "王一鸣", "DEPT-SCM", "驻厂品控工程师", Decimal("13800.0000"), "active"),
        ("EMP-014", None, "刘欣怡", "DEPT-FIN", "结算对账会计", Decimal("13200.0000"), "active"),
        (
            "EMP-015",
            None,
            "黄俊杰",
            "DEPT-FIN",
            "税务与出口退税专员",
            Decimal("14600.0000"),
            "active",
        ),
        ("EMP-016", None, "杨雪", "DEPT-WH", "头程订舱调度员", Decimal("12600.0000"), "active"),
        ("EMP-017", None, "徐凯文", "DEPT-WH", "深圳前置仓主管", Decimal("11800.0000"), "active"),
        ("EMP-018", None, "马思雨", "DEPT-ADM", "选品结构设计师", Decimal("15500.0000"), "active"),
        ("EMP-019", None, "朱晨曦", "DEPT-ADM", "行政资产专员", Decimal("10500.0000"), "active"),
        (
            "EMP-020",
            None,
            "胡锦程",
            "DEPT-OPS",
            "英国站新锐运营",
            Decimal("11000.0000"),
            "onboarding",
        ),
    )
    employees: dict[str, HrEmployee] = {}
    for idx, (eno, uname, name, dcode, pos, sal, st) in enumerate(emp_specs):
        uid = users_by_name[uname] if uname is not None and uname in users_by_name else None
        emp = HrEmployee(
            id=demo_uuid(f"hr_emp.{eno}"),
            employee_no=eno,
            user_id=uid,
            name=name,
            department_id=depts[dcode].id,
            department_code=dcode,
            position=pos,
            email=f"{eno.lower().replace('-', '')}@crosserp.example",
            manager_user_id=admin_id if uname != "admin" else None,
            employment_status=st,
            hire_date=(now - timedelta(days=360 - idx * 14)).date(),
            base_salary_amount=sal,
            currency="CNY",
            id_number=f"31010119900101{idx + 1001:04d}",
            bank_account=f"622202100100{idx + 1001:04d}",
            leave_balance_days=8 - (idx % 4),
            contract_meta_json={"termYears": 3, "workCity": "深圳/上海"},
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=120),
            updated_at=now - timedelta(days=2),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(emp)
        employees[eno] = emp
    session.flush()

    emp_list = list(employees.values())
    for day_off in range(3):
        wdate = (now - timedelta(days=day_off + 1)).date()
        for idx, emp in enumerate(emp_list[:15]):
            att_st = "late" if (day_off == 0 and idx in {3, 9}) else "present"
            session.add(
                HrAttendanceRecord(
                    id=demo_uuid(f"hr_att.{emp.employee_no}.{wdate.isoformat()}"),
                    employee_id=emp.id,
                    user_id=emp.user_id,
                    department_code=emp.department_code,
                    work_date=wdate,
                    status=att_st,
                    check_in_at=now - timedelta(days=day_off + 1, hours=10),
                    check_out_at=now - timedelta(days=day_off + 1, hours=1),
                    late_minutes=12 if att_st == "late" else 0,
                    overtime_minutes=60 if idx % 5 == 0 else 0,
                    version=1,
                    created_at=now - timedelta(days=day_off + 1),
                    updated_at=now - timedelta(days=day_off + 1),
                    provenance_json={"source": "realistic_seed"},
                )
            )

    for idx, (eno, ltype, days, reason, st) in enumerate(
        (
            ("EMP-002", "annual", 2, "家属体检陪同休年假 2 天", "approved"),
            ("EMP-009", "sick", 1, "急性肠胃炎医院就诊休息", "approved"),
            ("EMP-012", "annual", 3, "回老家办理房产过户手续", "submitted"),
            ("EMP-014", "personal", 1, "处理个人驾驶证到期换证", "draft"),
            ("EMP-016", "compensatory", 1, "双十一连续加班调休 1 天", "submitted"),
        )
    ):
        emp = employees[eno]
        session.add(
            HrLeaveRequest(
                id=demo_uuid(f"hr_leave.{idx}"),
                employee_id=emp.id,
                employee_user_id=emp.user_id,
                department_code=emp.department_code,
                leave_type=ltype,
                start_date=(now + timedelta(days=idx + 2)).date(),
                end_date=(now + timedelta(days=idx + 2 + days - 1)).date(),
                leave_days=days,
                reason=reason,
                status=st,
                version=1,
                created_by=emp.user_id if emp.user_id is not None else admin_id,
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )

    rule_active = HrPayrollRule(
        id=demo_uuid("hr_rule.SZ.v1"),
        city="SZ",
        rule_version=1,
        effective_from=datetime(2026, 1, 1, tzinfo=now.tzinfo).date(),
        pension_rate=Decimal("0.0800"),
        medical_rate=Decimal("0.0200"),
        unemployment_rate=Decimal("0.0050"),
        housing_fund_rate=Decimal("0.0500"),
        base_min_amount=Decimal("2360.0000"),
        base_max_amount=Decimal("31000.0000"),
        tax_threshold_amount=Decimal("5000.0000"),
        verified=True,
        verified_by=admin_id,
        verified_at=now - timedelta(days=60),
        status="active",
        version=1,
        created_by=admin_id,
        created_at=now - timedelta(days=60),
        updated_at=now - timedelta(days=60),
        provenance_json={
            "source": "realistic_seed",
            "note": "演示参考口径，正式发薪前请按当地人社最新政策复核",
        },
    )
    session.add(rule_active)
    session.add(
        HrPayrollRule(
            id=demo_uuid("hr_rule.SH.v1"),
            city="SH",
            rule_version=1,
            effective_from=datetime(2026, 7, 1, tzinfo=now.tzinfo).date(),
            pension_rate=Decimal("0.0800"),
            medical_rate=Decimal("0.0200"),
            unemployment_rate=Decimal("0.0050"),
            housing_fund_rate=Decimal("0.0700"),
            base_min_amount=Decimal("7384.0000"),
            base_max_amount=Decimal("36921.0000"),
            tax_threshold_amount=Decimal("5000.0000"),
            verified=True,
            verified_by=admin_id,
            verified_at=now - timedelta(days=5),
            status="active",
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=5),
            updated_at=now - timedelta(days=5),
            provenance_json={"source": "realistic_seed"},
        )
    )
    session.flush()

    for idx, emp in enumerate(emp_list[:10]):
        session.add(
            HrTaxDeduction(
                id=demo_uuid(f"hr_deduct.{emp.employee_no}"),
                employee_id=emp.id,
                employee_user_id=emp.user_id,
                department_code=emp.department_code,
                category=[
                    "housing_rent",
                    "children_education",
                    "elderly_care",
                    "mortgage_interest",
                ][idx % 4],
                monthly_amount=Decimal("1500.0000") if idx % 2 == 0 else Decimal("2000.0000"),
                currency="CNY",
                effective_from=datetime(2026, 1, 1, tzinfo=now.tzinfo).date(),
                status="active",
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=60),
                updated_at=now - timedelta(days=10),
                provenance_json={"source": "realistic_seed"},
            )
        )

    pay_vch = (
        vouchers[f"VCH-{current_period.replace('-', '')}-005"]
        if f"VCH-{current_period.replace('-', '')}-005" in vouchers
        else next(iter(vouchers.values()))
    )
    for p_idx, (period, st) in enumerate((("2026-11", "published"), (current_period, "reviewed"))):
        run_id = demo_uuid(f"hr_pay_run.{p_idx}.{period}")
        gross_sum = sum((e.base_salary_amount for e in emp_list), Decimal("0.0000"))
        tax_sum = (gross_sum * Decimal("0.0650")).quantize(Decimal("0.0001"))
        net_sum = (gross_sum * Decimal("0.7800")).quantize(Decimal("0.0001"))
        session.add(
            HrPayrollRun(
                id=run_id,
                period=period,
                rule_id=rule_active.id,
                rule_version=1,
                input_hash=_sha256_text(f"pay:{period}:{len(emp_list)}"),
                status=st,
                employee_count=len(emp_list),
                currency="CNY",
                gross_amount=gross_sum,
                net_amount=net_sum,
                tax_amount=tax_sum,
                review_reason="已完成考勤与个税附加扣除交叉复核"
                if st in {"reviewed", "published"}
                else None,
                reviewed_by=admin_id,
                reviewed_at=now - timedelta(days=2),
                submitted_by=admin_id if st == "published" else None,
                submitted_at=now - timedelta(days=1) if st == "published" else None,
                voucher_id=pay_vch.id,
                published_by=admin_id if st == "published" else None,
                published_at=now - timedelta(days=1) if st == "published" else None,
                adjustments_json=[],
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=6 - p_idx * 4),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.flush()
        for emp in emp_list:
            g = emp.base_salary_amount
            soc = (g * Decimal("0.1050")).quantize(Decimal("0.0001"))
            hf = (g * Decimal("0.0500")).quantize(Decimal("0.0001"))
            tax = (g * Decimal("0.0650")).quantize(Decimal("0.0001"))
            net = (g - soc - hf - tax).quantize(Decimal("0.0001"))
            session.add(
                HrPayslip(
                    id=demo_uuid(f"payslip.{p_idx}.{emp.employee_no}"),
                    payroll_run_id=run_id,
                    employee_id=emp.id,
                    employee_user_id=emp.user_id,
                    department_code=emp.department_code,
                    period=period,
                    currency="CNY",
                    gross_amount=g,
                    social_personal_amount=soc,
                    housing_fund_personal_amount=hf,
                    taxable_cumulative_amount=g,
                    tax_amount=tax,
                    net_amount=net,
                    rule_version=1,
                    status="published" if st == "published" else "reviewed",
                    published_at=now - timedelta(days=1) if st == "published" else None,
                    version=1,
                    created_at=now - timedelta(days=5),
                    updated_at=now - timedelta(hours=6),
                    provenance_json={"source": "realistic_seed"},
                )
            )
    session.flush()
    return {"employees": employees, "departments": depts}


def seed_office_and_kb(
    session: Session,
    *,
    admin_id: UUID,
    users_by_name: dict[str, UUID],
    employees: dict[str, HrEmployee],
    warehouses: dict[str, Warehouse],
    sku_by_code: dict[str, Sku],
    now: datetime,
    current_period: str,
) -> dict[str, Any]:
    """播种行政合同/固定资产/办公用品与知识库空间/文档/问答/上手清单。"""
    emp_vals = list(employees.values())
    for idx, (cno, title, cp, amt, exp_days, st) in enumerate(
        (
            (
                "OFC-2026-001",
                "深圳南山研发运营中心办公室租赁合同",
                "华润置地物业发展有限公司",
                Decimal("480000.0000"),
                310,
                "active",
            ),
            (
                "OFC-2026-002",
                "企业级 ERP 云服务器与灾备专线年度协议",
                "阿里云计算有限公司",
                Decimal("68400.0000"),
                185,
                "active",
            ),
            (
                "OFC-2026-003",
                "亚马逊欧洲站合规 WEEE 与包装法代理协议",
                "欧代易合规咨询服务公司",
                Decimal("32000.0000"),
                95,
                "active",
            ),
            (
                "OFC-2026-004",
                "宁波前置仓日常保洁与安保外包协议",
                "顺安物业管理有限公司",
                Decimal("42000.0000"),
                22,
                "active",
            ),
            (
                "OFC-2026-005",
                "跨境展位搭建与样品陈列设计合作协议",
                "星途会展服务有限公司",
                Decimal("28500.0000"),
                60,
                "draft",
            ),
        )
    ):
        session.add(
            OfficeContract(
                id=demo_uuid(f"ofc_contract.{cno}"),
                contract_no=cno,
                title=title,
                counterparty=cp,
                effective_from=(now - timedelta(days=90)).date(),
                expires_at=(now + timedelta(days=exp_days)).date(),
                currency="CNY",
                contract_amount=amt,
                owner_employee_id=emp_vals[idx % len(emp_vals)].id,
                status=st,
                note="含自动续签提醒节点，到期前 30 日需发起复审",
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=30),
                updated_at=now - timedelta(days=2),
                provenance_json={"source": "realistic_seed"},
            )
        )

    asset_specs = (
        (
            "AST-IT-001",
            "MacBook Pro 16寸 M3 开发机",
            "it_equipment",
            Decimal("18999.0000"),
            "in_use",
            "EMP-001",
        ),
        (
            "AST-IT-002",
            "MacBook Pro 14寸 运营办公本",
            "it_equipment",
            Decimal("12999.0000"),
            "in_use",
            "EMP-002",
        ),
        (
            "AST-IT-003",
            "ThinkPad X1 Carbon 财务专机",
            "it_equipment",
            Decimal("11500.0000"),
            "in_use",
            "EMP-004",
        ),
        (
            "AST-IT-004",
            "4K 高刷校色显示器 27寸",
            "it_equipment",
            Decimal("3200.0000"),
            "in_use",
            "EMP-018",
        ),
        (
            "AST-LAB-001",
            "摄影棚双色温柔光灯套装",
            "studio",
            Decimal("4800.0000"),
            "in_use",
            "EMP-018",
        ),
        ("AST-LAB-002", "全画幅产品精拍微距相机", "studio", Decimal("15600.0000"), "idle", None),
        (
            "AST-WH-001",
            "电动液压堆高叉车 1.5 吨",
            "warehouse",
            Decimal("24500.0000"),
            "in_use",
            "EMP-017",
        ),
        (
            "AST-WH-002",
            "高速工业条码热敏打印机",
            "warehouse",
            Decimal("2800.0000"),
            "in_use",
            "EMP-005",
        ),
        ("AST-WH-003", "智能电子称重扫码一体机", "warehouse", Decimal("6400.0000"), "idle", None),
        (
            "AST-OFC-001",
            "智能视频会议一体机 75寸",
            "office",
            Decimal("13800.0000"),
            "in_use",
            "EMP-019",
        ),
        (
            "AST-OFC-002",
            "财务高速单据自动扫描仪",
            "office",
            Decimal("4200.0000"),
            "in_use",
            "EMP-014",
        ),
        ("AST-OLD-001", "一代样品跌落测试台", "lab", Decimal("3600.0000"), "disposed", None),
    )
    for acode, aname, cat, pamt, st, eno in asset_specs:
        monthly_dep = (pamt * Decimal("0.95") / Decimal("36")).quantize(Decimal("0.0001"))
        session.add(
            OfficeAsset(
                id=demo_uuid(f"ofc_asset.{acode}"),
                asset_code=acode,
                name=aname,
                category=cat,
                currency="CNY",
                purchase_amount=pamt,
                salvage_amount=(pamt * Decimal("0.05")).quantize(Decimal("0.0001")),
                accumulated_depreciation_amount=(monthly_dep * Decimal("6")).quantize(
                    Decimal("0.0001")
                ),
                monthly_depreciation_amount=monthly_dep,
                useful_life_months=36,
                status=st,
                holder_employee_id=employees[eno].id if eno is not None else None,
                checked_out_at=now - timedelta(days=45) if eno is not None else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=180),
                updated_at=now - timedelta(days=5),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (period, st, amt) in enumerate(
        (("2026-10", "posted", Decimal("3182.5000")), ("2026-11", "drafted", Decimal("3182.5000")))
    ):
        session.add(
            OfficeDepreciationRun(
                id=demo_uuid(f"ofc_dep.{idx}.{period}"),
                period=period,
                currency="CNY",
                asset_count=11,
                depreciation_amount=amt,
                status=st,
                details_json=[{"assetCode": "AST-IT-001", "amount": "501.36"}],
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=20 - idx * 15),
                updated_at=now - timedelta(days=2),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (title, content, aud, st) in enumerate(
        (
            (
                "Q4 旺季海外仓备货截止时间与头程订舱排期通知",
                "请运营与供应链团队于本周五 18:00 前锁定 12 月美森及中欧班列补货计划。",
                "all",
                "published",
            ),
            (
                "11 月月度结算核对及反结账关闭日提醒",
                "本月结账窗口将于下周二 20:00 关闭，各站点请核实未匹配银行流水与报销票据。",
                "finance",
                "published",
            ),
            (
                "新入职同事 ERP 权限开通与双因素安全培训指引",
                "请新员工登录知识库查阅《新人上手必读》，完成密码强校验绑定。",
                "all",
                "published",
            ),
            (
                "关于元旦期间值班客服排班与紧急退款审批说明",
                "草稿待确认排班人员名单后下周发布。",
                "ops",
                "draft",
            ),
        )
    ):
        session.add(
            OfficeAnnouncement(
                id=demo_uuid(f"ofc_ann.{idx}"),
                title=title,
                content=content,
                audience=aud,
                status=st,
                published_by=admin_id if st == "published" else None,
                published_at=now - timedelta(days=4 - idx) if st == "published" else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=6),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    supplies: list[OfficeSupply] = []
    for code, name, unit, qty, safe in (
        ("SUP-A4-PAPER", "A4 复印纸 80g 500张/包", "包", 48, 15),
        ("SUP-THERMAL-LBL", "FNSKU 热敏不干胶标签纸 (1000张/卷)", "卷", 120, 40),
        ("SUP-CARTON-STD", "跨境加厚五层外箱 50x40x40cm", "个", 350, 100),
        ("SUP-TAPE-CLEAR", "封箱透明胶带 60mm", "卷", 96, 30),
        ("SUP-INK-BLACK", "激光打印机黑色碳粉盒", "支", 12, 4),
        ("SUP-BUBBLE-WRAP", "防摔气泡膜缓冲卷 50cm", "卷", 18, 6),
    ):
        sup = OfficeSupply(
            id=demo_uuid(f"ofc_sup.{code}"),
            code=code,
            name=name,
            unit=unit,
            on_hand_qty=qty,
            safety_qty=safe,
            version=1,
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=1),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(sup)
        supplies.append(sup)
    session.flush()

    ops_uid = users_by_name["ops"]
    wh_uid = users_by_name["warehouse"]
    for idx in range(5):
        session.add(
            OfficeSupplyRequest(
                id=demo_uuid(f"ofc_sup_req.{idx}"),
                supply_id=supplies[idx % len(supplies)].id,
                requester_user_id=wh_uid if idx % 2 == 0 else ops_uid,
                requested_qty=4 + idx * 2,
                reason="日常样品寄送及打包粘贴产品条码领用",
                status="approved" if idx < 3 else "pending",
                version=1,
                created_by=wh_uid,
                created_at=now - timedelta(days=3 - (idx % 3)),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )

    space_specs = (
        ("KB-OPS-HANDBOOK", "跨境运营与物流标准作业手册", "public", "normal"),
        ("KB-FIN-COMPLIANCE", "财税核算、成本结转与 VAT 合规制度", "finance_only", "sensitive"),
        ("KB-WAREHOUSE-SOP", "国内外仓库收货、盘点与质检规程", "public", "normal"),
        ("KB-ONBOARDING", "新员工岗位快速上手指南", "public", "normal"),
    )
    spaces: dict[str, KbSpace] = {}
    for code, name, vis, sens in space_specs:
        is_fin = vis == "finance_only"
        sp = KbSpace(
            id=demo_uuid(f"kb_space.{code}"),
            code=code,
            name=name,
            visibility=vis,
            sensitivity=sens,
            reviewer_user_ids_json=[str(admin_id)],
            acl_json={
                "viewRoles": ["admin", "finance", "accountant"]
                if is_fin
                else ["admin", "operator", "finance", "purchaser"],
                "editRoles": ["admin", "operator"],
                "downloadRoles": ["admin", "operator", "finance"],
                "financeOnly": is_fin,
                "department": "finance" if is_fin else "ops",
            },
            members_json=[str(admin_id)],
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=90),
            updated_at=now - timedelta(days=2),
        )
        session.add(sp)
        spaces[code] = sp
    session.flush()

    folders: dict[str, KbFolder] = {}
    for fkey, sp_code, fname in (
        ("f_amz", "KB-OPS-HANDBOOK", "Amazon 店铺日常运营"),
        ("f_logi", "KB-OPS-HANDBOOK", "美森快船与欧线物流清关"),
        ("f_close", "KB-FIN-COMPLIANCE", "月结对账与凭证过账指引"),
        ("f_tax", "KB-FIN-COMPLIANCE", "出口退税与 VAT 申报清单"),
        ("f_wh", "KB-WAREHOUSE-SOP", "入库质检与批次盘点规则"),
        ("f_new", "KB-ONBOARDING", "新人首周必学任务"),
    ):
        fl = KbFolder(
            id=demo_uuid(f"kb_folder.{fkey}"),
            space_id=spaces[sp_code].id,
            name=fname,
            sort_order=1,
            is_active=True,
            version=1,
            created_at=now - timedelta(days=80),
            updated_at=now - timedelta(days=2),
        )
        session.add(fl)
        folders[fkey] = fl
    session.flush()

    page_specs = (
        (
            "ops-settlement-guide",
            "Amazon 结算单导入与清洗异常排查三步法",
            "KB-OPS-HANDBOOK",
            "f_amz",
            "published",
            "sku",
            str(sku_by_code["INT-CUP-500"].id),
            "# 结算清洗排查规范\n"
            "1. 上传平台原生 TSV/CSV 文件，不要修改表头。\n"
            "2. 在异常中心认领未映射费项。\n"
            "3. 确认平衡后点击推送对账。",
        ),
        (
            "ops-replenish-safety",
            "旺季备货安全库存天数设定模型（美森 35 天 / 空派 12 天）",
            "KB-OPS-HANDBOOK",
            "f_logi",
            "published",
            "warehouse",
            str(warehouses["fba_ont8"].id),
            "# 安全库存公式\n补货点 = 日均加权销量 x (备货交期 + 头程在途 + 安全缓冲 14 天)。",
        ),
        (
            "fin-closing-checklist",
            "月结前必查五项清单与反结账审批红线",
            "KB-FIN-COMPLIANCE",
            "f_close",
            "published",
            None,
            None,
            "# 月结标准动作\n"
            "1. 完成所有资金流水核销。\n"
            "2. 跑通全店铺 COGS 成本结转。\n"
            "3. 核验未实现汇兑重估。\n"
            "4. 无草稿状态凭证残留。",
        ),
        (
            "fin-vat-de-rule",
            "德国站自缴 VAT 备查台账与申报跟踪口径",
            "KB-FIN-COMPLIANCE",
            "f_tax",
            "published",
            None,
            None,
            "# 德国 VAT 口径\n由卖家自行申报的 19% 增值税需每月核对进销项并生成计提凭证。",
        ),
        (
            "fin-export-rebate-sop",
            "跨境出口退税四证合一（报关单/发票/提单/水单）归档规范",
            "KB-FIN-COMPLIANCE",
            "f_tax",
            "published",
            None,
            None,
            "# 出口退税单证\n出口退税案卷齐备四证后方可转为 ready 状态向主管税务提交。",
        ),
        (
            "wh-inbound-qc",
            "不锈钢保温杯与氮化镓电器入库 AQL 抽检标准",
            "KB-WAREHOUSE-SOP",
            "f_wh",
            "published",
            None,
            None,
            "# 抽检标准\n电器类全检耐压测试与插脚规；保温杯按 AQL 1.5 抽检真空保温性能与漆面瑕疵。",
        ),
        (
            "wh-cycle-count",
            "海外仓月末循环盘点差异处理与报损审批流程",
            "KB-WAREHOUSE-SOP",
            "f_wh",
            "in_review",
            None,
            None,
            "# 盘点差异\n单次盘盈盘亏超 500 元需附复盘原因提交仓储主管及财务审批。",
        ),
        (
            "new-clerk-quickstart",
            "非技术背景文员 AI 助手一句话办理日常业务指引",
            "KB-ONBOARDING",
            "f_new",
            "published",
            None,
            None,
            "# AI 助手快速上手\n您可以直接对助手说：\n"
            "- 帮我把 11 月美国站的结算单对账并算一下利润\n"
            "- 新建一个黑色陶瓷马克杯商品\n"
            "- 查询目前哪些商品触发了低库存预警",
        ),
    )
    pages: list[KbPage] = []
    for idx, (slug, title, sp_c, f_k, st, etype, eid, body) in enumerate(page_specs):
        source_entry = [{"kind": "manual", "ref": f"SOP-{slug}", "title": "内部制度汇编 2026"}]
        pg = KbPage(
            id=demo_uuid(f"kb_page.{slug}"),
            space_id=spaces[sp_c].id,
            folder_id=folders[f_k].id,
            slug=slug,
            title=title,
            status=st,
            current_version_no=1,
            content_md=body,
            entity_type=etype,
            entity_id=eid,
            sources_json=source_entry,
            tags_json=["SOP", "业务指南"],
            attachments_json=[],
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=30 - idx * 2),
            updated_at=now - timedelta(days=1),
        )
        session.add(pg)
        session.flush()
        pages.append(pg)
        session.add(
            KbPageVersion(
                id=demo_uuid(f"kb_ver.{slug}.1"),
                page_id=pg.id,
                version_no=1,
                title=title,
                content_md=body,
                change_note="初始发布标准规范版本",
                sources_json=source_entry,
                is_active=True,
                created_by=admin_id,
                created_at=now - timedelta(days=30 - idx * 2),
            )
        )
        session.add(
            KbReview(
                id=demo_uuid(f"kb_rev.{slug}"),
                page_id=pg.id,
                version_no=1,
                status="approved" if st == "published" else "pending",
                reviewer_user_id=admin_id if st == "published" else None,
                submitted_by=admin_id,
                decision_note="内容口径与最新业务一致，准予发布" if st == "published" else None,
                decided_at=now - timedelta(days=2) if st == "published" else None,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=2),
            )
        )
    session.flush()

    for idx, (q, a, st) in enumerate(
        (
            (
                "未知平台费用描述在导入后去了哪里？",
                "未知费用不会丢失，系统会留在“清洗异常队列”中等待认领，并在确认归类后自动重投射进入结算清分。",
                "published",
            ),
            (
                "AI 助手发起改账或作废单据会直接生效吗？",
                "不会。所有改账、付款或退税提交动作都会先生成待审批单据并经由主管审核通过后才会正式过账。",
                "published",
            ),
            (
                "如何处理海外仓与系统库存账实不符？",
                "请在“库存盘点”新建盘点单录入实盘数量，提交确认后系统会自动记录盘盈/盘亏库存流水并通知财务核算。",
                "published",
            ),
            (
                "退货未寄回实物的退款如何在对账里标记？",
                "在“对账异常”页面可将其标记为待核实索赔并关联对应售后退货单号。",
                "suggested",
            ),
        )
    ):
        session.add(
            KbQaPair(
                id=demo_uuid(f"kb_qa.{idx}"),
                space_id=spaces["KB-OPS-HANDBOOK"].id,
                question=q,
                answer_md=a,
                page_id=pages[idx % len(pages)].id,
                status=st,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=10 - idx),
                updated_at=now - timedelta(days=1),
            )
        )

    session.add(
        KbCompileRun(
            id=demo_uuid("kb_compile.1"),
            space_id=spaces["KB-OPS-HANDBOOK"].id,
            status="completed",
            compiled_count=len(pages),
            rule_entries_json=[{"rule": "ops-settlement-guide", "status": "ok"}],
            triggered_by=admin_id,
            created_at=now - timedelta(days=2),
            finished_at=now - timedelta(days=2) + timedelta(seconds=6),
        )
    )
    session.add(
        KbLintFinding(
            id=demo_uuid("kb_lint.1"),
            space_id=spaces["KB-WAREHOUSE-SOP"].id,
            page_id=pages[6].id,
            finding_kind="pending_review_stale",
            severity="medium",
            message="《海外仓月末循环盘点差异处理》在待审状态超过 3 天，请主管尽快复核发布。",
            entity_ref_json={"slug": "wh-cycle-count"},
            status="open",
            created_at=now - timedelta(days=1),
            updated_at=now - timedelta(days=1),
        )
    )

    for idx, (role_s, title, items) in enumerate(
        (
            (
                "ops",
                "跨境运营专员入职七日上手清单",
                [
                    {"step": "熟悉店铺仪表盘与异常中心", "done": True},
                    {"step": "演练补货建议转采购申请", "done": False},
                ],
            ),
            (
                "finance",
                "跨境核算会计入职七日上手清单",
                [
                    {"step": "掌握平台结算清分与银行流水核销", "done": True},
                    {"step": "完成一次试算凭证复核", "done": True},
                ],
            ),
            (
                "warehouse",
                "仓储物流主管入职七日上手清单",
                [
                    {"step": "熟悉采购收货质检与库存批次", "done": True},
                    {"step": "演练头程在途货件追踪", "done": False},
                ],
            ),
        )
    ):
        session.add(
            OnboardingChecklist(
                id=demo_uuid(f"onboard.{role_s}"),
                role_slug=role_s,
                user_id=users_by_name[role_s],
                title=title,
                items_json=items,
                progress_json={"completed": 1, "total": len(items)},
                version=1,
                updated_by=admin_id,
                created_at=now - timedelta(days=15 - idx),
                updated_at=now - timedelta(days=1),
            )
        )

    contract_file = ensure_demo_file(
        session,
        key="demo_emp_contract",
        filename="员工劳动合同样本-脱敏.txt",
        content_type="text/plain",
        content_bytes="CrossERP 跨境电商有限公司劳动合同样本（仅作系统演练展示）。".encode(),
        uploaded_by=admin_id,
        now=now,
    )
    session.add(
        PersonalFileRecord(
            id=demo_uuid("personal_file.admin"),
            employee_user_id=admin_id,
            file_id=contract_file.id,
            title="劳动合同与保密协议扫描件（归档样本）",
            category="contract",
            file_name="员工劳动合同样本-脱敏.txt",
            sha256=_sha256_text("demo_emp_contract"),
            size_bytes=92,
            uploaded_by=admin_id,
            created_at=now - timedelta(days=30),
        )
    )
    session.flush()
    return {"spaces": spaces, "pages": pages}


def _add_if_missing(session: Session, model: Any, field: Any, value: Any, instance: Any) -> None:
    existing = session.scalar(select(model).where(field == value))
    if existing is None:
        session.add(instance)


def seed_approvals_notify_integration_ai_iam(
    session: Session,
    *,
    admin_id: UUID,
    users_by_name: dict[str, UUID],
    stores_by_name: dict[str, Store],
    batches: list[ImportBatch],
    vouchers: dict[str, Voucher],
    purchase_orders: dict[str, PurchaseOrder],
    expense_claims: dict[str, ExpenseClaim],
    now: datetime,
    current_period: str,
) -> None:
    """播种审批流、通知中心、集成连接器、数字孪生、AI 工具/日志与 IAM 安全治理。"""
    for idx, (code, name, tier) in enumerate(
        (
            ("voucher.post", "会计凭证过账审批", "high"),
            ("voucher.reverse", "会计凭证红字冲销", "high"),
            ("purchase.approve", "大额采购订单审批", "medium"),
            ("expense.pay", "费用报销打款审批", "medium"),
            ("payroll.publish", "月度薪资发放审批", "high"),
            ("period.reopen", "会计期间反结账审批", "high"),
            ("vat.submit", "海外 VAT 计提申报审批", "medium"),
            ("agent.action", "智能体高风险动作人工确认", "high"),
        )
    ):
        _add_if_missing(
            session,
            ApprovalType,
            ApprovalType.code,
            code,
            ApprovalType(
                id=demo_uuid(f"appr_type.{code}"),
                code=code,
                name=name,
                risk_tier=tier,
                enabled=True,
                template_json={"steps": [{"role": "approver", "mode": "any"}]},
                created_at=now - timedelta(days=60 - idx),
            ),
        )
        _add_if_missing(
            session,
            WorkflowRule,
            WorkflowRule.approval_type,
            code,
            WorkflowRule(
                id=demo_uuid(f"wf_rule.{code}"),
                approval_type=code,
                version=1,
                steps_json=[{"step": 1, "role": "approver", "label": "主管复核"}],
                enabled=True,
                updated_by=admin_id,
                updated_at=now - timedelta(days=30),
            ),
        )
    session.flush()

    po_vals = list(purchase_orders.values())
    vch_vals = list(vouchers.values())
    exp_vals = list(expense_claims.values())

    appr_specs = (
        (
            "ap1",
            "Voucher",
            str(vch_vals[12].id) if len(vch_vals) > 12 else str(vch_vals[0].id),
            "pending",
            "voucher.post",
            "high",
            "human",
            "待审德国站 11 月 VAT 计提凭证过账",
        ),
        (
            "ap2",
            "PurchaseOrder",
            str(po_vals[0].id) if po_vals else "PO-1",
            "pending",
            "purchase.approve",
            "medium",
            "human",
            "深圳饮水杯大货补货采购订单审批",
        ),
        (
            "ap3",
            "ExpenseClaim",
            str(exp_vals[2].id) if len(exp_vals) > 2 else "EXP-3",
            "pending",
            "expense.pay",
            "medium",
            "human",
            "桌面无线挂灯新开模打样费用报销审批",
        ),
        (
            "ap4",
            "HrPayrollRun",
            str(demo_uuid(f"hr_pay_run.1.{current_period}")),
            "pending",
            "payroll.publish",
            "high",
            "human",
            "本期全员薪资计算批次发放审批",
        ),
        (
            "ap5",
            "AgentSuggestion",
            str(demo_uuid("agent_sugg.sg1")),
            "pending",
            "agent.action",
            "high",
            "agent",
            "智能体建议针对低库存款 INT-CUP-500 发起紧急补货草稿",
        ),
        (
            "ap6",
            "Voucher",
            str(vch_vals[0].id),
            "approved",
            "voucher.post",
            "high",
            "human",
            "10 月北美站销售结算凭证已复核过账",
        ),
        (
            "ap7",
            "ExpenseClaim",
            str(exp_vals[0].id),
            "approved",
            "expense.pay",
            "medium",
            "human",
            "深圳秋季选品展差旅费报销已批准付款",
        ),
        (
            "ap8",
            "PeriodReopenRequest",
            str(demo_uuid("reopen.2026-09")),
            "rejected",
            "period.reopen",
            "high",
            "human",
            "历史已归档测试反结账模拟单据",
        ),
    )
    approvals: list[Approval] = []
    for idx, (akey, ttype, tid, st, atype, tier, actor_t, comment) in enumerate(appr_specs):
        ap = Approval(
            id=demo_uuid(f"approval.{akey}"),
            target_type=ttype,
            target_id=tid,
            state=st,
            payload_hash=_sha256_text(f"{ttype}:{tid}"),
            requested_by="demo-ops-manager" if idx % 2 == 0 else "demo-finance",
            requested_at=now - timedelta(days=5 - (idx % 4)),
            approver="demo-owner" if st != "pending" else None,
            decided_at=now - timedelta(days=1) if st != "pending" else None,
            comment=comment,
            token_hash=_sha256_text(f"tok:{akey}") if st == "approved" else None,
            version=1,
            approval_type=atype,
            risk_tier=tier,
            actor_type=actor_t,
            on_behalf_of=admin_id if actor_t == "agent" else None,
            resolution={"note": comment},
            content_hash=_sha256_text(comment),
            approver_ids=[str(users_by_name["approver"])],
            current_step=1 if st != "pending" else 0,
        )
        session.add(ap)
        approvals.append(ap)
    session.flush()

    session.add(
        ExportArtifact(
            id=demo_uuid("export_art.1"),
            approval_id=approvals[5].id,
            target_id="kingdee",
            file_path="exports/kingdee_vouchers_202610.xlsx",
            ext_ref="KD-BATCH-202610-01",
            sha256=_sha256_text("kingdee_vouchers_202610"),
            created_at=now - timedelta(days=8),
        )
    )

    sugg_specs = (
        (
            "sg1",
            "replenish_draft",
            "inventory",
            "L2",
            "high",
            "proposed",
            {"sku": "INT-CUP-500", "suggestedQty": 1200, "targetWarehouse": "WH-FBA-ONT8"},
            approvals[4].id,
        ),
        (
            "sg2",
            "cleansing_fix",
            "ingest",
            "L1",
            "high",
            "proposed",
            {"field": "amount_description", "mappedCategory": "marketing_fee"},
            None,
        ),
        (
            "sg3",
            "ad_bid_adjust",
            "ads",
            "L2",
            "medium",
            "proposed",
            {"campaign": "CAMP-US-SP-EAR", "acos": "21.2%", "action": "适当提高精准大词竞价"},
            None,
        ),
        (
            "sg4",
            "voucher_draft",
            "finance",
            "L2",
            "high",
            "accepted",
            {"voucherNo": f"VCH-{current_period.replace('-', '')}-001", "amount": "15920.00 USD"},
            approvals[5].id,
        ),
        (
            "sg5",
            "freight_dispute",
            "logistics",
            "L2",
            "medium",
            "proposed",
            {"shipmentNo": "SHP-2026-102", "varianceCny": "550.00"},
            None,
        ),
    )
    for skey, kind, mod, aut, conf, st, payload, ap_id in sugg_specs:
        session.add(
            AgentSuggestion(
                id=demo_uuid(f"agent_sugg.{skey}"),
                kind=kind,
                module=mod,
                autonomy_level=aut,
                confidence=conf,
                status=st,
                payload_json=payload,
                evidence_json=[{"source": "确定性指标规则检测", "confidence": conf}],
                on_behalf_of=admin_id,
                approval_id=ap_id,
                version=1,
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(hours=3),
            )
        )

    for plugin, name, ep, addr in (
        (
            "feishu",
            "飞书管理群机器人通知",
            "https://open.feishu.cn/open-apis/bot/v2/hook/demo",
            None,
        ),
        (
            "wecom",
            "企业微信财务审批提醒",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo",
            None,
        ),
        (
            "dingtalk",
            "钉钉仓库预警播报群",
            "https://oapi.dingtalk.com/robot/send?access_token=demo",
            None,
        ),
        ("email", "跨境合规专员通知邮箱", None, "compliance-notice@crosserp.example"),
        ("webhook", "外部 WMS 状态回调通知", "https://wms-callback.crosserp.example/hook", None),
    ):
        session.add(
            NotifyChannel(
                id=demo_uuid(f"notify_ch.{plugin}"),
                plugin=plugin,
                name=name,
                enabled=True,
                endpoint_url=ep,
                address=addr,
                secret_digest=_sha256_text(f"secret:{plugin}"),
                last_tested_at=now - timedelta(days=1),
                last_test_delivery="ok",
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=30),
                updated_at=now - timedelta(days=1),
            )
        )

    for etype, sev in (
        ("inventory.alert.low_stock", "warning"),
        ("recon.issue.opened", "warning"),
        ("approval.pending", "info"),
        ("shipment.eta_delayed", "warning"),
        ("purchase.rfq_recorded", "info"),
    ):
        _add_if_missing(
            session,
            NotifyRule,
            NotifyRule.event_type,
            etype,
            NotifyRule(
                id=demo_uuid(f"notify_rule.{etype}"),
                event_type=etype,
                enabled=True,
                min_severity=sev,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=20),
                updated_at=now - timedelta(days=2),
            ),
        )

    for idx in range(12):
        kind_list = ("inventory_alert", "order_exception", "approval", "shipment", "replenishment")
        kind = kind_list[idx % len(kind_list)]
        title_map = {
            "inventory_alert": "美西仓保温杯等爆款低于安全库存阈值，请及时生成补货计划",
            "order_exception": "多笔订单出现高额折扣或地址缺失异常，待客服确认处理",
            "approval": "有新提交的采购订单与凭证过账申请等待您审批",
            "shipment": "中欧班列头程货件清关放行完成，预计 3 日内送达德国海外仓",
            "replenishment": "本周运营补货预测已完成重算，可查看建议采购量",
        }
        session.add(
            Notification(
                id=demo_uuid(f"notif.n{idx + 1}"),
                recipient_user_id=admin_id,
                kind=kind,
                status="unread" if idx < 8 else "read",
                ref_entity=kind,
                ref_id=str(approvals[idx % len(approvals)].id),
                payload_json={"title": title_map[kind], "message": title_map[kind]},
                read_at=now - timedelta(days=1) if idx >= 8 else None,
                created_at=now - timedelta(hours=idx * 4 + 1),
            )
        )

    _add_if_missing(
        session,
        NotifySubscriptionSet,
        NotifySubscriptionSet.user_id,
        admin_id,
        NotifySubscriptionSet(
            user_id=admin_id,
            list_version=1,
            provenance_json={"source": "realistic_seed"},
            updated_at=now - timedelta(days=2),
        ),
    )
    for etype in ("inventory.alert.low_stock", "approval.pending", "order.exception.opened"):
        existing_sub = session.scalar(
            select(NotifySubscription).where(
                NotifySubscription.user_id == admin_id,
                NotifySubscription.event_type == etype,
                NotifySubscription.channel == "in_app",
            )
        )
        if existing_sub is None:
            session.add(
                NotifySubscription(
                    id=demo_uuid(f"notify_sub.{etype}"),
                    user_id=admin_id,
                    event_type=etype,
                    channel="in_app",
                    created_at=now - timedelta(days=15),
                    updated_at=now - timedelta(days=1),
                )
            )

    _add_if_missing(
        session,
        ImBinding,
        ImBinding.user_id,
        admin_id,
        ImBinding(
            id=demo_uuid("im_bind.admin.feishu"),
            user_id=admin_id,
            channel="feishu",
            external_user_id="ou_admin_demo_001",
            status="bound",
            bound_at=now - timedelta(days=20),
            version=1,
            created_at=now - timedelta(days=20),
            updated_at=now - timedelta(days=2),
            provenance_json={"source": "realistic_seed"},
        ),
    )
    _add_if_missing(
        session,
        ImApprovalSetting,
        ImApprovalSetting.setting_key,
        "default",
        ImApprovalSetting(
            id=demo_uuid("im_appr_set.default"),
            setting_key="default",
            enabled=True,
            allowed_types_json=["purchase.approve", "expense.pay"],
            channels_json=["feishu", "wecom"],
            card_ttl_minutes=1440,
            currency="CNY",
            web_only_threshold_amount=Decimal("50000.0000"),
            masked_callback_secrets_json={"feishu": "sec_****demo"},
            version=1,
            updated_by=admin_id,
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=2),
            provenance_json={"source": "realistic_seed"},
        ),
    )

    for plat, dname, st, alias in (
        ("amazon_sp", "Amazon SP-API 卖家授权", "connected", "北美与欧洲主账号（沙盒演示）"),
        ("shopify", "Shopify Admin API 应用授权", "connected", "Brand Direct 独立站（沙盒演示）"),
        ("lingxing", "领星 ERP 数据迁移接口", "disconnected", None),
        ("tiktok_shop", "TikTok Shop 跨境店授权", "disconnected", None),
    ):
        _add_if_missing(
            session,
            PlatformAuthRecord,
            PlatformAuthRecord.platform,
            plat,
            PlatformAuthRecord(
                id=demo_uuid(f"plat_auth.{plat}"),
                platform=plat,
                display_name=dname,
                status=st,
                account_alias=alias,
                masked_credential="tok_****sandbox" if st == "connected" else None,
                scopes_json=["orders:read", "settlements:read", "inventory:read"],
                connected_by=admin_id if st == "connected" else None,
                connected_at=now - timedelta(days=18) if st == "connected" else None,
                updated_at=now - timedelta(days=1),
            ),
        )

    for target, dname, mode in (
        ("kingdee", "金蝶云·星空标准凭证导出模板", "xlsx_template"),
        ("yonyou", "用友 U8/YonSuite 凭证导出模板", "xlsx_template"),
        ("generic_csv", "通用会计总账标准 CSV 导出", "csv_export"),
    ):
        _add_if_missing(
            session,
            LedgerTargetConfig,
            LedgerTargetConfig.target,
            target,
            LedgerTargetConfig(
                id=demo_uuid(f"ledger_tgt.{target}"),
                target=target,
                display_name=dname,
                mode=mode,
                enabled=True,
                config_json={"bookCode": "MAIN_CN_2026"},
                version=1,
                updated_by=admin_id,
                updated_at=now - timedelta(days=10),
            ),
        )

    batch_id = batches[0].id if batches else None
    for idx, (plat, conn, fname, st) in enumerate(
        (
            ("amazon", "amazon_settlement_tsv", "amazon_us_settlement_202611.tsv", "committed"),
            ("shopify", "shopify_payout_csv", "shopify_payout_202611.csv", "committed"),
            ("amazon", "amazon_order_csv", "amazon_de_orders_current.csv", "previewed"),
        )
    ):
        session.add(
            IntegrationImportStaging(
                id=demo_uuid(f"int_stage.{idx}"),
                batch_id=batch_id,
                platform=plat,
                connector_id=conn,
                file_name=fname,
                file_sha256=_sha256_text(fname),
                status=st,
                preview_json={
                    "columns": ["order_id", "sku", "amount", "currency"],
                    "sampleRows": 5,
                },
                counts_json={"total": 60, "valid": 58, "quarantined": 2},
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=4 - idx),
                updated_at=now - timedelta(hours=5),
            )
        )
        session.add(
            IntegrationSyncJob(
                id=demo_uuid(f"int_job.{idx}"),
                platform=plat,
                sync_kind="orders_settlements",
                status="sandbox_simulated",
                summary_json={"fetchedOrders": 42, "newSettlements": 2, "note": "演示沙盒同步结果"},
                triggered_by=admin_id,
                created_at=now - timedelta(days=3 - idx),
                finished_at=now - timedelta(days=3 - idx) + timedelta(seconds=12),
            )
        )
        session.add(
            IntegrationLog(
                id=demo_uuid(f"int_log.{idx}"),
                category="platform_sync",
                target_key=plat,
                level="info",
                status="ok",
                message=f"完成 {fname} 数据拉取与规范化清洗检查",
                detail_json={"connector": conn},
                actor_user_id=admin_id,
                created_at=now - timedelta(days=3 - idx),
            )
        )

    rep_file = ensure_demo_file(
        session,
        key="demo_profit_report_csv",
        filename=f"SKU利润汇总报表_{current_period}.csv",
        content_type="text/csv",
        content_bytes=(
            "SKU,店铺,销售额,净利润,币种\nINT-CUP-500,amazon-us,14520.00,4890.00,USD\n".encode()
        ),
        uploaded_by=admin_id,
        now=now,
    )
    for idx, (rname, entity, cols) in enumerate(
        (
            (
                "全站销售订单跟踪汇总表",
                "SalesOrder",
                [
                    {"field": "orderNo"},
                    {"field": "orderedAt"},
                    {"field": "status"},
                    {"field": "fulfillment"},
                    {"field": "refund"},
                ],
            ),
            (
                "各仓库存余量安全库存清单",
                "InventoryPosition",
                [
                    {"field": "warehouseId"},
                    {"field": "warehouseKind"},
                    {"field": "internalSku"},
                    {"field": "balanceQty"},
                ],
            ),
            (
                "头程在途物流发运跟踪表",
                "Shipment",
                [
                    {"field": "status"},
                    {"field": "carrierId"},
                    {"field": "originWarehouseId"},
                    {"field": "destinationWarehouseId"},
                    {"field": "eta"},
                ],
            ),
            (
                "供应链在途采购订单汇总表",
                "PurchaseOrder",
                [
                    {"field": "supplierId"},
                    {"field": "currency"},
                    {"field": "status"},
                    {"field": "total"},
                    {"field": "baseTotal"},
                ],
            ),
        )
    ):
        rep_id = demo_uuid(f"report.{idx}")
        session.add(
            Report(
                id=rep_id,
                name=rname,
                source_entity=entity,
                columns_json=cols,
                filters_json=[],
                owner_id=admin_id,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=10 - idx),
                updated_at=now - timedelta(days=1),
            )
        )
        session.flush()
        session.add(
            ReportRun(
                id=demo_uuid(f"report_run.{idx}"),
                report_id=rep_id,
                run_by=admin_id,
                file_id=rep_file.id,
                row_count=32 + idx * 8,
                contains_sensitive=False,
                created_at=now - timedelta(hours=12 - idx),
            )
        )

    us_store = stores_by_name["amazon-us"]
    snaps: list[TwinSnapshot] = []
    for idx, (kind, desc) in enumerate(
        (
            ("daily", "昨日全站库存、在途头程与现金头寸日度快照"),
            ("period_close", "2026-10 会计月结完成时点数字孪生基准"),
            ("event", "黑五促销预热档期前安全库存压测基线"),
            ("manual", "手动保存的供应链调整对比锚点"),
        )
    ):
        snap = TwinSnapshot(
            id=demo_uuid(f"twin_snap.{idx}"),
            as_of=now - timedelta(days=idx * 5 + 1),
            kind=kind,
            hash=_sha256_text(f"snap:{idx}:{kind}"),
            scope_json=["inventory", "finance", "logistics"],
            state_json={"totalCashCny": "1842600.00", "stockValueCny": "694800.00", "note": desc},
            created_by=admin_id,
            created_at=now - timedelta(days=idx * 5 + 1),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(snap)
        snaps.append(snap)
    session.flush()

    for idx, (etype, eid, field, sys_v, ext_v, ext_src, st, impact) in enumerate(
        (
            (
                "inventory",
                demo_uuid("sku.INT-CUP-500"),
                "available_qty",
                320,
                316,
                "Amazon FBA ONT8 实时回传",
                "open",
                True,
            ),
            (
                "shipment",
                demo_uuid("shipment.ship2"),
                "eta",
                "2026-12-05",
                "2026-12-08",
                "中外运空运物流轨迹推送",
                "open",
                False,
            ),
            (
                "cash",
                demo_uuid("cash_txn.ct4"),
                "bank_balance",
                "107850.24",
                "107835.24",
                "招商银行美元户回单",
                "open",
                True,
            ),
            (
                "settlement",
                demo_uuid("sku.INT-EAR-PRO"),
                "referral_fee_rate",
                "0.15",
                "0.155",
                "Amazon 电子配件新佣金费率表",
                "resolved",
                True,
            ),
        )
    ):
        session.add(
            TwinDrift(
                id=demo_uuid(f"twin_drift.{idx}"),
                handler="agent",
                agent_attempts=1,
                assignee_user_id=admin_id,
                money_impact=impact,
                entity_type=etype,
                entity_id=eid,
                store_id=us_store.id,
                field=field,
                system_value_json={"value": sys_v},
                external_value_json={"value": ext_v},
                external_source=ext_src,
                detected_at=now - timedelta(days=2 - (idx % 2)),
                status=st,
                resolution_note="已核对并同步最新佣金费率" if st == "resolved" else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(hours=5),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (sname, st, assum, res) in enumerate(
        (
            (
                "圣诞大促提价 8% 与广告加投 15% 利润推演",
                "simulated",
                {"priceDeltaPct": 8, "adSpendDeltaPct": 15},
                {"projectedNetProfitCny": "+128400.00", "stockoutRisk": "中"},
            ),
            (
                "美西海运改空派 30% 货量应对断货预警",
                "simulated",
                {"airFreightRatio": 0.30},
                {"stockoutDaysSaved": 14, "marginImpactPct": "-2.1%"},
            ),
            (
                "欧元汇率波动 -3% 敏感性压力测试",
                "promoted",
                {"eurCnyShock": -0.03},
                {"fxLossCny": "-42800.00", "hedgeSuggested": True},
            ),
            (
                "新款钛杯起订量降至 300 件资金占用模拟",
                "draft",
                {"moq": 300},
                {"cashSavedCny": "38000.00"},
            ),
        )
    ):
        session.add(
            TwinScenario(
                id=demo_uuid(f"twin_scen.{idx}"),
                name=sname,
                base_snapshot_id=snaps[0].id,
                status=st,
                assumptions_json=assum,
                simulated_actions_json=[{"action": "recalculate_margin"}],
                results_json=res,
                promoted_refs_json=[],
                owner_id=admin_id,
                version=1,
                created_at=now - timedelta(days=4 - idx),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )

    pv_default = PromptVersion(
        id=demo_uuid("prompt_ver.default.v1"),
        name="crosserp-copilot-main",
        version="v2.4",
        sha256=_sha256_text("crosserp-copilot-main-v2.4"),
        content="面向跨境电商一线文员的确定性业务助手提示词版本。",
        created_at=now - timedelta(days=30),
    )
    session.add(pv_default)
    session.flush()

    for code, name, rkind, desc, aut in (
        (
            "ops_copilot",
            "店铺运营与选品助理",
            "specialist",
            "擅长解答销售趋势、产品列表、定价与补货排查。",
            "L1",
        ),
        (
            "finance_auditor",
            "财务对账与结账协理",
            "specialist",
            "协助梳理平台结算清分、费用差异及凭证草稿。",
            "L2",
        ),
        (
            "supply_coordinator",
            "供应链与头程跟踪助理",
            "specialist",
            "跟踪供应商交期、采购收货及海外仓断货预警。",
            "L2",
        ),
        (
            "doc_parser",
            "单据识别与自动录单助理",
            "worker",
            "解析上传的发票、报价单及报表，提取结构化字段待确认。",
            "L1",
        ),
    ):
        _add_if_missing(
            session,
            AgentDefinitionRecord,
            AgentDefinitionRecord.code,
            code,
            AgentDefinitionRecord(
                id=demo_uuid(f"agent_def.{code}"),
                code=code,
                name=name,
                role_kind=rkind,
                description=desc,
                prompt_version_id=pv_default.id,
                kb_space_ids_json=[str(demo_uuid("kb_space.KB-OPS-HANDBOOK"))],
                tool_ids_json=["catalog.sku.list", "finance.profit.query"],
                max_autonomy=aut,
                enabled=True,
                version=1,
                created_at=now - timedelta(days=30),
                updated_at=now - timedelta(days=2),
            ),
        )

    for tname, kind, seff, aut in (
        ("erp_list_entities", "erp", "none", "L0"),
        ("erp_execute_action", "erp", "write", "L2"),
        ("erp_upload_ingest", "erp", "write", "L1"),
        ("erp_search_kb", "kb", "none", "L0"),
        ("erp_query_profit", "analytics", "none", "L0"),
        ("erp_check_stock", "analytics", "none", "L0"),
    ):
        _add_if_missing(
            session,
            AgentToolReg,
            AgentToolReg.name,
            tname,
            AgentToolReg(
                id=demo_uuid(f"agent_tool.{tname}"),
                name=tname,
                kind=kind,
                execution_mode="in_process",
                side_effect=seff,
                enabled=True,
                allowed_roles_json=["admin", "ops", "finance", "buyer", "warehouse"],
                rate_limit_per_minute=60,
                max_autonomy_level=aut,
                last_test_at=now - timedelta(days=1),
                last_test_ok=True,
                version=1,
                created_at=now - timedelta(days=30),
                updated_at=now - timedelta(days=1),
            ),
        )

    _add_if_missing(
        session,
        McpServerRecord,
        McpServerRecord.name,
        "跨境物流轨迹扩展接口（演示禁用）",
        McpServerRecord(
            id=demo_uuid("mcp_srv.logistics"),
            name="跨境物流轨迹扩展接口（演示禁用）",
            transport="http",
            endpoint_url="https://mcp-demo.crosserp.example/logistics",
            enabled=False,
            imported_tools_json=["track_container", "query_port_congestion"],
            version=1,
            created_at=now - timedelta(days=20),
            updated_at=now - timedelta(days=5),
        ),
    )

    for pat, mod, clvl, hlvl, req_c, desc in (
        ("Sku.create", "catalog", "L1", "L2", False, "新建标准商品档案（记录创建日志）"),
        ("Sku.update", "catalog", "L1", "L2", False, "修改商品基础规格属性"),
        ("Voucher.post", "finance", "L2", "L2", True, "过账凭证必须经审批人确认"),
        ("PurchaseOrder.submit", "procurement", "L2", "L2", True, "提交大额采购单须经人工复核"),
        ("PayrollRun.publish", "hr", "L2", "L2", True, "发布全员薪资条强制人工确认"),
    ):
        _add_if_missing(
            session,
            AutonomyPolicyRecord,
            AutonomyPolicyRecord.action_pattern,
            pat,
            AutonomyPolicyRecord(
                id=demo_uuid(f"aut_pol.{pat}"),
                action_pattern=pat,
                module=mod,
                configured_level=clvl,
                hard_cap_level=hlvl,
                requires_human_confirm=req_c,
                description=desc,
                version=1,
                updated_by=admin_id,
                updated_at=now - timedelta(days=10),
            ),
        )

    session.add(
        LlmBudget(
            id=demo_uuid(f"llm_budget.org.{current_period}"),
            scope="org",
            period=current_period,
            limit_amount=Decimal("2000.0000"),
            limit_tokens=50000000,
            currency="CNY",
            warn_percent=80,
            created_by="admin",
            created_at=now - timedelta(days=20),
        )
    )
    for idx, (q, a) in enumerate(
        (
            (
                "帮我查看目前库存告急的热门商品有哪些？",
                "已为您查询全站库存余额：美西仓和宁波前置仓有 6 款商品缺货预警，"
                "其中保温杯可用仅 140 件。",
            ),
            (
                "本月德国站点的利润状况如何？",
                "德国自营店本月销售额约为 24,800 欧元，"
                "扣除平台费用与头程运费后净毛利率为 26.4%。",
            ),
            (
                "列出待我审批的采购与费用单据。",
                "当前有 5 张待审批单据，"
                "包含 1 笔 11 月德国站 VAT 计提凭证及 1 笔保温杯大货采购单。",
            ),
        )
    ):
        call_id = demo_uuid(f"llm_call.{idx}")
        session.add(
            LlmCall(
                id=call_id,
                ts=now - timedelta(hours=idx * 5 + 1),
                user_id=admin_id,
                username="admin",
                channel="web",
                model="deepseek-chat",
                prompt_version_id=pv_default.id,
                input_tokens=820 + idx * 140,
                output_tokens=340 + idx * 90,
                latency_ms=1120 + idx * 240,
                cost_estimate=Decimal("0.0185"),
                currency="CNY",
                status="ok",
                question_text=q,
                answer_text=a,
                trace_id=f"trc_demo_{idx + 1001}",
            )
        )
        session.flush()
        session.add(
            LlmToolCall(
                id=demo_uuid(f"llm_tool_call.{idx}"),
                llm_call_id=call_id,
                seq=1,
                tool_name="erp_list_entities",
                args_json={"limit": 20},
                result_rows=10,
                latency_ms=42,
                status="ok",
            )
        )

    session.add(
        EvalRun(
            id=demo_uuid("eval_run.1"),
            ts=now - timedelta(days=3),
            model="deepseek-chat",
            prompt_version_id=pv_default.id,
            git_sha="b02d9d5000000000000000000000000000000000",
            total=42,
            passed=41,
            details_json={"passRate": "97.6%", "suite": "clerk_ux_benchmark"},
            triggered_by="admin",
        )
    )

    for idx, (tname, tkind, cron, st) in enumerate(
        (
            ("每日 09:00 安全库存与断货巡检", "scheduled", "0 9 * * *", "idle"),
            ("每周一汇率中间价自动校验任务", "scheduled", "0 8 * * 1", "idle"),
            ("月末倒数第二日未核销流水提醒", "scheduled", "0 18 29 * *", "idle"),
        )
    ):
        session.add(
            AgentTaskRecord(
                id=demo_uuid(f"agent_task.{idx}"),
                name=tname,
                task_kind=tkind,
                schedule_cron=cron,
                agent_definition_id=demo_uuid("agent_def.ops_copilot"),
                enabled=True,
                status=st,
                config_json={"notifyChannel": "in_app"},
                last_run_at=now - timedelta(days=1),
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=20),
                updated_at=now - timedelta(days=1),
            )
        )

    for idx, (fname, dkind, st, ext_data) in enumerate(
        (
            (
                "永康恒瑞 11 月批量对账发票明细.pdf",
                "invoice",
                "parsed",
                {
                    "supplier": "永康市恒瑞不锈钢制品有限公司",
                    "amount": "56400.00",
                    "currency": "CNY",
                },
            ),
            (
                "美森快船 12 月头程报价表.xlsx",
                "freight_quote",
                "parsed",
                {
                    "carrier": "美森快船",
                    "port": "SHANGHAI -> LOS ANGELES",
                    "ratePerKg": "14.50 CNY",
                },
            ),
            (
                "新品防水户外蓝牙音箱规格确认书.docx",
                "sku_spec",
                "pending_review",
                {"proposedSku": "INT-SPK-OUTDR", "unitCost": "68.00"},
            ),
        )
    ):
        session.add(
            AgentInboxItem(
                id=demo_uuid(f"agent_inbox.{idx}"),
                user_id=admin_id,
                file_name=fname,
                doc_kind=dkind,
                status=st,
                extracted_json=ext_data,
                suggestion_id=demo_uuid("agent_sugg.sg1") if idx == 0 else None,
                created_at=now - timedelta(days=2 - (idx % 2)),
                updated_at=now - timedelta(hours=4),
            )
        )

    for idx, (rname, perms) in enumerate(
        (
            ("制单员与过账审批人分离", ["voucher:create", "voucher:post"]),
            ("采购下单员与仓库收货确认分离", ["purchase:create", "receipt:confirm"]),
            ("报销申请人与打款出纳分离", ["expense:submit", "expense:pay"]),
            ("薪资算薪人与发薪复核人分离", ["payroll:calculate", "payroll:publish"]),
        )
    ):
        session.add(
            IamSodRule(
                id=demo_uuid(f"iam_sod.{idx}"),
                name=rname,
                permissions=perms,
                enabled=True,
                updated_by=admin_id,
                updated_at=now - timedelta(days=30),
            )
        )

    for fkey, perm, masked in (
        ("hr_employee.id_number", "hr:sensitive:read", True),
        ("hr_employee.bank_account", "hr:salary:read", True),
        ("hr_employee.base_salary_amount", "hr:salary:read", True),
        ("supplier.bank_account", "finance:ap:read", False),
        ("crm_customer.email", "crm:pii:read", False),
    ):
        _add_if_missing(
            session,
            IamFieldPolicy,
            IamFieldPolicy.field_key,
            fkey,
            IamFieldPolicy(
                id=demo_uuid(f"iam_fp.{fkey}"),
                field_key=fkey,
                permission=perm,
                masked=masked,
                updated_by=admin_id,
                updated_at=now - timedelta(days=30),
            ),
        )

    for idx, (dname, entity, stype, vals) in enumerate(
        (
            ("运营岗按负责店铺隔离数据", "order_line", "store", ["amazon-us", "amazon-de"]),
            (
                "仓管岗按所属物理仓隔离数据",
                "stock_balance",
                "warehouse",
                ["WH-CN-SZ", "WH-FBA-ONT8"],
            ),
            (
                "人事考勤按所属部门隔离",
                "hr_attendance_record",
                "department",
                ["DEPT-OPS", "DEPT-SCM"],
            ),
        )
    ):
        session.add(
            IamDataScopeRule(
                id=demo_uuid(f"iam_scope.{idx}"),
                name=dname,
                entity=entity,
                scope_type=stype,
                values=vals,
                updated_by=admin_id,
                updated_at=now - timedelta(days=20),
            )
        )

    ops_uid = users_by_name["ops"]
    buyer_uid = users_by_name["buyer"]
    for idx, (uid, perm, reason) in enumerate(
        (
            (ops_uid, "finance:profit:export", "黑五期间临时开放运营主管导出全站利润表"),
            (buyer_uid, "catalog:cost:read", "年度供应商调价谈判临时授权查看历史加权成本"),
        )
    ):
        session.add(
            IamTemporaryGrant(
                id=demo_uuid(f"iam_temp.{idx}"),
                user_id=uid,
                permission=perm,
                effect="allow",
                reason=reason,
                starts_at=now - timedelta(days=2),
                expires_at=now + timedelta(days=7),
                created_by=admin_id,
                created_at=now - timedelta(days=2),
            )
        )

    for idx, uid in enumerate((ops_uid, buyer_uid, users_by_name["finance"])):
        session.add(
            IamAccessReview(
                id=demo_uuid(f"iam_rev.{idx}"),
                user_id=uid,
                state="open" if idx == 0 else "approved",
                snapshot={"roles": ["ops" if idx == 0 else "member"], "stores": ["amazon-us"]},
                reviewed_by=admin_id if idx > 0 else None,
                reviewed_at=now - timedelta(days=3) if idx > 0 else None,
                created_at=now - timedelta(days=7),
            )
        )

    for dkey, vals in (
        ("currency_codes", ["CNY", "USD", "EUR", "GBP", "JPY", "CAD", "AUD"]),
        ("platform_types", ["amazon", "shopify", "tiktok", "walmart", "manual"]),
        ("shipping_terms", ["EXW", "FOB", "CIF", "DDP", "DDU"]),
        ("expense_categories", ["差旅住宿", "样机打样", "物流快递", "日常办公", "团队建设"]),
    ):
        _add_if_missing(
            session,
            IamDictionary,
            IamDictionary.key,
            dkey,
            IamDictionary(
                key=dkey,
                values=vals,
                updated_by=admin_id,
                updated_at=now - timedelta(days=30),
            ),
        )

    for idx, (akind, st, summary) in enumerate(
        (
            ("high_risk_export", "open", "检测到非财务账号尝试批量导出含成本利润明细，已拦截记录"),
            ("after_hours_login", "resolved", "欧洲站运营负责人深夜异地 IP 登录已核实为出差柏林"),
            (
                "approval_self_attempt",
                "open",
                "测试提交人尝试审批自己发起的草稿已被职责分离规则阻止",
            ),
        )
    ):
        session.add(
            AuditAlert(
                id=demo_uuid(f"audit_alert.{idx}"),
                kind=akind,
                status=st,
                detail_json={"summary": summary},
                created_at=now - timedelta(days=3 - idx),
                resolved_at=now - timedelta(days=1) if st == "resolved" else None,
                resolved_by=admin_id if st == "resolved" else None,
            )
        )

    for chain, rdays in (("business", 3650), ("ai_governance", 1825), ("security_iam", 3650)):
        _add_if_missing(
            session,
            RetentionPolicy,
            RetentionPolicy.chain,
            chain,
            RetentionPolicy(
                id=demo_uuid(f"ret_pol.{chain}"),
                chain=chain,
                retain_days=rdays,
                updated_by=admin_id,
                updated_at=now - timedelta(days=30),
            ),
        )

    session.flush()
