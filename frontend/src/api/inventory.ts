import { UuidLookupMap, isUuidLike, normalizeUuidKey, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { projectOnHand } from '@/mocks/project'
import {
  projectAlerts,
  projectBalances,
  projectMovements,
  projectStockDoc,
  projectStockDocs,
  projectWarehouses,
} from '@/mocks/project-supply'
import { FlowError } from '@/mocks/services/errors'
import type { CountActual, StockDocDraft, WarehouseDraft } from '@/mocks/services/inventory'
import type {
  AlertRow,
  BalanceRow,
  InventoryTotals,
  MovementRow,
  OnHandRow,
  StockAlert,
  StockDocDetail,
  StockDocLineView,
  StockDocRow,
  WarehouseRow,
} from '@/types/domain'
import type { StockDoc, Warehouse, WarehouseKind } from '@/types/entities'

const MAX_PAGE_SIZE = 200

interface BackendPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

interface BackendMoney {
  amountMinor: number
  currency: string
}

interface BackendWarehouse {
  id: string
  name: string
  kind: string
  country: string
  owner?: string | null
  status: string
  version: number
}

interface BackendSku {
  id: string
  internalSku: string
  title: string
  unitCost?: BackendMoney | null
}

interface BackendOnHandItem {
  warehouseId: string
  internalSku: string
  onHand: number
  reserved: number
  available: number
}

interface BackendBalanceItem {
  warehouseId: string
  warehouseKind: string
  internalSku: string
  batchId: string
  balanceQty: number
}

interface BackendMovementItem {
  id: string
  postedAt: string
  warehouseId: string
  internalSku: string
  batchId: string | null
  qtyDelta: number
  balanceQty: number
  refType: string
  refId: string
}

interface BackendInventoryDocLine {
  internalSku: string
  qty: number
  batchId?: string | null
  amount?: BackendMoney | null
}

interface BackendInventoryDoc {
  id: string
  version: number
  kind: 'in' | 'out' | 'transfer'
  status: string
  warehouseId?: string | null
  sourceWarehouseId?: string | null
  destinationWarehouseId?: string | null
  lines: BackendInventoryDocLine[]
  updatedAt: string
}

interface BackendStockCountLine {
  internalSku: string
  bookQty: number
  batchId?: string | null
  countQty?: number | null
}

interface BackendStockCount {
  id: string
  version: number
  warehouseId: string
  status: string
  lines: BackendStockCountLine[]
  updatedAt: string
}

interface BackendAlertItem {
  id: string
  warehouseId: string
  internalSku: string
  batchId: string | null
  kind: string
  status: string
  currentQty: number
  thresholdQty: number | null
  createdAt: string
}

export type RealStockDocDraft = StockDocDraft & {
  batchId?: string | null
  amountMinor?: number
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isNotFoundError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 404 || err.code === 'NOT_FOUND')
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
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

function normalizeWarehouseKind(raw: string): WarehouseKind {
  const lower = raw.trim().toLowerCase()
  if (lower === 'fba')
    return 'fba'
  if (lower === 'overseas')
    return 'overseas'

  return 'domestic'
}

function normalizeDisplayKind(raw: string): string {
  return raw.trim().toLowerCase()
}

function toBackendWarehouseKind(kind: WarehouseKind): string {
  return kind === 'fba' ? 'FBA' : kind
}

function formatWarehouseCode(row: BackendWarehouse): string {
  const owner = row.owner?.trim() ?? ''
  if (/^WH-[A-Z0-9-]+$/.test(owner))
    return owner

  const country = (row.country || 'CN').trim().toUpperCase().slice(0, 4) || 'CN'
  const shortId = row.id.replace(/-/g, '').slice(0, 4).toUpperCase() || '0001'

  return `WH-${country}-${shortId}`
}

function mapWarehouseRow(row: BackendWarehouse): WarehouseRow {
  return {
    id: row.id,
    code: formatWarehouseCode(row),
    name: row.name,
    kind: normalizeDisplayKind(row.kind),
    country: row.country,
    status: row.status === 'active' ? 'active' : 'disabled',
  }
}

function mapWarehouseEntity(row: BackendWarehouse): Warehouse {
  return {
    id: row.id,
    code: formatWarehouseCode(row),
    name: row.name,
    kind: normalizeWarehouseKind(row.kind),
    country: row.country,
    storeId: null,
    active: row.status === 'active',
  }
}

async function loadWarehouseMap(): Promise<UuidLookupMap<BackendWarehouse>> {
  const map = new UuidLookupMap<BackendWarehouse>()
  if (!canAttemptAuxRead('warehouse:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
    for (const row of rows)
      map.set(row.id, row)
  }
  catch {
    // 无仓库读取权限或临时读取失败时使用通用中文占位展示
  }

  return map
}

async function loadSkuMap(): Promise<Map<string, BackendSku>> {
  const map = new Map<string, BackendSku>()
  if (!canAttemptAuxRead('item:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendSku>('/api/v1/catalog/skus')
    for (const row of rows)
      map.set(row.internalSku, row)
  }
  catch {
    // 无商品读取权限时回退为 SKU 编码展示
  }

  return map
}

function mapBackendDocType(kind: BackendInventoryDoc['kind']): StockDoc['docType'] {
  if (kind === 'in')
    return 'inbound'
  if (kind === 'out')
    return 'outbound'

  return 'transfer'
}

function toBackendDocKind(docType: StockDocDraft['docType']): 'in' | 'out' | 'transfer' {
  if (docType === 'inbound')
    return 'in'
  if (docType === 'outbound')
    return 'out'

  return 'transfer'
}

function formatDocNo(prefix: string, id: string): string {
  return `${prefix}-${id.slice(0, 8).toUpperCase()}`
}

function countLineId(docId: string, internalSku: string, batchId?: string | null): string {
  return `${docId}::${internalSku}::${batchId ?? ''}`
}

function mapInventoryDocDetail(
  doc: BackendInventoryDoc,
  warehouseMap: Map<string, BackendWarehouse>,
): StockDocDetail {
  const docType = mapBackendDocType(doc.kind)
  const prefix = docType === 'inbound' ? 'IN' : docType === 'outbound' ? 'OUT' : 'TR'
  const warehouseId = doc.kind === 'transfer' ? (doc.sourceWarehouseId ?? '') : (doc.warehouseId ?? '')
  const toWarehouseId = doc.kind === 'transfer' ? (doc.destinationWarehouseId ?? '') : ''
  const warehouseName = warehouseMap.get(warehouseId)?.name ?? warehouseId
  const toWarehouseName = toWarehouseId ? (warehouseMap.get(toWarehouseId)?.name ?? toWarehouseId) : ''

  const lines: StockDocLineView[] = (doc.lines ?? []).map((line, index) => ({
    id: `${doc.id}::${index}::${line.internalSku}`,
    internalSku: line.internalSku,
    qtyExpected: line.qty,
    qtyActual: doc.status === 'posted' ? line.qty : 0,
    variance: 0,
    bookQty: line.qty,
  }))

  return {
    id: doc.id,
    docNo: formatDocNo(prefix, doc.id),
    docType,
    warehouseId,
    warehouseName,
    toWarehouseId,
    toWarehouseName,
    status: doc.status,
    remark: '',
    createdBy: '系统单据',
    createdAt: doc.updatedAt.slice(0, 10),
    lineSummary: (doc.lines ?? []).map(line => `${line.internalSku} × ${line.qty}`).join('；'),
    lines,
    timeline: [],
    related: [],
  }
}

function mapStockCountDetail(
  count: BackendStockCount,
  warehouseMap: Map<string, BackendWarehouse>,
): StockDocDetail {
  const warehouseName = warehouseMap.get(count.warehouseId)?.name ?? count.warehouseId

  const lines: StockDocLineView[] = (count.lines ?? []).map(line => {
    const qtyActual = line.countQty ?? line.bookQty

    return {
      id: countLineId(count.id, line.internalSku, line.batchId),
      internalSku: line.internalSku,
      qtyExpected: line.bookQty,
      qtyActual,
      variance: qtyActual - line.bookQty,
      bookQty: line.bookQty,
    }
  })

  return {
    id: count.id,
    docNo: formatDocNo('CT', count.id),
    docType: 'count',
    warehouseId: count.warehouseId,
    warehouseName,
    toWarehouseId: '',
    toWarehouseName: '',
    status: count.status,
    remark: '',
    createdBy: '系统单据',
    createdAt: count.updatedAt.slice(0, 10),
    lineSummary: (count.lines ?? []).map(line => `${line.internalSku} × ${line.bookQty}`).join('；'),
    lines,
    timeline: [],
    related: [],
  }
}

function toStockDocEntity(detail: StockDocDetail): StockDoc {
  return {
    id: detail.id,
    docNo: detail.docNo,
    docType: detail.docType as StockDoc['docType'],
    warehouseId: detail.warehouseId,
    toWarehouseId: detail.toWarehouseId ? detail.toWarehouseId : null,
    status: detail.status,
    remark: detail.remark,
    createdBy: detail.createdBy,
    createdAt: detail.createdAt,
  }
}

async function resolveOutboundBatchId(
  warehouseId: string,
  internalSku: string,
  qty: number,
  explicitBatchId?: string | null,
): Promise<string> {
  if (explicitBatchId && explicitBatchId.trim().length > 0)
    return explicitBatchId.trim()

  if (!canAttemptAuxRead('stock_ledger:read'))
    return 'unbatched'

  try {
    const balances = await fetchAllPages<BackendBalanceItem>('/api/v1/inventory/balances', {
      q: internalSku,
    })

    const matched = balances.filter(
      item => item.warehouseId === warehouseId && item.internalSku === internalSku && item.balanceQty >= qty,
    )

    const unbatched = matched.find(item => item.batchId === 'unbatched')
    if (unbatched)
      return 'unbatched'

    if (matched.length > 0)
      return matched[0].batchId
  }
  catch {
    // 结存读取失败时回退为 unbatched
  }

  return 'unbatched'
}

// 真实接口: GET /api/v1/inventory/on-hand
export async function fetchOnHand(): Promise<{ rows: OnHandRow[]; totals: InventoryTotals }> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_ledger:read')

    return projectOnHand(database().db)
  }

  const [onHandItems, warehouseMap, skuMap, alertRows] = await Promise.all([
    fetchAllPages<BackendOnHandItem>('/api/v1/inventory/on-hand'),
    loadWarehouseMap(),
    loadSkuMap(),
    fetchAllPages<BackendAlertItem>('/api/v1/inventory/alerts', { status: 'open' }).catch(
      (): BackendAlertItem[] => [],
    ),
  ])

  const lowSkus = new Set<string>(
    alertRows.filter(item => item.kind === 'below_safety').map(item => item.internalSku),
  )

  interface SkuBuckets {
    fbaQty: number
    overseasQty: number
    domesticQty: number
    fbaNames: Set<string>
    overseasNames: Set<string>
    domesticNames: Set<string>
  }

  const grouped = new Map<string, SkuBuckets>()

  for (const item of onHandItems) {
    let bucket = grouped.get(item.internalSku)
    if (!bucket) {
      bucket = {
        fbaQty: 0,
        overseasQty: 0,
        domesticQty: 0,
        fbaNames: new Set<string>(),
        overseasNames: new Set<string>(),
        domesticNames: new Set<string>(),
      }
      grouped.set(item.internalSku, bucket)
    }

    const wh = warehouseMap.get(normalizeUuidKey(item.warehouseId))
    const kind = normalizeWarehouseKind(wh?.kind ?? 'domestic')
    const whLabel = wh?.name ?? '默认仓库'
    const qty = item.available

    if (kind === 'fba') {
      bucket.fbaQty += qty
      bucket.fbaNames.add(whLabel)
    }
    else if (kind === 'overseas') {
      bucket.overseasQty += qty
      bucket.overseasNames.add(whLabel)
    }
    else {
      bucket.domesticQty += qty
      bucket.domesticNames.add(whLabel)
    }
  }

  const rows: OnHandRow[] = [...grouped.entries()].map(([sku, bucket]) => {
    const totalAvailable = bucket.fbaQty + bucket.overseasQty + bucket.domesticQty
    const alert: StockAlert = totalAvailable <= 0 ? 'stockout' : lowSkus.has(sku) ? 'low' : 'ok'

    return {
      sku,
      name: skuMap.get(sku)?.title ?? sku,
      fbaQty: bucket.fbaQty,
      fbaWarehouse: bucket.fbaNames.size > 0 ? [...bucket.fbaNames].join('、') : 'FBA',
      overseasQty: bucket.overseasQty,
      overseasWarehouse: bucket.overseasNames.size > 0 ? [...bucket.overseasNames].join('、') : '海外仓',
      domesticQty: bucket.domesticQty,
      domesticWarehouse: bucket.domesticNames.size > 0 ? [...bucket.domesticNames].join('、') : '国内仓',
      dailySales: 0,
      coverDays: totalAvailable > 0 ? 999 : 0,
      alert,
    }
  })

  return {
    rows,
    totals: {
      fbaQty: rows.reduce((sum, row) => sum + row.fbaQty, 0),
      overseasQty: rows.reduce((sum, row) => sum + row.overseasQty, 0),
      domesticQty: rows.reduce((sum, row) => sum + row.domesticQty, 0),
      lowSku: rows.filter(row => row.alert === 'low').length,
      stockoutSku: rows.filter(row => row.alert === 'stockout').length,
    },
  }
}

// 真实接口: GET /api/v1/inventory/warehouses
export async function fetchWarehouses(): Promise<WarehouseRow[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('warehouse:read')

    return projectWarehouses(database().db)
  }

  const rows = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')

  return rows.map(mapWarehouseRow)
}

// 真实接口: POST /api/v1/inventory/warehouses
export async function createWarehouse(input: WarehouseDraft): Promise<Warehouse> {
  if (!isRealModule('inv')) {
    await delay()

    return database().saveWarehouse(input, assertPermission('warehouse:create'))
  }

  const owner = input.code.trim().slice(0, 64)

  const body: Record<string, unknown> = {
    name: input.name.trim(),
    kind: toBackendWarehouseKind(input.kind),
    country: input.country.trim() || 'CN',
  }

  if (owner.length > 0)
    body.owner = owner

  const created = await httpRequest<BackendWarehouse>('POST', '/api/v1/inventory/warehouses', { body })

  return mapWarehouseEntity(created)
}

// 真实接口: PATCH /api/v1/inventory/warehouses/{id}
export async function updateWarehouse(id: string, input: WarehouseDraft): Promise<Warehouse> {
  if (!isRealModule('inv')) {
    await delay()

    return database().saveWarehouse({ ...input, id }, assertPermission('warehouse:write'))
  }

  const warehouses = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
  const target = warehouses.find(item => item.id === id)
  if (!target)
    throw new FlowError('仓库不存在', { code: 'NOT_FOUND', status: 404 })

  const owner = input.code.trim().slice(0, 64)

  const body: Record<string, unknown> = {
    expectedVersion: target.version,
    name: input.name.trim(),
    kind: toBackendWarehouseKind(input.kind),
    country: input.country.trim() || target.country,
  }

  if (owner.length > 0)
    body.owner = owner

  const updated = await httpRequest<BackendWarehouse>(
    'PATCH',
    `/api/v1/inventory/warehouses/${encodeURIComponent(id)}`,
    { body },
  )

  return mapWarehouseEntity(updated)
}

// 真实接口: POST /api/v1/inventory/warehouses/status
export async function changeWarehouseActive(ids: string[], active: boolean): Promise<void> {
  if (!isRealModule('inv')) {
    await delay()
    database().setWarehouseActive(ids, active, assertPermission('warehouse:write'))

    return
  }

  if (ids.length === 0)
    return

  const warehouses = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
  const versionMap = new Map(warehouses.map(item => [item.id, item.version]))

  const versions = ids.map(id => {
    const expectedVersion = versionMap.get(id)
    if (expectedVersion === undefined)
      throw new FlowError('仓库不存在', { code: 'NOT_FOUND', status: 404 })

    return { id, expectedVersion }
  })

  await httpRequest<Record<string, unknown>>('POST', '/api/v1/inventory/warehouses/status', {
    body: {
      ids,
      status: active ? 'active' : 'inactive',
      versions,
    },
  })
}

// 真实接口: GET /api/v1/inventory/balances?kind=
export async function fetchBalances(kind?: 'fba' | 'overseas' | 'domestic'): Promise<BalanceRow[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_ledger:read')

    return projectBalances(database().db, kind)
  }

  const [balances, warehouseMap, skuMap] = await Promise.all([
    fetchAllPages<BackendBalanceItem>('/api/v1/inventory/balances', kind ? { kind } : {}),
    loadWarehouseMap(),
    loadSkuMap(),
  ])

  const mapped = balances.map((item): BalanceRow => {
    const normalizedKind = normalizeDisplayKind(item.warehouseKind)
    const warehouseName = warehouseMap.get(normalizeUuidKey(item.warehouseId))?.name ?? '默认仓库'
    const title = skuMap.get(item.internalSku)?.title ?? item.internalSku

    return {
      id: `${item.warehouseId}:${item.internalSku}:${item.batchId}`,
      warehouseId: item.warehouseId,
      warehouseName,
      kind: normalizedKind,
      internalSku: item.internalSku,
      title,
      onHand: item.balanceQty,
      reserved: 0,
      inTransit: 0,
      unfulfillable: 0,
      available: item.balanceQty,
    }
  })

  if (!kind)
    return mapped

  return mapped.filter(item => item.kind === kind)
}

const MOVEMENT_REASON_ZH: Record<string, string> = {
  purchase_receipt: '采购收货入库',
  sales_order: '销售订单出库',
  sales_return: '销售退货入库',
  purchase_return: '采购退货出库',
  stock_doc: '库存单据变动',
  inbound: '采购入库',
  outbound: '出库发货',
  transfer: '仓库调拨',
  stock_count: '盘点盈亏调整',
  manual_adjust: '手工库存调整',
  shipment: '头程物流出库',
}

function formatMovementReason(refType: string): string {
  const key = refType.trim().toLowerCase()

  return MOVEMENT_REASON_ZH[key] ?? (refType.trim() || '库存变动')
}

function formatMovementRefNo(refId: string): string {
  const trimmed = refId.trim()
  if (!trimmed)
    return '—'

  return isUuidLike(trimmed) ? `DOC-${trimmed.replace(/-/g, '').slice(0, 8).toUpperCase()}` : trimmed
}

// 真实接口: GET /api/v1/inventory/movements
export async function fetchMovements(): Promise<MovementRow[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_ledger:read')

    return projectMovements(database().db)
  }

  const [movements, warehouseMap, lookups] = await Promise.all([
    fetchAllPages<BackendMovementItem>('/api/v1/inventory/movements'),
    loadWarehouseMap(),
    resolveLookupBundle(['users']),
  ])

  return movements.map(item => {
    const rawActor = (item as unknown as Record<string, unknown>).createdBy

    return {
      id: item.id,
      occurredAt: item.postedAt.slice(0, 10),
      warehouseName: warehouseMap.get(normalizeUuidKey(item.warehouseId))?.name ?? '默认仓库',
      internalSku: item.internalSku,
      qtyDelta: item.qtyDelta,
      inTransitDelta: 0,
      reason: formatMovementReason(item.refType),
      refType: item.refType,
      refId: formatMovementRefNo(item.refId),
      createdBy: resolveLabelOrFallback(lookups.users, rawActor, undefined, '系统自动记账'),
    }
  })
}

// 真实接口: GET /api/v1/inventory/docs?docType= 或 GET /api/v1/inventory/counts
export async function fetchStockDocs(
  docType: 'inbound' | 'outbound' | 'transfer' | 'count',
): Promise<StockDocRow[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_entry:read')

    return projectStockDocs(database().db, docType)
  }

  const warehouseMap = await loadWarehouseMap()

  if (docType === 'count') {
    const counts = await fetchAllPages<BackendStockCount>('/api/v1/inventory/counts')

    return counts.map(item => mapStockCountDetail(item, warehouseMap))
  }

  const docs = await fetchAllPages<BackendInventoryDoc>('/api/v1/inventory/docs', { docType })
  const expectedKind = toBackendDocKind(docType)

  return docs
    .filter(item => item.kind === expectedKind)
    .map(item => mapInventoryDocDetail(item, warehouseMap))
}

// 真实接口: GET /api/v1/inventory/docs/{id}（404 回退 GET /api/v1/inventory/counts/{id}）
export async function fetchStockDoc(id: string): Promise<StockDocDetail | null> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_entry:read')

    return projectStockDoc(database().db, id)
  }

  const warehouseMap = await loadWarehouseMap()

  try {
    const doc = await httpRequest<BackendInventoryDoc>(
      'GET',
      `/api/v1/inventory/docs/${encodeURIComponent(id)}`,
    )

    return mapInventoryDocDetail(doc, warehouseMap)
  }
  catch (err: unknown) {
    if (!isNotFoundError(err))
      throw err
  }

  try {
    const count = await httpRequest<BackendStockCount>(
      'GET',
      `/api/v1/inventory/counts/${encodeURIComponent(id)}`,
    )

    return mapStockCountDetail(count, warehouseMap)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }
}

// 真实接口: POST /api/v1/inventory/docs 或 POST /api/v1/inventory/counts
export async function createStockDoc(input: RealStockDocDraft): Promise<StockDoc> {
  if (!isRealModule('inv')) {
    await delay()

    return database().createStockDoc(input, assertPermission('stock_entry:create'))
  }

  const warehouseMap = await loadWarehouseMap()

  if (input.docType === 'count') {
    const created = await httpRequest<BackendStockCount>('POST', '/api/v1/inventory/counts', {
      body: { warehouseId: input.warehouseId },
    })

    return toStockDocEntity(mapStockCountDetail(created, warehouseMap))
  }

  const kind = toBackendDocKind(input.docType)
  let linePayload: Record<string, unknown>

  if (kind === 'in') {
    let amountMinor = typeof input.amountMinor === 'number' && Number.isFinite(input.amountMinor)
      ? Math.max(0, Math.trunc(input.amountMinor))
      : -1

    if (amountMinor < 0) {
      const skuMap = await loadSkuMap()
      const unitCost = skuMap.get(input.internalSku)?.unitCost
      if (unitCost && unitCost.currency.toUpperCase() === 'CNY' && Number.isFinite(unitCost.amountMinor))
        amountMinor = Math.max(0, Math.trunc(unitCost.amountMinor) * input.qty)
      else
        amountMinor = 0
    }

    linePayload = {
      internalSku: input.internalSku,
      qty: input.qty,
      amount: {
        amountMinor,
        currency: 'CNY',
      },
    }
    if (input.batchId && input.batchId.trim().length > 0 && input.batchId !== 'unbatched')
      linePayload.batchId = input.batchId.trim()
  }
  else {
    const batchId = await resolveOutboundBatchId(
      input.warehouseId,
      input.internalSku,
      input.qty,
      input.batchId,
    )

    linePayload = {
      internalSku: input.internalSku,
      qty: input.qty,
      batchId,
    }
  }

  let body: Record<string, unknown>

  if (kind === 'transfer') {
    body = {
      kind,
      sourceWarehouseId: input.warehouseId,
      destinationWarehouseId: input.toWarehouseId ?? '',
      lines: [linePayload],
    }
  }
  else {
    body = {
      kind,
      warehouseId: input.warehouseId,
      lines: [linePayload],
    }
  }

  const created = await httpRequest<BackendInventoryDoc>('POST', '/api/v1/inventory/docs', { body })

  return toStockDocEntity(mapInventoryDocDetail(created, warehouseMap))
}

// 真实接口: POST /api/v1/inventory/docs/{id}/post
export async function completeStockDoc(id: string): Promise<StockDoc> {
  if (!isRealModule('inv')) {
    await delay()

    return database().postDraftDoc(id, assertPermission('stock_entry:write'))
  }

  const [doc, warehouseMap] = await Promise.all([
    httpRequest<BackendInventoryDoc>('GET', `/api/v1/inventory/docs/${encodeURIComponent(id)}`),
    loadWarehouseMap(),
  ])

  const result = await httpRequest<Record<string, unknown>>(
    'POST',
    `/api/v1/inventory/docs/${encodeURIComponent(id)}/post`,
    { body: { expectedVersion: doc.version } },
  )

  if (isRecord(result) && typeof result.kind === 'string')
    return toStockDocEntity(mapInventoryDocDetail(result as unknown as BackendInventoryDoc, warehouseMap))

  const refreshed = await httpRequest<BackendInventoryDoc>(
    'GET',
    `/api/v1/inventory/docs/${encodeURIComponent(id)}`,
  )

  return toStockDocEntity(mapInventoryDocDetail(refreshed, warehouseMap))
}

// 真实接口: POST /api/v1/inventory/transfers/{id}/post
export async function confirmTransfer(id: string): Promise<StockDoc> {
  if (!isRealModule('inv')) {
    await delay()

    return database().postTransfer(id, assertPermission('stock_entry:write'))
  }

  const [doc, warehouseMap] = await Promise.all([
    httpRequest<BackendInventoryDoc>('GET', `/api/v1/inventory/docs/${encodeURIComponent(id)}`),
    loadWarehouseMap(),
  ])

  const result = await httpRequest<Record<string, unknown>>(
    'POST',
    `/api/v1/inventory/transfers/${encodeURIComponent(id)}/post`,
    { body: { expectedVersion: doc.version } },
  )

  if (isRecord(result) && typeof result.kind === 'string')
    return toStockDocEntity(mapInventoryDocDetail(result as unknown as BackendInventoryDoc, warehouseMap))

  const refreshed = await httpRequest<BackendInventoryDoc>(
    'GET',
    `/api/v1/inventory/docs/${encodeURIComponent(id)}`,
  )

  return toStockDocEntity(mapInventoryDocDetail(refreshed, warehouseMap))
}

// 真实接口: PATCH /inventory/counts/{id}/lines -> POST /submit -> POST /post
export async function postStockCount(id: string, actuals: CountActual[]): Promise<StockDoc> {
  if (!isRealModule('inv')) {
    await delay()

    return database().postCount(id, actuals, assertPermission('stock_reconciliation:write'))
  }

  const encodedId = encodeURIComponent(id)
  const warehouseMap = await loadWarehouseMap()

  let current = await httpRequest<BackendStockCount>('GET', `/api/v1/inventory/counts/${encodedId}`)

  if (current.status === 'draft' || current.status === 'counting') {
    const lineInputs = current.lines.map(line => {
      const syntheticId = countLineId(current.id, line.internalSku, line.batchId)
      const matched = actuals.find(item => item.lineId === syntheticId || item.lineId === line.internalSku)
      const countQty = matched ? matched.qtyActual : (line.countQty ?? line.bookQty)

      const entry: Record<string, unknown> = {
        internalSku: line.internalSku,
        countQty,
      }

      if (line.batchId)
        entry.batchId = line.batchId

      return entry
    })

    await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/inventory/counts/${encodedId}/lines`, {
      body: {
        expectedVersion: current.version,
        lines: lineInputs,
      },
    })

    current = await httpRequest<BackendStockCount>('GET', `/api/v1/inventory/counts/${encodedId}`)
  }

  if (current.status === 'counting') {
    const submitResult = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/inventory/counts/${encodedId}/submit`,
      { body: { expectedVersion: current.version } },
    )

    current = await httpRequest<BackendStockCount>('GET', `/api/v1/inventory/counts/${encodedId}`)

    if (
      current.status === 'submitted'
      || (isRecord(submitResult) && submitResult.applied === false)
    )
      return toStockDocEntity(mapStockCountDetail(current, warehouseMap))
  }

  if (current.status === 'approved') {
    await httpRequest<Record<string, unknown>>('POST', `/api/v1/inventory/counts/${encodedId}/post`, {
      body: { expectedVersion: current.version },
    })

    current = await httpRequest<BackendStockCount>('GET', `/api/v1/inventory/counts/${encodedId}`)
  }

  return toStockDocEntity(mapStockCountDetail(current, warehouseMap))
}

// 真实接口: GET /api/v1/inventory/alerts
export async function fetchAlerts(): Promise<AlertRow[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('stock_ledger:read')

    return projectAlerts(database().db)
  }

  const [alerts, warehouseMap] = await Promise.all([
    fetchAllPages<BackendAlertItem>('/api/v1/inventory/alerts'),
    loadWarehouseMap(),
  ])

  return alerts.map(item => ({
    id: item.id,
    warehouseId: item.warehouseId,
    warehouseName: warehouseMap.get(normalizeUuidKey(item.warehouseId))?.name ?? '默认仓库',
    internalSku: item.internalSku,
    kind: item.kind,
    threshold: item.thresholdQty ?? 0,
    onHand: item.currentQty,
    triggeredAt: item.createdAt.slice(0, 10),
    status: item.status,
  }))
}
