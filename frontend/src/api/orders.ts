import { resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { formatExceptionKindLabel } from '@/utils/friendly-labels'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { projectOrder, projectOrders } from '@/mocks/project'
import { projectChannels, projectExceptions, projectFulfillment, projectReturns } from '@/mocks/project-ops'
import { FlowError } from '@/mocks/services/errors'
import type {
  ChannelRow,
  CurrencyCode,
  ExceptionRow,
  FulfillmentRow,
  OrderDetail,
  OrderEvent,
  OrderLine,
  OrderSummary,
  RelatedDoc,
  ReturnRow,
} from '@/types/domain'
import { type Minor, addMinor, minorFromDecimal, mulQty, toDisplay } from '@/utils/money'

const MAX_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

const ORDER_STATUS_ZH: Record<string, string> = {
  paid: '待发货',
  pending: '待发货',
  shipped: '已发货',
  partial_refund: '部分退款',
  partially_refunded: '部分退款',
  refunded: '已退款',
  cancelled: '已取消',
}

interface BackendPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

interface BackendMoney {
  amountMinor: number | string
  currency?: string
}

interface BackendSalesOrderLine {
  id: string
  lineNo: number
  internalSku: string
  title: string
  qty: number
  unitPrice?: BackendMoney | number | string | null
  currency?: string | null
}

interface BackendSalesOrder {
  id: string
  storeId: string
  orderNo: string
  orderedAt: string
  status: string
  fulfillment: string
  warehouseId?: string | null
  trackingNo?: string | null
  shippedAt?: string | null
  refund?: BackendMoney | number | string | null
  customerId?: string | null
  opportunityId?: string | null
  shipmentId?: string | null
  buyerName?: string | null
  buyerEmail?: string | null
  version: number
  createdAt: string
  updatedAt: string
  lines?: BackendSalesOrderLine[]
}

interface BackendSalesReturnLine {
  id: string
  lineNo: number
  internalSku: string
  qty: number
}

interface BackendSalesReturn {
  id: string
  orderId: string
  storeId: string
  warehouseId?: string | null
  status: string
  disposition?: string | null
  disposedAt?: string | null
  version: number
  createdBy?: string | null
  createdAt: string
  updatedAt: string
  lines?: BackendSalesReturnLine[]
}

interface BackendOrderException {
  id: string
  orderId: string
  storeId: string
  warehouseId?: string | null
  kind: string
  status: string
  severity?: string | null
  tags?: string[]
  resolutionNote?: string | null
  version: number
  createdAt: string
  updatedAt: string
}

interface BackendSalesChannel {
  id: string
  storeId: string
  name: string
  platform: string
  marketplace: string
  currency: string
  legalEntity?: string | null
  version: number
  orderCount: number
  pendingCount: number
  shippedCount: number
}

interface BackendWarehouse {
  id: string
  name: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isNotFoundError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 404 || err.code === 'NOT_FOUND')
}

function isAuxAccessFallbackError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 403 || err.status === 404 || err.code === 'FORBIDDEN' || err.code === 'DATA_SCOPE_DENIED')
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
}

function normalizeCurrency(raw: unknown, fallback: CurrencyCode = 'USD'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function parseMinorNumber(raw: unknown): Minor {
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
      return 0
    }
  }

  return 0
}

function parseMoneyField(raw: unknown, fallbackCurrency: CurrencyCode): { amountMinor: Minor; currency: CurrencyCode } {
  if (isRecord(raw)) {
    const currency = raw.currency !== undefined ? normalizeCurrency(raw.currency, fallbackCurrency) : fallbackCurrency
    const rawMinor = raw.amountMinor

    if (typeof rawMinor === 'number' && Number.isFinite(rawMinor))
      return { amountMinor: Math.trunc(rawMinor), currency }

    if (typeof rawMinor === 'string')
      return { amountMinor: parseMinorNumber(rawMinor), currency }

    return { amountMinor: 0, currency }
  }

  if (typeof raw === 'number' && Number.isFinite(raw))
    return { amountMinor: Math.trunc(raw), currency: fallbackCurrency }

  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (trimmed.length === 0)
      return { amountMinor: 0, currency: fallbackCurrency }

    try {
      return { amountMinor: minorFromDecimal(trimmed), currency: fallbackCurrency }
    }
    catch {
      return { amountMinor: parseMinorNumber(trimmed), currency: fallbackCurrency }
    }
  }

  return { amountMinor: 0, currency: fallbackCurrency }
}

function normalizeOrderStatusCode(rawStatus: string): string {
  const code = rawStatus.trim().toLowerCase()
  if (code === 'pending')
    return 'paid'
  if (code === 'partially_refunded')
    return 'partial_refund'

  return code
}

function orderStatusLabel(statusCode: string): string {
  return ORDER_STATUS_ZH[statusCode] ?? statusCode
}

function normalizeReturnStatus(rawStatus: string, rawDisposition?: string | null): string {
  const status = rawStatus.trim().toLowerCase()
  if (status === 'registered' || status === 'received')
    return 'posted'

  if (status === 'disposed') {
    const disposition = (rawDisposition ?? '').trim().toLowerCase()
    if (disposition === 'restock')
      return 'restocked'
    if (disposition === 'scrap')
      return 'scrapped'

    return disposition || 'disposed'
  }

  return status
}

function utcLabel(value: string): string {
  if (!value)
    return ''

  return `${value.slice(0, 16).replace('T', ' ')} UTC`
}

async function fetchAllPages<T>(
  path: string,
  query: Record<string, string | number | boolean | undefined> = {},
): Promise<T[]> {
  const items: T[] = []
  let page = 1

  while (true) {
    const response = await httpRequest<BackendPageResponse<T>>('GET', path, {
      query: {
        ...query,
        page,
        pageSize: MAX_PAGE_SIZE,
      },
    })

    const batch = Array.isArray(response.items) ? response.items : []

    items.push(...batch)

    const total = typeof response.total === 'number' ? response.total : items.length
    if (batch.length === 0 || items.length >= total || batch.length < MAX_PAGE_SIZE)
      break

    page += 1
  }

  return items
}

async function loadChannelMap(): Promise<Map<string, BackendSalesChannel>> {
  const map = new Map<string, BackendSalesChannel>()

  try {
    const channels = await fetchAllPages<BackendSalesChannel>('/api/v1/sales/channels')
    for (const channel of channels) {
      map.set(channel.storeId, channel)
      map.set(channel.id, channel)
    }
  }
  catch (err: unknown) {
    if (!isAuxAccessFallbackError(err))
      throw err
  }

  return map
}

async function loadWarehouseMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()

  if (!canAttemptAuxRead('warehouse:read'))
    return map

  try {
    const warehouses = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
    for (const warehouse of warehouses)
      map.set(warehouse.id, warehouse.name)
  }
  catch (err: unknown) {
    if (!isAuxAccessFallbackError(err))
      throw err
  }

  return map
}

function resolveOrderCurrency(order: BackendSalesOrder, channel?: BackendSalesChannel): CurrencyCode {
  if (isRecord(order.refund) && order.refund.currency !== undefined)
    return normalizeCurrency(order.refund.currency)

  const lines = Array.isArray(order.lines) ? order.lines : []
  for (const line of lines) {
    if (isRecord(line.unitPrice) && line.unitPrice.currency !== undefined)
      return normalizeCurrency(line.unitPrice.currency)
    if (line.currency)
      return normalizeCurrency(line.currency)
  }

  if (channel?.currency)
    return normalizeCurrency(channel.currency)

  return 'USD'
}

function computeOrderTotals(order: BackendSalesOrder, currency: CurrencyCode): {
  grossMinor: Minor
  refundMinor: Minor
  netMinor: Minor
} {
  const lines = Array.isArray(order.lines) ? order.lines : []
  let grossMinor: Minor = 0

  for (const line of lines) {
    const qty = typeof line.qty === 'number' && Number.isFinite(line.qty) ? line.qty : 0
    const price = parseMoneyField(line.unitPrice, currency)

    grossMinor = addMinor(grossMinor, mulQty(price.amountMinor, qty))
  }

  const refundParsed = parseMoneyField(order.refund, currency)
  const refundMinor = refundParsed.amountMinor
  const netMinor = grossMinor - refundMinor

  return { grossMinor, refundMinor, netMinor }
}

function mapOrderSummary(
  order: BackendSalesOrder,
  channelMap: Map<string, BackendSalesChannel>,
): OrderSummary {
  const channel = channelMap.get(order.storeId)
  const currency = resolveOrderCurrency(order, channel)
  const { grossMinor, refundMinor, netMinor } = computeOrderTotals(order, currency)
  const statusCode = normalizeOrderStatusCode(order.status)

  return {
    id: order.id,
    orderNo: order.orderNo,
    storeId: order.storeId,
    storeName: channel?.name ?? order.storeId,
    platform: channel?.platform ?? '',
    marketplace: channel?.marketplace ?? '',
    orderedAt: utcLabel(order.orderedAt),
    status: orderStatusLabel(statusCode),
    statusCode,
    currency,
    itemTotal: toDisplay(grossMinor, currency),
    feeTotal: 0,
    refund: toDisplay(refundMinor, currency),
    net: toDisplay(netMinor, currency),
    fulfillment: order.fulfillment,
  }
}

async function loadOpportunityName(opportunityId?: string | null): Promise<string | undefined> {
  if (!opportunityId || !canAttemptAuxRead('lead:read'))
    return undefined

  try {
    const raw = await httpRequest<Record<string, unknown>>('GET', `/api/v1/crm/opportunities/${encodeURIComponent(opportunityId)}`)
    const name = typeof raw.name === 'string' ? raw.name.trim() : ''

    return name || undefined
  }
  catch {
    return undefined
  }
}

function mapOrderDetail(
  order: BackendSalesOrder,
  channelMap: Map<string, BackendSalesChannel>,
  warehouseMap: Map<string, string>,
  customerMap: ReadonlyMap<string, string>,
  opportunityName?: string,
): OrderDetail {
  const summary = mapOrderSummary(order, channelMap)
  const rawLines = Array.isArray(order.lines) ? order.lines : []

  const lines: OrderLine[] = rawLines.map(line => {
    const lineCurrency = line.currency ? normalizeCurrency(line.currency, summary.currency) : summary.currency
    const price = parseMoneyField(line.unitPrice, lineCurrency)

    return {
      sku: line.internalSku,
      title: line.title || line.internalSku,
      qty: line.qty,
      unitPrice: toDisplay(price.amountMinor, price.currency),
      currency: price.currency,
    }
  })

  const buyerParts = [order.buyerName, order.buyerEmail]
    .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)

  const buyerRef = buyerParts.length > 0 ? buyerParts.join(' · ') : '已脱敏'

  const warehouseName = order.warehouseId
    ? (warehouseMap.get(order.warehouseId) ?? order.warehouseId)
    : ''

  const timeline: OrderEvent[] = []
  if (order.createdAt)
    timeline.push({ time: utcLabel(order.createdAt), title: '订单创建', detail: order.orderNo })
  if (order.shippedAt)
    timeline.push({ time: utcLabel(order.shippedAt), title: '订单发货', detail: order.trackingNo || '已出库' })

  const customerName = order.customerId
    ? resolveLabelOrFallback(customerMap, order.customerId, undefined, '企业客户')
    : ''

  const resolvedOppName = order.opportunityId
    ? (opportunityName || `关联商机 (${order.opportunityId.slice(0, 6).toUpperCase()})`)
    : ''

  const related: RelatedDoc[] = []
  if (order.customerId)
    related.push({ id: order.customerId, type: '客户', label: customerName, to: `/crm/accounts/${order.customerId}` })
  if (order.opportunityId)
    related.push({ id: order.opportunityId, type: '商机', label: resolvedOppName, to: `/crm/opportunities/${order.opportunityId}` })
  if (order.shipmentId)
    related.push({ id: order.shipmentId, type: '物流运单', label: order.trackingNo || '头程运单', to: `/logistics/shipments/${order.shipmentId}` })

  return {
    ...summary,
    buyerRef,
    customer: order.customerId
      ? { id: order.customerId, name: customerName, to: `/crm/accounts/${order.customerId}` }
      : undefined,
    opportunity: order.opportunityId
      ? { id: order.opportunityId, name: resolvedOppName, stage: '', to: `/crm/opportunities/${order.opportunityId}` }
      : undefined,
    lines,
    fees: [],
    shipment: {
      warehouse: warehouseName,
      carrier: '',
      trackingNo: order.trackingNo || '待生成',
      shippedAt: order.shippedAt ? utcLabel(order.shippedAt) : '未发货',
    },
    timeline,
    related,
  }
}

// 真实接口: GET /api/v1/sales/orders
export async function fetchOrders() {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectOrders(database().db)
  }

  const [orders, channelMap] = await Promise.all([
    fetchAllPages<BackendSalesOrder>('/api/v1/sales/orders'),
    loadChannelMap(),
  ])

  return orders.map(order => mapOrderSummary(order, channelMap))
}

// 真实接口: GET /api/v1/sales/orders/{id}
export async function fetchOrder(id: string) {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectOrder(database().db, id)
  }

  let order: BackendSalesOrder

  try {
    order = await httpRequest<BackendSalesOrder>('GET', `/api/v1/sales/orders/${encodeURIComponent(id)}`)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }

  const [channelMap, warehouseMap, lookups, opportunityName] = await Promise.all([
    loadChannelMap(),
    loadWarehouseMap(),
    resolveLookupBundle(['customers']),
    loadOpportunityName(order.opportunityId),
  ])

  return mapOrderDetail(order, channelMap, warehouseMap, lookups.customers, opportunityName)
}

// 真实接口: GET /api/v1/sales/returns
export async function fetchReturns(): Promise<ReturnRow[]> {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectReturns(database().db)
  }

  const [returns, orders, channelMap] = await Promise.all([
    fetchAllPages<BackendSalesReturn>('/api/v1/sales/returns'),
    fetchAllPages<BackendSalesOrder>('/api/v1/sales/orders'),
    loadChannelMap(),
  ])

  const orderMap = new Map<string, BackendSalesOrder>()
  for (const order of orders)
    orderMap.set(order.id, order)

  return returns.map(ret => {
    const order = orderMap.get(ret.orderId)
    const channel = channelMap.get(ret.storeId)
    const currency = order ? resolveOrderCurrency(order, channel) : normalizeCurrency(channel?.currency)
    const orderLines = Array.isArray(order?.lines) ? order.lines : []
    const unitPriceBySku = new Map<string, Minor>()

    for (const line of orderLines) {
      const parsed = parseMoneyField(line.unitPrice, currency)

      unitPriceBySku.set(line.internalSku, parsed.amountMinor)
    }

    const retLines = Array.isArray(ret.lines) ? ret.lines : []
    let amountMinor: Minor = 0

    for (const line of retLines) {
      const unitMinor = unitPriceBySku.get(line.internalSku) ?? 0

      amountMinor = addMinor(amountMinor, mulQty(unitMinor, line.qty))
    }

    return {
      id: ret.id,
      orderId: ret.orderId,
      orderNo: order?.orderNo ?? ret.orderId,
      storeName: channel?.name ?? ret.storeId,
      amount: toDisplay(amountMinor, currency),
      currency,
      postedAt: (ret.disposedAt ?? ret.createdAt ?? '').slice(0, 10),
      status: normalizeReturnStatus(ret.status, ret.disposition),
    }
  })
}

// 真实接口: GET /api/v1/sales/exceptions
export async function fetchExceptions(): Promise<ExceptionRow[]> {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectExceptions(database().db)
  }

  const [exceptions, orders, channelMap] = await Promise.all([
    fetchAllPages<BackendOrderException>('/api/v1/sales/exceptions'),
    fetchAllPages<BackendSalesOrder>('/api/v1/sales/orders'),
    loadChannelMap(),
  ])

  const orderMap = new Map<string, BackendSalesOrder>()
  for (const order of orders)
    orderMap.set(order.id, order)

  return exceptions.map(exc => {
    const order = orderMap.get(exc.orderId)
    const channel = channelMap.get(exc.storeId)
    const currency = order ? resolveOrderCurrency(order, channel) : normalizeCurrency(channel?.currency)
    const grossMinor = order ? computeOrderTotals(order, currency).grossMinor : 0
    const tags = Array.isArray(exc.tags) ? exc.tags : []
    const kindLabel = formatExceptionKindLabel(exc.kind)
    const sevKey = (exc.severity?.trim() || 'medium').toLowerCase()
    const sevLabelMap: Record<string, string> = { critical: '紧急', high: '高', medium: '中', low: '低' }
    const summary = exc.resolutionNote?.trim() || (tags.length > 0 ? tags.join('、') : kindLabel)

    return {
      id: exc.id,
      code: kindLabel,
      severity: sevLabelMap[sevKey] ?? '中',
      storeName: channel?.name ?? exc.storeId,
      refNo: order?.orderNo ?? `ORD-${exc.orderId.slice(0, 8).toUpperCase()}`,
      orderId: exc.orderId,
      amount: toDisplay(grossMinor, currency),
      currency,
      status: exc.status,
      summary,
    }
  })
}

interface ChannelGroupAccumulator {
  id: string
  platform: string
  currency: CurrencyCode
  orders: number
  salesMinor: Minor
  refundsMinor: Minor
}

function getOrCreateChannelGroup(
  groups: Map<string, ChannelGroupAccumulator>,
  key: string,
  platform: string,
  currency: CurrencyCode,
): ChannelGroupAccumulator {
  const existing = groups.get(key)
  if (existing)
    return existing

  const created: ChannelGroupAccumulator = {
    id: key,
    platform,
    currency,
    orders: 0,
    salesMinor: 0,
    refundsMinor: 0,
  }

  groups.set(key, created)

  return created
}

// 真实接口: GET /api/v1/sales/channels
export async function fetchChannels(): Promise<ChannelRow[]> {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectChannels(database().db)
  }

  const [channels, orders] = await Promise.all([
    fetchAllPages<BackendSalesChannel>('/api/v1/sales/channels'),
    fetchAllPages<BackendSalesOrder>('/api/v1/sales/orders'),
  ])

  const channelMap = new Map<string, BackendSalesChannel>()
  for (const channel of channels) {
    channelMap.set(channel.storeId, channel)
    channelMap.set(channel.id, channel)
  }

  const groups = new Map<string, ChannelGroupAccumulator>()

  for (const channel of channels) {
    const currency = normalizeCurrency(channel.currency)
    const key = `${channel.platform}-${currency}`
    const current = getOrCreateChannelGroup(groups, key, channel.platform, currency)

    current.orders += typeof channel.orderCount === 'number' ? channel.orderCount : 0
  }

  const orderCountsByKey = new Map<string, number>()

  for (const order of orders) {
    const channel = channelMap.get(order.storeId)
    const platform = channel?.platform ?? 'Unknown'
    const currency = resolveOrderCurrency(order, channel)
    const key = `${platform}-${currency}`
    const { grossMinor, refundMinor } = computeOrderTotals(order, currency)
    const current = getOrCreateChannelGroup(groups, key, platform, currency)

    current.salesMinor = addMinor(current.salesMinor, grossMinor)
    current.refundsMinor = addMinor(current.refundsMinor, refundMinor)
    orderCountsByKey.set(key, (orderCountsByKey.get(key) ?? 0) + 1)
  }

  return [...groups.values()].map(group => {
    const countedFromOrders = orderCountsByKey.get(group.id) ?? 0

    return {
      id: group.id,
      platform: group.platform,
      currency: group.currency,
      orders: group.orders > 0 ? group.orders : countedFromOrders,
      sales: toDisplay(group.salesMinor, group.currency),
      refunds: toDisplay(group.refundsMinor, group.currency),
    }
  })
}

// 真实接口: GET /api/v1/sales/fulfillment
export async function fetchFulfillment(): Promise<FulfillmentRow[]> {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return projectFulfillment(database().db)
  }

  const [orders, channelMap, warehouseMap] = await Promise.all([
    fetchAllPages<BackendSalesOrder>('/api/v1/sales/fulfillment'),
    loadChannelMap(),
    loadWarehouseMap(),
  ])

  return orders.map(order => ({
    id: order.id,
    orderNo: order.orderNo,
    storeName: channelMap.get(order.storeId)?.name ?? order.storeId,
    status: normalizeOrderStatusCode(order.status),
    fulfillment: order.fulfillment,
    warehouse: order.warehouseId ? (warehouseMap.get(order.warehouseId) ?? order.warehouseId) : '',
    carrier: '',
    trackingNo: order.trackingNo ?? '',
    shippedAt: order.shippedAt ? order.shippedAt.slice(0, 10) : '',
  }))
}
