"""唯一的外部写出入口。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.approval.payload import compute as compute_payload
from crosserp.approval.service import hash_token, mark_exported
from crosserp.approval.state import ApprovalState
from crosserp.audit.log import append
from crosserp.core.errors import CrossErpError
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    EntityVersion,
    ExportArtifact,
    Voucher,
    VoucherLine,
)
from crosserp.ledger.targets.base import LedgerTarget
from crosserp.vouchers.accounts import AccountMapping, is_placeholder_code, read_account_chart
from crosserp.vouchers.model import VoucherDraft, VoucherLineDraft
from crosserp.vouchers.service import save_draft

# 调整草稿使用示例科目占位编码。占位编码拒绝过账。本函数只写 state=draft。
_DRAFT_ACCOUNTS = {
    "fx_diff": AccountMapping("fx_diff", "待会计核实-汇兑差", "汇兑差", "either"),
    "platform_receivable": AccountMapping(
        "platform_receivable", "待会计核实-平台应收", "平台应收", "either"
    ),
}


class ApprovalRequired(CrossErpError):
    """写出前置审批不满足。"""

    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(message)


def write_issue_adjustment_draft(
    session: Session,
    *,
    issue_id: UUID,
    store_id: UUID,
    period: str,
    amount: Decimal,
    currency: str,
    created_by: str,
) -> Voucher:
    """由对账异常写一张借贷平衡的调整凭证草稿。不导出、不过账。"""
    if not isinstance(amount, Decimal):
        raise TypeError("调整金额必须是 Decimal")
    if amount == 0:
        raise ValueError("调整金额不能为零")
    magnitude = abs(amount)
    debit_account = _DRAFT_ACCOUNTS["fx_diff"]
    credit_account = _DRAFT_ACCOUNTS["platform_receivable"]
    if amount < 0:
        debit_account, credit_account = credit_account, debit_account
    source_ref = str(issue_id)
    summary = f"异常调整 {source_ref}"
    draft = VoucherDraft(
        id=None,
        store_id=store_id,
        period=period,
        source_type="issue",
        source_id=source_ref,
        currency=currency,
        inputs_hash=_digest(
            {"issueId": source_ref, "amount": str(amount), "currency": currency, "period": period}
        ),
        accounts_hash=_digest(
            {
                key: {
                    "code": item.code,
                    "name": item.name,
                    "direction": item.direction,
                }
                for key, item in _DRAFT_ACCOUNTS.items()
            }
        ),
        created_by=created_by,
        lines=(
            VoucherLineDraft(
                1,
                debit_account.key,
                debit_account.code,
                debit_account.name,
                magnitude,
                Decimal(0),
                summary,
                source_ref,
            ),
            VoucherLineDraft(
                2,
                credit_account.key,
                credit_account.code,
                credit_account.name,
                Decimal(0),
                magnitude,
                summary,
                source_ref,
            ),
        ),
    )
    return save_draft(session, draft)


def _digest(value: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def ledger_export_dir() -> Path:
    """写出文件的唯一目录。"""
    return Path.cwd() / "exports"


def export(
    session: Session,
    batch_id: str,
    target_id: str,
    approval_token: str | None,
) -> ExportArtifact:
    """验证审批、生成 XLSX、记录产物并消费一次性 token。"""
    return export_many(
        session,
        batch_id,
        approval_token,
        target_ids=[target_id],
    )[0]


def export_many(
    session: Session,
    batch_id: str,
    approval_token: str | None,
    *,
    target_ids: list[str],
) -> list[ExportArtifact]:
    """一次校验并消费审批 token, 生成多个格式的凭证产物。"""
    if not target_ids:
        raise ValueError("至少需要一个写出目标")
    approval: Approval | None = None
    approval_id: UUID | None = None
    reason: tuple[str, str] | None = None
    bind = session.get_bind()
    # 先用独立会话完成拒绝判断，避免 SQLite 读锁挡住拒绝审计。  # noqa: RUF003
    with Session(bind=bind) as validation:
        if approval_token:
            approval = validation.scalar(
                select(Approval).where(Approval.token_hash == hash_token(approval_token))
            )
        if approval is None:
            reason = ("MISSING_APPROVAL", "没有有效审批或审批 token 不正确")
        else:
            approval_id = approval.id
            if approval.target_type + ":" + approval.target_id != batch_id:
                reason = ("TARGET_MISMATCH", "审批对象与要导出的对象不一致")
            elif approval.used_at is not None:
                reason = ("TOKEN_USED", "审批已被使用，不能重复导出")  # noqa: RUF001
            elif approval.state not in {
                ApprovalState.APPROVED.value,
                "auto_effective",
                "initiator_confirmed",
            }:
                reason = ("NOT_APPROVED", "审批当前不是已批准状态")
            else:
                current_hash = _payload_hash(validation, approval.target_type, approval.target_id)
                if current_hash != approval.payload_hash:
                    reason = (
                        "PAYLOAD_CHANGED",
                        "审批后的报表内容已经变化，请重新申请审批",  # noqa: RUF001
                    )

    if reason is not None:
        _record_denial(session, batch_id, reason[1], approval_id)
        raise ApprovalRequired(reason[0], reason[1])
    assert approval_id is not None
    approval = session.get(Approval, approval_id)
    if approval is None:
        _record_denial(session, batch_id, "审批单在导出前消失", approval_id)
        raise ApprovalRequired("MISSING_APPROVAL", "审批单在导出前消失")
    targets = [_target(target_id) for target_id in target_ids]
    if any(approval.target_type not in target.supported_types for target in targets):
        _record_denial(session, batch_id, "TARGET_TYPE_MISMATCH", approval.id)
        raise ApprovalRequired("TARGET_TYPE_MISMATCH", "审批对象类型与写出目标不匹配")
    paths = [
        target.render(
            session,
            batch_id=batch_id,
            approval_id=str(approval.id),
            output_dir=ledger_export_dir(),
        )
        for target in targets
    ]
    now = datetime.now(UTC)
    artifacts: list[ExportArtifact] = []
    for target, path in zip(targets, paths, strict=True):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        artifact = ExportArtifact(
            id=uuid4(),
            approval_id=approval.id,
            target_id=target.id,
            file_path=str(path),
            ext_ref=None,
            sha256=digest,
            created_at=now,
        )
        session.add(artifact)
        session.flush()
        artifacts.append(artifact)
    approval.used_at = now
    mark_exported(session, approval, actor="system")
    for artifact, path, target in zip(artifacts, paths, targets, strict=True):
        append(
            session,
            "system",
            "ledger.export",
            "export_artifact",
            str(artifact.id),
            None,
            {
                "approval_id": str(approval.id),
                "target_id": target.id,
                "file_path": str(path),
                "sha256": artifact.sha256,
            },
            approval_id=approval.id,
            approver_id=None,
            self_approved=False,
        )
    return artifacts


def _record_denial(
    session: Session,
    batch_id: str,
    reason: str,
    approval_id: UUID | None,
) -> None:
    """在独立事务里写拒绝审计，避免外层回滚吞掉拒绝记录。"""  # noqa: RUF002
    bind = session.get_bind()
    with Session(bind=bind) as audit_session, audit_session.begin():
        append(
            audit_session,
            "system",
            "ledger.export_denied",
            "ledger_export",
            batch_id,
            None,
            {"approval_id": None if approval_id is None else str(approval_id)},
            reason=reason,
            approval_id=approval_id,
            self_approved=False,
        )


def _payload_hash(session: Session, target_type: str, target_id: str | None = None) -> str:
    if target_id is None:
        target_id = target_type
        target_type = "profit_report"
    try:
        return compute_payload(session, target_type, target_id)
    except LookupError as exc:
        raise ApprovalRequired("MISSING_REPORT", str(exc)) from exc
    except ValueError as exc:
        raise ApprovalRequired("INVALID_TARGET", str(exc)) from exc


def export_target_catalog() -> tuple[tuple[str, frozenset[str]], ...]:
    """列出写出目标 id 及其支持的审批对象类型。"""
    targets = (_target("xlsx"), _target("kingdee_xlsx"), _target("generic_xlsx"))
    return tuple((target.id, target.supported_types) for target in targets)


def _target(target_id: str) -> LedgerTarget:
    if target_id == "xlsx":
        from crosserp.ledger.targets.xlsx import XlsxLedgerTarget

        return XlsxLedgerTarget()
    if target_id == "kingdee_xlsx":
        from crosserp.ledger.targets.kingdee_xlsx import KingdeeXlsxTarget

        return KingdeeXlsxTarget()
    if target_id == "generic_xlsx":
        from crosserp.ledger.targets.generic_xlsx import GenericXlsxTarget

        return GenericXlsxTarget()
    raise ApprovalRequired("UNKNOWN_TARGET", f"不支持的写出目标 {target_id}")


# 07 §0.3.1 演示建议数字编码与中文名(真实使用前需会计核实)
P3_DEMO_ACCOUNTS: dict[str, AccountMapping] = {
    "bank_deposit": AccountMapping("bank_deposit", "1002", "银行存款", "either"),
    "platform_receivable": AccountMapping("platform_receivable", "1122", "应收账款-平台", "either"),
    "platform_reserve": AccountMapping("platform_reserve", "1231", "其他应收款-平台预留", "either"),
    "inventory_in_transit": AccountMapping("inventory_in_transit", "1402", "在途物资", "either"),
    "inventory": AccountMapping("inventory", "1405", "库存商品", "either"),
    "landed_cost_clearing": AccountMapping(
        "landed_cost_clearing", "1405.99", "计入存货的费用", "either"
    ),
    "inventory_gain": AccountMapping("inventory_gain", "1901.01", "待处理财产损溢-盘盈", "credit"),
    "inventory_loss": AccountMapping(
        "inventory_loss", "1901.02", "待处理财产损溢-盘亏及报废", "debit"
    ),
    "ap": AccountMapping("ap", "2202", "应付账款", "either"),
    "grni": AccountMapping("grni", "2202.01", "应付账款-暂估", "either"),
    "vat_output": AccountMapping("vat_output", "2221.01", "应交税费-应交增值税(销项)", "credit"),
    "vat_input": AccountMapping("vat_input", "2221.02", "应交税费-应交增值税(进项)", "debit"),
    "opening_equity": AccountMapping("opening_equity", "3103", "期初余额对方", "either"),
    "current_year_profit": AccountMapping("current_year_profit", "4103", "本年利润", "either"),
    "sales_revenue": AccountMapping("sales_revenue", "6001", "主营业务收入", "credit"),
    "refund_revenue": AccountMapping("refund_revenue", "6001.01", "主营业务收入冲减", "debit"),
    "cogs": AccountMapping("cogs", "6401", "主营业务成本", "either"),
    "platform_fee": AccountMapping("platform_fee", "6601.01", "销售费用-平台佣金", "debit"),
    "ad_cost": AccountMapping("ad_cost", "6601.02", "销售费用-广告费", "debit"),
    "refund_fee": AccountMapping("refund_fee", "6601.03", "平台费用冲回", "credit"),
    "fba_fee": AccountMapping("fba_fee", "6601.04", "销售费用-FBA配送费", "debit"),
    "fx_diff": AccountMapping("fx_diff", "6603.01", "财务费用-已实现汇兑损益", "either"),
    "bank_charge": AccountMapping("bank_charge", "6603.02", "财务费用-银行手续费", "debit"),
    "fx_unrealized": AccountMapping(
        "fx_unrealized", "6603.03", "财务费用-未实现汇兑损益", "either"
    ),
    "admin_expense": AccountMapping("admin_expense", "6602", "管理费用-报销及差旅", "debit"),
    "employee_advance": AccountMapping(
        "employee_advance", "1221.01", "其他应收款-员工借款", "either"
    ),
    "other_payable_employee": AccountMapping(
        "other_payable_employee", "2241.01", "其他应付款-员工报销", "either"
    ),
}


def resolve_posting_accounts(*, allow_placeholder: bool = False) -> dict[str, AccountMapping]:
    """解析过账科目映射; 若 CROSSERP_ACCOUNTS_FILE 存在则优先读取并在过账前拦截占位码."""
    configured = (
        os.environ["CROSSERP_ACCOUNTS_FILE"].strip()
        if "CROSSERP_ACCOUNTS_FILE" in os.environ
        else ""
    )
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            accounts, _digest = read_account_chart(path)
            if not allow_placeholder:
                for mapping in accounts.values():
                    if is_placeholder_code(mapping.code):
                        raise APIError(
                            ErrorCode.PLACEHOLDER_ACCOUNT_CODE,
                            f"科目 {mapping.key} 使用占位编码 {mapping.code}, 不能过账",
                            details={"accountKey": mapping.key, "code": mapping.code},
                            status_code=422,
                        )
            merged = dict(P3_DEMO_ACCOUNTS)
            merged.update(accounts)
            return merged
    return dict(P3_DEMO_ACCOUNTS)


def _validate_lines_balance(lines: Sequence[VoucherLineDraft]) -> tuple[Decimal, Decimal]:
    if not lines:
        raise APIError(ErrorCode.LEDGER_UNBALANCED, "凭证至少需要一条分录", status_code=422)
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for line in lines:
        if line.debit < 0 or line.credit < 0:
            raise APIError(ErrorCode.LEDGER_UNBALANCED, "分录金额不能为负数", status_code=422)
        if line.debit > 0 and line.credit > 0:
            raise APIError(
                ErrorCode.LEDGER_UNBALANCED, "一条分录不能同时有借方和贷方", status_code=422
            )
        if line.debit == 0 and line.credit == 0:
            raise APIError(ErrorCode.LEDGER_UNBALANCED, "分录借贷不能同时为零", status_code=422)
        total_debit += line.debit
        total_credit += line.credit
    if total_debit != total_credit:
        raise APIError(
            ErrorCode.LEDGER_UNBALANCED,
            f"凭证借贷不平: 借方 {total_debit} != 贷方 {total_credit}",
            details={"totalDebit": str(total_debit), "totalCredit": str(total_credit)},
            status_code=422,
        )
    return total_debit, total_credit


def _check_period_open(session: Session, period: str, *, allow_closed_period: bool) -> None:
    period_row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if period_row is not None and period_row.status == "closed" and not allow_closed_period:
        raise APIError(
            ErrorCode.PERIOD_CLOSED,
            f"会计期间 {period} 已结账",
            details={"period": period},
            status_code=409,
        )


def _voucher_hashes(
    *,
    store_id: UUID | None,
    period: str,
    source_type: str,
    source_id: str,
    currency: str,
    reverses_voucher_id: UUID | None,
    adjusts_voucher_id: UUID | None,
    lines: Sequence[VoucherLineDraft],
) -> tuple[str, str]:
    inputs_hash = _digest(
        {
            "storeId": None if store_id is None else str(store_id),
            "period": period,
            "sourceType": source_type,
            "sourceId": source_id,
            "currency": currency,
            "reversesVoucherId": None if reverses_voucher_id is None else str(reverses_voucher_id),
            "adjustsVoucherId": None if adjusts_voucher_id is None else str(adjusts_voucher_id),
            "lines": [
                {
                    "lineNo": line.line_no,
                    "accountKey": line.account_key,
                    "accountCode": line.account_code,
                    "debit": str(line.debit),
                    "credit": str(line.credit),
                    "summary": line.summary,
                    "sourceRef": line.source_ref,
                }
                for line in lines
            ],
        }
    )
    accounts_hash = _digest(
        {line.account_key: {"code": line.account_code, "name": line.account_name} for line in lines}
    )
    return inputs_hash, accounts_hash


def _snapshot_voucher(row: Voucher, lines: Sequence[VoucherLine]) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "voucherNo": row.voucher_no,
        "period": row.period,
        "state": row.state,
        "docstatus": row.docstatus,
        "totalDebit": str(row.total_debit),
        "totalCredit": str(row.total_credit),
        "inputsHash": row.inputs_hash,
        "accountsHash": row.accounts_hash,
        "lines": [
            {
                "lineNo": line.line_no,
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "debit": str(line.debit),
                "credit": str(line.credit),
                "summary": line.summary,
                "sourceRef": line.source_ref,
            }
            for line in lines
        ],
    }


def create_balanced_voucher_draft(
    session: Session,
    *,
    store_id: UUID | None,
    period: str,
    source_type: str,
    source_id: str,
    currency: str,
    origin: str,
    created_by: str,
    on_behalf_of: UUID | None,
    reverses_voucher_id: UUID | None,
    adjusts_voucher_id: UUID | None,
    lines: Sequence[VoucherLineDraft],
    allow_closed_period: bool,
    provenance_json: dict[str, Any] | None,
) -> Voucher:
    """P3 唯一凭证草稿创建入口: 校验借贷平衡、期间开放与同来源去重, 并写初始 EntityVersion."""
    total_debit, total_credit = _validate_lines_balance(lines)
    _check_period_open(session, period, allow_closed_period=allow_closed_period)

    store_clause = Voucher.store_id.is_(None) if store_id is None else Voucher.store_id == store_id
    existing = session.scalar(
        select(Voucher).where(
            store_clause,
            Voucher.period == period,
            Voucher.source_type == source_type,
            Voucher.source_id == source_id,
            Voucher.state.notin_(("void", "reversed")),
        )
    )
    if existing is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "同一来源已有未作废或未冲销凭证",
            details={
                "sourceType": source_type,
                "sourceId": source_id,
                "existingId": str(existing.id),
            },
            status_code=409,
        )

    inputs_hash, accounts_hash = _voucher_hashes(
        store_id=store_id,
        period=period,
        source_type=source_type,
        source_id=source_id,
        currency=currency,
        reverses_voucher_id=reverses_voucher_id,
        adjusts_voucher_id=adjusts_voucher_id,
        lines=lines,
    )
    row_id = uuid4()
    now = datetime.now(UTC)
    voucher_no = f"VCH-{period.replace('-', '')}-{row_id.hex[:8].upper()}"
    row = Voucher(
        id=row_id,
        voucher_no=voucher_no,
        store_id=store_id,
        period=period,
        source_type=source_type,
        source_id=source_id,
        state="draft",
        docstatus=0,
        origin=origin,
        on_behalf_of=on_behalf_of,
        reverses_voucher_id=reverses_voucher_id,
        reversed_by_voucher_id=None,
        replaces_voucher_id=None,
        adjusts_voucher_id=adjusts_voucher_id,
        company_id=None,
        currency=currency,
        total_debit=total_debit,
        total_credit=total_credit,
        inputs_hash=inputs_hash,
        accounts_hash=accounts_hash,
        provenance_json=provenance_json,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()

    line_rows: list[VoucherLine] = []
    for line in lines:
        line_row = VoucherLine(
            id=uuid4(),
            voucher_id=row.id,
            line_no=line.line_no,
            account_key=line.account_key,
            account_code=line.account_code,
            account_name=line.account_name,
            debit=line.debit,
            credit=line.credit,
            summary=line.summary,
            source_ref=line.source_ref,
        )
        session.add(line_row)
        line_rows.append(line_row)
    session.flush()

    snapshot = _snapshot_voucher(row, line_rows)
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="Voucher",
            entity_id=str(row.id),
            version=1,
            changed_at=now,
            actor_type="agent" if origin == "agent" else "human",
            actor_id=None,
            on_behalf_of=on_behalf_of,
            channel="web",
            action_id="Voucher.create",
            before_json=None,
            after_json=snapshot,
            diff_json=snapshot,
        )
    )
    session.flush()
    return row


def revise_voucher_draft(
    session: Session,
    *,
    voucher_id: UUID,
    period: str,
    lines: Sequence[VoucherLineDraft],
    updated_by: str,
) -> tuple[dict[str, Any], Voucher]:
    """修改 draft 或 rejected 状态凭证分录并重置为 draft."""
    row = session.get(Voucher, voucher_id)
    if row is None:
        raise not_found(message="凭证不存在")
    if row.state not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"凭证当前状态 {row.state} 不允许修改",
            details={"state": row.state},
            status_code=409,
        )
    _check_period_open(session, period, allow_closed_period=False)
    total_debit, total_credit = _validate_lines_balance(lines)

    old_lines = list(
        session.scalars(
            select(VoucherLine)
            .where(VoucherLine.voucher_id == row.id)
            .order_by(VoucherLine.line_no)
        )
    )
    before_dict = _snapshot_voucher(row, old_lines)
    before_dict["updatedBy"] = updated_by

    session.execute(delete(VoucherLine).where(VoucherLine.voucher_id == row.id))
    session.flush()

    for line in lines:
        session.add(
            VoucherLine(
                id=uuid4(),
                voucher_id=row.id,
                line_no=line.line_no,
                account_key=line.account_key,
                account_code=line.account_code,
                account_name=line.account_name,
                debit=line.debit,
                credit=line.credit,
                summary=line.summary,
                source_ref=line.source_ref,
            )
        )

    inputs_hash, accounts_hash = _voucher_hashes(
        store_id=row.store_id,
        period=period,
        source_type=row.source_type,
        source_id=row.source_id,
        currency=row.currency,
        reverses_voucher_id=row.reverses_voucher_id,
        adjusts_voucher_id=row.adjusts_voucher_id,
        lines=lines,
    )
    row.period = period
    row.total_debit = total_debit
    row.total_credit = total_credit
    row.inputs_hash = inputs_hash
    row.accounts_hash = accounts_hash
    row.state = "draft"
    row.docstatus = 0
    row.updated_at = datetime.now(UTC)
    session.flush()
    return before_dict, row


def post_approved_voucher(
    session: Session,
    *,
    voucher_id: UUID,
    approval: Approval | None,
    allow_closed_period: bool,
) -> Voucher:
    """唯一凭证过账出口: 严检审批状态、分录平衡、非占位编码与期间状态, 同步冲销原凭证."""
    if approval is None or approval.state not in {
        ApprovalState.APPROVED.value,
        "auto_effective",
        "initiator_confirmed",
    }:
        raise APIError(ErrorCode.FORBIDDEN, "未通过审批不能过账", status_code=403)

    row = session.get(Voucher, voucher_id)
    if row is None:
        raise not_found(message="凭证不存在")
    if row.state not in {"draft", "pending", "approved"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"凭证当前状态 {row.state} 不能过账",
            details={"state": row.state},
            status_code=409,
        )

    lines = list(
        session.scalars(
            select(VoucherLine)
            .where(VoucherLine.voucher_id == row.id)
            .order_by(VoucherLine.line_no)
        )
    )
    if not lines:
        raise APIError(ErrorCode.LEDGER_UNBALANCED, "凭证无分录, 不能过账", status_code=422)

    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for line in lines:
        if line.debit < 0 or line.credit < 0:
            raise APIError(ErrorCode.LEDGER_UNBALANCED, "分录金额不能为负数", status_code=422)
        if (line.debit > 0 and line.credit > 0) or (line.debit == 0 and line.credit == 0):
            raise APIError(
                ErrorCode.LEDGER_UNBALANCED,
                f"第 {line.line_no} 行分录借贷方向非法",
                status_code=422,
            )
        if is_placeholder_code(line.account_code):
            raise APIError(
                ErrorCode.PLACEHOLDER_ACCOUNT_CODE,
                f"分录 {line.line_no} 使用占位编码 {line.account_code}, 不能过账",
                details={"lineNo": line.line_no, "accountCode": line.account_code},
                status_code=422,
            )
        total_debit += line.debit
        total_credit += line.credit

    if (
        total_debit != total_credit
        or row.total_debit != total_debit
        or row.total_credit != total_credit
    ):
        raise APIError(
            ErrorCode.LEDGER_UNBALANCED,
            f"凭证借贷不平: 借方 {total_debit} != 贷方 {total_credit}",
            status_code=422,
        )

    _check_period_open(session, row.period, allow_closed_period=allow_closed_period)

    now = datetime.now(UTC)
    if row.reverses_voucher_id is not None:
        stmt = select(Voucher).where(Voucher.id == row.reverses_voucher_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        orig = session.scalar(stmt)
        if orig is None:
            raise not_found(message="被冲销原凭证不存在")
        if orig.state != "posted" or orig.reversed_by_voucher_id is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "原凭证未过账或已被冲销",
                details={"origId": str(orig.id), "origState": orig.state},
                status_code=409,
            )
        orig.state = "reversed"
        orig.docstatus = 2
        orig.reversed_by_voucher_id = row.id
        orig.updated_at = now

    row.state = "posted"
    row.docstatus = 1
    row.updated_at = now
    session.flush()
    return row


def create_reversal_voucher_draft(
    session: Session,
    *,
    voucher_id: UUID,
    target_period: str,
    origin: str,
    created_by: str,
    on_behalf_of: UUID | None,
    reason: str,
    allow_closed_period: bool,
) -> Voucher:
    """对已过账凭证生成全额红字冲销草稿(借贷完全对调)."""
    orig = session.get(Voucher, voucher_id)
    if orig is None:
        raise not_found(message="原凭证不存在")
    if orig.state != "posted" or orig.reversed_by_voucher_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已过账且未冲销凭证允许生成红字冲销",
            details={"state": orig.state, "reversedBy": str(orig.reversed_by_voucher_id)},
            status_code=409,
        )
    orig_lines = list(
        session.scalars(
            select(VoucherLine)
            .where(VoucherLine.voucher_id == orig.id)
            .order_by(VoucherLine.line_no)
        )
    )
    reversal_lines = tuple(
        VoucherLineDraft(
            line_no=line.line_no,
            account_key=line.account_key,
            account_code=line.account_code,
            account_name=line.account_name,
            debit=line.credit,
            credit=line.debit,
            summary=f"红字冲销 {line.summary} ({reason})"[:200],
            source_ref=line.source_ref,
        )
        for line in orig_lines
    )
    return create_balanced_voucher_draft(
        session,
        store_id=orig.store_id,
        period=target_period,
        source_type="reversal",
        source_id=str(orig.id),
        currency=orig.currency,
        origin=origin,
        created_by=created_by,
        on_behalf_of=on_behalf_of,
        reverses_voucher_id=orig.id,
        adjusts_voucher_id=None,
        lines=reversal_lines,
        allow_closed_period=allow_closed_period,
        provenance_json={"reversesVoucherId": str(orig.id), "reason": reason},
    )
