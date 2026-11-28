import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, currentActor, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { TWIN_ROUTE_REGISTRY, type TwinOverview, fetchTwinOverview } from '@/api/twin'
import { projectCalendar, projectPeriods, projectTodos } from '@/mocks/project-ops'
import { projectDashboard, projectStores } from '@/mocks/project'
import { projectMyDashboard, projectMyTodos } from '@/mocks/services/home'
import { useSessionStore } from '@/stores/session'
import type { CalendarEventRow, CurrencyCode, DashboardPayload, Store, StoreRank, TodoRow } from '@/types/domain'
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

function buildDashboardPayload(
  summaryRaw: unknown,
  homeRaw: unknown,
  storeRows: Store[],
  storeId: string,
  fallbackPeriod: string,
  twinRaw?: TwinOverview | null,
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

  const storeRanks: StoreRank[] = scopedStores.map(store => ({
    storeId: store.id,
    storeName: store.name,
    platform: store.platform,
    marketplace: store.marketplace,
    sales: 0,
    profit: 0,
    matchRate: 0,
    currency: store.currency,
  }))

  const inventoryDisplay = inventoryValue
    ? toDisplay(Math.trunc(inventoryValue.amountMinor), toCurrencyCode(inventoryValue.currency, 'CNY'))
    : 0

  return {
    periodLabel,
    kpi: {
      sales: inventoryDisplay,
      fees: 0,
      netProfit: 0,
      grossMargin: 0,
      refundRate: 0,
      matchRate: 0,
      openIssues: effectiveOpenIssues,
      pendingApprovals: todoCount,
      currency: 'USD',
    },
    trend: [
      {
        month: periodLabel,
        sales: inventoryDisplay,
        profit: 0,
      },
    ],
    stores: storeRanks,
    reasons: alertCount > 0 ? [{ code: 'INVENTORY_ALERT', count: alertCount }] : [],
  }
}

function mapTodoKind(rawKind: string): string {
  if (rawKind === 'order_exception')
    return 'exception'

  if (rawKind === 'inventory_alert')
    return 'alert'

  return rawKind || 'approval'
}

function mapTodoRow(raw: unknown): TodoRow {
  const item = isRecord(raw) ? raw : {}
  const rawKind = String(item.kind ?? 'approval')
  const id = String(item.id ?? '')
  const kind = mapTodoKind(rawKind)
  const dueAt = String(item.dueAt ?? '')

  let title = `待办 ${id}`
  let detail = '待处理业务事项'
  let to = '/approvals'

  if (kind === 'approval') {
    title = `待审批事项 ${id.slice(0, 8)}`
    detail = '审批流等待处理或确认'
    to = id ? `/approvals/${id}` : '/approvals'
  }
  else if (kind === 'alert') {
    title = `库存预警 ${id.slice(0, 8)}`
    detail = '安全库存或断货预警待处理'
    to = '/inventory/alerts'
  }
  else if (kind === 'exception') {
    title = `订单异常 ${id.slice(0, 8)}`
    detail = '未关闭订单异常待排查'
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
      title: `运单预计到港 ${refId.slice(0, 8)}`,
      start: at,
      kind: 'arrival',
      to: refId ? `/logistics/shipments/${refId}` : '/logistics/shipments',
    }
  }

  if (rawKind === 'contract_end') {
    return {
      id: `${rawKind}-${refId}`,
      title: `采购合同到期 ${refId.slice(0, 8)}`,
      start: at,
      kind: 'ship',
      to: '/procurement/contracts',
    }
  }

  return {
    id: `${rawKind || 'period_close'}-${refId}`,
    title: `会计月结日 ${refId}`,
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

    const [summaryResult, homeResult, storesResult, twinResult] = await Promise.allSettled([
      httpRequest<unknown>('GET', '/api/v1/dashboard/summary', { query }),
      httpRequest<unknown>('GET', '/api/v1/dashboard/home'),
      httpRequest<unknown>('GET', '/api/v1/stores', { query: { pageSize: 200 } }),
      twinLoader ? twinLoader() : Promise.resolve(null),
    ])

    if (summaryResult.status === 'rejected')
      throw summaryResult.reason

    const homeData = homeResult.status === 'fulfilled' ? homeResult.value : null
    const twinData = twinResult.status === 'fulfilled' ? twinResult.value : null

    const storeRows = storesResult.status === 'fulfilled'
      ? extractItems(storesResult.value).map(mapStore)
      : []

    return buildDashboardPayload(summaryResult.value, homeData, storeRows, storeId, normalizedPeriod, twinData)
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

    const [homeResult, summaryResult, storesResult] = await Promise.allSettled([
      httpRequest<unknown>('GET', '/api/v1/dashboard/home'),
      httpRequest<unknown>('GET', '/api/v1/dashboard/summary', { query: summaryQuery }),
      httpRequest<unknown>('GET', '/api/v1/stores', { query: { pageSize: 200 } }),
    ])

    if (homeResult.status === 'rejected' && summaryResult.status === 'rejected')
      throw summaryResult.reason

    const homeData = homeResult.status === 'fulfilled' ? homeResult.value : null
    const summaryData = summaryResult.status === 'fulfilled' ? summaryResult.value : null

    const storeRows = storesResult.status === 'fulfilled'
      ? extractItems(storesResult.value).map(mapStore)
      : []

    return buildDashboardPayload(summaryData, homeData, storeRows, storeId, normalizedPeriod)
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

// 真实接口: GET /api/v1/dashboard/todos
export async function fetchTodos(): Promise<TodoRow[]> {
  if (isRealModule('dash')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/dashboard/todos', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapTodoRow)
  }

  await delay()
  assertPermission('report:read')

  return projectTodos(database().db)
}

/** 首页个人待办：只返回当前用户作为负责人或处理人的记录。 */
export async function fetchMyTodos(): Promise<TodoRow[]> {
  if (isRealModule('dash')) {
    if (getRealPermissionSnapshot() !== null && !canPermission('report:read'))
      return []

    const payload = await httpRequest<unknown>('GET', '/api/v1/dashboard/todos', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapTodoRow)
  }

  await delay()

  const session = useSessionStore()

  return projectMyTodos(database().db, roleSubject(session.role, session.userId), session.userId, currentActor().name)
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
