import { UuidLookupMap, normalizeUuidKey, resolveLabelOrFallback } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import {
  projectPurchaseOrder,
  projectPurchaseOrders,
  projectPurchaseReturns,
  projectReceipts,
  projectStatements,
  projectSupplier,
  projectSuppliers,
  projectSupplyLookups,
} from '@/mocks/project-supply'
import { FlowError } from '@/mocks/services/errors'
import type { PurchaseDraft, PurchaseReturnDraft, SupplierDraft } from '@/mocks/services/procurement'
import type {
  CurrencyCode,
  LookupOption,
  PurchaseLineView,
  PurchaseOrderDetailView,
  PurchaseOrderRow,
  PurchaseReturnRow,
  ReceiptRow,
  StatementRow,
  SupplierDetailView,
  SupplierOrderView,
  SupplierRow,
  SupplyLookups,
} from '@/types/domain'
import type {
  PurchaseOrder,
  PurchaseReturn,
  Supplier,
  SupplierStatement,
} from '@/types/entities'
import { type Minor, minorFromDecimal, toDisplay } from '@/utils/money'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

// 当供应商为外币且系统汇率表无配置时的静态折合 CNY 兜底汇率
const FALLBACK_TO_CNY_RATE: Record<Exclude<CurrencyCode, 'CNY'>, string> = {
  USD: '7.14',
  EUR: '7.71',
  GBP: '9.07',
  JPY: '0.048',
}

export type RealSupplierInput = SupplierDraft & {
  taxId?: string | null
  bankAccount?: string | null
  aliases?: string[]
  expectedVersion?: number
}

export type RealPurchaseDraft = PurchaseDraft & {
  currency?: CurrencyCode
  rate?: string
  warehouseId?: string | null
}

export type RealPurchaseReturnDraft = PurchaseReturnDraft & {
  warehouseId?: string
}

export type RealSupplyLookups = SupplyLookups & {
  contracts?: LookupOption[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isNotFoundError(error: unknown): boolean {
  return error instanceof FlowError && error.status === 404
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
}

function normalizeCurrency(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function safeText(raw: unknown, fallback = ''): string {
  if (typeof raw === 'string')
    return raw.trim()

  if (typeof raw === 'number' && Number.isFinite(raw))
    return String(raw)

  return fallback
}

function safeNumber(raw: unknown, fallback = 0): number {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return raw

  if (typeof raw === 'string' && raw.trim().length > 0) {
    const parsed = Number(raw.trim())
    if (Number.isFinite(parsed))
      return parsed
  }

  return fallback
}

function moneyMinor(raw: unknown): Minor {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (isRecord(raw) && typeof raw.amountMinor === 'number' && Number.isFinite(raw.amountMinor))
    return Math.trunc(raw.amountMinor)

  return 0
}

function moneyDisplay(raw: unknown, fallbackCurrency: CurrencyCode): { amount: number; currency: CurrencyCode } {
  if (!isRecord(raw))
    return { amount: 0, currency: fallbackCurrency }

  const currency = normalizeCurrency(raw.currency, fallbackCurrency)

  return {
    amount: toDisplay(moneyMinor(raw), currency),
    currency,
  }
}

function formatDateOnly(raw: unknown): string {
  return typeof raw === 'string' ? raw.slice(0, 10) : ''
}

function toIsoUtc(raw: string): string {
  const text = raw.trim()
  if (/^\d{4}-\d{2}-\d{2}$/.test(text))
    return `${text}T00:00:00Z`

  if (text.includes('T')) {
    if (/Z|[+-]\d{2}:?\d{2}$/i.test(text))
      return text

    return `${text}Z`
  }

  throw new FlowError('交期格式应为 YYYY-MM-DD 或 ISO-8601 日期时间')
}

function isMaskedValue(value: string): boolean {
  return /^\*+/.test(value.trim())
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
    const payload = await httpRequest<unknown>('GET', path, {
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

function mapSupplierStatus(rawStatus: unknown): string {
  const status = safeText(rawStatus, 'active')
  if (status === 'blocked')
    return 'paused'

  return status
}

function mapPoStatus(rawStatus: unknown): string {
  const status = safeText(rawStatus, 'draft')
  if (status === 'pending')
    return 'submitted'

  if (status === 'partially_received')
    return 'partial'

  return status
}

function mapReceiptStatus(rawStatus: unknown): string {
  const status = safeText(rawStatus, 'confirmed')
  if (status === 'confirmed')
    return 'posted'

  return status
}

function formatPoNo(id: string, rawNo?: unknown): string {
  const explicit = safeText(rawNo)
  if (explicit)
    return explicit

  return id ? `PO-${id.slice(0, 8)}` : ''
}

function formatDocNo(prefix: string, id: string, rawNo?: unknown): string {
  const explicit = safeText(rawNo)
  if (explicit)
    return explicit

  return id ? `${prefix}-${id.slice(0, 8)}` : ''
}

async function loadLookupMaps(): Promise<{
  suppliers: UuidLookupMap<string>
  warehouses: UuidLookupMap<string>
}> {
  const suppliers = new UuidLookupMap<string>()
  const warehouses = new UuidLookupMap<string>()

  if (canAttemptAuxRead('purchase_order:read')) {
    try {
      const items = await fetchAllPages('/api/v1/procurement/lookups')
      for (const raw of items) {
        if (!isRecord(raw))
          continue

        const kind = safeText(raw.kind)
        const id = safeText(raw.value ?? raw.id)
        const label = safeText(raw.label, id)
        if (!id)
          continue

        if (kind === 'supplier')
          suppliers.set(id, label)
        else if (kind === 'warehouse')
          warehouses.set(id, label)
      }
    }
    catch {
      // 辅助名称映射降级，不阻断主数据读取
    }
  }

  return { suppliers, warehouses }
}

function buildSupplierContactSummary(raw: Record<string, unknown>): string {
  const aliases = Array.isArray(raw.aliases)
    ? raw.aliases.map(item => safeText(item)).filter(item => item.length > 0)
    : []

  const taxId = safeText(raw.taxId)
  const bankAccount = safeText(raw.bankAccount)

  return [aliases[0] ?? '', taxId, bankAccount].filter(item => item.length > 0).join(' · ') || '已建档合作方'
}

function buildSupplierRemark(raw: Record<string, unknown>): string {
  const parts: string[] = []

  const aliases = Array.isArray(raw.aliases)
    ? raw.aliases.map(item => safeText(item)).filter(item => item.length > 0)
    : []

  if (aliases.length > 0)
    parts.push(`别名: ${aliases.join('、')}`)

  const taxId = safeText(raw.taxId)
  if (taxId)
    parts.push(`税号: ${taxId}`)

  const bankAccount = safeText(raw.bankAccount)
  if (bankAccount)
    parts.push(`账户: ${bankAccount}`)

  return parts.join(' | ')
}

function mapSupplierEntity(raw: Record<string, unknown>): Supplier {
  return {
    id: safeText(raw.id),
    name: safeText(raw.name),
    country: safeText(raw.country, 'CN'),
    currency: normalizeCurrency(raw.currency),
    status: mapSupplierStatus(raw.status),
    remark: buildSupplierRemark(raw),
  }
}

function mapPoRow(
  raw: Record<string, unknown>,
  supplierNames: UuidLookupMap<string>,
): PurchaseOrderRow {
  const id = safeText(raw.id)
  const supplierId = safeText(raw.supplierId)
  const currency = normalizeCurrency(raw.currency)
  const total = moneyDisplay(raw.total, currency)
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const firstExpected = rawLines.length > 0 ? formatDateOnly(rawLines[0].expectedAt) : ''

  return {
    id,
    no: formatPoNo(id, raw.no),
    supplierId,
    supplierName: resolveLabelOrFallback(supplierNames, normalizeUuidKey(supplierId), raw.supplierName, '合作供应商'),
    status: mapPoStatus(raw.status),
    currency: total.currency,
    expectedAt: firstExpected || formatDateOnly(raw.updatedAt),
    amount: total.amount,
    createdAt: formatDateOnly(raw.createdAt ?? raw.updatedAt),
  }
}

function mapPoEntity(raw: Record<string, unknown>, fallback?: { supplierId?: string; expectedAt?: string; currency?: CurrencyCode }): PurchaseOrder {
  const id = safeText(raw.id)
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const firstExpected = rawLines.length > 0 ? formatDateOnly(rawLines[0].expectedAt) : ''

  return {
    id,
    no: formatPoNo(id, raw.no),
    supplierId: safeText(raw.supplierId, fallback?.supplierId ?? ''),
    status: mapPoStatus(raw.status),
    currency: normalizeCurrency(raw.currency, fallback?.currency ?? 'CNY'),
    expectedAt: firstExpected || fallback?.expectedAt || formatDateOnly(raw.updatedAt),
    createdBy: safeText(raw.createdBy),
    createdAt: formatDateOnly(raw.createdAt ?? raw.updatedAt),
  }
}

// 真实接口: GET /api/v1/procurement/lookups
export async function fetchSupplyLookups(): Promise<RealSupplyLookups> {
  if (isRealModule('proc')) {
    const rawItems = await fetchAllPages('/api/v1/procurement/lookups')
    const skus: LookupOption[] = []
    const suppliers: LookupOption[] = []
    const warehouses: LookupOption[] = []

    for (const raw of rawItems) {
      if (!isRecord(raw))
        continue

      const kind = safeText(raw.kind)
      const id = safeText(raw.value ?? raw.id)
      const label = safeText(raw.label, id)
      if (!id)
        continue

      const option: LookupOption = { id, label: kind === 'sku' && label !== id ? `${id} ${label}` : label }
      if (kind === 'sku')
        skus.push(option)
      else if (kind === 'supplier')
        suppliers.push(option)
      else if (kind === 'warehouse')
        warehouses.push(option)
    }

    const carriers: LookupOption[] = []
    if (canAttemptAuxRead('shipment:read')) {
      try {
        const carrierRows = await fetchAllPages('/api/v1/logistics/carriers')
        for (const raw of carrierRows) {
          if (!isRecord(raw))
            continue

          const id = safeText(raw.id)
          if (id)
            carriers.push({ id, label: safeText(raw.name, id) })
        }
      }
      catch {
        // 无物流权限时降级为空数组
      }
    }

    const purchaseOrders: LookupOption[] = []
    try {
      const orderRows = await fetchAllPages('/api/v1/procurement/orders')
      for (const raw of orderRows) {
        if (!isRecord(raw))
          continue

        const id = safeText(raw.id)
        if (id)
          purchaseOrders.push({ id, label: formatPoNo(id, raw.no) })
      }
    }
    catch {
      // 查询失败时降级为空数组
    }

    const contracts: LookupOption[] = []
    if (canAttemptAuxRead('contract:read')) {
      try {
        const contractRows = await fetchAllPages('/api/v1/procurement/contracts')
        for (const raw of contractRows) {
          if (!isRecord(raw))
            continue

          const id = safeText(raw.id)
          if (id)
            contracts.push({ id, label: safeText(raw.title, id) })
        }
      }
      catch {
        // 无合同权限时降级为空数组
      }
    }

    return {
      skus,
      suppliers,
      warehouses,
      carriers,
      purchaseOrders,
      contracts,
    }
  }

  await delay()
  assertPermission('purchase_order:read')

  return projectSupplyLookups(database().db)
}

// 真实接口: GET /api/v1/procurement/suppliers
export async function fetchSuppliers(): Promise<SupplierRow[]> {
  if (isRealModule('proc')) {
    const rawItems = await fetchAllPages('/api/v1/procurement/suppliers')
    const openPoCountBySupplier = new Map<string, number>()

    if (canAttemptAuxRead('purchase_order:read')) {
      try {
        const orders = await fetchAllPages('/api/v1/procurement/orders')
        for (const rawOrder of orders) {
          if (!isRecord(rawOrder))
            continue

          const status = safeText(rawOrder.status)
          const supplierId = safeText(rawOrder.supplierId)
          if (supplierId && status !== 'received' && status !== 'cancelled')
            openPoCountBySupplier.set(supplierId, (openPoCountBySupplier.get(supplierId) ?? 0) + 1)
        }
      }
      catch {
        // 无采购单读权限时仅回退 0
      }
    }

    return rawItems.filter(isRecord).map(raw => {
      const id = safeText(raw.id)

      return {
        id,
        name: safeText(raw.name, id),
        country: safeText(raw.country, 'CN'),
        currency: normalizeCurrency(raw.currency),
        status: mapSupplierStatus(raw.status),
        contact: buildSupplierContactSummary(raw),
        openPo: openPoCountBySupplier.get(id) ?? 0,
      }
    })
  }

  await delay()
  assertPermission('supplier:read')

  return projectSuppliers(database().db)
}

// 真实接口: GET /api/v1/procurement/suppliers/{id}
export async function fetchSupplier(id: string): Promise<SupplierDetailView | null> {
  if (isRealModule('proc')) {
    const detail = await getDetailOrNull(`/api/v1/procurement/suppliers/${encodeURIComponent(id)}`)
    if (!detail)
      return null

    const currency = normalizeCurrency(detail.currency)
    const orders: SupplierOrderView[] = []

    if (canAttemptAuxRead('purchase_order:read')) {
      try {
        const rawOrders = await fetchAllPages('/api/v1/procurement/orders', { q: id })
        for (const rawOrder of rawOrders) {
          if (!isRecord(rawOrder) || safeText(rawOrder.supplierId) !== id)
            continue

          const orderId = safeText(rawOrder.id)
          const total = moneyDisplay(rawOrder.total, currency)
          const rawLines = Array.isArray(rawOrder.lines) ? rawOrder.lines.filter(isRecord) : []

          orders.push({
            id: orderId,
            no: formatPoNo(orderId, rawOrder.no),
            status: mapPoStatus(rawOrder.status),
            expectedAt: (rawLines.length > 0 ? formatDateOnly(rawLines[0].expectedAt) : '') || formatDateOnly(rawOrder.updatedAt),
            amount: total.amount,
            currency: total.currency,
          })
        }
      }
      catch {
        // 无采购单读权限时降级为空订单列表
      }
    }

    return {
      id: safeText(detail.id, id),
      name: safeText(detail.name),
      country: safeText(detail.country, 'CN'),
      currency,
      status: mapSupplierStatus(detail.status),
      remark: buildSupplierRemark(detail),
      contacts: [],
      orders,
      apBalance: 0,
      apCurrency: currency,
      timeline: [],
    }
  }

  await delay()
  assertPermission('supplier:read')

  return projectSupplier(database().db, id)
}

// 真实接口: POST /api/v1/procurement/suppliers
export async function createSupplier(input: RealSupplierInput): Promise<Supplier> {
  if (isRealModule('proc')) {
    const name = input.name.trim()
    if (!name)
      throw new FlowError('请填写供应商名称')

    const aliases = Array.isArray(input.aliases)
      ? input.aliases.map(item => item.trim()).filter(item => item.length > 0)
      : []

    const body: Record<string, unknown> = {
      name,
      currency: normalizeCurrency(input.currency),
    }

    const taxId = typeof input.taxId === 'string' ? input.taxId.trim() : ''
    if (taxId)
      body.taxId = taxId

    const bankAccount = typeof input.bankAccount === 'string' ? input.bankAccount.trim() : ''
    if (bankAccount)
      body.bankAccount = bankAccount

    if (aliases.length > 0)
      body.aliases = aliases

    const payload = await httpRequest<unknown>('POST', '/api/v1/procurement/suppliers', { body })
    const result = isRecord(payload) ? payload : {}

    return mapSupplierEntity({
      ...result,
      name: result.name ?? name,
      currency: result.currency ?? body.currency,
    })
  }

  await delay()

  return database().saveSupplier(input, assertPermission('supplier:create'))
}

// 真实接口: PATCH /api/v1/procurement/suppliers/{id}
export async function updateSupplier(id: string, input: RealSupplierInput): Promise<Supplier> {
  if (isRealModule('proc')) {
    let expectedVersion = typeof input.expectedVersion === 'number' ? input.expectedVersion : undefined
    if (expectedVersion === undefined) {
      const current = await httpRequest<unknown>('GET', `/api/v1/procurement/suppliers/${encodeURIComponent(id)}`)

      expectedVersion = isRecord(current) ? safeNumber(current.version, 0) : 0
    }

    const body: Record<string, unknown> = { expectedVersion }
    const name = input.name.trim()
    if (name)
      body.name = name

    if (input.currency)
      body.currency = normalizeCurrency(input.currency)

    const taxId = typeof input.taxId === 'string' ? input.taxId.trim() : ''
    if (taxId && !isMaskedValue(taxId))
      body.taxId = taxId

    const bankAccount = typeof input.bankAccount === 'string' ? input.bankAccount.trim() : ''
    if (bankAccount && !isMaskedValue(bankAccount))
      body.bankAccount = bankAccount

    if (Array.isArray(input.aliases)) {
      const cleaned = input.aliases.map(item => item.trim()).filter(item => item.length > 0)
      if (cleaned.length > 0)
        body.aliases = cleaned
    }

    const payload = await httpRequest<unknown>(
      'PATCH',
      `/api/v1/procurement/suppliers/${encodeURIComponent(id)}`,
      { body },
    )

    const result = isRecord(payload) ? payload : {}

    return mapSupplierEntity({
      ...result,
      id: result.id ?? id,
      name: result.name ?? name,
      currency: result.currency ?? input.currency,
    })
  }

  await delay()

  return database().saveSupplier({ ...input, id }, assertPermission('supplier:write'))
}

// 真实接口: POST /api/v1/procurement/suppliers/status
export async function changeSupplierStatus(ids: string[], status: 'active' | 'paused'): Promise<void> {
  if (isRealModule('proc')) {
    if (ids.length === 0)
      return

    const versions = await Promise.all(
      ids.map(async id => {
        const detail = await httpRequest<unknown>('GET', `/api/v1/procurement/suppliers/${encodeURIComponent(id)}`)

        return {
          id,
          expectedVersion: isRecord(detail) ? safeNumber(detail.version, 0) : 0,
        }
      }),
    )

    await httpRequest<unknown>('POST', '/api/v1/procurement/suppliers/status', {
      body: {
        ids,
        status: status === 'paused' ? 'blocked' : 'active',
        versions,
      },
    })

    return
  }

  await delay()
  database().setSupplierStatus(ids, status, assertPermission('supplier:write'))
}

// 真实接口: GET /api/v1/procurement/orders
export async function fetchPurchaseOrders(): Promise<PurchaseOrderRow[]> {
  if (isRealModule('proc')) {
    const [rawItems, lookupMaps] = await Promise.all([
      fetchAllPages('/api/v1/procurement/orders'),
      loadLookupMaps(),
    ])

    return rawItems.filter(isRecord).map(raw => mapPoRow(raw, lookupMaps.suppliers))
  }

  await delay()
  assertPermission('purchase_order:read')

  return projectPurchaseOrders(database().db)
}

// 真实接口: GET /api/v1/procurement/orders/{id}
export async function fetchPurchaseOrder(id: string): Promise<PurchaseOrderDetailView | null> {
  if (isRealModule('proc')) {
    const [detail, lookupMaps] = await Promise.all([
      getDetailOrNull(`/api/v1/procurement/orders/${encodeURIComponent(id)}`),
      loadLookupMaps(),
    ])

    if (!detail)
      return null

    const baseRow = mapPoRow(detail, lookupMaps.suppliers)
    const rawLines = Array.isArray(detail.lines) ? detail.lines.filter(isRecord) : []

    const receiptRows: PurchaseOrderDetailView['receipts'] = []
    const receivedBySku = new Map<string, number>()

    if (canAttemptAuxRead('purchase_receipt:read')) {
      try {
        const allReceipts = await fetchAllPages('/api/v1/procurement/receipts', { q: id })
        for (const rawReceipt of allReceipts) {
          if (!isRecord(rawReceipt) || safeText(rawReceipt.poId) !== id)
            continue

          const receiptId = safeText(rawReceipt.id)
          const warehouseId = safeText(rawReceipt.warehouseId)
          const rLines = Array.isArray(rawReceipt.lines) ? rawReceipt.lines.filter(isRecord) : []
          let totalQty = 0

          for (const rLine of rLines) {
            const sku = safeText(rLine.internalSku)
            const qty = safeNumber(rLine.qty, 0)

            totalQty += qty
            if (sku)
              receivedBySku.set(sku, (receivedBySku.get(sku) ?? 0) + qty)
          }

          receiptRows.push({
            id: receiptId,
            no: formatDocNo('PRC', receiptId, rawReceipt.no),
            warehouseName: resolveLabelOrFallback(lookupMaps.warehouses, warehouseId, rawReceipt.warehouseName, '默认仓库'),
            receivedAt: formatDateOnly(rawReceipt.occurredAt ?? rawReceipt.createdAt),
            qty: totalQty,
            status: mapReceiptStatus(rawReceipt.status),
          })
        }
      }
      catch {
        // 无收货单读权限时仅回退空收货列表
      }
    }

    const lines: PurchaseLineView[] = rawLines.map((line, index) => {
      const sku = safeText(line.internalSku)
      const qty = safeNumber(line.qty, 0)
      const receivedFromReceipts = Math.min(qty, receivedBySku.get(sku) ?? 0)
      if (receivedFromReceipts > 0)
        receivedBySku.set(sku, Math.max(0, (receivedBySku.get(sku) ?? 0) - receivedFromReceipts))

      const lineMoney = moneyDisplay(line.lineAmount, baseRow.currency)
      const unitPriceStr = safeText(line.unitPrice)
      let unitCost = safeNumber(unitPriceStr, 0)
      if (unitCost === 0 && unitPriceStr) {
        try {
          unitCost = toDisplay(minorFromDecimal(unitPriceStr), lineMoney.currency)
        }
        catch {
          unitCost = 0
        }
      }

      return {
        id: safeText(line.id, `${id}-line-${index + 1}`),
        internalSku: sku,
        qty,
        receivedQty: line.receivedQty !== undefined ? safeNumber(line.receivedQty, 0) : receivedFromReceipts,
        unitCost,
        currency: lineMoney.currency,
        amount: lineMoney.amount,
      }
    })

    const related = receiptRows.map(item => ({
      id: item.id,
      type: '收货',
      label: item.no,
      to: '/procurement/receipts',
    }))

    return {
      ...baseRow,
      lines,
      receipts: receiptRows,
      timeline: [],
      related,
    }
  }

  await delay()
  assertPermission('purchase_order:read')

  return projectPurchaseOrder(database().db, id)
}

async function resolvePurchaseRate(currency: Exclude<CurrencyCode, 'CNY'>, explicitRate?: string): Promise<string> {
  const cleanedExplicit = explicitRate?.trim()
  if (cleanedExplicit)
    return cleanedExplicit

  if (canAttemptAuxRead('report:read')) {
    try {
      const fxRows = await fetchAllPages('/api/v1/finance/fx-rates')
      for (const raw of fxRows) {
        if (!isRecord(raw))
          continue

        const fromCcy = safeText(raw.fromCcy).toUpperCase()
        const toCcy = safeText(raw.toCcy).toUpperCase()
        const rateText = safeText(raw.rate)
        if (fromCcy === currency && toCcy === 'CNY' && rateText && safeNumber(rateText, 0) > 0)
          return rateText
      }
    }
    catch {
      // 无汇率表权限时回退默认折算汇率
    }
  }

  return FALLBACK_TO_CNY_RATE[currency]
}

// 真实接口: POST /api/v1/procurement/orders
export async function createPurchaseOrder(input: RealPurchaseDraft): Promise<PurchaseOrder> {
  if (isRealModule('proc')) {
    if (!input.lines || input.lines.length === 0)
      throw new FlowError('请至少添加一行货品')

    let currency = input.currency ? normalizeCurrency(input.currency) : undefined
    if (!currency) {
      const supplier = await getDetailOrNull(`/api/v1/procurement/suppliers/${encodeURIComponent(input.supplierId)}`)

      currency = normalizeCurrency(supplier?.currency, 'CNY')
    }

    const expectedAtIso = toIsoUtc(input.expectedAt)

    const body: Record<string, unknown> = {
      supplierId: input.supplierId.trim(),
      currency,
      lines: input.lines.map(line => ({
        internalSku: line.internalSku.trim(),
        qty: Math.trunc(line.qty),
        unitPrice: String(line.unitCost).trim(),
        expectedAt: expectedAtIso,
      })),
    }

    if (currency !== 'CNY')
      body.rate = await resolvePurchaseRate(currency, input.rate)

    if (typeof input.warehouseId === 'string' && input.warehouseId.trim().length > 0)
      body.warehouseId = input.warehouseId.trim()

    const createdPayload = await httpRequest<unknown>('POST', '/api/v1/procurement/orders', { body })
    const created = isRecord(createdPayload) ? createdPayload : {}
    const createdId = safeText(created.id)
    const createdVersion = safeNumber(created.version, 1)

    if (input.submit && createdId) {
      const submittedPayload = await httpRequest<unknown>(
        'POST',
        `/api/v1/procurement/orders/${encodeURIComponent(createdId)}/submit`,
        {
          body: { expectedVersion: createdVersion },
        },
      )

      const submitted = isRecord(submittedPayload) ? submittedPayload : {}

      return mapPoEntity(
        { ...created, status: submitted.status ?? created.status },
        { supplierId: input.supplierId, expectedAt: formatDateOnly(input.expectedAt), currency },
      )
    }

    return mapPoEntity(created, {
      supplierId: input.supplierId,
      expectedAt: formatDateOnly(input.expectedAt),
      currency,
    })
  }

  await delay()

  return database().createPurchase(input, assertPermission('purchase_order:create'))
}

// 真实接口: POST /api/v1/procurement/orders/{id}/cancel
export async function cancelPurchaseOrder(id: string): Promise<PurchaseOrder> {
  if (isRealModule('proc')) {
    const current = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(id)}`)
    const expectedVersion = isRecord(current) ? safeNumber(current.version, 0) : 0

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/procurement/orders/${encodeURIComponent(id)}/cancel`,
      {
        body: { expectedVersion },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapPoEntity({ ...(isRecord(current) ? current : {}), ...result, id })
  }

  await delay()

  return database().cancelPurchase(id, assertPermission('purchase_order:write'))
}

// 真实接口: GET /api/v1/procurement/receipts
export async function fetchReceipts(): Promise<ReceiptRow[]> {
  if (isRealModule('proc')) {
    const [rawItems, lookupMaps] = await Promise.all([
      fetchAllPages('/api/v1/procurement/receipts'),
      loadLookupMaps(),
    ])

    const poOrderedQty = new Map<string, number>()
    if (canAttemptAuxRead('purchase_order:read')) {
      try {
        const orders = await fetchAllPages('/api/v1/procurement/orders')
        for (const rawOrder of orders) {
          if (!isRecord(rawOrder))
            continue

          const orderId = safeText(rawOrder.id)
          const lines = Array.isArray(rawOrder.lines) ? rawOrder.lines.filter(isRecord) : []
          const ordered = lines.reduce((sum, line) => sum + safeNumber(line.qty, 0), 0)
          if (orderId)
            poOrderedQty.set(orderId, ordered)
        }
      }
      catch {
        // 无采购单权限时回退本次收货数
      }
    }

    return rawItems.filter(isRecord).map(raw => {
      const id = safeText(raw.id)
      const poId = safeText(raw.poId)
      const warehouseId = safeText(raw.warehouseId)
      const lines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
      const qty = lines.reduce((sum, line) => sum + safeNumber(line.qty, 0), 0)
      const orderedQty = poOrderedQty.get(poId) ?? qty

      return {
        id,
        no: formatDocNo('PRC', id, raw.no),
        purchaseOrderId: poId,
        purchaseOrderNo: formatPoNo(poId),
        warehouseName: resolveLabelOrFallback(lookupMaps.warehouses, warehouseId, raw.warehouseName, '默认仓库'),
        receivedAt: formatDateOnly(raw.occurredAt ?? raw.createdAt),
        status: mapReceiptStatus(raw.status),
        qty,
        orderedQty,
        variance: qty - orderedQty,
      }
    })
  }

  await delay()
  assertPermission('purchase_receipt:read')

  return projectReceipts(database().db)
}

// 真实接口: GET /api/v1/procurement/returns
export async function fetchPurchaseReturns(): Promise<PurchaseReturnRow[]> {
  if (isRealModule('proc')) {
    const [rawItems, lookupMaps] = await Promise.all([
      fetchAllPages('/api/v1/procurement/returns'),
      loadLookupMaps(),
    ])

    return rawItems.filter(isRecord).map(raw => {
      const id = safeText(raw.id)
      const poId = safeText(raw.poId)
      const supplierId = safeText(raw.supplierId)
      const warehouseId = safeText(raw.warehouseId)
      const warehouseLabel = resolveLabelOrFallback(lookupMaps.warehouses, warehouseId, raw.warehouseName, '默认仓库')
      const currency = normalizeCurrency(raw.currency)
      const total = moneyDisplay(raw.totalAmount, currency)
      const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []

      return {
        id,
        no: formatDocNo('PR', id, raw.no),
        supplierId,
        supplierName: resolveLabelOrFallback(lookupMaps.suppliers, supplierId, raw.supplierName, '合作供应商'),
        purchaseOrderId: poId,
        purchaseOrderNo: formatPoNo(poId),
        status: safeText(raw.status, 'draft'),
        currency: total.currency,
        amount: total.amount,
        lines: rawLines.map(line => ({
          internalSku: safeText(line.internalSku),
          warehouseName: warehouseLabel,
          batchNo: '—',
          qty: safeNumber(line.qty, 0),
        })),
        payableReduction: total.amount,
      }
    })
  }

  await delay()
  assertPermission('purchase_order:read')

  return projectPurchaseReturns(database().db)
}

function mapPurchaseReturnEntity(raw: Record<string, unknown>, fallback?: Partial<PurchaseReturn>): PurchaseReturn {
  const id = safeText(raw.id, fallback?.id ?? '')
  const currency = normalizeCurrency(raw.currency, fallback?.currency ?? 'CNY')
  const totalMinor = moneyMinor(raw.totalAmount)

  return {
    id,
    no: formatDocNo('PR', id, raw.no),
    supplierId: safeText(raw.supplierId, fallback?.supplierId ?? ''),
    purchaseOrderId: safeText(raw.poId, fallback?.purchaseOrderId ?? ''),
    status: safeText(raw.status, fallback?.status ?? 'draft'),
    currency,
    amount: totalMinor || (fallback?.amount ?? 0),
    payableReduction: totalMinor || (fallback?.payableReduction ?? 0),
  }
}

// 真实接口: POST /api/v1/procurement/returns
export async function createPurchaseReturn(input: RealPurchaseReturnDraft): Promise<PurchaseReturn> {
  if (isRealModule('proc')) {
    const poDetail = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(input.purchaseOrderId)}`)
    const po = isRecord(poDetail) ? poDetail : {}
    const poVersion = safeNumber(po.version, 1)
    const poLines = Array.isArray(po.lines) ? po.lines.filter(isRecord) : []

    let warehouseId = input.warehouseId?.trim() || input.lines?.find(line => line.warehouseId)?.warehouseId?.trim() || ''
    const receivedBySku = new Map<string, number>()

    if (canAttemptAuxRead('purchase_receipt:read')) {
      try {
        const receipts = await fetchAllPages('/api/v1/procurement/receipts', { q: input.purchaseOrderId })
        for (const rawReceipt of receipts) {
          if (!isRecord(rawReceipt) || safeText(rawReceipt.poId) !== input.purchaseOrderId)
            continue

          if (safeText(rawReceipt.status) !== 'confirmed')
            continue

          if (!warehouseId)
            warehouseId = safeText(rawReceipt.warehouseId)

          if (safeText(rawReceipt.warehouseId) === warehouseId) {
            const rLines = Array.isArray(rawReceipt.lines) ? rawReceipt.lines.filter(isRecord) : []
            for (const rLine of rLines) {
              const sku = safeText(rLine.internalSku)
              if (sku)
                receivedBySku.set(sku, (receivedBySku.get(sku) ?? 0) + safeNumber(rLine.qty, 0))
            }
          }
        }
      }
      catch {
        // 无收货单读权限时回退 lookups 仓库与采购行
      }
    }

    if (!warehouseId) {
      const lookups = await loadLookupMaps()

      warehouseId = lookups.warehouses.keys().next().value ?? ''
    }

    if (!warehouseId)
      throw new FlowError('找不到可用于退货的收货仓库')

    let lines = (input.lines ?? []).map(line => ({
      internalSku: line.internalSku.trim(),
      qty: Math.trunc(line.qty),
    }))

    if (lines.length === 0) {
      const firstReceiptSku = [...receivedBySku.entries()].find(([, qty]) => qty > 0)
      if (firstReceiptSku) {
        const [sku, recQty] = firstReceiptSku
        const matchedPoLine = poLines.find(line => safeText(line.internalSku) === sku)
        const unitPrice = safeNumber(matchedPoLine?.unitPrice, 0)
        const requestedAmount = safeNumber(input.amount, 0)
        let targetQty = Math.min(5, recQty)
        if (unitPrice > 0 && requestedAmount > 0)
          targetQty = Math.max(1, Math.min(recQty, Math.round(requestedAmount / unitPrice)))

        lines = [{ internalSku: sku, qty: targetQty }]
      }
      else if (poLines.length > 0) {
        const sku = safeText(poLines[0].internalSku)

        lines = [{ internalSku: sku, qty: 1 }]
      }
    }

    if (lines.length === 0)
      throw new FlowError('退货明细不能为空')

    const payload = await httpRequest<unknown>('POST', '/api/v1/procurement/returns', {
      body: {
        poId: input.purchaseOrderId,
        warehouseId,
        purchaseOrderExpectedVersion: poVersion,
        lines,
      },
    })

    const result = isRecord(payload) ? payload : {}

    return mapPurchaseReturnEntity(result, {
      supplierId: input.supplierId,
      purchaseOrderId: input.purchaseOrderId,
      currency: normalizeCurrency(po.currency),
    })
  }

  await delay()

  return database().createPurchaseReturn(input, assertPermission('purchase_order:create'))
}

// 真实接口: POST /api/v1/procurement/returns/{id}/confirm
export async function confirmPurchaseReturn(id: string): Promise<PurchaseReturn> {
  if (isRealModule('proc')) {
    const returns = await fetchAllPages('/api/v1/procurement/returns', { q: id })
    const matched = returns.filter(isRecord).find(item => safeText(item.id) === id)
    if (!matched)
      throw new FlowError(`找不到采购退货: ${id}`, { code: 'NOT_FOUND', status: 404 })

    const expectedVersion = safeNumber(matched.version, 1)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/procurement/returns/${encodeURIComponent(id)}/confirm`,
      {
        body: { expectedVersion },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapPurchaseReturnEntity({ ...matched, ...result, id })
  }

  await delay()

  return database().confirmPurchaseReturn(id, assertPermission('purchase_order:write'))
}

// 真实接口: GET /api/v1/procurement/statements
export async function fetchStatements(): Promise<StatementRow[]> {
  if (isRealModule('proc')) {
    const [rawItems, lookupMaps] = await Promise.all([
      fetchAllPages('/api/v1/procurement/statements'),
      loadLookupMaps(),
    ])

    return rawItems.filter(isRecord).map(raw => {
      const id = safeText(raw.id)
      const supplierId = safeText(raw.supplierId)
      const period = safeText(raw.period)
      const balance = moneyDisplay(raw.balance, 'CNY')

      return {
        id,
        no: formatDocNo('ST', id, raw.no),
        supplierId,
        supplierName: resolveLabelOrFallback(lookupMaps.suppliers, supplierId, raw.supplierName, '合作供应商'),
        period,
        status: safeText(raw.status, 'draft'),
        currency: balance.currency,
        amount: balance.amount,
        receivedAmount: balance.amount,
        paidAmount: 0,
        variance: 0,
      }
    })
  }

  await delay()
  assertPermission('supplier:read')

  return projectStatements(database().db)
}

function mapStatementEntity(raw: Record<string, unknown>, fallback?: Partial<SupplierStatement>): SupplierStatement {
  const id = safeText(raw.id, fallback?.id ?? '')
  const balance = isRecord(raw.balance) ? raw.balance : null
  const currency = normalizeCurrency(balance?.currency, fallback?.currency ?? 'CNY')
  const amount = balance ? moneyMinor(balance) : (fallback?.amount ?? 0)

  return {
    id,
    no: formatDocNo('ST', id, raw.no),
    supplierId: safeText(raw.supplierId, fallback?.supplierId ?? ''),
    period: safeText(raw.period, fallback?.period ?? ''),
    status: safeText(raw.status, fallback?.status ?? 'draft'),
    currency,
    amount,
  }
}

// 真实接口: POST /api/v1/procurement/statements
export async function generateStatement(supplierId: string, period: string): Promise<SupplierStatement> {
  if (isRealModule('proc')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/procurement/statements', {
      body: { supplierId, period },
    })

    const result = isRecord(payload) ? payload : {}

    return mapStatementEntity(result, { supplierId, period })
  }

  await delay()

  return database().generateStatement(supplierId, period, assertPermission('supplier:create'))
}

// 真实接口: POST /api/v1/procurement/statements/{id}/submit
export async function submitStatement(id: string): Promise<SupplierStatement> {
  if (isRealModule('proc')) {
    const statements = await fetchAllPages('/api/v1/procurement/statements', { q: id })
    const matched = statements.filter(isRecord).find(item => safeText(item.id) === id)
    if (!matched)
      throw new FlowError(`找不到供应商对账单: ${id}`, { code: 'NOT_FOUND', status: 404 })

    const expectedVersion = safeNumber(matched.version, 1)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/procurement/statements/${encodeURIComponent(id)}/submit`,
      {
        body: { expectedVersion },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapStatementEntity({ ...matched, ...result, id })
  }

  await delay()

  return database().submitStatement(id, assertPermission('supplier:write'))
}
