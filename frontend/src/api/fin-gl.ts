import { decidePendingEntityApproval } from '@/api/_p3-approval'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot, readMock } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import {
  type GlReconcileRow,
  type OpeningBatch,
  activateOpening,
  approveReopen,
  balanceOpening,
  createReopenRequest,
  createReversal,
  getOpening,
  listGlReconcile,
  listReopenRequests,
  listReversals,
  settlementSplit,
} from '@/mocks/services/fin-gl'
import { useSessionStore } from '@/stores/session'
import type { CurrencyCode } from '@/types/domain'
import type { Platform, VoucherEntity } from '@/types/entities'
import { minorToDecimal } from '@/utils/money'

export interface ReopenRequest {
  id: string
  period: string
  reason: string
  impact: string
  requestedBy: string
  requestedByName: string
  approvedBy?: string
  approvedByName?: string
  status: 'pending' | 'rejected' | 'approved'
  cooldownUntil: string
  approvalId?: string
  version?: number
  reversalVoucherId?: string
}

export type ReversalCandidateRow = VoucherEntity & {
  canReverse: boolean
  reversalStatus: string
}

export interface SettlementSplitLine {
  id: string
  bucket: string
  mapping: string
  amountFc: string
  amountCny: number
  status: string
}

export interface SettlementSplitDetail {
  id: string
  storeId: string
  platform: Platform
  externalId: string
  periodStart: string
  periodEnd: string
  total: number
  currency: CurrencyCode
  status: string
  source: 'sp_api' | 'file' | 'plugin'
  reserveDelta?: number
  fxRate: string
  payoutAmountFc: string
  payoutAmountCny: number
  differenceCny: number
  splitLines: SettlementSplitLine[]
}

const MAX_PAGE_SIZE = 200
const MAX_PAGES = 50
const CURRENCY_CODES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

interface BackendPageResponse<T> {
  items?: T[]
  data?: T[]
  page?: number
  pageSize?: number
  total?: number
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function safeText(value: unknown, fallback = ''): string {
  if (typeof value === 'string')
    return value.trim()

  if (typeof value === 'number' && Number.isFinite(value))
    return String(value)

  return fallback
}

function moneyMinor(raw: unknown): number {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (isRecord(raw) && typeof raw.amountMinor === 'number' && Number.isFinite(raw.amountMinor))
    return Math.trunc(raw.amountMinor)

  return 0
}

function asCurrencyCode(raw: unknown, fallback: CurrencyCode = 'USD'): CurrencyCode {
  const upper = safeText(raw).toUpperCase()
  if (CURRENCY_CODES.includes(upper as CurrencyCode))
    return upper as CurrencyCode

  return fallback
}

function asPlatform(raw: unknown): Platform {
  const text = safeText(raw).toLowerCase()
  if (text === 'shopify')
    return 'Shopify'

  if (text === 'tiktok' || text === 'tiktok shop' || text === 'tiktok_shop')
    return 'TikTok Shop'

  return 'Amazon'
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
}

function isNotFoundError(error: unknown): boolean {
  return error instanceof FlowError && error.status === 404
}

async function fetchAllPages<T = Record<string, unknown>>(
  path: string,
  query: Record<string, string | number | boolean | undefined | null> = {},
): Promise<T[]> {
  const items: T[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const response = await httpRequest<BackendPageResponse<T> | T[]>('GET', path, {
      query: {
        ...query,
        page,
        pageSize: MAX_PAGE_SIZE,
      },
    })

    if (Array.isArray(response)) {
      items.push(...response)
      break
    }

    const batch = Array.isArray(response.items)
      ? response.items
      : Array.isArray(response.data)
        ? response.data
        : []

    items.push(...batch)

    const total = typeof response.total === 'number' ? response.total : items.length
    if (batch.length === 0 || items.length >= total || batch.length < MAX_PAGE_SIZE)
      break
  }

  return items
}

async function loadWarehouseNameMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()
  if (!canAttemptAuxRead('warehouse:read'))
    return map

  try {
    const rows = await fetchAllPages<Record<string, unknown>>('/api/v1/inventory/warehouses')
    for (const row of rows) {
      const id = safeText(row.id)
      const name = safeText(row.name)
      if (id && name)
        map.set(id, name)
    }
  }
  catch {
    // 无仓库读取权限时回退为仓库 ID 展示
  }

  return map
}

async function loadUserNameMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()
  if (!canAttemptAuxRead('user:read') && !canAttemptAuxRead('iam:read'))
    return map

  try {
    const rows = await fetchAllPages<Record<string, unknown>>('/api/v1/iam/users')
    for (const row of rows) {
      const id = safeText(row.id ?? row.userId)
      const name = safeText(row.displayName ?? row.name ?? row.username)
      if (id && name)
        map.set(id, name)
    }
  }
  catch {
    // 无用户读取权限时回退为用户 ID 展示
  }

  return map
}

function emptyOpeningBatch(): OpeningBatch {
  return {
    id: 'opening-empty',
    status: 'collecting',
    trialDebit: 0,
    trialCredit: 0,
    inventoryLedger: 0,
    inventoryAccount: 0,
    stockRows: [],
    invoiceRows: [],
  }
}

function mapOpeningStatus(rawStatus: unknown): OpeningBatch['status'] {
  const normalized = safeText(rawStatus).toLowerCase()
  if (normalized === 'balanced' || normalized === 'trial_balanced')
    return 'trial_balanced'

  if (normalized === 'pending' || normalized === 'pending_approval')
    return 'pending_approval'

  if (normalized === 'activated' || normalized === 'live')
    return 'live'

  return 'collecting'
}

function resolveInventoryAccountMinor(rawBatch: Record<string, unknown>, inventoryLedger: number, status: OpeningBatch['status']): number {
  const balances = Array.isArray(rawBatch.balances) ? rawBatch.balances.filter(isRecord) : []
  let foundInventory = false
  let netMinor = 0

  for (const line of balances) {
    const key = safeText(line.accountKey)
    const code = safeText(line.accountCode)
    if (key === 'inventory' || code === '1405') {
      foundInventory = true
      netMinor += moneyMinor(line.debitMinor ?? line.debit) - moneyMinor(line.creditMinor ?? line.credit)
    }
  }

  if (foundInventory)
    return netMinor

  if (status === 'trial_balanced' || status === 'pending_approval' || status === 'live')
    return inventoryLedger

  return 0
}

function mapOpeningBatch(raw: unknown, warehouseNames: Map<string, string>): OpeningBatch {
  if (!isRecord(raw))
    return emptyOpeningBatch()

  const status = mapOpeningStatus(raw.status)
  const inventoryLedger = moneyMinor(raw.stockTotal ?? raw.inventoryLedger)
  const inventoryAccount = resolveInventoryAccountMinor(raw, inventoryLedger, status)
  const rawStockLines = Array.isArray(raw.stockLines) ? raw.stockLines.filter(isRecord) : []
  const rawInvoiceLines = Array.isArray(raw.invoiceLines) ? raw.invoiceLines.filter(isRecord) : []

  return {
    id: safeText(raw.id ?? raw.openingId, 'opening-empty'),
    status,
    trialDebit: moneyMinor(raw.trialDebit),
    trialCredit: moneyMinor(raw.trialCredit),
    inventoryLedger,
    inventoryAccount,
    stockRows: rawStockLines.map(line => {
      const warehouseId = safeText(line.warehouseId)

      return {
        sku: safeText(line.internalSku ?? line.sku),
        warehouse: warehouseNames.get(warehouseId) ?? (warehouseId || safeText(line.warehouse)),
        qty: typeof line.qty === 'number' && Number.isFinite(line.qty) ? line.qty : 0,
        amount: moneyMinor(line.amount),
      }
    }),
    invoiceRows: rawInvoiceLines.map(line => ({
      side: safeText(line.side).toLowerCase() === 'ap' ? 'ap' : 'ar',
      partner: safeText(line.partnerRef ?? line.partner),
      docNo: safeText(line.docNo),
      amount: moneyMinor(line.amountCny ?? line.amountFc ?? line.amount),
    })),
    preparedBy: safeText(raw.createdBy ?? raw.preparedBy) || undefined,
    activatedBy: safeText(raw.activatedBy) || undefined,
    approvedBy: safeText(raw.approvedBy) || undefined,
  }
}

async function fetchLatestOpeningRaw(): Promise<Record<string, unknown> | null> {
  const payload = await httpRequest<Record<string, unknown>>('GET', '/api/v1/accounting/opening')
  if (isRecord(payload.latest))
    return payload.latest

  const items = Array.isArray(payload.items) ? payload.items.filter(isRecord) : []

  return items.length > 0 ? items[0] : null
}

function mapReopenStatus(rawStatus: unknown): ReopenRequest['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'approved')
    return 'approved'

  if (status === 'rejected')
    return 'rejected'

  return 'pending'
}

function computeCooldownUntil(createdAt: unknown): string {
  const text = safeText(createdAt)
  if (!text)
    return ''

  const parsed = Date.parse(text)
  if (Number.isNaN(parsed))
    return ''

  return new Date(parsed + 86400000).toISOString()
}

function mapReopenRequest(raw: Record<string, unknown>, userNames: Map<string, string>): ReopenRequest {
  const requestedBy = safeText(raw.requestedBy)
  const approvedBy = safeText(raw.approvedBy) || undefined
  const requestedByName = safeText(raw.requestedByName) || userNames.get(requestedBy) || requestedBy

  const approvedByName = approvedBy
    ? (safeText(raw.approvedByName) || userNames.get(approvedBy) || approvedBy)
    : undefined

  return {
    id: safeText(raw.id),
    period: safeText(raw.period),
    reason: safeText(raw.reason),
    impact: safeText(raw.impact ?? raw.impactText),
    requestedBy,
    requestedByName,
    approvedBy,
    approvedByName,
    status: mapReopenStatus(raw.status),
    cooldownUntil: safeText(raw.cooldownUntil) || computeCooldownUntil(raw.createdAt),
    approvalId: safeText(raw.approvalId) || undefined,
    version: typeof raw.version === 'number' && Number.isFinite(raw.version) ? raw.version : undefined,
    reversalVoucherId: safeText(raw.reversalVoucherId) || undefined,
  }
}

function mapVoucherStatus(rawStatus: unknown): VoucherEntity['status'] {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'pending' || status === 'approved' || status === 'posted' || status === 'rejected')
    return status

  return 'draft'
}

function mapVoucherEntity(raw: Record<string, unknown>): VoucherEntity {
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const firstSummary = rawLines.map(line => safeText(line.summary ?? line.memo)).find(text => text.length > 0)
  const fallbackSummary = [safeText(raw.sourceType), safeText(raw.sourceId)].filter(Boolean).join(' ')

  return {
    id: safeText(raw.id),
    no: safeText(raw.no ?? raw.voucherNo) || safeText(raw.id),
    period: safeText(raw.period),
    status: mapVoucherStatus(raw.status),
    debit: moneyMinor(raw.totalDebit ?? raw.debit),
    credit: moneyMinor(raw.totalCredit ?? raw.credit),
    currency: 'CNY',
    summary: safeText(raw.summary) || firstSummary || fallbackSummary || '凭证',
    submitter: safeText(raw.createdBy ?? raw.submitter),
    reversesVoucherId: safeText(raw.reversesVoucherId) || undefined,
    reversedByVoucherId: safeText(raw.reversedByVoucherId) || undefined,
    replacesVoucherId: safeText(raw.replacesVoucherId) || undefined,
    adjustsVoucherId: safeText(raw.adjustsVoucherId) || undefined,
  }
}

function actor() {
  const session = useSessionStore()

  return { userId: session.userId, name: session.displayName, role: session.role, at: new Date().toISOString() }
}

export async function fetchGlReconcile(): Promise<GlReconcileRow[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages<Record<string, unknown>>('/api/v1/accounting/inventory-reconciliation')
    const currentPeriod = new Date().toISOString().slice(0, 7)

    return items.map((item): GlReconcileRow => {
      const accountKey = safeText(item.accountKey)
      const accountCode = safeText(item.accountCode)
      const accountName = safeText(item.accountName, accountKey || accountCode || '库存科目')
      const glMinor = moneyMinor(item.glBalance)
      const isTransit = accountKey === 'inventory_in_transit' || accountCode === '1402'
      const warehouses = Array.isArray(item.warehouses) ? item.warehouses.filter(isRecord) : []

      const warehouseNames = warehouses
        .map(entry => safeText(entry.warehouseName ?? entry.warehouseId))
        .filter(Boolean)

      return {
        id: safeText(item.id, `${accountKey}-${accountCode}`),
        period: safeText(item.period, currentPeriod),
        warehouse: warehouseNames.length > 0 ? warehouseNames.join('、') : accountName,
        sku: accountCode ? `${accountCode} · ${accountName}` : accountName,
        ledgerBalance: moneyMinor(item.ledgerBalance),
        inventoryAccount: isTransit ? 0 : glMinor,
        inventoryTransit: isTransit ? glMinor : 0,
        difference: moneyMinor(item.difference),
        status: item.status === 'matched' || item.balanced === true ? 'matched' : 'difference',
      }
    })
  }

  await delay()
  assertPermission('stock_ledger:report')

  return readMock(listGlReconcile())
}

export async function fetchOpening(): Promise<OpeningBatch> {
  if (isRealModule('gl')) {
    const [latest, warehouseNames] = await Promise.all([
      fetchLatestOpeningRaw(),
      loadWarehouseNameMap(),
    ])

    return latest ? mapOpeningBatch(latest, warehouseNames) : emptyOpeningBatch()
  }

  await delay()
  assertPermission('journal_entry:create')

  return readMock(getOpening())
}

export async function importOpeningFile(file: File, meta?: Record<string, unknown>): Promise<OpeningBatch> {
  if (isRealModule('gl')) {
    const formData = new FormData()

    formData.append('file', file)
    if (meta !== undefined)
      formData.append('meta', JSON.stringify(meta))

    const [response, warehouseNames] = await Promise.all([
      httpRequest<Record<string, unknown>>('POST', '/api/v1/accounting/opening/imports', { formData }),
      loadWarehouseNameMap(),
    ])

    const openingPayload = isRecord(response.opening)
      ? response.opening
      : isRecord(response.after)
        ? response.after
        : null

    if (openingPayload)
      return mapOpeningBatch(openingPayload, warehouseNames)

    const latest = await fetchLatestOpeningRaw()

    return latest ? mapOpeningBatch(latest, warehouseNames) : emptyOpeningBatch()
  }

  await delay()
  assertPermission('journal_entry:create')

  return readMock(getOpening())
}

export async function balanceOpeningTrial(): Promise<OpeningBatch> {
  if (isRealModule('gl')) {
    const [latest, warehouseNames] = await Promise.all([
      fetchLatestOpeningRaw(),
      loadWarehouseNameMap(),
    ])

    if (!latest)
      throw new FlowError('当前没有可试算的期初批次', { code: 'NOT_FOUND', status: 404 })

    const openingId = safeText(latest.openingId ?? latest.id)
    const body: Record<string, unknown> = { openingId }
    if (typeof latest.version === 'number' && Number.isFinite(latest.version))
      body.expectedVersion = latest.version

    const response = await httpRequest<Record<string, unknown>>('POST', '/api/v1/accounting/opening/trial', { body })
    if (isRecord(response.after))
      return mapOpeningBatch(response.after, warehouseNames)

    const refreshed = await fetchLatestOpeningRaw()

    return refreshed ? mapOpeningBatch(refreshed, warehouseNames) : emptyOpeningBatch()
  }

  const current = actor()
  const row = balanceOpening(database().db, current)

  database().persist()

  return readMock(row)
}

export async function activateOpeningBatch(): Promise<OpeningBatch> {
  if (isRealModule('gl')) {
    const [latest, warehouseNames] = await Promise.all([
      fetchLatestOpeningRaw(),
      loadWarehouseNameMap(),
    ])

    if (!latest)
      throw new FlowError('当前没有可启用的期初批次', { code: 'NOT_FOUND', status: 404 })

    const openingId = safeText(latest.openingId ?? latest.id)
    const body: Record<string, unknown> = { openingId }
    if (typeof latest.version === 'number' && Number.isFinite(latest.version))
      body.expectedVersion = latest.version

    const response = await httpRequest<Record<string, unknown>>('POST', '/api/v1/accounting/opening/activate', { body })
    if (isRecord(response.after))
      return mapOpeningBatch(response.after, warehouseNames)

    const refreshed = await fetchLatestOpeningRaw()

    return refreshed ? mapOpeningBatch(refreshed, warehouseNames) : emptyOpeningBatch()
  }

  const current = actor()
  const row = activateOpening(database().db, current)

  database().persist()

  return readMock(row)
}

export async function fetchReopenRequests(): Promise<ReopenRequest[]> {
  if (isRealModule('gl')) {
    const [items, userNames] = await Promise.all([
      fetchAllPages<Record<string, unknown>>('/api/v1/accounting/period-reopen-requests'),
      loadUserNameMap(),
    ])

    return items.map(item => mapReopenRequest(item, userNames))
  }

  await delay()
  assertPermission('period_closing_voucher:cancel')

  return readMock(listReopenRequests())
}

export async function requestPeriodReopen(period: string, reason: string, impact: string): Promise<ReopenRequest> {
  if (isRealModule('gl')) {
    const cleanedReason = reason.trim()
    const cleanedImpact = impact.trim()
    if (!cleanedReason || !cleanedImpact)
      throw new FlowError('反结账必须填写原因和影响范围', { code: 'VALIDATION_FAILED', status: 422 })

    const [response, userNames] = await Promise.all([
      httpRequest<Record<string, unknown>>(
        'POST',
        `/api/v1/accounting/periods/${encodeURIComponent(period)}/reopen-requests`,
        {
          body: {
            period,
            reason: cleanedReason,
            impact: cleanedImpact,
          },
        },
      ),
      loadUserNameMap(),
    ])

    const reopenRaw = isRecord(response.reopenRequest) ? response.reopenRequest : response
    const mapped = mapReopenRequest(reopenRaw, userNames)
    const approvalId = safeText(response.approvalId)
    if (approvalId && !mapped.approvalId)
      mapped.approvalId = approvalId

    return mapped
  }

  const current = actor()
  const row = createReopenRequest(database().db, current, period, reason, impact)

  database().persist()

  return readMock(row)
}

export async function approvePeriodReopen(requestId: string): Promise<ReopenRequest> {
  if (isRealModule('gl')) {
    const requests = await fetchAllPages<Record<string, unknown>>('/api/v1/accounting/period-reopen-requests')
    const targetRaw = requests.find(item => safeText(item.id) === requestId)
    if (!targetRaw)
      throw new FlowError('反结账申请不存在', { code: 'NOT_FOUND', status: 404 })

    const targetPeriod = safeText(targetRaw.period)
    const approvalIdHint = safeText(targetRaw.approvalId) || undefined

    await decidePendingEntityApproval({
      targetId: requestId,
      targetTypes: ['AccountingPeriod', 'accountingperiod', 'PeriodReopenRequest', 'period_reopen_request'],
      approvalIdHint,
      fallbackMatcher: approvalItem => {
        const resolution = isRecord(approvalItem.resolution) ? approvalItem.resolution : null
        const effect = resolution && isRecord(resolution.effect) ? resolution.effect : null
        const payload = effect && isRecord(effect.payload) ? effect.payload : null
        if (!effect || !payload)
          return false

        if (safeText(effect.action) !== 'AccountingPeriod.reopen_requests')
          return false

        const payloadReopenId = safeText(payload.reopenRequestId)
        if (payloadReopenId)
          return payloadReopenId === requestId

        return Boolean(targetPeriod) && safeText(payload.period) === targetPeriod
      },
      decision: 'approve',
      entityLabel: '反结账申请',
    })

    const [refreshed, userNames] = await Promise.all([
      fetchAllPages<Record<string, unknown>>('/api/v1/accounting/period-reopen-requests'),
      loadUserNameMap(),
    ])

    const updatedRaw = refreshed.find(item => safeText(item.id) === requestId)
    if (updatedRaw)
      return mapReopenRequest(updatedRaw, userNames)

    return {
      ...mapReopenRequest(targetRaw, userNames),
      status: 'approved',
    }
  }

  const current = actor()
  const row = approveReopen(database().db, current, requestId)

  database().persist()

  return readMock(row)
}

export async function fetchReversalCandidates(): Promise<ReversalCandidateRow[]> {
  if (isRealModule('gl')) {
    const items = await fetchAllPages<Record<string, unknown>>('/api/v1/accounting/reversals/candidates')

    return items.map((item): ReversalCandidateRow => {
      const entity = mapVoucherEntity(item)
      const canReverse = entity.status === 'posted' && !entity.reversedByVoucherId

      return {
        ...entity,
        canReverse,
        reversalStatus: entity.reversedByVoucherId
          ? '已生成红字'
          : entity.status === 'posted'
            ? '可冲销'
            : '红字草稿',
      }
    })
  }

  await delay()
  assertPermission('journal_entry:write')

  return readMock(listReversals(database().db))
}

export async function draftVoucherReversal(voucherId: string): Promise<VoucherEntity> {
  if (isRealModule('gl')) {
    const original = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/finance/vouchers/${encodeURIComponent(voucherId)}`,
    )

    const body: Record<string, unknown> = { reason: '红字冲销' }
    if (typeof original.version === 'number' && Number.isFinite(original.version))
      body.expectedVersion = original.version

    const reversal = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/vouchers/${encodeURIComponent(voucherId)}/reverse`,
      { body },
    )

    return mapVoucherEntity(reversal)
  }

  const current = actor()
  const row = createReversal(database().db, current, voucherId)

  database().persist()

  return readMock(row)
}

async function fetchSettlementHeaderSafe(id: string): Promise<Record<string, unknown> | null> {
  if (!canAttemptAuxRead('report:read'))
    return null

  try {
    return await httpRequest<Record<string, unknown>>('GET', `/api/v1/finance/settlements/${encodeURIComponent(id)}`)
  }
  catch {
    return null
  }
}

export async function fetchSettlementSplit(id: string): Promise<SettlementSplitDetail | null> {
  if (isRealModule('gl')) {
    try {
      const firstPage = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/finance/settlements/${encodeURIComponent(id)}/split`,
        { query: { page: 1, pageSize: MAX_PAGE_SIZE } },
      )

      const collectedItems: Record<string, unknown>[] = Array.isArray(firstPage.items)
        ? firstPage.items.filter(isRecord)
        : []

      const total = typeof firstPage.total === 'number' ? firstPage.total : collectedItems.length
      for (let page = 2; page <= MAX_PAGES && collectedItems.length < total; page += 1) {
        const nextPage = await httpRequest<Record<string, unknown>>(
          'GET',
          `/api/v1/finance/settlements/${encodeURIComponent(id)}/split`,
          { query: { page, pageSize: MAX_PAGE_SIZE } },
        )

        const batch = Array.isArray(nextPage.items) ? nextPage.items.filter(isRecord) : []
        if (batch.length === 0)
          break

        collectedItems.push(...batch)
        if (batch.length < MAX_PAGE_SIZE)
          break
      }

      const header = await fetchSettlementHeaderSafe(id)
      const currency = asCurrencyCode(firstPage.currency ?? header?.currency, 'USD')
      const platform = asPlatform(header?.platform)

      const source: 'sp_api' | 'file' | 'plugin' = header && safeText(header.source) === 'plugin'
        ? 'plugin'
        : platform === 'Amazon'
          ? 'sp_api'
          : 'file'

      const payoutMinor = moneyMinor(firstPage.payoutAmount ?? header?.netPayout)
      const rateDate = safeText(firstPage.rateDate)
      const periodStart = safeText(header?.periodStart).slice(0, 10) || rateDate
      const periodEnd = safeText(header?.periodEnd).slice(0, 10) || rateDate

      return {
        id: safeText(firstPage.settlementId ?? header?.id, id),
        storeId: safeText(firstPage.storeId ?? header?.storeId),
        platform,
        externalId: safeText(firstPage.externalId ?? header?.externalId, id),
        periodStart,
        periodEnd,
        total: payoutMinor,
        currency,
        status: safeText(firstPage.status ?? header?.status, 'imported'),
        source,
        fxRate: safeText(firstPage.fxRate, '—'),
        payoutAmountFc: minorToDecimal(payoutMinor),
        payoutAmountCny: moneyMinor(firstPage.payoutAmountCny),
        differenceCny: moneyMinor(firstPage.differenceCny),
        splitLines: collectedItems.map(line => {
          const lineFcMinor = moneyMinor(line.amountFc)
          const accountKey = safeText(line.accountKey)

          return {
            id: safeText(line.id),
            bucket: safeText(line.bucket),
            mapping: accountKey || '待人工确认',
            amountFc: minorToDecimal(lineFcMinor),
            amountCny: moneyMinor(line.amountCny),
            status: safeText(line.status) === 'confirmed' ? 'confirmed' : 'suspended',
          }
        }),
      }
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()
  assertPermission('payment_reconciliation:read')

  return readMock(settlementSplit(database().db, id))
}

export async function draftSettlementSplitVoucher(id: string, period?: string): Promise<Record<string, unknown>> {
  if (isRealModule('gl')) {
    const body: Record<string, unknown> = {}
    if (period && period.trim().length > 0)
      body.comment = `结算期间 ${period.trim()}`

    return httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/finance/settlements/${encodeURIComponent(id)}/split/draft-voucher`,
      { body },
    )
  }

  await delay()
  assertPermission('journal_entry:create')

  const split = settlementSplit(database().db, id)
  if (!split)
    throw new FlowError('结算单不存在', { code: 'NOT_FOUND', status: 404 })

  return readMock({
    id,
    settlementId: id,
    status: 'vouchered',
    voucherState: 'draft',
    period: period ?? split.periodEnd.slice(0, 7),
    applied: true,
  })
}
