import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, database, delay, readMock } from '@/api/mock-client'
import { accountsPayablePermissionKey } from '@/config/permissions'
import { projectIssues, projectProfit, projectProfitSku, projectRecon, projectVouchers } from '@/mocks/project'
import { GAP_A_VOUCHER_TARGET, submitSuggestion } from '@/mocks/services/approvals'
import { FlowError } from '@/mocks/services/errors'
import {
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
import type { FxRate, Platform, VoucherEntity } from '@/types/entities'
import { formatMoney } from '@/utils/format'
import { type Minor, addMinor, minorToDecimal, toDisplay } from '@/utils/money'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const P3_UNAVAILABLE_MESSAGE = '总账与资金模块（P3）后端接口尚未接入'
const CURRENCY_CODES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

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

function assertGlMockOnly(): void {
  if (isRealModule('gl'))
    throw new FlowError(P3_UNAVAILABLE_MESSAGE, { code: 'NOT_IMPLEMENTED', status: 501 })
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

function mapProfitRow(raw: unknown): ProfitRow {
  const item = (isRecord(raw) ? raw : {}) as RawProfitItem
  const currency = asCurrencyCode(item.currency)
  const internalSku = String(item.internalSku ?? '')
  const storeId = String(item.storeId ?? '')

  return {
    sku: internalSku,
    name: String(item.name ?? internalSku),
    storeId,
    storeName: String(item.storeName ?? storeId),
    currency,
    revenue: toDisplay(moneyMinor(item.revenue), currency),
    platformFee: toDisplay(moneyMinor(item.fees), currency),
    ads: toDisplay(moneyMinor(item.ads), currency),
    firstMile: toDisplay(moneyMinor(item.freight), currency),
    cost: toDisplay(moneyMinor(item.cogs), currency),
    profit: toDisplay(moneyMinor(item.profit), currency),
  }
}

function mapProfitSkuRow(raw: unknown): ProfitSkuRow {
  const item = (isRecord(raw) ? raw : {}) as RawProfitItem
  const currency = asCurrencyCode(item.currency)
  const internalSku = String(item.internalSku ?? '')
  const storeId = String(item.storeId ?? '')

  return {
    sku: internalSku,
    name: String(item.name ?? internalSku),
    storeId,
    storeName: String(item.storeName ?? storeId),
    currency,
    revenue: moneyMinor(item.revenue),
    platformFee: moneyMinor(item.fees),
    ads: moneyMinor(item.ads),
    firstMile: moneyMinor(item.freight),
    cost: moneyMinor(item.cogs),
    profit: moneyMinor(item.profit),
  }
}

function aggregateStoreProfits(items: RawProfitItem[]): StoreProfit[] {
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
    const currency = asCurrencyCode(item.currency)

    const current = grouped.get(storeId) ?? {
      storeId,
      storeName: String(item.storeName ?? storeId),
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
    grouped.set(storeId, current)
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

function mapReconRun(raw: unknown): ReconRun {
  const item = isRecord(raw) ? raw : {}

  const matched = typeof item.matched === 'number'
    ? item.matched
    : (typeof item.groupsMatched === 'number' ? item.groupsMatched : 0)

  const unmatched = typeof item.unmatched === 'number'
    ? item.unmatched
    : Math.max(0, (typeof item.groupsTotal === 'number' ? item.groupsTotal : 0) - matched)

  const rateNumber = item.matchRate !== null && item.matchRate !== undefined ? Number(item.matchRate) : Number.NaN
  const matchRate = Number.isFinite(rateNumber) ? Math.round(rateNumber * 10000) / 100 : 0

  return {
    id: String(item.id ?? ''),
    storeName: String(item.storeName ?? item.storeId ?? ''),
    period: String(item.period ?? ''),
    matched,
    unmatched,
    matchRate,
    status: String(item.status ?? ''),
    finishedAt: formatDateTimeText(item.finishedAt ?? item.updatedAt ?? item.createdAt),
  }
}

function mapReconDetail(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const base = mapReconRun(item)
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

function mapIssueRow(raw: unknown): IssueRow & {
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
  const sourceFile = provenance.sourceFile ? String(provenance.sourceFile) : ''
  const rowNo = provenance.rowNo !== undefined && provenance.rowNo !== null ? String(provenance.rowNo) : ''
  const refNo = sourceFile ? (rowNo ? `${sourceFile}#${rowNo}` : sourceFile) : String(item.reconRunId ?? item.id ?? '')

  return {
    id: String(item.id ?? ''),
    code: String(item.kind ?? item.code ?? '') as IssueCode,
    severity,
    storeId,
    storeName: String(item.storeName ?? (storeId || '—')),
    refNo,
    amount: moneyMinor(item.amount),
    currency: moneyCurrency(item.amount, 'USD'),
    status: String(item.status ?? 'open'),
    summary: String(item.summary ?? item.resolutionNote ?? ''),
    version: typeof item.version === 'number' ? item.version : 0,
    resolutionNote: typeof item.resolutionNote === 'string' ? item.resolutionNote : null,
    timeline: [],
  }
}

function mapSettlementHeader(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const currency = asCurrencyCode(item.currency)
  const total = moneyMinor(item.netPayout)
  const platform = asPlatform(item.platform)
  const source: 'sp_api' | 'file' | 'plugin' = platform === 'Amazon' ? 'sp_api' : 'file'

  return {
    id: String(item.id ?? ''),
    storeId: String(item.storeId ?? ''),
    storeName: String(item.storeName ?? item.storeId ?? ''),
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

function mapSettlementDetail(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const header = mapSettlementHeader(item)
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

function mapIssueVoucherDraft(raw: unknown): VoucherEntity {
  const item = isRecord(raw) ? raw : {}
  const amount = moneyMinor(item.amount)
  const statusRaw = String(item.status ?? 'draft')
  const validStatuses: VoucherStatus[] = ['draft', 'pending', 'approved', 'posted', 'rejected']
  const status: VoucherStatus = validStatuses.includes(statusRaw as VoucherStatus) ? (statusRaw as VoucherStatus) : 'draft'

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
    const rawItems = await fetchAllPages('/api/v1/finance/profit')
    const typedItems = rawItems.filter(isRecord) as RawProfitItem[]

    const periods = typedItems
      .map(item => (typeof item.period === 'string' ? item.period : ''))
      .filter(period => period.length > 0)
      .sort()

    const latestPeriod = periods.at(-1)
    const activeItems = latestPeriod ? typedItems.filter(item => item.period === latestPeriod) : typedItems

    return {
      rows: activeItems.map(mapProfitRow),
      stores: aggregateStoreProfits(activeItems),
    }
  }

  await delay()
  assertPermission('report:read')

  return projectProfit(database().db)
}

/** 单 SKU 利润详情（P1 真实接口：`GET /api/v1/finance/profit/sku/{internalSku}`）。 */
export async function fetchProfitSku(internalSku: string, storeId?: string): Promise<ProfitSkuDetail | null> {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<{
      internalSku?: unknown
      period?: unknown
      row?: unknown
      rows?: unknown[]
    }>(`/api/v1/finance/profit/sku/${encodeURIComponent(internalSku)}`, storeId ? { storeId } : undefined)

    if (!payload)
      return null

    const rawRows = Array.isArray(payload.rows) ? payload.rows : []
    const rows = rawRows.map(mapProfitSkuRow)
    const row = payload.row ? mapProfitSkuRow(payload.row) : rows[0]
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
    const items = await fetchAllPages('/api/v1/finance/recon-runs')

    return items.map(mapReconRun)
  }

  await delay()
  assertPermission('report:read')

  return projectRecon(database().db)
}

/** 触发对账运行（P1 真实接口：`POST /api/v1/finance/recon-runs`）。 */
export async function createReconRun(input: { storeId: string; period: string; asOf?: string }) {
  if (isRealModule('finance')) {
    const result = await httpRequest<unknown>('POST', '/api/v1/finance/recon-runs', { body: input })

    return mapReconDetail(result)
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
    const items = await fetchAllPages('/api/v1/finance/issues')

    return items.map(mapIssueRow)
  }

  await delay()
  assertPermission('report:read')

  return projectIssues(database().db)
}

/** 凭证列表（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchVouchers() {
  assertGlMockOnly()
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
    const items = await fetchAllPages('/api/v1/finance/settlements')

    return items.map(mapSettlementHeader)
  }

  await delay()
  assertPermission('report:read')

  return readMock(settlements(database().db))
}

/** 结算详情（P1 真实接口：`GET /api/v1/finance/settlements/{id}`）。 */
export async function fetchSettlement(id: string) {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<unknown>(`/api/v1/finance/settlements/${encodeURIComponent(id)}`)

    return payload ? mapSettlementDetail(payload) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(settlementDetail(database().db, id))
}

/** 对账运行详情（P1 真实接口：`GET /api/v1/finance/recon-runs/{id}`）。 */
export async function fetchReconDetail(id: string) {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<unknown>(`/api/v1/finance/recon-runs/${encodeURIComponent(id)}`)

    return payload ? mapReconDetail(payload) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(reconDetail(database().db, id))
}

/** 异常详情（P1 真实接口：`GET /api/v1/finance/issues/{id}`）。 */
export async function fetchIssueDetail(id: string) {
  if (isRealModule('finance')) {
    const payload = await getDetailOrNull<unknown>(`/api/v1/finance/issues/${encodeURIComponent(id)}`)

    return payload ? mapIssueRow(payload) : null
  }

  await delay()
  assertPermission('report:read')

  return readMock(issueDetail(database().db, id))
}

/** 凭证详情（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchVoucherDetail(id: string) {
  assertGlMockOnly()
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

/** 应收列表（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchAr() {
  assertGlMockOnly()
  await delay()
  assertPermission('report:read')

  return readMock(arRows(database().db))
}

/** 应付列表（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchAp() {
  assertGlMockOnly()
  await delay()
  assertPermission(accountsPayablePermissionKey)

  return readMock(apRows(database().db))
}

/** 应收账龄（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchArAging() {
  assertGlMockOnly()
  await delay()
  assertPermission('report:read')

  return readMock(arAging(database().db))
}

/** 应付账龄（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchApAging() {
  assertGlMockOnly()
  await delay()
  assertPermission(accountsPayablePermissionKey)

  return readMock(apAging(database().db))
}

/** 核销候选列表（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchClearing() {
  assertGlMockOnly()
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

/** 资金流水列表（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function fetchCash() {
  assertGlMockOnly()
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

/** 从利润生成凭证草稿（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function draftVoucherFromProfit() {
  assertGlMockOnly()

  const actor = assertPermission('journal_entry:create')
  const row = createVoucherFromProfit(database().db, actor)

  database().persist()

  return row
}

/** 提交核销审批（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function submitClearingApproval(ids: string[] = []) {
  assertGlMockOnly()

  const actor = assertPermission('approval:create')
  const selected = ids.length ? ids : database().db.finance2?.clearing.slice(0, 1).map(item => item.id) ?? []
  const row = submitClearing(database().db, selected, actor)

  database().persist()

  return row
}

/** 提交凭证审批（P3 未上线接口，挂 `isRealModule('gl')` 保持 mock）。 */
export async function submitVoucherApproval(id: string) {
  assertGlMockOnly()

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
        && entry.status === 'pending',
    )

    return isRecord(matched) ? String(matched.id ?? '') : ''
  }

  await delay()
  assertPermission('approval:read')

  const targetType = source === 'gap-a' ? GAP_A_VOUCHER_TARGET : 'voucher'

  return database().db.approvals.filter(item => item.targetType === targetType && item.targetId === voucherId && item.status === 'pending').at(-1)?.id ?? ''
}

/** 权限和草稿/平衡检查全部通过后，才把 gap-a 凭证改为待审批并挂到统一审批（P3 未上线接口，挂 `isRealModule('gl')`）。 */
export async function submitBoundGapAVoucher(id: string) {
  assertGlMockOnly()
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
