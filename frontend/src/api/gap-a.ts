import { type LookupBundle, isUuidLike, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { decidePendingEntityApproval } from '@/api/_p3-approval'
import { httpRequest, isRealModule } from '@/api/http'
import { formatDeptLabel } from '@/utils/friendly-labels'
import { assertCan, assertPermission, delay } from '@/api/mock-client'
import { expenseApprovalPermissionKeys } from '@/config/permissions'
import { FlowError } from '@/mocks/services/errors'
import * as service from '@/mocks/services/gap-a'
import type { CurrencyCode } from '@/types/domain'
import type {
  BudgetRow,
  CogsRun,
  EmployeeLoan,
  ExpenseClaim,
  ExpenseClaimLine,
  ExpenseClaimStatus,
  ExpensePolicy,
  ExportRebateDocument,
  ExportRebateRow,
  FxRevaluationRow,
  GapAAuditEvent,
  GapAVoucher,
  GapApprovalStatus,
  LedgerEntry,
  PeriodCloseState,
  StatementRow,
  TravelRequest,
  TrialBalanceRow,
  VatReturnRow,
  VoucherSourceLink,
} from '@/types/gap-a'
import { type Minor, minorFromDecimal } from '@/utils/money'
import type { AppAction } from '@/utils/permission'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const PERIOD_RE = /^\d{4}-(?:0[1-9]|1[0-2])$/
const BUDGET_WARNING_BPS = 8000
const DEFAULT_PAYABLE_ACCOUNT = '其他应付款-员工'

const MOCK_POLICY_CATEGORY_MAP: Record<string, string> = {
  'policy-transport': '交通',
  'policy-hotel': '住宿',
  'policy-meal': '餐补',
}

function assertAny(actions: AppAction[]) {
  let lastError: unknown

  for (const action of actions) {
    try {
      return assertCan(action)
    }
    catch (error) {
      lastError = error
    }
  }

  throw lastError instanceof Error ? lastError : new Error('当前角色不能执行这个操作')
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isUuid(value: string | null | undefined): value is string {
  return typeof value === 'string' && UUID_RE.test(value.trim())
}

function isNotFoundError(error: unknown): boolean {
  return error instanceof FlowError && error.status === 404
}

function safeText(value: unknown, fallback = ''): string {
  if (typeof value === 'string')
    return value.trim()

  if (typeof value === 'number' && Number.isFinite(value))
    return String(value)

  return fallback
}

function asCurrencyCode(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function moneyMinor(raw: unknown, fallback: Minor = 0): Minor {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (/^-?\d+$/.test(trimmed))
      return Math.trunc(Number(trimmed))

    try {
      return minorFromDecimal(trimmed)
    }
    catch {
      return fallback
    }
  }

  if (isRecord(raw) && 'amountMinor' in raw)
    return moneyMinor(raw.amountMinor, fallback)

  return fallback
}

function toSafeMinorInt(value: number, label = '金额'): number {
  if (typeof value !== 'number' || !Number.isFinite(value))
    throw new FlowError(`${label}必须是有效的有限数值`, { code: 'VALIDATION_FAILED', status: 422 })

  return Math.trunc(value)
}

function moneyCurrency(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (isRecord(raw) && raw.currency !== undefined)
    return asCurrencyCode(raw.currency, fallback)

  return fallback
}

function extractItems(payload: unknown): unknown[] {
  if (Array.isArray(payload))
    return payload

  if (isRecord(payload)) {
    if (Array.isArray(payload.items))
      return payload.items

    if (Array.isArray(payload.data))
      return payload.data
  }

  return []
}

async function fetchAllPages(
  path: string,
  query: Record<string, string | number | boolean | undefined | null> = {},
): Promise<Record<string, unknown>[]> {
  const collected: Record<string, unknown>[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const payload = await httpRequest<unknown>('GET', path, {
      query: { ...query, page, pageSize: DEFAULT_PAGE_SIZE },
    })

    const items = extractItems(payload).filter(isRecord)

    collected.push(...items)

    if (Array.isArray(payload))
      break

    const total = isRecord(payload) && typeof payload.total === 'number' ? payload.total : items.length
    if (collected.length >= total || items.length < DEFAULT_PAGE_SIZE)
      break
  }

  return collected
}

async function getDetailOrNull(path: string): Promise<Record<string, unknown> | null> {
  try {
    const payload = await httpRequest<unknown>('GET', path)

    return isRecord(payload) ? payload : null
  }
  catch (error) {
    if (isNotFoundError(error))
      return null

    throw error
  }
}

function isValidPeriod(period: string | undefined): period is string {
  return typeof period === 'string' && PERIOD_RE.test(period.trim())
}

function currentMonthPeriod(): string {
  return new Date().toISOString().slice(0, 7)
}

function mapClaimStatus(rawStatus: unknown, voucherId?: unknown): ExpenseClaimStatus {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'paid' || status === 'posted' || (typeof voucherId === 'string' && voucherId.length > 0))
    return 'posted'

  if (status === 'approved' || status === 'finance_approved')
    return 'finance_approved'

  if (status === 'manager_approved')
    return 'manager_approved'

  if (status === 'pending' || status === 'submitted' || status === 'awaiting_initiator')
    return 'submitted'

  if (status === 'rejected' || status === 'withdrawn')
    return 'rejected'

  return 'draft'
}

function mapApprovalSteps(status: ExpenseClaimStatus): ExpenseClaim['approvalSteps'] {
  if (status === 'posted' || status === 'finance_approved') {
    return [
      { title: '部门主管', status: 'approved' },
      { title: '财务', status: 'approved' },
    ]
  }

  if (status === 'manager_approved') {
    return [
      { title: '部门主管', status: 'approved' },
      { title: '财务', status: 'pending' },
    ]
  }

  if (status === 'rejected') {
    return [
      { title: '部门主管', status: 'rejected' },
      { title: '财务', status: 'pending' },
    ]
  }

  return [
    { title: '部门主管', status: 'pending' },
    { title: '财务', status: 'pending' },
  ]
}

type ExpenseLookups = Pick<LookupBundle, 'employees' | 'users' | 'departments'>

function resolveExpenseActorName(
  employeeId: unknown,
  explicitName: unknown,
  lookups?: ExpenseLookups,
): string {
  if (lookups) {
    const empHit = resolveLabelOrFallback(lookups.employees, employeeId, explicitName, '')
    if (empHit)
      return empHit
    const userHit = resolveLabelOrFallback(lookups.users, employeeId, explicitName, '')
    if (userHit)
      return userHit
  }
  const explicit = safeText(explicitName)
  if (explicit && !isUuidLike(explicit))
    return explicit
  const rawEmp = safeText(employeeId)

  return rawEmp && !isUuidLike(rawEmp) ? rawEmp : '企业员工'
}

function resolveExpenseDeptName(rawDept: unknown, lookups?: ExpenseLookups): string {
  const dept = safeText(rawDept)
  if (!dept)
    return '运营部'
  const mapped = lookups ? resolveLabelOrFallback(lookups.departments, dept, undefined, '') : ''

  return formatDeptLabel(mapped || dept)
}

function formatExpenseDocNo(prefix: string, rawNo: unknown, id: string): string {
  const explicit = safeText(rawNo)
  if (explicit && !isUuidLike(explicit))
    return explicit

  return isUuid(id) ? `${prefix}-${id.replace(/-/g, '').slice(0, 6).toUpperCase()}` : id
}

function mapClaim(raw: Record<string, unknown>, lookups?: ExpenseLookups): ExpenseClaim {
  const id = safeText(raw.id)
  const currency = moneyCurrency(raw.total, asCurrencyCode(raw.currency))
  const total = moneyMinor(raw.total)
  const status = mapClaimStatus(raw.status, raw.voucherId)
  const provenance = isRecord(raw.provenance) ? raw.provenance : {}
  const attachments = Array.isArray(raw.attachments) ? raw.attachments.filter(isRecord) : []
  const firstAttachment = attachments[0]
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []

  const lines: ExpenseClaimLine[] = rawLines.map((line, index) => ({
    id: safeText(line.id, `${id}-${safeText(line.lineNo, String(index + 1))}`),
    category: safeText(line.category, '一般费用'),
    merchant: safeText(line.merchant ?? line.description, '—'),
    amount: moneyMinor(line.amount),
    currency: moneyCurrency(line.amount, currency),
    occurredOn: safeText(line.occurredOn ?? raw.createdAt).slice(0, 10),
    note: safeText(line.description ?? line.note),
  }))

  const overCapReason = safeText(provenance.overCapReason)
  const standardLimit = moneyMinor(provenance.standardLimitMinor, total)
  const createdAt = safeText(raw.createdAt)

  return {
    id,
    docNo: formatExpenseDocNo('EXP', raw.claimNo, id),
    claimantId: safeText(raw.employeeId) || undefined,
    identityStatus: 'resolved',
    claimant: resolveExpenseActorName(raw.employeeId, raw.employeeName ?? raw.claimantName, lookups),
    department: resolveExpenseDeptName(raw.department, lookups),
    status,
    total,
    currency,
    standardLimit,
    overStandard: Boolean(overCapReason) || (standardLimit > 0 && total > standardLimit),
    attachmentName: safeText(firstAttachment?.name ?? firstAttachment?.fileId),
    origin: raw.origin === 'agent' || raw.origin === 'ai' ? 'ai' : 'human',
    lines,
    approvalSteps: mapApprovalSteps(status),
    budgetPeriod: createdAt.slice(0, 7),
    createdAt,
  }
}

function mapLoanStatus(rawStatus: unknown): EmployeeLoan['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'repaid')
    return 'repaid'

  if (status === 'approved' || status === 'paid')
    return 'approved'

  if (status === 'pending' || status === 'submitted')
    return 'submitted'

  return 'draft'
}

function mapLoan(raw: Record<string, unknown>, lookups?: ExpenseLookups): EmployeeLoan {
  const id = safeText(raw.id || raw.loanId)
  const currency = moneyCurrency(raw.amount, asCurrencyCode(raw.currency))
  const amount = moneyMinor(raw.amount)
  const outstanding = moneyMinor(raw.outstanding)
  const settled = Math.max(0, amount - outstanding)
  const repayments = Array.isArray(raw.repayments) ? raw.repayments : []

  const repaymentAmounts = repayments
    .map(item => (isRecord(item) ? moneyMinor(item.amount ?? item.amountMinor) : moneyMinor(item)))
    .filter(value => value > 0)

  return {
    id,
    docNo: formatExpenseDocNo('LOAN', raw.loanNo, id),
    claimantId: safeText(raw.employeeId) || undefined,
    identityStatus: 'resolved',
    claimant: resolveExpenseActorName(raw.employeeId, raw.employeeName ?? raw.claimantName, lookups),
    purpose: safeText(raw.reason),
    status: mapLoanStatus(raw.status),
    amount,
    settled,
    outstanding,
    currency,
    dueOn: safeText(raw.paidAt ?? raw.createdAt).slice(0, 10),
    repaymentAmounts: repaymentAmounts.length > 0 ? repaymentAmounts : undefined,
    audit: [],
  }
}

function mapTripStatus(rawStatus: unknown): TravelRequest['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'approved')
    return 'approved'

  if (status === 'rejected' || status === 'withdrawn')
    return 'rejected'

  if (status === 'submitted' || status === 'pending' || status === 'awaiting_initiator')
    return 'submitted'

  return 'draft'
}

function mapTrip(raw: Record<string, unknown>, lookups?: ExpenseLookups): TravelRequest {
  const id = safeText(raw.id || raw.tripId)
  const currency = moneyCurrency(raw.budget, asCurrencyCode(raw.currency))

  return {
    id,
    docNo: formatExpenseDocNo('TRV', raw.tripNo, id),
    claimantId: safeText(raw.employeeId) || undefined,
    identityStatus: 'resolved',
    claimant: resolveExpenseActorName(raw.employeeId, raw.employeeName ?? raw.claimantName, lookups),
    destination: safeText(raw.destination),
    startOn: safeText(raw.startDate ?? raw.startOn).slice(0, 10),
    endOn: safeText(raw.endDate ?? raw.endOn).slice(0, 10),
    budget: moneyMinor(raw.budget),
    currency,
    status: mapTripStatus(raw.status),
    linkedClaimId: safeText(raw.matchedClaimId) || undefined,
  }
}

function mapPolicy(raw: Record<string, unknown>): ExpensePolicy {
  const rules = isRecord(raw.rules) ? raw.rules : {}
  const currency = moneyCurrency(raw.capAmount, asCurrencyCode(raw.currency))

  return {
    id: safeText(raw.id),
    category: safeText(raw.category),
    department: safeText(rules.department, '全公司'),
    limit: raw.capAmount !== null && raw.capAmount !== undefined ? moneyMinor(raw.capAmount) : 0,
    currency,
    effectiveFrom: safeText(rules.effectiveFrom ?? raw.createdAt).slice(0, 10),
    active: Boolean(raw.active ?? true),
    debitAccount: safeText(rules.debitAccount) || undefined,
    creditAccount: safeText(rules.creditAccount, DEFAULT_PAYABLE_ACCOUNT),
    mappingNote: safeText(rules.mappingNote) || undefined,
  }
}

function mapBudget(raw: Record<string, unknown>): BudgetRow {
  const currency = moneyCurrency(raw.amount, asCurrencyCode(raw.currency))
  const budget = moneyMinor(raw.amount)
  const actual = moneyMinor(raw.used)
  let status: BudgetRow['status'] = 'normal'

  if (budget > 0 && actual >= budget)
    status = 'exceeded'
  else if (budget > 0 && actual * 10000 >= budget * BUDGET_WARNING_BPS)
    status = 'warning'

  return {
    id: safeText(raw.id || raw.budgetId),
    period: safeText(raw.period),
    department: safeText(raw.department),
    account: safeText(raw.account, '部门费用预算'),
    budget,
    actual,
    currency,
    status,
  }
}

function mapLedgerEntry(raw: Record<string, unknown>): LedgerEntry {
  const currency = moneyCurrency(raw.debit, asCurrencyCode(raw.currency))

  return {
    id: safeText(raw.id),
    period: safeText(raw.period),
    voucherId: safeText(raw.voucherId),
    account: safeText(raw.accountName ?? raw.account ?? raw.accountKey),
    summary: safeText(raw.summary),
    debit: moneyMinor(raw.debit),
    credit: moneyMinor(raw.credit),
    currency,
    sourceType: safeText(raw.sourceType),
    sourceId: safeText(raw.sourceId),
  }
}

function mapTrialBalanceRow(raw: Record<string, unknown>): TrialBalanceRow {
  const currency = moneyCurrency(raw.closing, asCurrencyCode(raw.currency))

  return {
    account: safeText(raw.accountName ?? raw.account ?? raw.accountKey),
    opening: moneyMinor(raw.opening),
    debit: moneyMinor(raw.debit),
    credit: moneyMinor(raw.credit),
    closing: moneyMinor(raw.closing),
    currency,
  }
}

function mapStatementRow(raw: Record<string, unknown>): StatementRow {
  const currency = moneyCurrency(raw.amount, asCurrencyCode(raw.currency))

  return {
    account: safeText(raw.account),
    label: safeText(raw.label ?? raw.account),
    amount: moneyMinor(raw.amount),
    currency,
    sourceIds: Array.isArray(raw.sourceIds) ? raw.sourceIds.map(item => String(item)) : [],
  }
}

function mapPeriodState(raw: Record<string, unknown>): PeriodCloseState {
  const rawStatus = safeText(raw.status).toLowerCase()
  const status: PeriodCloseState['status'] = rawStatus === 'closed' || rawStatus === 'closing' ? rawStatus : 'open'
  const rawChecklist = Array.isArray(raw.checklist) ? raw.checklist.filter(isRecord) : []

  const checks = rawChecklist.map((item, index) => ({
    id: safeText(item.key ?? item.id, `check-${index + 1}`),
    label: safeText(item.title ?? item.label),
    passed: Boolean(item.passed),
    detail: typeof item.detail === 'string'
      ? item.detail
      : (isRecord(item.details) ? JSON.stringify(item.details) : ''),
  }))

  return {
    period: safeText(raw.period),
    status,
    checks,
    closedAt: safeText(raw.closedAt) || undefined,
  }
}

function mapCogsStatus(rawStatus: unknown): CogsRun['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'preview' || status === 'drafted' || status === 'submitted' || status === 'posted')
    return status

  return 'drafted'
}

function mapCogsRun(raw: Record<string, unknown>): CogsRun {
  const currency = moneyCurrency(raw.totalCost, asCurrencyCode(raw.currency))
  const lines = Array.isArray(raw.lines) ? raw.lines : []

  return {
    id: safeText(raw.id),
    period: safeText(raw.period),
    outboundCount: lines.length,
    amount: moneyMinor(raw.totalCost),
    currency,
    status: mapCogsStatus(raw.status),
    voucherId: safeText(raw.voucherId) || undefined,
  }
}

function mapFxStatus(rawStatus: unknown): FxRevaluationRow['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'posted')
    return 'posted'

  if (status === 'drafted' || status === 'vouchered')
    return 'drafted'

  return 'preview'
}

function mapFxRow(raw: Record<string, unknown>): FxRevaluationRow {
  return {
    id: safeText(raw.id),
    period: safeText(raw.period),
    currency: asCurrencyCode(raw.currency, 'USD'),
    closingRate: safeText(raw.closingRate ?? raw.rateText),
    balance: moneyMinor(raw.baseCny),
    gainLoss: moneyMinor(raw.diffCny),
    status: mapFxStatus(raw.status),
    voucherId: safeText(raw.voucherId) || undefined,
  }
}

function mapVatStatus(rawStatus: unknown): VatReturnRow['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'submitted' || status === 'pending' || status === 'approved' || status === 'filed')
    return 'submitted'

  if (status === 'ready')
    return 'ready'

  return 'draft'
}

function mapVatRow(raw: Record<string, unknown>): VatReturnRow {
  const details = isRecord(raw.details) ? raw.details : {}
  const currency = moneyCurrency(raw.amount, asCurrencyCode(raw.currency, 'EUR'))
  const payable = moneyMinor(raw.amount)

  return {
    id: safeText(raw.id),
    store: safeText(raw.country ?? raw.storeId),
    period: safeText(raw.period),
    outputTax: moneyMinor(details.outputTax, payable),
    inputTax: moneyMinor(details.inputTax, 0),
    payable,
    dueOn: safeText(details.dueOn ?? raw.updatedAt).slice(0, 10),
    status: mapVatStatus(raw.status),
    currency,
    submittedAt: safeText(raw.submittedAt) || undefined,
  }
}

function normalizeRebateDocType(rawType: unknown): ExportRebateDocument['documentType'] {
  const raw = safeText(rawType)
  const lower = raw.toLowerCase()

  if (raw === '报关单' || lower === 'customs_declaration' || lower === 'customs')
    return '报关单'

  if (raw === '进项发票' || raw === '发票' || lower === 'vat_invoice' || lower === 'input_invoice' || lower === 'commercial_invoice' || lower === 'invoice')
    return '进项发票'

  if (raw === '运输凭证' || lower === 'transport_doc' || lower === 'shipping_doc' || lower === 'bill_of_lading')
    return '运输凭证'

  return '其他'
}

function serializeRebateDocType(documentType: unknown): string {
  const raw = safeText(documentType)
  const lower = raw.toLowerCase()

  if (raw === '报关单' || lower === 'customs_declaration' || lower === 'customs')
    return 'customs_declaration'

  if (raw === '进项发票' || raw === '发票' || lower === 'invoice' || lower === 'vat_invoice' || lower === 'commercial_invoice' || lower === 'input_invoice')
    return 'invoice'

  if (raw === '运输凭证' || lower === 'transport_doc' || lower === 'shipping_doc' || lower === 'bill_of_lading')
    return 'transport_doc'

  return 'other'
}

function mapRebateStatus(rawStatus: unknown): ExportRebateRow['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'paid')
    return 'paid'

  if (status === 'filed' || status === 'submitted')
    return 'submitted'

  if (status === 'complete' || status === 'ready')
    return 'ready'

  return 'collecting'
}

function mapRebateRow(raw: Record<string, unknown>): ExportRebateRow {
  const currency = moneyCurrency(raw.rebateAmount, asCurrencyCode(raw.currency))
  const rawDocs = Array.isArray(raw.docs) ? raw.docs.filter(isRecord) : []

  const documents: ExportRebateDocument[] = rawDocs.map((doc, index) => ({
    id: safeText(doc.fileId ?? doc.id, `doc-${index + 1}`),
    fileName: safeText(doc.fileName),
    documentType: normalizeRebateDocType(doc.docType ?? doc.documentType),
    size: Number(doc.size ?? 0),
    uploadedAt: safeText(doc.uploadedAt),
  }))

  return {
    id: safeText(raw.id),
    declarationNo: safeText(raw.caseNo ?? raw.filingRef ?? raw.id),
    store: safeText(raw.storeId),
    period: safeText(raw.period),
    inputInvoice: safeText(raw.purchaseOrderId ?? raw.filingRef),
    amount: moneyMinor(raw.rebateAmount),
    currency,
    status: mapRebateStatus(raw.status),
    dueOn: safeText(raw.filedAt ?? raw.updatedAt).slice(0, 10),
    documents,
  }
}

function mapVoucherSourceType(rawSourceType: unknown): VoucherSourceLink['sourceType'] {
  const sourceType = safeText(rawSourceType).toLowerCase()
  if (sourceType === 'order' || sourceType === 'period_summary')
    return 'order'

  if (sourceType === 'settlement')
    return 'settlement'

  if (sourceType === 'expense_claim' || sourceType === 'claim')
    return 'expense_claim'

  if (sourceType === 'cogs' || sourceType === 'cogs_run')
    return 'cogs'

  if (sourceType === 'fx_revaluation')
    return 'fx_revaluation'

  return 'profit'
}

function mapVoucherStatus(rawStatus: unknown): GapAVoucher['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'posted' || status === 'reversed')
    return 'posted'

  if (status === 'approved')
    return 'approved'

  if (status === 'rejected' || status === 'withdrawn')
    return 'rejected'

  if (status === 'pending' || status === 'awaiting_initiator')
    return 'pending'

  return 'draft'
}

function mapVoucher(raw: Record<string, unknown>): GapAVoucher {
  const currency = moneyCurrency(raw.totalDebit, asCurrencyCode(raw.currency))
  const debit = moneyMinor(raw.totalDebit)
  const credit = moneyMinor(raw.totalCredit)
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const debitLine = rawLines.find(line => moneyMinor(line.debit) > 0)
  const creditLine = rawLines.find(line => moneyMinor(line.credit) > 0)
  const sourceType = safeText(raw.sourceType)
  const sourceId = safeText(raw.sourceId)
  const firstSummary = safeText(rawLines[0]?.summary ?? rawLines[0]?.memo)
  const mappedSourceType = mapVoucherSourceType(sourceType)

  const sourceLinks: VoucherSourceLink[] = []
  if (sourceId) {
    sourceLinks.push({
      sourceType: mappedSourceType,
      sourceId,
      label: `${sourceType || mappedSourceType} ${sourceId}`,
      to: mappedSourceType === 'expense_claim' ? `/expense/claims/${sourceId}` : '/finance/vouchers',
      amount: debit,
      currency,
    })
  }

  return {
    id: safeText(raw.id),
    createdById: safeText(raw.createdBy) || undefined,
    identityStatus: 'resolved',
    no: safeText(raw.no, safeText(raw.id)),
    period: safeText(raw.period),
    summary: firstSummary || `${sourceType} ${sourceId}`.trim(),
    status: mapVoucherStatus(raw.status),
    debit,
    credit,
    currency,
    debitAccount: safeText(debitLine?.accountName ?? debitLine?.accountKey) || undefined,
    creditAccount: safeText(creditLine?.accountName ?? creditLine?.accountKey) || undefined,
    sourceLinks,
    timeline: [],
  }
}

function mapAuditEvent(raw: Record<string, unknown>): GapAAuditEvent {
  const actorType = safeText(raw.actorType, 'human')
  const rawActorId = safeText(raw.actorId)
  const agentId = safeText(raw.agentId)
  const actor = agentId || rawActorId || actorType
  const diffText = raw.diff !== undefined && raw.diff !== null ? JSON.stringify(raw.diff) : ''

  return {
    id: safeText(raw.id),
    at: safeText(raw.at),
    actor,
    actorId: rawActorId || undefined,
    identityStatus: rawActorId ? 'resolved' : 'needs_manual_repair',
    action: safeText(raw.action),
    detail: safeText(raw.reason, diffText || safeText(raw.action)),
    origin: actorType === 'agent' ? 'ai' : 'human',
    agentSuggestionId: actorType === 'agent' && safeText(raw.refId) ? safeText(raw.refId) : undefined,
  }
}

async function resolveDefaultStoreId(preferredId?: string): Promise<string | null> {
  const stores = await fetchAllPages('/api/v1/stores')
  if (stores.length === 0)
    return null

  if (preferredId) {
    const matched = stores.find(
      store => safeText(store.id) === preferredId
        || safeText(store.code) === preferredId
        || safeText(store.name) === preferredId,
    )

    if (matched && isUuid(safeText(matched.id)))
      return safeText(matched.id)
  }

  const first = stores.find(store => isUuid(safeText(store.id)))

  return first ? safeText(first.id) : null
}

// 真实接口: GET /api/v1/expense/claims
export async function fetchGapAClaims() {
  if (isRealModule('exp')) {
    const [items, lookups] = await Promise.all([
      fetchAllPages('/api/v1/expense/claims'),
      resolveLookupBundle(['employees', 'users', 'departments']),
    ])

    return items.map(item => mapClaim(item, lookups))
  }

  await delay()

  return service.listClaims()
}

// 真实接口: GET /api/v1/expense/claims/{id}
export async function fetchGapAClaim(id: string) {
  if (isRealModule('exp')) {
    const [payload, lookups] = await Promise.all([
      getDetailOrNull(`/api/v1/expense/claims/${encodeURIComponent(id)}`),
      resolveLookupBundle(['employees', 'users', 'departments']),
    ])

    return payload ? mapClaim(payload, lookups) : null
  }

  await delay()

  return service.claim(id)
}

// 真实接口: POST /api/v1/expense/claims
export async function createGapAClaim(input: { claimant: string; department: string; attachmentName: string; line: Omit<ExpenseClaimLine, 'id'>; origin: 'human' | 'ai'; agentSuggestionId?: string }) {
  if (isRealModule('exp')) {
    const currency = input.line.currency || 'CNY'
    const amountMinor = toSafeMinorInt(input.line.amount, '报销金额')
    const description = [input.line.merchant, input.line.note].filter(item => item && item.trim().length > 0).join(' · ')

    const body: Record<string, unknown> = {
      department: input.department || '运营部',
      currency,
      lines: [
        {
          category: input.line.category || 'general',
          description,
          amount: { amountMinor, currency },
          occurredOn: input.line.occurredOn || undefined,
        },
      ],
      attachments: input.attachmentName
        ? [{ fileId: input.attachmentName, name: input.attachmentName }]
        : [],
      total: { amountMinor, currency },
    }

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/expense/claims', { body })
    if (Array.isArray(created.lines))
      return mapClaim(created)

    const targetId = safeText(created.id ?? created.entityId)
    if (targetId) {
      const detail = await fetchGapAClaim(targetId)
      if (detail)
        return detail
    }

    return mapClaim({
      id: targetId,
      department: input.department,
      currency,
      total: { amountMinor, currency },
      status: 'draft',
      origin: input.origin,
      lines: [input.line],
    })
  }

  const actor = assertCan('create')

  await delay()

  return service.createClaim({ ...input, claimantId: actor.userId })
}

// 真实接口(补充): PATCH /api/v1/expense/claims/{id}
export async function updateGapAClaimDraft(
  id: string,
  input: {
    department?: string
    currency?: CurrencyCode
    lines?: Array<{
      category: string
      description?: string
      amountMinor: number
      currency?: CurrencyCode
      occurredOn?: string
    }>
    overCapReason?: string
    expectedVersion?: number
  },
) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/expense/claims/${encodeURIComponent(id)}`)
    const fallbackCurrency = asCurrencyCode(input.currency ?? current?.currency)

    const body: Record<string, unknown> = {
      department: input.department,
      currency: input.currency,
      overCapReason: input.overCapReason,
      expectedVersion: input.expectedVersion ?? (typeof current?.version === 'number' ? current.version : undefined),
    }

    if (input.lines) {
      body.lines = input.lines.map(line => {
        const lineCurrency = asCurrencyCode(line.currency, fallbackCurrency)

        return {
          category: line.category,
          description: line.description ?? '',
          amount: { amountMinor: toSafeMinorInt(line.amountMinor, '报销明细金额'), currency: lineCurrency },
          occurredOn: line.occurredOn,
        }
      })
    }

    const updated = await httpRequest<Record<string, unknown>>(
      'PATCH',
      `/api/v1/expense/claims/${encodeURIComponent(id)}`,
      { body },
    )

    return mapClaim(updated)
  }

  assertCan('update')
  await delay()

  return service.claim(id)
}

// 真实接口: POST /api/v1/expense/claims/{id}/submit
export async function submitGapAClaim(id: string) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/expense/claims/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/claims/${encodeURIComponent(id)}/submit`,
      { body: expectedVersion !== undefined ? { expectedVersion } : {} },
    )

    return fetchGapAClaim(id)
  }

  assertCan('create')
  await delay()

  return service.submitClaim(id)
}

// 真实接口(补充): POST /api/v1/expense/claims/{id}/pay
export async function payGapAClaim(
  id: string,
  input?: {
    paymentAccount?: string
    period?: string
    comment?: string
    expectedVersion?: number
  },
) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/expense/claims/${encodeURIComponent(id)}`)
    const expectedVersion = input?.expectedVersion ?? (typeof current?.version === 'number' ? current.version : undefined)

    const updated = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/claims/${encodeURIComponent(id)}/pay`,
      {
        body: {
          paymentAccount: input?.paymentAccount,
          period: input?.period,
          comment: input?.comment,
          expectedVersion,
        },
      },
    )

    return (await fetchGapAClaim(id)) ?? mapClaim(updated)
  }

  assertCan('approve')
  await delay()

  return service.claim(id)
}

// 契约调整 #1: 经 _p3-approval.ts::decidePendingEntityApproval 调 /approvals/{id}/decide 或 /initiator-confirm / /withdraw
export async function decideGapAClaim(id: string, step: 'manager' | 'finance', status: Extract<GapApprovalStatus, 'approved' | 'rejected'>) {
  if (isRealModule('exp')) {
    await decidePendingEntityApproval({
      targetId: id,
      targetTypes: ['ExpenseClaim', 'expense_claim'],
      decision: status === 'approved' ? 'approve' : 'reject',
      comment: step === 'manager' ? '主管审批' : '财务审批',
      entityLabel: '报销单',
    })

    return fetchGapAClaim(id)
  }

  assertPermission(step === 'manager' ? expenseApprovalPermissionKeys.manager : expenseApprovalPermissionKeys.finance)
  await delay()

  return service.decideClaim(id, step, status)
}

// 真实接口: GET /api/v1/expense/loans
export async function fetchGapALoans() {
  if (isRealModule('exp')) {
    const [items, lookups] = await Promise.all([
      fetchAllPages('/api/v1/expense/loans'),
      resolveLookupBundle(['employees', 'users', 'departments']),
    ])

    return items.map(item => mapLoan(item, lookups))
  }

  await delay()

  return service.listLoans()
}

// 真实接口: GET /api/v1/expense/loans/{id}
export async function fetchGapALoan(id: string) {
  if (isRealModule('exp')) {
    const [payload, lookups] = await Promise.all([
      getDetailOrNull(`/api/v1/expense/loans/${encodeURIComponent(id)}`),
      resolveLookupBundle(['employees', 'users', 'departments']),
    ])

    return payload ? mapLoan(payload, lookups) : null
  }

  await delay()

  return service.loan(id)
}

// 真实接口(补充): POST /api/v1/expense/loans
export async function createGapALoan(input: {
  employeeId?: string
  department?: string
  amountMinor: number
  currency?: CurrencyCode
  reason?: string
  loanNo?: string
}) {
  if (isRealModule('exp')) {
    const currency = input.currency ?? 'CNY'
    const amountMinor = toSafeMinorInt(input.amountMinor, '借款金额')

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/expense/loans', {
      body: {
        employeeId: input.employeeId,
        department: input.department ?? '运营部',
        currency,
        amount: { amountMinor, currency },
        reason: input.reason ?? '',
        loanNo: input.loanNo,
      },
    })

    const targetId = safeText(created.id ?? created.loanId ?? created.entityId)
    if (created.amount !== undefined)
      return mapLoan(created)

    if (targetId) {
      const detail = await fetchGapALoan(targetId)
      if (detail)
        return detail
    }

    return mapLoan({
      id: targetId,
      employeeId: input.employeeId,
      department: input.department ?? '运营部',
      currency,
      amount: { amountMinor, currency },
      outstanding: { amountMinor, currency },
      status: 'draft',
      reason: input.reason ?? '',
    })
  }

  assertCan('create')
  await delay()

  return service.listLoans()[0] ?? null
}

// 真实接口(补充): POST /api/v1/expense/loans/{id}/pay
export async function payGapALoan(
  id: string,
  input?: {
    period?: string
    paymentAccount?: string
    comment?: string
    expectedVersion?: number
  },
) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/expense/loans/${encodeURIComponent(id)}`)
    const expectedVersion = input?.expectedVersion ?? (typeof current?.version === 'number' ? current.version : undefined)

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/loans/${encodeURIComponent(id)}/pay`,
      {
        body: {
          period: input?.period,
          paymentAccount: input?.paymentAccount,
          comment: input?.comment,
          expectedVersion,
        },
      },
    )

    return fetchGapALoan(id)
  }

  assertPermission('employee_advance:write')
  await delay()

  return service.loan(id)
}

// 真实接口: POST /api/v1/expense/loans/{id}/repay
export async function repayGapALoan(id: string, amount: number) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/expense/loans/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined
    const currency = moneyCurrency(current?.amount, asCurrencyCode(current?.currency))

    const updated = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/loans/${encodeURIComponent(id)}/repay`,
      {
        body: {
          amountMinor: toSafeMinorInt(amount, '还款金额'),
          currency,
          expectedVersion,
        },
      },
    )

    return (await fetchGapALoan(id)) ?? mapLoan(updated)
  }

  assertPermission('employee_advance:write')
  await delay()

  return service.repayLoan(id, amount)
}

// 真实接口: POST /api/v1/expense/loans/{id}/offset
export async function offsetGapALoan(id: string, claimId: string) {
  if (isRealModule('exp')) {
    let resolvedClaimId = claimId
    if (!isUuid(resolvedClaimId)) {
      const claims = await fetchAllPages('/api/v1/expense/claims')
      const candidate = claims.find(item => ['approved', 'paid', 'posted'].includes(safeText(item.status).toLowerCase())) ?? claims[0]
      if (candidate && isUuid(safeText(candidate.id)))
        resolvedClaimId = safeText(candidate.id)
    }

    const current = await getDetailOrNull(`/api/v1/expense/loans/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/loans/${encodeURIComponent(id)}/offset`,
      {
        body: {
          claimId: resolvedClaimId,
          expectedVersion,
        },
      },
    )

    return fetchGapALoan(id)
  }

  assertPermission('employee_advance:write')
  await delay()

  return service.offsetLoan(id, claimId)
}

// 真实接口: GET /api/v1/expense/trips
export async function fetchGapATrips() {
  if (isRealModule('exp')) {
    const [items, lookups] = await Promise.all([
      fetchAllPages('/api/v1/expense/trips'),
      resolveLookupBundle(['employees', 'users', 'departments']),
    ])

    return items.map(item => mapTrip(item, lookups))
  }

  await delay()

  return service.listTrips()
}

// 真实接口: POST /api/v1/expense/trips
export async function createGapATrip(input: { claimant: string; destination: string; startOn: string; endOn: string; budget: number; currency: CurrencyCode }) {
  if (isRealModule('exp')) {
    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/expense/trips', {
      body: {
        destination: input.destination,
        startDate: input.startOn,
        endDate: input.endOn,
        budget: { amountMinor: toSafeMinorInt(input.budget, '差旅预算'), currency: input.currency },
        currency: input.currency,
      },
    })

    return mapTrip(created)
  }

  const actor = assertCan('create')

  await delay()

  return service.createTrip({ ...input, claimant: actor.name, claimantId: actor.userId })
}

// 真实接口: POST /api/v1/expense/trips/{id}/submit
export async function submitGapATrip(id: string) {
  if (isRealModule('exp')) {
    const trips = await fetchAllPages('/api/v1/expense/trips')
    const current = trips.find(item => safeText(item.id || item.tripId) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/trips/${encodeURIComponent(id)}/submit`,
      { body: expectedVersion !== undefined ? { expectedVersion } : {} },
    )

    const refreshed = await fetchGapATrips()

    return refreshed.find(item => item.id === id) ?? null
  }

  assertCan('create')
  await delay()

  return service.submitTrip(id)
}

// 真实接口: POST /api/v1/expense/trips/{id}/match-suggestion
export async function suggestGapATripClaim(id: string) {
  if (isRealModule('exp')) {
    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/trips/${encodeURIComponent(id)}/match-suggestion`,
      { body: { limit: 10 } },
    )

    const candidates = Array.isArray(payload.candidates) ? payload.candidates.filter(isRecord) : []
    const best = candidates[0]
    if (!best)
      throw new FlowError('没有找到符合差旅人、日期或预算规则的报销单', { code: 'NOT_FOUND', status: 404 })

    const trips = await fetchGapATrips()
    const trip = trips.find(item => item.id === id)
    const claimId = safeText(best.claimId)
    const detailClaim = claimId ? await fetchGapAClaim(claimId) : null
    const currency = moneyCurrency(best.total, asCurrencyCode(best.currency))

    const claim: ExpenseClaim = detailClaim ?? {
      id: claimId,
      claimantId: safeText(best.employeeId) || undefined,
      identityStatus: 'resolved',
      claimant: safeText(best.claimNo) || safeText(best.employeeId, claimId),
      department: safeText(best.department),
      status: mapClaimStatus(best.status),
      total: moneyMinor(best.total),
      currency,
      standardLimit: moneyMinor(best.total),
      overStandard: false,
      attachmentName: '',
      origin: 'human',
      lines: [],
      approvalSteps: mapApprovalSteps(mapClaimStatus(best.status)),
      budgetPeriod: '',
      createdAt: '',
    }

    const fallbackTrip: TravelRequest = trip ?? {
      id,
      claimant: '',
      destination: '',
      startOn: '',
      endOn: '',
      budget: 0,
      currency,
      status: 'approved',
    }

    const reasons = Array.isArray(best.reasons) ? best.reasons.map(item => String(item)).filter(Boolean) : []

    return {
      trip: fallbackTrip,
      claim,
      score: Number(best.score ?? 0),
      rule: reasons.join('；') || '同人员优先，其次日期在出差窗口内，且报销金额不超过预算',
    }
  }

  assertCan('suggest')
  await delay()

  return service.suggestTripClaim(id)
}

// 真实接口: POST /api/v1/expense/trips/{id}/match
export async function confirmGapATripClaim(id: string, claimId: string) {
  if (isRealModule('exp')) {
    const trips = await fetchAllPages('/api/v1/expense/trips')
    const current = trips.find(item => safeText(item.id || item.tripId) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/expense/trips/${encodeURIComponent(id)}/match`,
      {
        body: {
          claimId,
          expectedVersion,
        },
      },
    )

    const refreshed = await fetchGapATrips()

    return refreshed.find(item => item.id === id) ?? null
  }

  assertCan('update')
  await delay()

  return service.confirmTripClaim(id, claimId)
}

// 真实接口: GET /api/v1/expense/policies
export async function fetchGapAPolicies() {
  if (isRealModule('exp')) {
    const items = await fetchAllPages('/api/v1/expense/policies')

    return items.map(mapPolicy)
  }

  await delay()

  return service.listPolicies()
}

// 真实接口: PATCH /api/v1/expense/policies/{id} 或 POST /api/v1/expense/policies
export async function createGapAPolicy(id: string, limit: number, mapping?: { debitAccount?: string; creditAccount?: string }) {
  if (isRealModule('exp')) {
    const policies = await fetchAllPages('/api/v1/expense/policies')
    const inferredCategory = MOCK_POLICY_CATEGORY_MAP[id] ?? id

    const existing = isUuid(id)
      ? policies.find(item => safeText(item.id) === id)
      : policies.find(
        item => safeText(item.id) === id
          || safeText(item.code) === id
          || safeText(item.category) === inferredCategory,
      )

    const capMinor = toSafeMinorInt(limit, '费用标准上限')
    let mappingRules: Record<string, unknown> | undefined
    if (mapping) {
      mappingRules = {
        debitAccount: mapping.debitAccount,
        creditAccount: mapping.creditAccount ?? DEFAULT_PAYABLE_ACCOUNT,
      }
    }

    if (existing) {
      const targetId = safeText(existing.id)
      const currency = moneyCurrency(existing.capAmount, asCurrencyCode(existing.currency))
      const existingRules = isRecord(existing.rules) ? existing.rules : {}
      const expectedVersion = typeof existing.version === 'number' ? existing.version : undefined

      const updated = await httpRequest<Record<string, unknown>>(
        'PATCH',
        `/api/v1/expense/policies/${encodeURIComponent(targetId)}`,
        {
          body: {
            capAmount: { amountMinor: capMinor, currency },
            rules: mappingRules ? { ...existingRules, ...mappingRules } : undefined,
            expectedVersion,
          },
        },
      )

      return mapPolicy(updated)
    }

    if (isUuid(id)) {
      const updated = await httpRequest<Record<string, unknown>>(
        'PATCH',
        `/api/v1/expense/policies/${encodeURIComponent(id)}`,
        {
          body: {
            capAmount: { amountMinor: capMinor, currency: 'CNY' },
            rules: mappingRules,
          },
        },
      )

      return mapPolicy(updated)
    }

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/expense/policies', {
      body: {
        code: id,
        name: inferredCategory,
        category: inferredCategory,
        currency: 'CNY',
        capAmount: { amountMinor: capMinor, currency: 'CNY' },
        rules: mappingRules ?? {},
        active: true,
      },
    })

    return mapPolicy(created)
  }

  assertPermission('expense_claim_type:write')
  await delay()

  return service.savePolicy(id, limit, mapping)
}

// 真实接口: GET /api/v1/accounting/gl
export async function fetchGapALedger(period?: string) {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/accounting/gl', isValidPeriod(period) ? { period } : {})

    return items.map(mapLedgerEntry)
  }

  await delay()

  return service.listLedger(period)
}

// 真实接口: GET /api/v1/accounting/trial-balance
export async function fetchGapATrialBalance(period?: string) {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/accounting/trial-balance', isValidPeriod(period) ? { period } : {})

    return items.map(mapTrialBalanceRow)
  }

  await delay()

  return service.trialBalance(period)
}

// 真实接口: GET /api/v1/accounting/statements/{kind}
export async function fetchGapAStatement(kind: 'income' | 'balance' | 'cashflow', period?: string) {
  if (isRealModule('gl')) {
    const payload = await httpRequest<unknown>(
      'GET',
      `/api/v1/accounting/statements/${encodeURIComponent(kind)}`,
      isValidPeriod(period) ? { query: { period } } : undefined,
    )

    return extractItems(payload).filter(isRecord).map(mapStatementRow)
  }

  await delay()

  return service.statement(kind, period)
}

// 真实接口: GET /api/v1/accounting/periods
export async function fetchGapAPeriods() {
  if (isRealModule('gl')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/accounting/periods')

    return extractItems(payload).filter(isRecord).map(mapPeriodState)
  }

  await delay()

  return service.listPeriods()
}

// 真实接口: POST /api/v1/accounting/periods/{period}/close
export async function closeGapAPeriod(period: string) {
  if (isRealModule('gl')) {
    const closed = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/accounting/periods/${encodeURIComponent(period)}/close`,
      { body: {} },
    )

    return mapPeriodState(closed)
  }

  assertCan('approve')
  await delay()

  return service.closePeriod(period)
}

// 真实接口: GET /api/v1/accounting/cogs-runs
export async function fetchGapACogs() {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/accounting/cogs-runs')

    return items.map(mapCogsRun)
  }

  await delay()

  return service.listCogs()
}

// 真实接口: POST /api/v1/accounting/cogs-runs
export async function createGapACogsVoucher(period: string) {
  if (isRealModule('gl')) {
    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/accounting/cogs-runs', {
      body: { period, currency: 'CNY' },
    })

    const voucherId = safeText(created.voucherId)
    if (voucherId)
      return fetchGapAVoucher(voucherId)

    return null
  }

  assertAny(['create', 'approve'])
  await delay()

  return service.createCogsVoucher(period)
}

// 真实接口: GET /api/v1/budget/budgets
export async function fetchGapABudgets() {
  if (isRealModule('exp')) {
    const items = await fetchAllPages('/api/v1/budget/budgets')

    return items.map(mapBudget)
  }

  await delay()

  return service.listBudgets()
}

// 真实接口: GET /api/v1/budget/budgets/{id}
export async function fetchGapABudget(id: string) {
  if (isRealModule('exp')) {
    const payload = await getDetailOrNull(`/api/v1/budget/budgets/${encodeURIComponent(id)}`)

    return payload ? mapBudget(payload) : null
  }

  await delay()

  return service.budget(id)
}

// 真实接口: PATCH /api/v1/budget/budgets/{id}
export async function saveGapABudget(id: string, amount: number) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/budget/budgets/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined
    const currency = moneyCurrency(current?.amount, asCurrencyCode(current?.currency))

    const updated = await httpRequest<Record<string, unknown>>(
      'PATCH',
      `/api/v1/budget/budgets/${encodeURIComponent(id)}`,
      {
        body: {
          amountMinor: toSafeMinorInt(amount, '预算金额'),
          currency,
          expectedVersion,
        },
      },
    )

    return mapBudget(updated)
  }

  assertPermission('budget:write')
  await delay()

  return service.saveBudget(id, amount)
}

// 真实接口(补充): POST /api/v1/budget/budgets/{id}/adjustments
export async function adjustGapABudget(
  id: string,
  input: {
    deltaMinor?: number
    targetMinor?: number
    reason: string
    currency?: CurrencyCode
    expectedVersion?: number
  },
) {
  if (isRealModule('exp')) {
    const current = await getDetailOrNull(`/api/v1/budget/budgets/${encodeURIComponent(id)}`)
    const expectedVersion = input.expectedVersion ?? (typeof current?.version === 'number' ? current.version : undefined)

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/budget/budgets/${encodeURIComponent(id)}/adjustments`,
      {
        body: {
          deltaMinor: input.deltaMinor !== undefined ? toSafeMinorInt(input.deltaMinor, '预算调整金额') : undefined,
          targetMinor: input.targetMinor !== undefined ? toSafeMinorInt(input.targetMinor, '预算目标金额') : undefined,
          currency: input.currency,
          reason: input.reason,
          expectedVersion,
        },
      },
    )

    return fetchGapABudget(id)
  }

  assertPermission('budget:write')
  await delay()

  return input.targetMinor !== undefined ? service.saveBudget(id, input.targetMinor) : service.budget(id)
}

// 真实接口: GET /api/v1/accounting/fx-revaluations
export async function fetchGapAFx() {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/accounting/fx-revaluations')

    return items.map(mapFxRow)
  }

  await delay()

  return service.listFx()
}

// 真实接口: POST /api/v1/accounting/fx-revaluations/{id}/draft
export async function createGapAFxVoucher(id: string) {
  if (isRealModule('gl')) {
    const rows = await fetchAllPages('/api/v1/accounting/fx-revaluations')
    const current = rows.find(item => safeText(item.id) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    const result = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/accounting/fx-revaluations/${encodeURIComponent(id)}/draft`,
      { body: expectedVersion !== undefined ? { expectedVersion } : {} },
    )

    const voucherId = safeText(result.voucherId)
    if (voucherId)
      return fetchGapAVoucher(voucherId)

    return null
  }

  assertAny(['create', 'approve'])
  await delay()

  return service.createFxVoucher(id)
}

// 真实接口: GET /api/v1/tax/vat-returns
export async function fetchGapAVat(period?: string) {
  if (isRealModule('tax')) {
    const items = await fetchAllPages('/api/v1/tax/vat-returns', period ? { q: period } : {})
    const mapped = items.map(mapVatRow)

    return period ? mapped.filter(row => row.period === period) : mapped
  }

  await delay()

  return service.listVat(period)
}

// 真实接口: POST /api/v1/tax/vat-returns/{id}/submit
export async function submitGapAVat(id: string) {
  if (isRealModule('tax')) {
    const rows = await fetchAllPages('/api/v1/tax/vat-returns')
    const current = rows.find(item => safeText(item.id) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/tax/vat-returns/${encodeURIComponent(id)}/submit`,
      { body: expectedVersion !== undefined ? { expectedVersion } : {} },
    )

    const refreshed = await fetchGapAVat()

    return refreshed.find(item => item.id === id) ?? null
  }

  assertPermission('vat_return:write')
  await delay()

  return service.submitVat(id)
}

// 真实接口: GET /api/v1/tax/export-rebates
export async function fetchGapARebates() {
  if (isRealModule('tax')) {
    const items = await fetchAllPages('/api/v1/tax/export-rebates')

    return items.map(mapRebateRow)
  }

  await delay()

  return service.listRebates()
}

// 真实接口: POST /api/v1/tax/export-rebates/{id}/documents (multipart file + meta)
export async function uploadGapARebateDocument(
  id: string,
  input: Omit<ExportRebateDocument, 'id' | 'uploadedAt'> & { file?: File },
) {
  if (isRealModule('tax')) {
    const rows = await fetchAllPages('/api/v1/tax/export-rebates')
    const current = rows.find(item => safeText(item.id) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined
    const fileName = input.file?.name || input.fileName || 'document.bin'

    const filePayload = input.file && input.file.size > 0
      ? input.file
      : new File([new Uint8Array(Math.max(1, Math.min(input.size || 1, 64)))], fileName, {
        type: 'application/octet-stream',
      })

    const formData = new FormData()

    formData.append('file', filePayload, fileName)
    formData.append('meta', JSON.stringify({
      docType: serializeRebateDocType(input.documentType),
      ...(expectedVersion !== undefined ? { expectedVersion } : {}),
    }))

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/tax/export-rebates/${encodeURIComponent(id)}/documents`,
      { formData },
    )

    const refreshed = await fetchGapARebates()

    return refreshed.find(item => item.id === id) ?? null
  }

  assertPermission('export_tax_rebate:write')
  await delay()

  return service.uploadRebateDocument(id, input)
}

// 真实接口: POST /api/v1/tax/export-rebates/{id}/validate
export async function validateGapARebate(id: string) {
  if (isRealModule('tax')) {
    const rows = await fetchAllPages('/api/v1/tax/export-rebates')
    const current = rows.find(item => safeText(item.id) === id)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined

    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/tax/export-rebates/${encodeURIComponent(id)}/validate`,
      { body: expectedVersion !== undefined ? { expectedVersion } : {} },
    )

    const summary = isRecord(payload.validationSummary) ? payload.validationSummary : {}
    const rawMissing = Array.isArray(summary.missingTypes) ? summary.missingTypes : []

    const missing = rawMissing
      .map(normalizeRebateDocType)
      .filter((docType): docType is '报关单' | '进项发票' | '运输凭证' => docType !== '其他')

    const refreshed = await fetchGapARebates()
    const item = refreshed.find(row => row.id === id)
    if (!item)
      return null

    return { item, missing }
  }

  assertPermission('export_tax_rebate:write')
  await delay()

  return service.validateRebate(id)
}

// 真实接口(补充): POST /api/v1/tax/export-rebates/{id}/file
export async function fileGapARebate(
  id: string,
  input?: {
    filingRef?: string
    comment?: string
    reason?: string
    expectedVersion?: number
  },
) {
  if (isRealModule('tax')) {
    const rows = await fetchAllPages('/api/v1/tax/export-rebates')
    const current = rows.find(item => safeText(item.id) === id)
    const expectedVersion = input?.expectedVersion ?? (typeof current?.version === 'number' ? current.version : undefined)

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/tax/export-rebates/${encodeURIComponent(id)}/file`,
      {
        body: {
          filingRef: input?.filingRef,
          comment: input?.comment,
          reason: input?.reason,
          expectedVersion,
        },
      },
    )

    const refreshed = await fetchGapARebates()

    return refreshed.find(item => item.id === id) ?? null
  }

  assertPermission('export_tax_rebate:submit')
  await delay()

  return service.listRebates().find(item => item.id === id) ?? null
}

// 真实接口: GET /api/v1/finance/vouchers
export async function fetchGapAVouchers() {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/vouchers')

    return items.map(mapVoucher)
  }

  await delay()

  return service.listVouchers()
}

// 真实接口: GET /api/v1/finance/vouchers/{id}
export async function fetchGapAVoucher(id: string) {
  if (isRealModule('gl')) {
    const payload = await getDetailOrNull(`/api/v1/finance/vouchers/${encodeURIComponent(id)}`)

    return payload ? mapVoucher(payload) : null
  }

  await delay()

  return service.voucher(id)
}

// 真实接口: POST /api/v1/finance/vouchers/{id}/submit
export async function submitGapAVoucher(id: string) {
  if (isRealModule('gl')) {
    const current = await getDetailOrNull(`/api/v1/finance/vouchers/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current?.version === 'number' ? current.version : undefined
    const payloadHash = safeText(current?.payloadHash) || undefined

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}/submit`,
      {
        body: {
          expectedVersion,
          payloadHash,
        },
      },
    )

    return fetchGapAVoucher(id)
  }

  assertAny(['create', 'approve'])
  await delay()

  return service.submitVoucher(id)
}

// 契约调整 #2: 经 _p3-approval.ts::decidePendingEntityApproval 调 /approvals/{id}/decide 或 /initiator-confirm / /withdraw
export async function decideGapAVoucher(id: string, approved: boolean) {
  if (isRealModule('gl')) {
    await decidePendingEntityApproval({
      targetId: id,
      targetTypes: ['Voucher', 'voucher', 'JournalEntry'],
      decision: approved ? 'approve' : 'reject',
      comment: approved ? '凭证审批通过' : '凭证审批驳回',
      entityLabel: '凭证',
    })

    return fetchGapAVoucher(id)
  }

  assertCan('approve')
  await delay()

  return service.approveVoucher(id, approved)
}

// 真实接口: POST /api/v1/finance/vouchers/from-profit
export async function createGapAProfitVoucher(period: string) {
  if (isRealModule('gl')) {
    const storeId = await resolveDefaultStoreId()
    if (!storeId)
      throw new FlowError('未找到可用店铺，无法生成利润凭证', { code: 'NOT_FOUND', status: 404 })

    const created = await httpRequest<Record<string, unknown>>(
      'POST',
      '/api/v1/finance/vouchers/from-profit',
      {
        body: {
          storeId,
          period,
          allowPlaceholder: true,
        },
      },
    )

    return mapVoucher(created)
  }

  assertAny(['create', 'approve'])
  await delay()

  return service.createProfitVoucher(period)
}

// 真实接口: POST /api/v1/finance/vouchers/from-order
export async function generateGapAOrderVoucher(storeId: string, granularity: 'per_order' | 'per_settlement' | 'per_period_summary') {
  if (isRealModule('gl')) {
    const ruleCode = granularity === 'per_period_summary' ? 'period_summary' : granularity
    const resolvedStoreId = isUuid(storeId) ? storeId : await resolveDefaultStoreId(storeId)

    const body: Record<string, unknown> = {
      ruleCode,
      allowPlaceholder: true,
    }

    if (ruleCode === 'period_summary') {
      if (resolvedStoreId)
        body.storeId = resolvedStoreId

      body.period = currentMonthPeriod()
    }
    else if (ruleCode === 'per_order') {
      const ordersPayload = await httpRequest<unknown>('GET', '/api/v1/sales/orders', {
        query: { page: 1, pageSize: 20 },
      })

      const orders = extractItems(ordersPayload).filter(isRecord)
      const matched = (resolvedStoreId ? orders.find(item => safeText(item.storeId) === resolvedStoreId) : undefined) ?? orders[0]
      if (!matched || !isUuid(safeText(matched.id)))
        throw new FlowError('未找到可用于生成凭证的销售订单', { code: 'NOT_FOUND', status: 404 })

      body.orderId = safeText(matched.id)
    }
    else {
      const settlementsPayload = await httpRequest<unknown>('GET', '/api/v1/finance/settlements', {
        query: { page: 1, pageSize: 20 },
      })

      const settlements = extractItems(settlementsPayload).filter(isRecord)
      const matched = (resolvedStoreId ? settlements.find(item => safeText(item.storeId) === resolvedStoreId) : undefined) ?? settlements[0]
      if (!matched || !isUuid(safeText(matched.id)))
        throw new FlowError('未找到可用于生成凭证的结算单', { code: 'NOT_FOUND', status: 404 })

      body.settlementId = safeText(matched.id)
    }

    const created = await httpRequest<Record<string, unknown>>(
      'POST',
      '/api/v1/finance/vouchers/from-order',
      { body },
    )

    return mapVoucher(created)
  }

  assertCan('create')
  await delay()

  return service.generateOrderVoucher(storeId, granularity)
}

// 真实接口: GET /api/v1/finance/voucher-rules
export async function fetchGapAOrderRules() {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/voucher-rules')

    return items.map(rule => {
      const code = safeText(rule.code)

      const granularity: 'per_order' | 'per_settlement' | 'per_period_summary' = code === 'period_summary'
        ? 'per_period_summary'
        : code === 'per_order'
          ? 'per_order'
          : 'per_settlement'

      return {
        storeId: safeText(rule.id ?? code),
        store: safeText(rule.name ?? code),
        granularity,
      }
    })
  }

  await delay()

  return service.listOrderRules()
}

// 真实接口: GET /api/v1/audit/logs
export async function fetchGapAAudits(refId?: string) {
  if (isRealModule('audit') || isRealModule('gl') || isRealModule('exp')) {
    const items = await fetchAllPages('/api/v1/audit/logs', refId ? { q: refId, refId } : {})

    const filtered = refId
      ? items.filter(item => {
        const itemRefId = safeText(item.refId)
        const itemId = safeText(item.id)

        return itemRefId === refId || itemId === refId
      })
      : items

    return (filtered.length > 0 ? filtered : items).map(mapAuditEvent)
  }

  await delay()

  return service.audits(refId)
}

export type GapACurrency = CurrencyCode
