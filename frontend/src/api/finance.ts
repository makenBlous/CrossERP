import {
  type LookupBundle,
  isUuidLike,
  normalizeUuidKey,
  resolveLabelOrFallback,
  resolveLookupBundle,
} from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, database, delay, readMock } from '@/api/mock-client'
import { accountsPayablePermissionKey } from '@/config/permissions'
import { projectIssues, projectProfit, projectProfitSku, projectRecon, projectVouchers } from '@/mocks/project'
import { GAP_A_VOUCHER_TARGET, submitSuggestion } from '@/mocks/services/approvals'
import { FlowError } from '@/mocks/services/errors'
import {
  type AgingSummary,
  type ClearingRow,
  type ColumnMapRow,
  type ExportRow,
  type FeeMapRow,
  type ImportBatchRow,
  accounts,
  addFxRate,
  apAging,
  apRows,
  arAging,
  arRows,
  cashRows,
  clearingRows,
  columnMapDetail,
  columnMapRows,
  confirmFeeMap,
  createExportArtifact,
  createVoucherFromIssue,
  createVoucherFromProfit,
  exportRows,
  feeMapRows,
  fxRates,
  handleIssue,
  importDetail,
  issueDetail,
  listImports,
  reconDetail,
  recordImport,
  saveColumnMap,
  settlementDetail,
  settlements,
  sourceRow,
  submitClearing,
  submitVoucher,
  voucherDetail,
} from '@/mocks/services/finance'
import * as gapA from '@/mocks/services/gap-a'
import { stableSubmitterId } from '@/mocks/services/home'
import type {
  CurrencyCode,
  IssueCode,
  IssueRow,
  ProfitRow,
  ProfitSkuDetail,
  ProfitSkuRow,
  ReconRun,
  StoreProfit,
  VoucherStatus,
} from '@/types/domain'
import type { ApprovalEntity, FxRate, Platform, VoucherEntity } from '@/types/entities'
import { formatMoney } from '@/utils/format'
import { type Minor, addMinor, minorToDecimal, toDisplay } from '@/utils/money'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const CURRENCY_CODES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']
const VOUCHER_STATUSES: readonly VoucherStatus[] = ['draft', 'pending', 'approved', 'posted', 'rejected']
const AGING_BUCKET_KEYS = ['0-30', '31-60', '61-90', '90+'] as const

interface PagedResponse {
  items?: unknown[]
  page?: number
  pageSize?: number
  total?: number
}

interface RawProfitItem {
  id?: unknown
  period?: unknown
  internalSku?: unknown
  storeId?: unknown
  storeName?: unknown
  name?: unknown
  currency?: unknown
  revenue?: unknown
  fees?: unknown
  ads?: unknown
  freight?: unknown
  cogs?: unknown
  profit?: unknown
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isNotFoundError(error: unknown): boolean {
  return error instanceof FlowError && error.status === 404
}

function asCurrencyCode(raw: unknown, fallback: CurrencyCode = 'USD'): CurrencyCode {
  const upper = typeof raw === 'string' ? raw.trim().toUpperCase() : ''
  if (CURRENCY_CODES.includes(upper as CurrencyCode))
    return upper as CurrencyCode

  return fallback
}

function asPlatform(raw: unknown): Platform {
  const text = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
  if (text === 'shopify')
    return 'Shopify'
  if (text === 'tiktok' || text === 'tiktok shop' || text === 'tiktok_shop')
    return 'TikTok Shop'

  return 'Amazon'
}

/** 从后端 Money 对象或原始整数读取万分位整数，字段被权限裁剪时返回 0。 */
function moneyMinor(raw: unknown): Minor {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)
  if (isRecord(raw) && typeof raw.amountMinor === 'number' && Number.isFinite(raw.amountMinor))
    return Math.trunc(raw.amountMinor)

  return 0
}

function moneyCurrency(raw: unknown, fallback: CurrencyCode = 'USD'): CurrencyCode {
  if (isRecord(raw) && raw.currency !== undefined)
    return asCurrencyCode(raw.currency, fallback)

  return fallback
}

function formatDateTimeText(raw: unknown): string {
  const text = typeof raw === 'string' ? raw : ''
  if (!text)
    return ''

  return text.slice(0, 16).replace('T', ' ')
}

function formatDateOnly(raw: unknown): string {
  const text = typeof raw === 'string' ? raw : ''

  return text.slice(0, 10)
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
): Promise<unknown[]> {
  const collected: unknown[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const payload = await httpRequest<PagedResponse | unknown[]>('GET', path, {
      query: { ...query, page, pageSize: DEFAULT_PAGE_SIZE },
    })

    const items = extractItems(payload)

    collected.push(...items)

    if (Array.isArray(payload))
      break

    const total = isRecord(payload) && typeof payload.total === 'number' ? payload.total : items.length
    if (collected.length >= total || items.length < DEFAULT_PAGE_SIZE)
      break
  }

  return collected
}

async function getDetailOrNull<T>(path: string, query?: Record<string, string | number | boolean | undefined | null>): Promise<T | null> {
  try {
    return await httpRequest<T>('GET', path, query ? { query } : undefined)
  }
  catch (error) {
    if (isNotFoundError(error))
      return null

    throw error
  }
}

function resolveStoreDisplay(bundle: LookupBundle | undefined, storeId: string, rawStoreName?: unknown): string {
  const meta = bundle?.stores.get(storeId)
  if (meta)
    return meta.displayName

  const explicit = typeof rawStoreName === 'string' ? rawStoreName.trim() : ''
  if (explicit)
    return explicit

  return storeId ? '默认店铺' : '—'
}

function mapProfitRow(raw: unknown, bundle?: LookupBundle): ProfitRow {
  const item = (isRecord(raw) ? raw : {}) as RawProfitItem
  const currency = asCurrencyCode(item.currency)
  const internalSku = String(item.internalSku ?? '')
  const storeId = String(item.storeId ?? '')
  const skuTitle = bundle?.skuTitles.get(internalSku)

  return {
    sku: internalSku,
    name: String(item.name ?? skuTitle ?? internalSku),
    storeId,
    storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
    currency,
    revenue: toDisplay(moneyMinor(item.revenue), currency),
    platformFee: toDisplay(moneyMinor(item.fees), currency),
    ads: toDisplay(moneyMinor(item.ads), currency),
    firstMile: toDisplay(moneyMinor(item.freight), currency),
    cost: toDisplay(moneyMinor(item.cogs), currency),
    profit: toDisplay(moneyMinor(item.profit), currency),
  }
}

function mapProfitSkuRow(raw: unknown, bundle?: LookupBundle): ProfitSkuRow {
  const item = (isRecord(raw) ? raw : {}) as RawProfitItem
  const currency = asCurrencyCode(item.currency)
  const internalSku = String(item.internalSku ?? '')
  const storeId = String(item.storeId ?? '')
  const skuTitle = bundle?.skuTitles.get(internalSku)

  return {
    sku: internalSku,
    name: String(item.name ?? skuTitle ?? internalSku),
    storeId,
    storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
    currency,
    revenue: moneyMinor(item.revenue),
    platformFee: moneyMinor(item.fees),
    ads: moneyMinor(item.ads),
    firstMile: moneyMinor(item.freight),
    cost: moneyMinor(item.cogs),
    profit: moneyMinor(item.profit),
  }
}

function aggregateStoreProfits(items: RawProfitItem[], bundle?: LookupBundle): StoreProfit[] {
  const grouped = new Map<string, {
    storeId: string
    storeName: string
    currency: CurrencyCode
    revenue: Minor
    platformFee: Minor
    ads: Minor
    firstMile: Minor
    cost: Minor
    profit: Minor
  }>()

  for (const item of items) {
    const storeId = String(item.storeId ?? '')
    const normSid = normalizeUuidKey(storeId) || storeId
    const currency = asCurrencyCode(item.currency)

    const current = grouped.get(normSid) ?? {
      storeId,
      storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
      currency,
      revenue: 0,
      platformFee: 0,
      ads: 0,
      firstMile: 0,
      cost: 0,
      profit: 0,
    }

    current.revenue = addMinor(current.revenue, moneyMinor(item.revenue))
    current.platformFee = addMinor(current.platformFee, moneyMinor(item.fees))
    current.ads = addMinor(current.ads, moneyMinor(item.ads))
    current.firstMile = addMinor(current.firstMile, moneyMinor(item.freight))
    current.cost = addMinor(current.cost, moneyMinor(item.cogs))
    current.profit = addMinor(current.profit, moneyMinor(item.profit))
    grouped.set(normSid, current)
  }

  return [...grouped.values()].map(entry => ({
    storeId: entry.storeId,
    storeName: entry.storeName,
    currency: entry.currency,
    revenue: toDisplay(entry.revenue, entry.currency),
    platformFee: toDisplay(entry.platformFee, entry.currency),
    ads: toDisplay(entry.ads, entry.currency),
    firstMile: toDisplay(entry.firstMile, entry.currency),
    cost: toDisplay(entry.cost, entry.currency),
    profit: toDisplay(entry.profit, entry.currency),
  }))
}

function mapReconRun(raw: unknown, bundle?: LookupBundle): ReconRun {
  const item = isRecord(raw) ? raw : {}

  const matched = typeof item.matched === 'number'
    ? item.matched
    : (typeof item.groupsMatched === 'number' ? item.groupsMatched : 0)

  const unmatched = typeof item.unmatched === 'number'
    ? item.unmatched
    : Math.max(0, (typeof item.groupsTotal === 'number' ? item.groupsTotal : 0) - matched)

  const totalGroups = matched + unmatched
  const rateNumber = item.matchRate !== null && item.matchRate !== undefined ? Number(item.matchRate) : Number.NaN

  const matchRate = Number.isFinite(rateNumber)
    ? Math.round(rateNumber * 10000) / 100
    : (totalGroups > 0 ? Math.round((matched / totalGroups) * 10000) / 100 : 0)

  return {
    id: String(item.id ?? ''),
    storeName: resolveStoreDisplay(bundle, String(item.storeId ?? ''), item.storeName),
    period: String(item.period ?? ''),
    matched,
    unmatched,
    matchRate,
    status: String(item.status ?? ''),
    finishedAt: formatDateTimeText(item.finishedAt ?? item.updatedAt ?? item.createdAt),
  }
}

function mapReconDetail(raw: unknown, bundle?: LookupBundle) {
  const item = isRecord(raw) ? raw : {}
  const base = mapReconRun(item, bundle)
  const matches = Array.isArray(item.matches) ? item.matches : []
  const issueItems = Array.isArray(item.issueItems) ? item.issueItems : []

  const matchGroups = matches.map(entry => {
    const match = isRecord(entry) ? entry : {}
    const hasDiff = isRecord(match.diff)
    const currency = hasDiff ? moneyCurrency(match.diff) : 'USD'

    return {
      id: String(match.id ?? ''),
      status: String(match.status ?? 'matched'),
      reference: String(match.orderLineId ?? match.settlementLineId ?? match.id ?? ''),
      amount: hasDiff ? formatMoney(toDisplay(moneyMinor(match.diff), currency), currency) : '—',
      reason: String(match.ruleId ?? '对账匹配'),
    }
  })

  const issueGroups = issueItems.map(entry => {
    const issue = isRecord(entry) ? entry : {}
    const detail = isRecord(issue.detail) ? issue.detail : {}
    const refCandidate = detail['order_id'] ?? detail['source_ref'] ?? detail.sku ?? issue.id

    return {
      id: String(issue.id ?? ''),
      status: 'unmatched',
      reference: String(refCandidate ?? ''),
      amount: typeof detail.amount === 'string' || typeof detail.amount === 'number' ? String(detail.amount) : '—',
      reason: String(issue.kind ?? issue.status ?? ''),
    }
  })

  return {
    ...base,
    storeId: String(item.storeId ?? ''),
    ruleSetVersion: String(item.ruleSetVersion ?? 'recon-v1'),
    groups: [...matchGroups, ...issueGroups],
  }
}

function mapIssueRow(raw: unknown, bundle?: LookupBundle): IssueRow & {
  storeId: string
  version: number
  resolutionNote: string | null
  timeline: Array<{ at: string; title: string; detail: string; actor: string }>
} {
  const item = isRecord(raw) ? raw : {}
  const provenance = isRecord(item.provenance) ? item.provenance : {}
  const severityRaw = item.severity

  const severity: IssueRow['severity'] = severityRaw === 'high' || severityRaw === 'medium' || severityRaw === 'low'
    ? severityRaw
    : 'medium'

  const storeId = item.storeId ? String(item.storeId) : ''
  const rawSourceFile = provenance.sourceFile ? String(provenance.sourceFile) : ''
  const sourceFile = rawSourceFile.split(/[/\\]/).pop() ?? rawSourceFile
  const rowNo = provenance.rowNo !== undefined && provenance.rowNo !== null ? String(provenance.rowNo) : ''
  const rawRefId = String(item.reconRunId ?? item.id ?? '')
  const refNo = sourceFile ? (rowNo ? `${sourceFile}#${rowNo}` : sourceFile) : formatShortFinanceRef('ISS', rawRefId)
  const rawSummary = String(item.summary ?? item.resolutionNote ?? '')

  const cleanedSummary = rawSummary
    .replace(/\{缺:[^}]+\}/g, '待核实明细')
    .replace(/[a-z]:\\(?:[^\s"'，。；]+\\)+([^\s"'，。；]+)/gi, '$1')
    .replace(/\/(?:Users|home|var|tmp|mnt|make)\/(?:[^\s"'，。；]+\/)+([^\s"'，。；]+)/g, '$1')

  return {
    id: String(item.id ?? ''),
    code: String(item.kind ?? item.code ?? '') as IssueCode,
    severity,
    storeId,
    storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
    refNo,
    amount: moneyMinor(item.amount),
    currency: moneyCurrency(item.amount, 'USD'),
    status: String(item.status ?? 'open'),
    summary: cleanedSummary,
    version: typeof item.version === 'number' ? item.version : 0,
    resolutionNote: typeof item.resolutionNote === 'string' ? item.resolutionNote : null,
    timeline: [],
  }
}

function mapSettlementHeader(raw: unknown, bundle?: LookupBundle) {
  const item = isRecord(raw) ? raw : {}
  const currency = asCurrencyCode(item.currency)
  const total = moneyMinor(item.netPayout)
  const platform = asPlatform(item.platform)
  const source: 'sp_api' | 'file' | 'plugin' = platform === 'Amazon' ? 'sp_api' : 'file'
  const storeId = String(item.storeId ?? '')

  return {
    id: String(item.id ?? ''),
    storeId,
    storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
    platform,
    externalId: String(item.externalId ?? ''),
    periodStart: formatDateOnly(item.periodStart),
    periodEnd: formatDateOnly(item.periodEnd),
    depositDate: item.depositDate ? formatDateOnly(item.depositDate) : null,
    currency,
    total,
    totalDisplay: toDisplay(total, currency),
    source,
    status: String(item.status ?? 'imported'),
    matched: typeof item.matched === 'number' ? item.matched : 0,
    rawRowId: String(item.sourceBatchId ?? item.id ?? ''),
    sourceBatchId: String(item.sourceBatchId ?? ''),
  }
}

function mapSettlementDetail(raw: unknown, bundle?: LookupBundle) {
  const item = isRecord(raw) ? raw : {}
  const header = mapSettlementHeader(item, bundle)
  const rawLines = Array.isArray(item.lines) ? item.lines : []
  const provenance = isRecord(item.provenance) ? item.provenance : {}
  const rawIds = Array.isArray(provenance.rawRecordIds) ? provenance.rawRecordIds : []
  const firstRawId = rawIds.length > 0 ? String(rawIds[0]) : header.rawRowId

  const lines = rawLines.map(entry => {
    const line = isRecord(entry) ? entry : {}

    return {
      id: String(line.id ?? ''),
      type: String(line.transactionType ?? line.amountType ?? ''),
      description: String(line.amountDescription ?? line.feeCategory ?? line.orderId ?? line.sku ?? ''),
      amount: moneyMinor(line.amount),
      rawRowId: line.rawRowId !== undefined && line.rawRowId !== null ? String(line.rawRowId) : firstRawId,
      feeCategory: typeof line.feeCategory === 'string' ? line.feeCategory : null,
    }
  })

  return {
    ...header,
    rawRowId: firstRawId,
    lines,
  }
}

function mapAccountRow(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const code = String(item.code ?? '')
  const direction: 'debit' | 'credit' = item.direction === 'credit' ? 'credit' : 'debit'

  const group = direction === 'debit'
    ? (code.startsWith('1') ? '资产' : '费用')
    : (code.startsWith('2') ? '负债' : '收入')

  return {
    id: String(item.accountKey ?? code),
    accountKey: String(item.accountKey ?? ''),
    code,
    name: String(item.nameZh ?? item.name ?? item.accountKey ?? ''),
    direction,
    active: item.active !== false,
    placeholder: Boolean(item.placeholder),
    group,
    review: Boolean(item.placeholder) || code !== '6001',
  }
}

function mapFxRateRow(raw: unknown): FxRate & { version?: number; grain?: string } {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? ''),
    period: String(item.period ?? ''),
    fromCcy: asCurrencyCode(item.fromCcy),
    toCcy: asCurrencyCode(item.toCcy, 'CNY'),
    rate: String(item.rate ?? '0'),
    source: String(item.source ?? ''),
    version: typeof item.version === 'number' ? item.version : undefined,
    grain: typeof item.grain === 'string' ? item.grain : undefined,
  }
}

function mapFeeMapRow(raw: unknown): FeeMapRow {
  const item = isRecord(raw) ? raw : {}
  const body = isRecord(item.body) ? item.body : {}
  const verified = Boolean(item.verified)
  const category = String(body.feeCategory ?? body.category ?? '')

  return {
    id: String(item.id ?? ''),
    platform: String(body.platform ?? item.ruleKey ?? '—'),
    description: String(body.amountDescription ?? body.description ?? body.amountType ?? item.ruleKey ?? ''),
    category,
    status: verified ? 'confirmed' : 'unmapped',
    suggestion: String(body.suggestion ?? category),
  }
}

function mapColumnMappings(body: Record<string, unknown>): Array<{ source: string; field: string }> {
  const columns = isRecord(body.columns) ? body.columns : {}

  return Object.entries(columns).map(([field, source]) => ({
    source: String(source ?? ''),
    field,
  }))
}

function mapColumnMapRow(raw: unknown): ColumnMapRow & { numericVersion?: number; body?: Record<string, unknown> } {
  const item = isRecord(raw) ? raw : {}
  const body = isRecord(item.body) ? item.body : {}
  const mappings = mapColumnMappings(body)
  const verified = Boolean(item.verified)
  const numericVersion = typeof item.version === 'number' ? item.version : undefined

  return {
    id: String(item.id ?? ''),
    connector: String(item.ruleKey ?? ''),
    name: `${String(item.ruleKey ?? '')} (${String(item.ruleVersion ?? 'v1')})`,
    fields: mappings.length,
    status: verified || item.status === 'confirmed' ? 'confirmed' : 'draft',
    updatedAt: formatDateOnly(item.updatedAt ?? item.createdAt),
    mappings,
    numericVersion,
    body,
  }
}

function mapImportBatchRow(raw: unknown): ImportBatchRow {
  const item = isRecord(raw) ? raw : {}
  const counts = isRecord(item.counts) ? item.counts : {}
  const id = String(item.id ?? item.batchId ?? '')
  const kind = String(item.kind ?? 'import')

  const rows = typeof counts.landed === 'number'
    ? counts.landed
    : (typeof item.rowCount === 'number' ? item.rowCount : 0)

  const errors = typeof counts.quarantined === 'number'
    ? counts.quarantined
    : (typeof item.errorCount === 'number' ? item.errorCount : 0)

  return {
    id,
    fileName: String(item.fileName ?? `${kind}-${id.slice(0, 8)}`),
    connector: String(item.source ?? item.mappingRuleVersion ?? kind),
    status: String(item.status ?? ''),
    rows,
    errors,
    importedAt: formatDateTimeText(item.createdAt ?? item.importedAt),
    failure: typeof item.message === 'string' && item.status === 'failed' ? item.message : undefined,
  }
}

function mapExportRow(raw: unknown): ExportRow {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.exportId ?? item.id ?? '')
  const target = String(item.target ?? '')

  return {
    id,
    fileName: String(item.fileName ?? `${target || 'export'}-${id.slice(0, 8)}`),
    approvalId: String(item.approvalId ?? ''),
    target,
    sha256: String(item.sha256 ?? ''),
    createdAt: formatDateTimeText(item.createdAt),
    status: String(item.status ?? 'available'),
  }
}

export interface VoucherDetailLine {
  seq: number
  account: string
  summary: string
  debit: Minor
  credit: Minor
  accountKey?: string
  accountCode?: string
  accountName?: string
  sourceRef?: string | null
}

export interface VoucherDetail extends VoucherEntity {
  lines: VoucherDetailLine[]
  debit: Minor
  credit: Minor
  balanced: boolean
  difference: Minor
  approvalId: string | undefined
  approvalIds: string[]
  timeline: Array<{ at: string; title: string; detail: string; actor: string }>
  version?: number
}

export interface ArItemRow {
  id: string
  storeId: string
  amount: Minor
  currency: CurrencyCode
  status: string
  dueAt: string
  storeName: string
  amountDisplay: number
  bucket: string
}

export interface ApItemRow {
  id: string
  supplierId: string
  purchaseOrderId?: string
  amount: Minor
  currency: CurrencyCode
  status: string
  dueAt: string
  supplier: string
  amountDisplay: number
  bucket: string
}

export interface ClearingItemRow extends ClearingRow {
  clearingId?: string | null
  settlementId?: string | null
  cashTxnIds?: string[]
  kind?: string
  queueStatus?: string
  ruleId?: string | null
  version?: number
}

export interface CashItemRow {
  id: string
  date: string
  account: string
  direction: string
  amount: Minor
  currency: CurrencyCode
  source: string
  status: string
}

function asVoucherStatus(raw: unknown, fallback: VoucherStatus = 'draft'): VoucherStatus {
  const value = typeof raw === 'string' ? raw.trim() : ''
  if (VOUCHER_STATUSES.includes(value as VoucherStatus))
    return value as VoucherStatus

  return fallback
}

function mapVoucherLines(rawLines: unknown): VoucherDetailLine[] {
  if (!Array.isArray(rawLines))
    return []

  return rawLines.filter(isRecord).map((line, index) => {
    const accountKey = typeof line.accountKey === 'string' ? line.accountKey : undefined
    const accountCode = typeof line.accountCode === 'string' ? line.accountCode : undefined
    const accountName = typeof line.accountName === 'string' ? line.accountName : undefined
    const account = String(accountName ?? accountCode ?? accountKey ?? line.account ?? '')

    return {
      seq: typeof line.lineNo === 'number' ? line.lineNo : (typeof line.seq === 'number' ? line.seq : index + 1),
      account,
      summary: String(line.summary ?? line.memo ?? ''),
      debit: moneyMinor(line.debit),
      credit: moneyMinor(line.credit),
      accountKey,
      accountCode,
      accountName,
      sourceRef: typeof line.sourceRef === 'string' ? line.sourceRef : null,
    }
  })
}

function mapVoucherEntity(raw: unknown): VoucherEntity {
  const item = isRecord(raw) ? raw : {}
  const lines = mapVoucherLines(item.lines)
  const lineDebit = lines.reduce((sum, line) => sum + line.debit, 0)
  const lineCredit = lines.reduce((sum, line) => sum + line.credit, 0)
  const firstSummary = lines.find(line => line.summary.trim().length > 0)?.summary ?? ''
  const period = String(item.period ?? '')
  const sourceType = String(item.sourceType ?? '凭证')

  const summary = typeof item.summary === 'string' && item.summary.trim().length > 0
    ? item.summary
    : (firstSummary || `${period} ${sourceType}`.trim())

  const debit = item.totalDebit !== undefined
    ? moneyMinor(item.totalDebit)
    : (item.debit !== undefined ? moneyMinor(item.debit) : lineDebit)

  const credit = item.totalCredit !== undefined
    ? moneyMinor(item.totalCredit)
    : (item.credit !== undefined ? moneyMinor(item.credit) : lineCredit)

  return {
    id: String(item.id ?? ''),
    no: String(item.no ?? item.id ?? ''),
    period,
    status: asVoucherStatus(item.status),
    debit,
    credit,
    currency: 'CNY',
    summary,
    submitter: String(item.createdBy ?? item.submitter ?? ''),
    ...(typeof item.reversesVoucherId === 'string' ? { reversesVoucherId: item.reversesVoucherId } : {}),
    ...(typeof item.reversedByVoucherId === 'string' ? { reversedByVoucherId: item.reversedByVoucherId } : {}),
    ...(typeof item.replacesVoucherId === 'string' ? { replacesVoucherId: item.replacesVoucherId } : {}),
    ...(typeof item.adjustsVoucherId === 'string' ? { adjustsVoucherId: item.adjustsVoucherId } : {}),
  }
}

function mapVoucherDetailRecord(raw: unknown, approvalIds: string[] = []): VoucherDetail {
  const item = isRecord(raw) ? raw : {}
  const base = mapVoucherEntity(item)
  const lines = mapVoucherLines(item.lines)
  const lineDebit = lines.reduce((sum, line) => sum + line.debit, 0)
  const lineCredit = lines.reduce((sum, line) => sum + line.credit, 0)
  const debit = item.totalDebit !== undefined ? moneyMinor(item.totalDebit) : (base.debit || lineDebit)
  const credit = item.totalCredit !== undefined ? moneyMinor(item.totalCredit) : (base.credit || lineCredit)
  const difference = debit - credit

  const rawApprovalIds = Array.isArray(item.approvalIds)
    ? item.approvalIds.map(entry => String(entry)).filter(entry => entry.length > 0)
    : approvalIds

  const approvalId = typeof item.approvalId === 'string' && item.approvalId.length > 0
    ? item.approvalId
    : rawApprovalIds.at(-1)

  const timeline: Array<{ at: string; title: string; detail: string; actor: string }> = []

  if (Array.isArray(item.timeline)) {
    for (const event of item.timeline) {
      if (!isRecord(event))
        continue

      timeline.push({
        at: formatDateTimeText(event.at ?? event.createdAt),
        title: String(event.title ?? event.action ?? ''),
        detail: String(event.detail ?? event.summary ?? ''),
        actor: String(event.actor ?? ''),
      })
    }
  }
  else if (typeof item.createdAt === 'string' && item.createdAt.length > 0) {
    timeline.push({
      at: formatDateTimeText(item.createdAt),
      title: '创建凭证',
      detail: `来源：${String(item.sourceType ?? 'gl')} · 状态：${base.status}`,
      actor: base.submitter,
    })
  }

  return {
    ...base,
    lines,
    debit,
    credit,
    balanced: difference === 0,
    difference,
    approvalId,
    approvalIds: rawApprovalIds,
    timeline,
    ...(typeof item.version === 'number' ? { version: item.version } : {}),
  }
}

function mapArRow(raw: unknown, bundle?: LookupBundle): ArItemRow {
  const item = isRecord(raw) ? raw : {}
  const currency = asCurrencyCode(item.currency ?? moneyCurrency(item.amount))
  const amount = moneyMinor(item.amount)
  const storeId = String(item.storeId ?? '')

  return {
    id: String(item.id ?? ''),
    storeId,
    amount,
    currency,
    status: String(item.status ?? 'open'),
    dueAt: formatDateOnly(item.dueAt ?? item.periodEnd),
    storeName: resolveStoreDisplay(bundle, storeId, item.storeName),
    amountDisplay: toDisplay(amount, currency),
    bucket: String(item.bucket ?? '0-30'),
  }
}

function mapApRow(raw: unknown, bundle?: LookupBundle): ApItemRow {
  const item = isRecord(raw) ? raw : {}
  const currency = asCurrencyCode(item.currency ?? moneyCurrency(item.amount), 'CNY')
  const amount = moneyMinor(item.amount)
  const supplierId = String(item.supplierId ?? '')

  return {
    id: String(item.id ?? ''),
    supplierId,
    ...(typeof item.purchaseOrderId === 'string' ? { purchaseOrderId: item.purchaseOrderId } : {}),
    amount,
    currency,
    status: String(item.status ?? 'confirmed'),
    dueAt: formatDateOnly(item.dueAt ?? item.docDate),
    supplier: bundle ? resolveLabelOrFallback(bundle.suppliers, supplierId, item.supplierName ?? item.supplier, '合作供应商') : String(item.supplierName ?? item.supplier ?? '合作供应商'),
    amountDisplay: toDisplay(amount, currency),
    bucket: String(item.bucket ?? '0-30'),
  }
}

function mapAgingBuckets(items: unknown[]): AgingSummary[] {
  const byKey = new Map<string, AgingSummary>()

  for (const raw of items) {
    if (!isRecord(raw))
      continue

    const key = String(raw.key ?? raw.bucket ?? '')
    if (!key)
      continue

    const count = typeof raw.count === 'number' && Number.isFinite(raw.count) ? raw.count : 0
    const rawAmounts = Array.isArray(raw.amounts) ? raw.amounts : []

    const amounts = rawAmounts
      .filter(isRecord)
      .map(entry => ({
        currency: asCurrencyCode(entry.currency ?? moneyCurrency(entry.amount)),
        amount: moneyMinor(entry.amount),
      }))

    byKey.set(key, { key, count, amounts })
  }

  return AGING_BUCKET_KEYS.map(key => byKey.get(key) ?? { key, count: 0, amounts: [] })
}

function formatShortFinanceRef(prefix: string, raw: unknown): string {
  const text = typeof raw === 'string' ? raw.trim() : ''
  if (!text)
    return '—'

  return isUuidLike(text) ? `${prefix}-${text.replace(/-/g, '').slice(0, 8).toUpperCase()}` : text
}

function mapClearingRow(raw: unknown, settlementExternalMap?: ReadonlyMap<string, string>): ClearingItemRow {
  const item = isRecord(raw) ? raw : {}
  const currency = asCurrencyCode(item.currency ?? moneyCurrency(item.amount))

  const cashTxnIds = Array.isArray(item.cashTxnIds)
    ? item.cashTxnIds.map(entry => String(entry)).filter(entry => entry.length > 0)
    : []

  const externalId = typeof item.externalId === 'string' ? item.externalId.trim() : ''
  const settlementId = typeof item.settlementId === 'string' ? item.settlementId.trim() : null
  const clearingId = typeof item.clearingId === 'string' ? item.clearingId.trim() : null
  const mappedSettlementNo = settlementId ? settlementExternalMap?.get(normalizeUuidKey(settlementId)) : undefined
  const formattedTxnList = cashTxnIds.map(txnId => formatShortFinanceRef('TXN', txnId))
  const payoutLabel = externalId || (formattedTxnList.length > 0 ? formattedTxnList.join(', ') : formatShortFinanceRef('CLR', item.ruleId ?? item.id))
  const arLabel = externalId || mappedSettlementNo || (settlementId ? formatShortFinanceRef('SET', settlementId) : formatShortFinanceRef('CLR', item.id))

  return {
    id: String(item.id ?? ''),
    payout: payoutLabel,
    ar: arLabel,
    currency,
    payoutAmount: moneyMinor(item.payoutTotal ?? item.amount),
    arAmount: moneyMinor(item.arAmount ?? item.amount),
    difference: moneyMinor(item.difference),
    status: String(item.status ?? 'candidate'),
    clearingId,
    settlementId,
    cashTxnIds,
    kind: typeof item.kind === 'string' ? item.kind : undefined,
    queueStatus: typeof item.queueStatus === 'string' ? item.queueStatus : undefined,
    ruleId: typeof item.ruleId === 'string' ? item.ruleId : null,
    version: typeof item.version === 'number' ? item.version : undefined,
  }
}

function mapCashRow(raw: unknown): CashItemRow {
  const item = isRecord(raw) ? raw : {}
  const amount = moneyMinor(item.amount)

  return {
    id: String(item.id ?? item.txnId ?? ''),
    date: formatDateOnly(item.valueDate ?? item.createdAt),
    account: String(item.accountId ?? ''),
    direction: amount < 0 ? 'out' : 'in',
    amount,
    currency: asCurrencyCode(item.currency ?? moneyCurrency(item.amount)),
    source: String(item.counterparty ?? item.referenceNo ?? 'bank'),
    status: String(item.status ?? 'unmatched'),
  }
}

function mapIssueVoucherDraft(raw: unknown): VoucherEntity {
  const item = isRecord(raw) ? raw : {}
  const amount = moneyMinor(item.amount)
  const status = asVoucherStatus(item.status)

  return {
    id: String(item.id ?? item.approvalId ?? ''),
    no: String(item.no ?? item.id ?? ''),
    period: String(item.period ?? ''),
    status,
    debit: amount,
    credit: amount,
    currency: 'CNY',
    summary: String(item.summary ?? `异常 ${String(item.issueId ?? '')} 调整凭证草稿`),
    submitter: String(item.submitter ?? ''),
  }
}

/** 利润列表（P1 真实接口：`GET /api/v1/finance/profit`）。 */
export async function fetchProfit() {
  if (isRealModule('finance')) {
    const [rawItems, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/profit'),
      resolveLookupBundle(['stores', 'catalog']),
    ])

    const typedItems = rawItems.filter(isRecord) as RawProfitItem[]

    const periods = typedItems
      .map(item => (typeof item.period === 'string' ? item.period : ''))
      .filter(period => period.length > 0)
      .sort()

    const latestPeriod = periods.at(-1)
    const activeItems = latestPeriod ? typedItems.filter(item => item.period === latestPeriod) : typedItems

    return {
      rows: activeItems.map(item => mapProfitRow(item, bundle)),
      stores: aggregateStoreProfits(activeItems, bundle),
    }
  }

  await delay()
  assertPermission('report:read')

  return projectProfit(database().db)
}

/** 单 SKU 利润详情（P1 真实接口：`GET /api/v1/finance/profit/sku/{internalSku}`）。 */
export async function fetchProfitSku(internalSku: string, storeId?: string): Promise<ProfitSkuDetail | null> {
  if (isRealModule('finance')) {
    const [payload, bundle] = await Promise.all([
      getDetailOrNull<{
        internalSku?: unknown
        period?: unknown
        row?: unknown
        rows?: unknown[]
      }>(`/api/v1/finance/profit/sku/${encodeURIComponent(internalSku)}`, storeId ? { storeId } : undefined),
      resolveLookupBundle(['stores', 'catalog']),
    ])

    if (!payload)
      return null

    const rawRows = Array.isArray(payload.rows) ? payload.rows : []
    const rows = rawRows.map(item => mapProfitSkuRow(item, bundle))
    const row = payload.row ? mapProfitSkuRow(payload.row, bundle) : rows[0]
    if (!row)
      return null

    return {
      row,
      rows: rows.length > 0 ? rows : [row],
      period: String(payload.period ?? ''),
      exampleData: false,
      sourceOrderScope: '来源订单范围按后端利润快照统计口径汇总。',
      sourceOrders: [],
    }
  }

  await delay()
  assertPermission('report:read')

  return projectProfitSku(database().db, internalSku, '2026-10', storeId)
}

/** 对账运行列表（P1 真实接口：`GET /api/v1/finance/recon-runs`）。 */
export async function fetchReconRuns() {
  if (isRealModule('finance')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/recon-runs'),
      resolveLookupBundle(['stores']),
    ])

    return items.map(item => mapReconRun(item, bundle))
  }

  await delay()
  assertPermission('report:read')

  return projectRecon(database().db)
}

/** 触发对账运行（P1 真实接口：`POST /api/v1/finance/recon-runs`）。 */
export async function createReconRun(input: { storeId: string; period: string; asOf?: string }) {
  if (isRealModule('finance')) {
    const [result, bundle] = await Promise.all([
      httpRequest<unknown>('POST', '/api/v1/finance/recon-runs', { body: input }),
      resolveLookupBundle(['stores']),
    ])

    return mapReconDetail(result, bundle)
  }

  const actor = assertPermission('integration:write')
  const id = `run-${database().db.reconRuns.length + 1}`
  const storeName = database().db.stores.find(store => store.id === input.storeId)?.name ?? input.storeId

  const row = {
    id,
    storeId: input.storeId,
    period: input.period,
    matched: 0,
    unmatched: 0,
    status: 'done',
    finishedAt: actor.at,
  }

  database().db.reconRuns.unshift(row)
  database().persist()

  return {
    ...row,
    storeName,
    matchRate: 0,
    ruleSetVersion: 'recon-v1',
    groups: [],
  }
}

/** 对账异常列表（P1 真实接口：`GET /api/v1/finance/issues`）。 */
export async function fetchIssues() {
  if (isRealModule('finance')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/issues'),
      resolveLookupBundle(['stores']),
    ])

    return items.map(item => mapIssueRow(item, bundle))
  }

  await delay()
  assertPermission('report:read')

  return projectIssues(database().db)
}

/** 凭证列表（P3 真实接口：`GET /api/v1/finance/vouchers`）。 */
export async function fetchVouchers(): Promise<VoucherEntity[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/vouchers')

    return items.map(mapVoucherEntity)
  }

  await delay()
  assertPermission('journal_entry:read')

  return projectVouchers(database().db)
}

/** 导入批次列表（P1 真实接口：`GET /api/v1/finance/imports`）。 */
export async function fetchImports() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/imports')

    return items.map(mapImportBatchRow)
  }

  await delay()
  assertPermission('integration:read')

  return readMock(listImports(database().db))
}

/** 导入批次详情（P1 真实接口：`GET /api/v1/finance/imports/{id}`）。 */
export async function fetchImport(id: string) {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<unknown>(`/api/v1/finance/imports/${encodeURIComponent(id)}`)

    return payload ? mapImportBatchRow(payload) : null
  }

  await delay()
  assertPermission('integration:read')

  return readMock(importDetail(database().db, id))
}

/** 上传文件并创建导入批次（P1 真实接口：`POST /api/v1/files` + `POST /api/v1/finance/imports`）。 */
export async function uploadImport(fileName: string, file?: File) {
  if (isRealModule('finance')) {
    let fileId: string | undefined

    if (file) {
      const uploadForm = new FormData()

      uploadForm.append('file', file, file.name || fileName)

      const fileRef = await httpRequest<{ fileId?: unknown }>('POST', '/api/v1/files', { formData: uploadForm })
      if (typeof fileRef?.fileId === 'string')
        fileId = fileRef.fileId
    }

    const importForm = new FormData()
    const payloadFile = file ?? new Blob([], { type: 'text/plain' })

    importForm.append('file', payloadFile, file?.name || fileName)

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/finance/imports', {
      formData: importForm,
    })

    const mapped = mapImportBatchRow({
      ...created,
      id: created.batchId ?? created.id,
      fileName: file?.name || fileName,
      createdAt: new Date().toISOString(),
    })

    return fileId ? { ...mapped, fileId } : mapped
  }

  const actor = assertPermission('integration:import')
  const row = recordImport(database().db, fileName, actor)

  database().persist()

  return readMock(row)
}

/** 财务原始行详情（P1 真实接口：`GET /api/v1/finance/rows/{table}/{id}`）。 */
export async function fetchSourceRow(table: string, id: string) {
  if (isRealModule('finance')) {
    const normalizedTable = table === 'raw' ? 'raw_row' : table

    const payload = await getDetailOrNull<Record<string, unknown>>(
      `/api/v1/finance/rows/${encodeURIComponent(normalizedTable)}/${encodeURIComponent(id)}`,
    )

    if (!payload)
      return null

    const rowPayload = isRecord(payload.payload)
      ? payload.payload
      : (isRecord(payload.fields) ? payload.fields : {})

    return {
      id: String(payload.id ?? id),
      table: String(payload.table ?? normalizedTable),
      sourceFile: String(payload.sourceFile ?? payload.table ?? normalizedTable),
      rowNo: typeof payload.rowNo === 'number' ? payload.rowNo : 1,
      payload: rowPayload,
      fields: payload.fields,
    }
  }

  await delay()
  assertPermission('integration:read')

  return readMock(sourceRow(table, id))
}

/** 结算列表（P1 真实接口：`GET /api/v1/finance/settlements`）。 */
export async function fetchSettlements() {
  if (isRealModule('finance')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/settlements'),
      resolveLookupBundle(['stores']),
    ])

    return items.map(item => mapSettlementHeader(item, bundle))
  }

  await delay()
  assertPermission('report:read')

  return readMock(settlements(database().db))
}

/** 结算详情（P1 真实接口：`GET /api/v1/finance/settlements/{id}`）。 */
export async function fetchSettlement(id: string) {
  if (isRealModule('finance')) {
    const [payload, bundle] = await Promise.all([
      getDetailOrNull<unknown>(`/api/v1/finance/settlements/${encodeURIComponent(id)}`),
      resolveLookupBundle(['stores']),
    ])

    return payload ? mapSettlementDetail(payload, bundle) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(settlementDetail(database().db, id))
}

/** 对账运行详情（P1 真实接口：`GET /api/v1/finance/recon-runs/{id}`）。 */
export async function fetchReconDetail(id: string) {
  if (isRealModule('finance')) {
    const [payload, bundle] = await Promise.all([
      getDetailOrNull<unknown>(`/api/v1/finance/recon-runs/${encodeURIComponent(id)}`),
      resolveLookupBundle(['stores']),
    ])

    return payload ? mapReconDetail(payload, bundle) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(reconDetail(database().db, id))
}

/** 异常详情（P1 真实接口：`GET /api/v1/finance/issues/{id}`）。 */
export async function fetchIssueDetail(id: string) {
  if (isRealModule('finance')) {
    const [payload, bundle] = await Promise.all([
      getDetailOrNull<unknown>(`/api/v1/finance/issues/${encodeURIComponent(id)}`),
      resolveLookupBundle(['stores']),
    ])

    return payload ? mapIssueRow(payload, bundle) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(issueDetail(database().db, id))
}

/** 凭证详情（P3 真实接口：`GET /api/v1/finance/vouchers/{id}`）。 */
export async function fetchVoucherDetail(id: string): Promise<VoucherDetail | null> {
  if (isRealModule('gl')) {
    const payload = await getDetailOrNull<Record<string, unknown>>(
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}`,
    )

    if (!payload)
      return null

    const approvalIds = isRealModule('approvals')
      ? await fetchVoucherApprovalIds(id, 'finance').catch(() => [])
      : []

    return mapVoucherDetailRecord(payload, approvalIds)
  }

  await delay()
  assertPermission('journal_entry:read')

  return readMock(voucherDetail(database().db, id))
}

/** 会计科目表（P1 真实接口：`GET /api/v1/finance/accounts`）。 */
export async function fetchAccounts() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/accounts')

    return items.map(mapAccountRow)
  }

  await delay()
  assertPermission('report:read')

  return readMock(accounts(database().db))
}

/** 汇率表（P1 真实接口：`GET /api/v1/finance/fx-rates`）。 */
export async function fetchFxRates() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/fx-rates')

    return items.map(mapFxRateRow)
  }

  await delay()
  assertPermission('report:read')

  return readMock(fxRates(database().db))
}

/** 新增月汇率（P1 真实接口：`POST /api/v1/finance/fx-rates`）。 */
export async function addFxRateEntry(input: {
  period: string
  fromCcy: 'USD' | 'CNY' | 'EUR' | 'GBP' | 'JPY'
  toCcy: 'USD' | 'CNY' | 'EUR' | 'GBP' | 'JPY'
  rate: string
  source?: string
  expectedVersion?: number
}) {
  if (isRealModule('finance')) {
    const body: Record<string, unknown> = {
      period: input.period,
      fromCcy: input.fromCcy,
      toCcy: input.toCcy,
      rate: input.rate,
      source: input.source?.trim() || '用户提供',
    }

    if (input.expectedVersion !== undefined)
      body.expectedVersion = input.expectedVersion

    const created = await httpRequest<unknown>('POST', '/api/v1/finance/fx-rates', { body })

    return mapFxRateRow(created)
  }

  const actor = assertPermission('integration:write')
  const row = addFxRate(database().db, input, actor)

  database().persist()

  return readMock(row)
}

/** 费用分类映射列表（P1 真实接口：`GET /api/v1/finance/fee-map`）。 */
export async function fetchFeeMap() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/fee-map')
    const feeItems = items.filter(entry => !isRecord(entry) || !entry.kind || entry.kind === 'fee')

    return feeItems.map(mapFeeMapRow)
  }

  await delay()
  assertPermission('integration:read')

  return readMock(feeMapRows(database().db))
}

/** 列映射模板列表（P1 真实接口：`GET /api/v1/finance/column-maps`）。 */
export async function fetchColumnMaps() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/column-maps')
    const columnItems = items.filter(entry => !isRecord(entry) || !entry.kind || entry.kind === 'column')

    return columnItems.map(mapColumnMapRow)
  }

  await delay()
  assertPermission('integration:read')

  return readMock(columnMapRows(database().db))
}

/** 列映射模板详情（P1 真实接口：`GET /api/v1/finance/column-maps/{id}`）。 */
export async function fetchColumnMap(id: string) {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<unknown>(`/api/v1/finance/column-maps/${encodeURIComponent(id)}`)

    return payload ? mapColumnMapRow(payload) : null
  }

  await delay()
  assertPermission('integration:read')

  return readMock(columnMapDetail(database().db, id))
}

/** 保存列映射新版本（P1 真实接口：`PUT /api/v1/finance/column-maps/{id}`）。 */
export async function saveColumnMapEntry(id: string, mappings: Array<{ source: string; field: string }>) {
  if (isRealModule('finance')) {
    const current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/finance/column-maps/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current.version === 'number' ? current.version : 1
    const rawBody = isRecord(current.body) ? current.body : {}

    const columns = Object.fromEntries(
      mappings
        .filter(item => item.field.trim().length > 0)
        .map(item => [item.field.trim(), item.source]),
    )

    const ruleBody: Record<string, unknown> = {
      columns,
      required: Array.isArray(rawBody.required) ? rawBody.required : [],
      amountFields: Array.isArray(rawBody.amountFields) ? rawBody.amountFields : [],
    }

    if (typeof rawBody.periodField === 'string' || rawBody.periodField === null)
      ruleBody.periodField = rawBody.periodField
    if (typeof rawBody.directionField === 'string' || rawBody.directionField === null)
      ruleBody.directionField = rawBody.directionField

    const updated = await httpRequest<unknown>('PUT', `/api/v1/finance/column-maps/${encodeURIComponent(id)}`, {
      body: {
        expectedVersion,
        body: ruleBody,
      },
    })

    return mapColumnMapRow(updated)
  }

  const actor = assertPermission('integration:write')
  const row = saveColumnMap(database().db, id, mappings, actor)

  database().persist()

  return readMock(row)
}

/** 应收列表（P3 真实接口：`GET /api/v1/finance/ar`）。 */
export async function fetchAr(): Promise<ArItemRow[]> {
  if (isRealModule('gl')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/ar'),
      resolveLookupBundle(['stores']),
    ])

    return items.map(item => mapArRow(item, bundle))
  }

  await delay()
  assertPermission('report:read')

  return readMock(arRows(database().db))
}

/** 应付列表（P3 真实接口：`GET /api/v1/finance/ap`）。 */
export async function fetchAp(): Promise<ApItemRow[]> {
  if (isRealModule('gl')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages('/api/v1/finance/ap'),
      resolveLookupBundle(['suppliers']),
    ])

    return items.map(item => mapApRow(item, bundle))
  }

  await delay()
  assertPermission(accountsPayablePermissionKey)

  return readMock(apRows(database().db))
}

/** 应收账龄（P3 真实接口：`GET /api/v1/finance/ar/aging`）。 */
export async function fetchArAging(): Promise<AgingSummary[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/ar/aging')

    return mapAgingBuckets(items)
  }

  await delay()
  assertPermission('report:read')

  return readMock(arAging(database().db))
}

/** 应付账龄（P3 真实接口：`GET /api/v1/finance/ap/aging`）。 */
export async function fetchApAging(): Promise<AgingSummary[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/ap/aging')

    return mapAgingBuckets(items)
  }

  await delay()
  assertPermission(accountsPayablePermissionKey)

  return readMock(apAging(database().db))
}

/** 核销候选列表（P3 真实接口：`GET /api/v1/finance/clearing`）。 */
export async function fetchClearing(): Promise<ClearingItemRow[]> {
  if (isRealModule('gl')) {
    const [items, settlementItems] = await Promise.all([
      fetchAllPages('/api/v1/finance/clearing'),
      fetchAllPages('/api/v1/finance/settlements').catch(() => []),
    ])

    const settlementExternalMap = new Map<string, string>()
    for (const rawSettlement of settlementItems) {
      if (!isRecord(rawSettlement))
        continue
      const sid = typeof rawSettlement.id === 'string' ? normalizeUuidKey(rawSettlement.id) : ''
      const ext = typeof rawSettlement.externalId === 'string' ? rawSettlement.externalId.trim() : ''
      if (sid && ext)
        settlementExternalMap.set(sid, ext)
    }

    return items.map(item => mapClearingRow(item, settlementExternalMap))
  }

  await delay()
  assertPermission('payment_entry:read')

  return readMock(clearingRows(database().db))
}

/** 导出产物列表（P1 真实接口：`GET /api/v1/finance/exports`）。 */
export async function fetchExports() {
  if (isRealModule('finance')) {
    const items = await fetchAllPages('/api/v1/finance/exports')

    return items.map(mapExportRow)
  }

  await delay()
  assertPermission('report:read')

  return readMock(exportRows(database().db))
}

/** 资金流水列表（P3 真实接口：`GET /api/v1/finance/cash`）。 */
export async function fetchCash(): Promise<CashItemRow[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages('/api/v1/finance/cash')

    return items.map(mapCashRow)
  }

  await delay()
  assertPermission('payment_entry:read')

  return readMock(cashRows(database().db))
}

/** 处置对账异常（P1 真实接口：`POST /api/v1/finance/issues/{id}/resolve`）。 */
export async function resolveIssue(id: string, action: 'explained' | 'ignored', note: string) {
  if (isRealModule('finance')) {
    const current = await httpRequest<{ version?: unknown }>('GET', `/api/v1/finance/issues/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current.version === 'number' ? current.version : 0

    await httpRequest<unknown>('POST', `/api/v1/finance/issues/${encodeURIComponent(id)}/resolve`, {
      body: {
        resolution: action,
        reason: note,
        expectedVersion,
      },
    })

    return fetchIssueDetail(id)
  }

  const actor = assertPermission('integration:write')

  handleIssue(database().db, id, action, note, actor)
  database().persist()

  return fetchIssueDetail(id)
}

/** 确认费用分类映射（P1 真实接口：`POST /api/v1/finance/fee-map/{id}/confirm`）。 */
export async function confirmFee(id: string, category: string) {
  if (isRealModule('finance')) {
    await httpRequest<unknown>('POST', `/api/v1/finance/fee-map/${encodeURIComponent(id)}/confirm`, {
      body: {
        comment: category || undefined,
        reason: category ? `确认费用分类：${category}` : undefined,
      },
    })

    return fetchFeeMap()
  }

  const actor = assertPermission('integration:write')

  confirmFeeMap(database().db, id, category, actor)
  database().persist()

  return fetchFeeMap()
}

/** 从异常生成凭证草稿（P1 真实接口：`POST /api/v1/finance/issues/{id}/draft-voucher`）。 */
export async function draftVoucherFromIssue(id: string) {
  if (isRealModule('finance')) {
    const current = await httpRequest<{ version?: unknown }>('GET', `/api/v1/finance/issues/${encodeURIComponent(id)}`)
    const expectedVersion = typeof current.version === 'number' ? current.version : 0

    const result = await httpRequest<unknown>('POST', `/api/v1/finance/issues/${encodeURIComponent(id)}/draft-voucher`, {
      body: {
        expectedVersion,
      },
    })

    return mapIssueVoucherDraft(result)
  }

  const actor = assertPermission('journal_entry:create')
  const row = createVoucherFromIssue(database().db, id, actor)

  database().persist()

  return row
}

/** 从利润生成凭证草稿（P3 真实接口：`GET /api/v1/finance/profit` + `POST /api/v1/finance/vouchers/from-profit`）。 */
export async function draftVoucherFromProfit(): Promise<VoucherEntity> {
  if (isRealModule('gl')) {
    const rawItems = await fetchAllPages('/api/v1/finance/profit')

    const candidates = rawItems
      .filter(isRecord)
      .map(item => ({
        storeId: typeof item.storeId === 'string' ? item.storeId.trim() : '',
        period: typeof item.period === 'string' ? item.period.trim() : '',
      }))
      .filter(item => item.storeId.length > 0 && /^\d{4}-(?:0[1-9]|1[0-2])$/.test(item.period))
      .sort((a, b) => a.period.localeCompare(b.period))

    const latest = candidates.at(-1)
    if (!latest)
      throw new FlowError('暂无可用的利润快照期间，无法生成凭证草稿', { code: 'NOT_FOUND', status: 404 })

    const created = await httpRequest<unknown>('POST', '/api/v1/finance/vouchers/from-profit', {
      body: {
        storeId: latest.storeId,
        period: latest.period,
        allowPlaceholder: true,
      },
    })

    if (isRecord(created) && (created.period !== undefined || created.totalDebit !== undefined))
      return mapVoucherEntity(created)

    const approvalId = isRecord(created) ? String(created.approvalId ?? '') : ''

    return {
      id: approvalId,
      no: approvalId,
      period: latest.period,
      status: 'pending',
      debit: 0,
      credit: 0,
      currency: 'CNY',
      summary: `${latest.period} 利润结转草稿`,
      submitter: '',
    }
  }

  const actor = assertPermission('journal_entry:create')
  const row = createVoucherFromProfit(database().db, actor)

  database().persist()

  return row
}

/** 提交核销审批（P3 真实接口：`POST /api/v1/finance/clearing/submit`）。 */
export async function submitClearingApproval(ids: string[] = []): Promise<ApprovalEntity | null> {
  if (isRealModule('gl')) {
    const clearingList = (await fetchAllPages('/api/v1/finance/clearing')).map(item => mapClearingRow(item))
    let matched: ClearingItemRow | undefined

    if (ids.length > 0) {
      matched = clearingList.find(
        item => ids.includes(item.id)
          || (item.clearingId && ids.includes(item.clearingId))
          || (item.settlementId && ids.includes(item.settlementId)),
      )
    }
    else {
      matched = clearingList.find(item => item.status === 'candidate' && (item.cashTxnIds?.length ?? 0) > 0)
        ?? clearingList.find(item => item.status === 'draft')
        ?? clearingList.find(item => item.status === 'candidate')
    }

    if (!matched && ids.length === 0)
      return null

    const body: Record<string, unknown> = {}
    if (matched) {
      if (matched.kind === 'clearing' && matched.clearingId) {
        body.clearingId = matched.clearingId
        if (typeof matched.version === 'number' && matched.version > 0)
          body.expectedVersion = matched.version
      }
      else if (matched.settlementId) {
        body.settlementId = matched.settlementId
      }
      else if (matched.clearingId) {
        body.clearingId = matched.clearingId
      }

      if (matched.cashTxnIds && matched.cashTxnIds.length > 0)
        body.cashTxnIds = matched.cashTxnIds
    }
    else {
      const rawId = ids[0]
      if (rawId.startsWith('cand:'))
        body.settlementId = rawId.slice('cand:'.length)
      else
        body.clearingId = rawId
    }

    const res = await httpRequest<Record<string, unknown>>('POST', '/api/v1/finance/clearing/submit', { body })
    const applied = res.applied === true || res.status === 'posted' || res.status === 'auto_effective'
    const targetId = String(res.clearingId ?? res.id ?? matched?.clearingId ?? matched?.settlementId ?? ids[0] ?? '')
    const currency = asCurrencyCode(moneyCurrency(res.amount, matched?.currency ?? 'USD'))
    const amount = moneyMinor(res.amount) || (matched?.payoutAmount ?? 0)

    return {
      id: String(res.approvalId ?? res.id ?? res.clearingId ?? targetId),
      targetType: 'Clearing',
      targetId,
      title: `核销 ${String(res.voucherNo ?? matched?.payout ?? targetId)}`,
      type: 'clearing',
      submitter: '',
      submittedAt: new Date().toISOString(),
      amount,
      currency,
      status: applied ? 'approved' : 'pending',
      summary: applied ? '核销已校验并过账生效。' : '核销申请已提交审批。',
      storeId: null,
      lines: [],
    }
  }

  const actor = assertPermission('approval:create')
  const selected = ids.length ? ids : database().db.finance2?.clearing.slice(0, 1).map(item => item.id) ?? []
  const row = submitClearing(database().db, selected, actor)

  database().persist()

  return row
}

/** 提交凭证审批（P3 真实接口：`GET` 版本 + `POST /api/v1/finance/vouchers/{id}/submit`）。 */
export async function submitVoucherApproval(id: string): Promise<VoucherEntity | ApprovalEntity | null> {
  if (isRealModule('gl')) {
    const current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/finance/vouchers/${encodeURIComponent(id)}`)
    const body: Record<string, unknown> = {}

    if (typeof current.version === 'number')
      body.expectedVersion = current.version
    if (typeof current.payloadHash === 'string' && current.payloadHash.length > 0)
      body.payloadHash = current.payloadHash

    const submitted = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}/submit`,
      { body },
    )

    if (submitted.period !== undefined || submitted.totalDebit !== undefined)
      return mapVoucherEntity(submitted)

    const refreshed = await getDetailOrNull<Record<string, unknown>>(
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}`,
    )

    if (refreshed)
      return mapVoucherEntity(refreshed)

    return mapVoucherEntity({
      ...current,
      status: submitted.applied === true ? 'posted' : 'pending',
    })
  }

  const actor = assertPermission('journal_entry:submit')
  const row = submitVoucher(database().db, id, actor)

  database().persist()

  return row
}

/** 纯前端工具函数：把提交人姓名映射为稳定创建人 ID，不发起请求。 */
export function financeCreatorId(submitter: string | undefined) {
  return stableSubmitterId(submitter)
}

/** 查询凭证关联的审批 ID 列表（真实模式下挂 `isRealModule('approvals')`）。 */
export async function fetchVoucherApprovalIds(voucherId: string, source: 'gap-a' | 'finance' = 'finance') {
  if (isRealModule('approvals')) {
    const items = await fetchAllPages('/api/v1/approvals')

    return items
      .filter(entry => isRecord(entry) && String(entry.targetId ?? '') === voucherId)
      .map(entry => String((entry as Record<string, unknown>).id ?? ''))
      .filter(id => id.length > 0)
  }

  await delay()
  assertPermission('approval:read')

  const targetType = source === 'gap-a' ? GAP_A_VOUCHER_TARGET : 'voucher'

  return database().db.approvals
    .filter(item => item.targetType === targetType && item.targetId === voucherId)
    .map(item => item.id)
}

/** 查询凭证当前待处理审批 ID（真实模式下挂 `isRealModule('approvals')`）。 */
export async function fetchPendingVoucherApprovalId(voucherId: string, source: 'gap-a' | 'finance' = 'finance') {
  if (isRealModule('approvals')) {
    const items = await fetchAllPages('/api/v1/approvals')

    const matched = items.find(
      entry => isRecord(entry)
        && String(entry.targetId ?? '') === voucherId
        && (entry.status === 'pending' || entry.status === 'awaiting_initiator'),
    )

    return isRecord(matched) ? String(matched.id ?? '') : ''
  }

  await delay()
  assertPermission('approval:read')

  const targetType = source === 'gap-a' ? GAP_A_VOUCHER_TARGET : 'voucher'

  return database().db.approvals.filter(item => item.targetType === targetType && item.targetId === voucherId && item.status === 'pending').at(-1)?.id ?? ''
}

/** 权限和草稿/平衡检查全部通过后，才把 gap-a 凭证改为待审批并挂到统一审批（P3 真实接口：`POST /api/v1/finance/vouchers/{id}/submit`）。 */
export async function submitBoundGapAVoucher(id: string): Promise<ApprovalEntity> {
  if (isRealModule('gl')) {
    const current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/finance/vouchers/${encodeURIComponent(id)}`)
    const body: Record<string, unknown> = {}

    if (typeof current.version === 'number')
      body.expectedVersion = current.version
    if (typeof current.payloadHash === 'string' && current.payloadHash.length > 0)
      body.payloadHash = current.payloadHash

    const submitted = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}/submit`,
      { body },
    )

    const applied = submitted.applied === true || submitted.status === 'posted' || submitted.status === 'auto_effective'

    const lines = mapVoucherLines(current.lines).map(line => ({
      account: line.account,
      debit: line.debit,
      credit: line.credit,
    }))

    return {
      id: String(submitted.approvalId ?? submitted.id ?? id),
      targetType: 'Voucher',
      targetId: String(current.id ?? id),
      title: String(current.no ?? `${String(current.period ?? '')} 凭证审批`.trim()),
      type: 'voucher',
      submitter: String(current.createdBy ?? ''),
      submittedAt: String(current.createdAt ?? new Date().toISOString()),
      amount: moneyMinor(current.totalDebit ?? submitted.totalDebit),
      currency: asCurrencyCode(current.currency ?? moneyCurrency(current.totalDebit, 'CNY'), 'CNY'),
      status: applied ? 'approved' : 'pending',
      summary: applied ? '凭证已校验并过账生效。' : '凭证已提交审批。',
      storeId: typeof current.storeId === 'string' ? current.storeId : null,
      lines,
      ...(typeof current.payloadHash === 'string' ? { payloadHash: current.payloadHash } : {}),
    }
  }

  if (!canPermission('system:create') && !canPermission('approval:approve'))
    assertPermission('system:create')
  const actor = assertPermission('agent_suggestion:create')
  const current = gapA.voucher(id)
  if (!current)
    throw new Error('未找到凭证')
  if (current.status !== 'draft')
    throw new Error('只有草稿凭证可以提交，不能重复提交或越过审批状态')
  if (current.debit !== current.credit || !Number.isSafeInteger(current.debit) || !Number.isSafeInteger(current.credit))
    throw new Error('凭证借贷不平衡，不能提交审批')

  const debitAccount = current.debitAccount || '主营业务成本'
  const creditAccount = current.creditAccount || '平台结算清算'
  const db = database().db

  const approval = submitSuggestion(db, {
    title: current.summary,
    summary: '借贷合计已按这张凭证校验，批准后只回写该凭证。',
    amount: minorToDecimal(current.debit),
    currency: current.currency,
    storeId: null,
    targetType: GAP_A_VOUCHER_TARGET,
    targetId: current.id,
    lines: [
      { account: debitAccount, debit: current.debit, credit: 0 },
      { account: creditAccount, debit: 0, credit: current.credit },
    ],
  }, actor)

  try {
    gapA.submitVoucher(id)
  }
  catch (error) {
    const index = db.approvals.findIndex(item => item.id === approval.id)
    if (index >= 0)
      db.approvals.splice(index, 1)
    db.audit = db.audit.filter(item => item.refId !== approval.id)
    database().persist()
    throw error
  }
  database().persist()

  return approval
}

/** 对账异常打标签（P3 真实接口：`POST /api/v1/finance/issues/{id}/tag`）。 */
export async function tagFinanceIssue(id: string, tag: string, note?: string) {
  if (isRealModule('gl')) {
    const current = await getDetailOrNull<{ version?: unknown }>(`/api/v1/finance/issues/${encodeURIComponent(id)}`)
    const body: Record<string, unknown> = { tag }

    if (note && note.trim().length > 0) {
      body.comment = note.trim()
      body.reason = note.trim()
    }
    if (current && typeof current.version === 'number')
      body.expectedVersion = current.version

    const result = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/issues/${encodeURIComponent(id)}/tag`,
      { body },
    )

    return {
      id: String(result.id ?? id),
      status: String(result.status ?? 'tagged'),
      tags: Array.isArray(result.tags) ? result.tags.map(entry => String(entry)) : [tag],
      resolutionNote: typeof result.resolutionNote === 'string' ? result.resolutionNote : (note ?? null),
    }
  }

  assertPermission('integration:write')

  const issue = database().db.issues.find(item => item.id === id)
  if (!issue)
    throw new FlowError('异常不存在', { code: 'NOT_FOUND', status: 404 })

  issue.status = 'tagged'
  if (note && note.trim().length > 0)
    issue.summary = note.trim()
  database().persist()

  return {
    id: issue.id,
    status: issue.status,
    tags: [tag],
    resolutionNote: note ?? null,
  }
}

/** 修改草稿/被驳回凭证（P3 真实接口：`PATCH /api/v1/finance/vouchers/{id}`）。 */
export async function updateDraftVoucher(
  id: string,
  input: {
    summary?: string
    period?: string
    lines?: Array<{ accountKey: string; debitMinor?: number; creditMinor?: number; summary?: string }>
    expectedVersion?: number
  },
): Promise<VoucherDetail> {
  if (isRealModule('gl')) {
    const current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/finance/vouchers/${encodeURIComponent(id)}`)
    const currency = asCurrencyCode(current.currency, 'CNY')
    const expectedVersion = input.expectedVersion ?? (typeof current.version === 'number' ? current.version : undefined)
    const body: Record<string, unknown> = {}

    if (input.period !== undefined)
      body.period = input.period
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion
    if (input.summary !== undefined && input.summary.trim().length > 0)
      body.reason = input.summary.trim()

    if (input.lines && input.lines.length > 0) {
      body.lines = input.lines.map(line => ({
        accountKey: line.accountKey,
        debit: { amountMinor: Math.trunc(line.debitMinor ?? 0), currency },
        credit: { amountMinor: Math.trunc(line.creditMinor ?? 0), currency },
        ...(line.summary ?? input.summary ? { summary: line.summary ?? input.summary } : {}),
      }))
    }
    else if (input.period === undefined && input.summary !== undefined) {
      const existingLines = mapVoucherLines(current.lines)
      if (existingLines.length > 0) {
        body.lines = existingLines.map(line => ({
          accountKey: line.accountKey ?? line.accountCode ?? line.account,
          ...(line.accountCode ? { accountCode: line.accountCode } : {}),
          ...(line.accountName ? { accountName: line.accountName } : {}),
          debit: { amountMinor: line.debit, currency },
          credit: { amountMinor: line.credit, currency },
          summary: input.summary || line.summary,
          ...(line.sourceRef ? { sourceRef: line.sourceRef } : {}),
        }))
      }
    }

    const updated = await httpRequest<Record<string, unknown>>(
      'PATCH',
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}`,
      { body },
    )

    return mapVoucherDetailRecord(updated)
  }

  assertPermission('journal_entry:write')

  const voucher = database().db.vouchers.find(item => item.id === id)
  if (!voucher)
    throw new FlowError('凭证不存在', { code: 'NOT_FOUND', status: 404 })

  if (input.period !== undefined)
    voucher.period = input.period
  if (input.summary !== undefined)
    voucher.summary = input.summary
  if (input.lines && input.lines.length > 0) {
    voucher.debit = input.lines.reduce((sum, line) => sum + Math.trunc(line.debitMinor ?? 0), 0)
    voucher.credit = input.lines.reduce((sum, line) => sum + Math.trunc(line.creditMinor ?? 0), 0)
  }

  database().persist()

  const detail = voucherDetail(database().db, id)
  if (!detail)
    throw new FlowError('凭证不存在', { code: 'NOT_FOUND', status: 404 })

  return detail
}

/** 导出已过账凭证（P3 真实接口：`POST /api/v1/finance/vouchers/{id}/exports`）。 */
export async function exportPostedVoucher(id: string, target?: string): Promise<ExportRow> {
  if (isRealModule('gl')) {
    const result = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/vouchers/${encodeURIComponent(id)}/exports`,
      {
        body: {
          targetId: target?.trim() || 'kingdee_xlsx',
        },
      },
    )

    const pkg = isRecord(result.exportPackage) ? result.exportPackage : result

    return mapExportRow(pkg)
  }

  const actor = assertPermission('journal_entry:export')
  const artifact = createExportArtifact(database().db, `apr-${id}`, id, actor.at)

  if (target?.trim())
    artifact.target = target.trim()

  database().persist()

  return readMock(artifact)
}
