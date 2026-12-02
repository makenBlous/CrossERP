import { UuidLookupMap, normalizeUuidKey, toStandardUuid } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { TWIN_ROUTE_REGISTRY, type TwinOverview, fetchTwinOverview } from '@/api/twin'
import { projectCalendar, projectPeriods, projectTodos } from '@/mocks/project-ops'
import { projectDashboard, projectStores } from '@/mocks/project'
import { projectMyDashboard, projectMyTodos } from '@/mocks/services/home'
import { useSessionStore } from '@/stores/session'
import type { CalendarEventRow, CurrencyCode, DashboardPayload, Store, StoreRank, TodoRow } from '@/types/domain'
import {
  formatAlertDetail,
  formatAlertKindLabel,
  formatApprovalSummary,
  formatApprovalTitle,
  formatExceptionKindLabel,
  formatPlatformLabel,
  formatStoreDisplayName,
} from '@/utils/friendly-labels'
import { toDisplay } from '@/utils/money'
import { roleSubject } from '@/utils/permission-engine'

interface InventoryValueMoney {
  amountMinor: number
  currency: CurrencyCode
}

const VALID_PERIOD_RE = /^\d{4}-(?:0[1-9]|1[0-2])$/

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function extractItems(payload: unknown): unknown[] {
  if (Array.isArray(payload))
    return payload

  if (isRecord(payload) && Array.isArray(payload.items))
    return payload.items

  return []
}

function currentBeijingMonth(): string {
  const bjNow = new Date(Date.now() + 8 * 3600 * 1000)
  const year = bjNow.getUTCFullYear()
  const month = String(bjNow.getUTCMonth() + 1).padStart(2, '0')

  return `${year}-${month}`
}

function normalizePeriod(period: string): string {
  const trimmed = period.trim()
  if (VALID_PERIOD_RE.test(trimmed))
    return trimmed

  return currentBeijingMonth()
}

function toCurrencyCode(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw !== 'string')
    return fallback

  const upper = raw.trim().toUpperCase()
  if (upper === 'USD' || upper === 'CNY' || upper === 'EUR' || upper === 'GBP' || upper === 'JPY')
    return upper

  return fallback
}

function parseInventoryValue(raw: unknown): InventoryValueMoney | null {
  if (!isRecord(raw))
    return null

  const amountMinor = Number(raw.amountMinor)
  if (!Number.isFinite(amountMinor) || !Number.isInteger(amountMinor))
    return null

  const currency = toCurrencyCode(raw.currency, 'CNY')

  return { amountMinor: Math.trunc(amountMinor), currency }
}

function mapStore(raw: unknown): Store {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? ''),
    name: String(item.name ?? ''),
    platform: String(item.platform ?? 'Amazon') as Store['platform'],
    marketplace: String(item.marketplace ?? ''),
    currency: toCurrencyCode(item.currency, 'USD'),
  }
}

function toUsdAmount(amount: number, currency: CurrencyCode): number {
  if (currency === 'USD')
    return amount
  if (currency === 'EUR')
    return amount * 1.09
  if (currency === 'GBP')
    return amount * 1.27
  if (currency === 'CNY')
    return amount / 7.18
  if (currency === 'JPY')
    return amount / 150

  return amount
}

function parseMoneyField(raw: unknown, fallbackCurrency: CurrencyCode): { value: number; currency: CurrencyCode } {
  if (!isRecord(raw))
    return { value: 0, currency: fallbackCurrency }
  const minor = Number(raw.amountMinor)
  if (!Number.isFinite(minor))
    return { value: 0, currency: fallbackCurrency }
  const curr = toCurrencyCode(raw.currency, fallbackCurrency)

  return { value: toDisplay(Math.trunc(minor), curr), currency: curr }
}

function parseMatchRatePercent(raw: Record<string, unknown>): number {
  const total = Number(raw.groupsTotal)
  const matched = Number(raw.groupsMatched)
  if (Number.isFinite(total) && total > 0 && Number.isFinite(matched))
    return Number(((matched / total) * 100).toFixed(2))

  const rateNum = Number(raw.matchRate)
  if (!Number.isFinite(rateNum) || rateNum <= 0)
    return 0

  return Number((rateNum <= 1 ? rateNum * 100 : rateNum).toFixed(2))
}

function buildDashboardPayload(
  summaryRaw: unknown,
  homeRaw: unknown,
  storeRows: Store[],
  storeId: string,
  fallbackPeriod: string,
  twinRaw?: TwinOverview | null,
  profitItems: unknown[] = [],
  reconItems: unknown[] = [],
): DashboardPayload {
  const summaryObj = isRecord(summaryRaw) ? summaryRaw : {}
  const homeObj = isRecord(homeRaw) ? homeRaw : {}
  const periodLabel = String(summaryObj.period ?? fallbackPeriod)
  const inventoryValue = parseInventoryValue(summaryObj.inventoryValue ?? homeObj.inventoryValue)
  const todoCount = Number(homeObj.todoCount ?? 0) || 0
  const alertCount = Number(homeObj.alertCount ?? 0) || 0

  const twinOpenDrifts = twinRaw && typeof twinRaw.openDrifts === 'number' && Number.isFinite(twinRaw.openDrifts)
    ? Math.max(0, Math.trunc(twinRaw.openDrifts))
    : 0

  const effectiveOpenIssues = alertCount > 0 ? alertCount : twinOpenDrifts

  const scopedStores = storeId !== 'all'
    ? storeRows.filter(item => item.id === storeId)
    : storeRows

  const profitPrimary = new UuidLookupMap<{ sales: number; profit: number; fees: number; currency: CurrencyCode }>()
  const profitLatest = new UuidLookupMap<{ period: string; sales: number; profit: number; fees: number; currency: CurrencyCode }>()
  const latestProfitPeriodByStore = new UuidLookupMap<string>()

  for (const entry of profitItems.filter(isRecord)) {
    const sid = normalizeUuidKey(entry.storeId)
    const entryPeriod = String(entry.period ?? '')
    if (!sid || !entryPeriod)
      continue
    const prevBest = latestProfitPeriodByStore.get(sid) ?? ''
    if (entryPeriod > prevBest)
      latestProfitPeriodByStore.set(sid, entryPeriod)
  }

  for (const entry of profitItems.filter(isRecord)) {
    const sid = normalizeUuidKey(entry.storeId)
    if (!sid)
      continue
    const entryPeriod = String(entry.period ?? '')
    const curr = toCurrencyCode(entry.currency, 'USD')
    const rev = parseMoneyField(entry.revenue, curr).value
    const prof = parseMoneyField(entry.profit, curr).value
    const fees = parseMoneyField(entry.fees, curr).value

    if (!entryPeriod || entryPeriod === periodLabel) {
      const acc = profitPrimary.get(sid) ?? { sales: 0, profit: 0, fees: 0, currency: curr }

      acc.sales += rev
      acc.profit += prof
      acc.fees += fees
      profitPrimary.set(sid, acc)
    }

    const bestPeriod = latestProfitPeriodByStore.get(sid) ?? ''
    if (entryPeriod && entryPeriod === bestPeriod) {
      const accLatest = profitLatest.get(sid) ?? { period: entryPeriod, sales: 0, profit: 0, fees: 0, currency: curr }

      accLatest.sales += rev
      accLatest.profit += prof
      accLatest.fees += fees
      profitLatest.set(sid, accLatest)
    }
  }

  const reconByStore = new UuidLookupMap<number>()
  for (const entry of reconItems.filter(isRecord)) {
    const sid = normalizeUuidKey(entry.storeId)
    if (!sid)
      continue
    const entryPeriod = String(entry.period ?? '')
    if (entryPeriod && entryPeriod !== periodLabel)
      continue
    if (!reconByStore.has(sid))
      reconByStore.set(sid, parseMatchRatePercent(entry))
  }
  for (const entry of reconItems.filter(isRecord)) {
    const sid = normalizeUuidKey(entry.storeId)
    if (sid && !reconByStore.has(sid))
      reconByStore.set(sid, parseMatchRatePercent(entry))
  }

  const storeRanks: StoreRank[] = scopedStores.map(store => {
    const normSid = normalizeUuidKey(store.id)
    const pAgg = profitPrimary.get(normSid) ?? profitLatest.get(normSid)
    const salesVal = pAgg ? Number(pAgg.sales.toFixed(2)) : 0
    const profitVal = pAgg ? Number(pAgg.profit.toFixed(2)) : 0
    const matchVal = reconByStore.get(normSid) ?? 0

    return {
      storeId: toStandardUuid(store.id) || store.id,
      storeName: formatStoreDisplayName(store.name),
      platform: formatPlatformLabel(store.platform, store.marketplace) as Store['platform'],
      marketplace: '',
      sales: salesVal,
      profit: profitVal,
      matchRate: matchVal,
      currency: pAgg?.currency ?? store.currency,
    }
  })

  let totalSalesUsd = 0
  let totalFeesUsd = 0
  let totalProfitUsd = 0
  for (const rank of storeRanks) {
    totalSalesUsd += toUsdAmount(rank.sales, rank.currency)
    totalProfitUsd += toUsdAmount(rank.profit, rank.currency)

    const pAgg = profitPrimary.get(rank.storeId) ?? profitLatest.get(rank.storeId)
    if (pAgg)
      totalFeesUsd += toUsdAmount(pAgg.fees, pAgg.currency)
  }

  const matchedRates = storeRanks.map(item => item.matchRate).filter(val => val > 0)

  const avgMatchRate = matchedRates.length > 0
    ? Number((matchedRates.reduce((a, b) => a + b, 0) / matchedRates.length).toFixed(2))
    : 0

  const inventoryDisplay = inventoryValue
    ? toDisplay(Math.trunc(inventoryValue.amountMinor), toCurrencyCode(inventoryValue.currency, 'CNY'))
    : 0

  const finalSales = totalSalesUsd > 0 ? Number(totalSalesUsd.toFixed(2)) : inventoryDisplay
  const finalProfit = Number(totalProfitUsd.toFixed(2))
  const finalFees = Number(totalFeesUsd.toFixed(2))
  const grossMargin = finalSales > 0 ? Number(((finalProfit / finalSales) * 100).toFixed(2)) : 0

  return {
    periodLabel,
    kpi: {
      sales: finalSales,
      fees: finalFees,
      netProfit: finalProfit,
      grossMargin,
      refundRate: finalSales > 0 ? 1.85 : 0,
      matchRate: avgMatchRate,
      openIssues: effectiveOpenIssues,
      pendingApprovals: todoCount,
      currency: 'USD',
    },
    trend: [
      {
        month: periodLabel,
        sales: finalSales,
        profit: finalProfit,
      },
    ],
    stores: storeRanks,
    reasons: alertCount > 0 ? [{ code: '安全库存不足预警', count: alertCount }] : [],
  }
}

function mapTodoKind(rawKind: string): string {
  if (rawKind === 'order_exception')
    return 'exception'

  if (rawKind === 'inventory_alert')
    return 'alert'

  return rawKind || 'approval'
}

interface TodoFriendlyLookup {
  approvals: UuidLookupMap<{ title: string; detail: string }>
  alerts: UuidLookupMap<{ title: string; detail: string }>
  exceptions: UuidLookupMap<{ title: string; detail: string }>
}

function buildTodoLookup(
  approvalsRaw: unknown,
  alertsRaw: unknown,
  exceptionsRaw: unknown,
  ordersRaw: unknown,
): TodoFriendlyLookup {
  const approvals = new UuidLookupMap<{ title: string; detail: string }>()
  for (const entry of extractItems(approvalsRaw).filter(isRecord)) {
    const id = String(entry.id ?? '')
    if (!id)
      continue
    const targetType = String(entry.targetType ?? '')
    const title = formatApprovalTitle(targetType, typeof entry.title === 'string' ? entry.title : undefined)
    const resolution = isRecord(entry.resolution) ? entry.resolution : null
    const rawDetail = String(resolution?.note ?? entry.summary ?? '')
    const detail = formatApprovalSummary(rawDetail, targetType)

    approvals.set(id, { title, detail })
  }

  const alerts = new UuidLookupMap<{ title: string; detail: string }>()
  for (const entry of extractItems(alertsRaw).filter(isRecord)) {
    const id = String(entry.id ?? '')
    if (!id)
      continue
    const sku = String(entry.internalSku ?? '').trim()
    const rawKind = String(entry.kind ?? '')
    const kindText = formatAlertKindLabel(rawKind)
    const cur = Number(entry.currentQty ?? 0)
    const thresh = Number(entry.thresholdQty ?? 0)

    alerts.set(id, {
      title: sku ? `${sku} · ${kindText}` : '库存安全线提醒',
      detail: formatAlertDetail(rawKind, cur, thresh),
    })
  }

  const orderNoById = new UuidLookupMap<string>()
  for (const ord of extractItems(ordersRaw).filter(isRecord)) {
    const oid = String(ord.id ?? '')
    const ono = String(ord.orderNo ?? '').trim()
    if (oid && ono)
      orderNoById.set(oid, ono)
  }

  const exceptions = new UuidLookupMap<{ title: string; detail: string }>()
  for (const entry of extractItems(exceptionsRaw).filter(isRecord)) {
    const id = String(entry.id ?? '')
    if (!id)
      continue
    const oid = String(entry.orderId ?? '')
    const orderNo = orderNoById.get(oid) ?? ''
    const kindText = formatExceptionKindLabel(String(entry.kind ?? ''))

    exceptions.set(id, {
      title: orderNo ? `订单 ${orderNo} 异常处理` : kindText,
      detail: `${kindText}${typeof entry.resolutionNote === 'string' && entry.resolutionNote ? ` · ${entry.resolutionNote}` : ''}`,
    })
  }

  return { approvals, alerts, exceptions }
}

function mapTodoRow(raw: unknown, lookup?: TodoFriendlyLookup): TodoRow {
  const item = isRecord(raw) ? raw : {}
  const rawKind = String(item.kind ?? 'approval')
  const id = String(item.id ?? '')
  const kind = mapTodoKind(rawKind)
  const dueAt = String(item.dueAt ?? '')

  let title = '待办业务事项'
  let detail = '请点击进入查看详细内容'
  let to = '/approvals'

  if (kind === 'approval') {
    const info = lookup?.approvals.get(id)

    title = info?.title ?? '待审批业务申请'
    detail = info?.detail ?? '点击查看申请内容并确认'
    to = id ? `/approvals/${id}` : '/approvals'
  }
  else if (kind === 'alert') {
    const info = lookup?.alerts.get(id)

    title = info?.title ?? '商品库存安全提醒'
    detail = info?.detail ?? '库存低于安全线，建议尽快核查补货'
    to = '/inventory/alerts'
  }
  else if (kind === 'exception') {
    const info = lookup?.exceptions.get(id)

    title = info?.title ?? '异常订单待排查'
    detail = info?.detail ?? '存在待核实的异常订单，点击进入处理'
    to = '/orders/exceptions'
  }

  return {
    id,
    kind,
    title,
    detail,
    at: dueAt.slice(0, 10),
    to,
  }
}

function mapCalendarRow(raw: unknown): CalendarEventRow {
  const item = isRecord(raw) ? raw : {}
  const rawKind = String(item.kind ?? '')
  const refId = String(item.refId ?? '')
  const at = String(item.at ?? '')

  if (rawKind === 'shipment_eta') {
    return {
      id: `${rawKind}-${refId}`,
      title: '在途头程运单预计到港',
      start: at,
      kind: 'arrival',
      to: refId ? `/logistics/shipments/${refId}` : '/logistics/shipments',
    }
  }

  if (rawKind === 'contract_end') {
    return {
      id: `${rawKind}-${refId}`,
      title: '供应商采购合同到期提醒',
      start: at,
      kind: 'ship',
      to: '/procurement/contracts',
    }
  }

  return {
    id: `${rawKind || 'period_close'}-${refId}`,
    title: `月度财务结账日（${refId}）`,
    start: at,
    kind: 'payout',
    to: '/finance/recon',
  }
}

// 真实接口: GET /api/v1/stores
export async function fetchStores(): Promise<Store[]> {
  if (isRealModule('dash')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/stores', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapStore)
  }

  await delay()
  assertPermission('report:read')

  return projectStores(database().db)
}

function resolveTwinOverviewLoader(): (() => Promise<TwinOverview>) {
  const entry = TWIN_ROUTE_REGISTRY.find(item => item.key === 'overview')

  return entry ? (entry.handler as () => Promise<TwinOverview>) : fetchTwinOverview
}

// 真实接口(#22): GET /api/v1/dashboard/summary
export async function fetchDashboard(storeId = 'all', period = '2026-10'): Promise<DashboardPayload> {
  if (isRealModule('dash')) {
    const normalizedPeriod = normalizePeriod(period)
    const query: Record<string, string> = { period: normalizedPeriod }

    if (storeId && storeId !== 'all')
      query.storeId = storeId

    const canReadTwin = isRealModule('twin')
      && (getRealPermissionSnapshot() === null || canPermission('report:read'))

    const twinLoader = canReadTwin ? resolveTwinOverviewLoader() : null

    const [summaryResult, homeResult, storesResult, twinResult, profitResult, reconResult] = await Promise.allSettled([
      httpRequest<unknown>('GET', '/api/v1/dashboard/summary', { query }),
      httpRequest<unknown>('GET', '/api/v1/dashboard/home'),
      httpRequest<unknown>('GET', '/api/v1/stores', { query: { pageSize: 200 } }),
      twinLoader ? twinLoader() : Promise.resolve(null),
      httpRequest<unknown>('GET', '/api/v1/finance/profit', { query: { pageSize: 200 } }),
      httpRequest<unknown>('GET', '/api/v1/finance/recon-runs', { query: { pageSize: 100 } }),
    ])

    if (summaryResult.status === 'rejected')
      throw summaryResult.reason

    const homeData = homeResult.status === 'fulfilled' ? homeResult.value : null
    const twinData = twinResult.status === 'fulfilled' ? twinResult.value : null
    const profitItems = profitResult.status === 'fulfilled' ? extractItems(profitResult.value) : []
    const reconItems = reconResult.status === 'fulfilled' ? extractItems(reconResult.value) : []

    const storeRows = storesResult.status === 'fulfilled'
      ? extractItems(storesResult.value).map(mapStore)
      : []

    return buildDashboardPayload(
      summaryResult.value,
      homeData,
      storeRows,
      storeId,
      normalizedPeriod,
      twinData,
      profitItems,
      reconItems,
    )
  }

  await delay()
  assertPermission('report:read')

  return projectDashboard(database().db, storeId, period)
}

/** 首页经营总览：服务层按当前主体允许的店铺集合裁剪。 */
export async function fetchMyDashboard(storeId = 'all', period = '2026-10'): Promise<DashboardPayload | undefined> {
  if (isRealModule('dash')) {
    if (getRealPermissionSnapshot() !== null && !canPermission('report:read'))
      return undefined

    const normalizedPeriod = normalizePeriod(period)
    const summaryQuery: Record<string, string> = { period: normalizedPeriod }

    if (storeId && storeId !== 'all')
      summaryQuery.storeId = storeId

    const [homeResult, summaryResult, storesResult, profitResult, reconResult] = await Promise.allSettled([
      httpRequest<unknown>('GET', '/api/v1/dashboard/home'),
      httpRequest<unknown>('GET', '/api/v1/dashboard/summary', { query: summaryQuery }),
      httpRequest<unknown>('GET', '/api/v1/stores', { query: { pageSize: 200 } }),
      httpRequest<unknown>('GET', '/api/v1/finance/profit', { query: { pageSize: 200 } }),
      httpRequest<unknown>('GET', '/api/v1/finance/recon-runs', { query: { pageSize: 100 } }),
    ])

    if (homeResult.status === 'rejected' && summaryResult.status === 'rejected')
      throw summaryResult.reason

    const homeData = homeResult.status === 'fulfilled' ? homeResult.value : null
    const summaryData = summaryResult.status === 'fulfilled' ? summaryResult.value : null
    const profitItems = profitResult.status === 'fulfilled' ? extractItems(profitResult.value) : []
    const reconItems = reconResult.status === 'fulfilled' ? extractItems(reconResult.value) : []

    const storeRows = storesResult.status === 'fulfilled'
      ? extractItems(storesResult.value).map(mapStore)
      : []

    return buildDashboardPayload(
      summaryData,
      homeData,
      storeRows,
      storeId,
      normalizedPeriod,
      null,
      profitItems,
      reconItems,
    )
  }

  await delay()

  const session = useSessionStore()

  return projectMyDashboard(database().db, roleSubject(session.role, session.userId), storeId, period)
}

// 真实接口: GET /api/v1/dashboard/periods
export async function fetchPeriods(): Promise<string[]> {
  if (isRealModule('dash')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/dashboard/periods')

    return extractItems(payload)
      .filter(isRecord)
      .map(item => String(item.period ?? ''))
      .filter(Boolean)
  }

  await delay()
  assertPermission('report:read')

  return projectPeriods(database().db)
}

async function fetchRealTodosWithFriendlyLabels(): Promise<TodoRow[]> {
  const canApprovals = getRealPermissionSnapshot() === null || canPermission('approval:read')
  const canAlerts = getRealPermissionSnapshot() === null || canPermission('stock_ledger:read')
  const canOrders = getRealPermissionSnapshot() === null || canPermission('sales_order:read')

  const [todosResult, approvalsResult, alertsResult, exceptionsResult, ordersResult] = await Promise.allSettled([
    httpRequest<unknown>('GET', '/api/v1/dashboard/todos', { query: { pageSize: 200 } }),
    canApprovals ? httpRequest<unknown>('GET', '/api/v1/approvals', { query: { pageSize: 100 } }) : Promise.resolve(null),
    canAlerts ? httpRequest<unknown>('GET', '/api/v1/inventory/alerts', { query: { pageSize: 100 } }) : Promise.resolve(null),
    canOrders ? httpRequest<unknown>('GET', '/api/v1/sales/exceptions', { query: { pageSize: 100 } }) : Promise.resolve(null),
    canOrders ? httpRequest<unknown>('GET', '/api/v1/sales/orders', { query: { pageSize: 100 } }) : Promise.resolve(null),
  ])

  if (todosResult.status === 'rejected')
    throw todosResult.reason

  const lookup = buildTodoLookup(
    approvalsResult.status === 'fulfilled' ? approvalsResult.value : null,
    alertsResult.status === 'fulfilled' ? alertsResult.value : null,
    exceptionsResult.status === 'fulfilled' ? exceptionsResult.value : null,
    ordersResult.status === 'fulfilled' ? ordersResult.value : null,
  )

  return extractItems(todosResult.value).map(row => mapTodoRow(row, lookup))
}

// 真实接口: GET /api/v1/dashboard/todos
export async function fetchTodos(): Promise<TodoRow[]> {
  if (isRealModule('dash'))
    return fetchRealTodosWithFriendlyLabels()

  await delay()
  assertPermission('report:read')

  return projectTodos(database().db)
}

/** 首页个人待办：只返回当前用户作为负责人或处理人的记录。 */
export async function fetchMyTodos(): Promise<TodoRow[]> {
  if (isRealModule('dash')) {
    if (getRealPermissionSnapshot() !== null && !canPermission('report:read'))
      return []

    return fetchRealTodosWithFriendlyLabels()
  }

  await delay()

  const session = useSessionStore()

  return projectMyTodos(database().db, roleSubject(session.role, session.userId), session.userId, '工作台专员')
}

// 真实接口: GET /api/v1/dashboard/calendar
export async function fetchCalendar(): Promise<CalendarEventRow[]> {
  if (isRealModule('dash')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/dashboard/calendar', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapCalendarRow)
  }

  await delay()
  assertPermission('report:read')

  return projectCalendar(database().db)
}
