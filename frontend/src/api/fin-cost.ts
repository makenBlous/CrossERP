import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import {
  type LedgerRow,
  appendAudit,
  approveLandedCost,
  getLandedCost,
  listGrni,
  listLandedCosts,
  listLedger,
  submitLandedCost,
} from '@/mocks/services/fin-cost'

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

interface BackendStockLedgerItem {
  id: string
  postedAt: string
  warehouseId: string
  internalSku: string
  batchId: string | null
  qtyDelta: number
  valueDelta?: BackendMoney | null
  balanceQty: number
  balanceValue?: BackendMoney | null
  refType: string
  refId: string
}

interface BackendWarehouse {
  id: string
  name: string
}

interface BackendBatch {
  id: string
  batchNo: string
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

async function loadWarehouseNameMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()
  if (!canAttemptAuxRead('warehouse:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
    for (const row of rows)
      map.set(row.id, row.name)
  }
  catch {
    // 无仓库读取权限时回退为仓库 ID 展示
  }

  return map
}

async function loadBatchNoMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()
  if (!canAttemptAuxRead('batch:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendBatch>('/api/v1/inventory/batches')
    for (const row of rows)
      map.set(row.id, row.batchNo)
  }
  catch {
    // 无批次读取权限时回退为批次 ID 展示
  }

  return map
}

// 真实接口: GET /api/v1/inventory/stock-ledger
export async function fetchStockLedger(): Promise<LedgerRow[]> {
  if (!isRealModule('inv')) {
    await delay()

    const actor = assertPermission('stock_ledger:read')

    return listLedger(actor)
  }

  const [rows, warehouseNames, batchNos] = await Promise.all([
    fetchAllPages<BackendStockLedgerItem>('/api/v1/inventory/stock-ledger'),
    loadWarehouseNameMap(),
    loadBatchNoMap(),
  ])

  return rows.map((item): LedgerRow => ({
    id: item.id,
    occurredAt: item.postedAt,
    warehouseName: warehouseNames.get(item.warehouseId) ?? item.warehouseId,
    internalSku: item.internalSku,
    batch: item.batchId ? (batchNos.get(item.batchId) ?? item.batchId) : 'unbatched',
    qtyDelta: item.qtyDelta,
    amountDelta: item.valueDelta && typeof item.valueDelta.amountMinor === 'number'
      ? Math.trunc(item.valueDelta.amountMinor)
      : undefined,
    balanceQty: item.balanceQty,
    balanceAmount: item.balanceValue && typeof item.balanceValue.amountMinor === 'number'
      ? Math.trunc(item.balanceValue.amountMinor)
      : undefined,
    valuationMethod: 'moving_average',
    refId: item.refId,
    actorId: '',
  }))
}

export async function fetchLandedCosts() {
  await delay()
  assertPermission('landed_cost_voucher:read')

  return listLandedCosts()
}

export async function fetchLandedCost(id: string) {
  await delay()
  assertPermission('landed_cost_voucher:read')

  return getLandedCost(id)
}

export async function submitLandedCostApproval(id: string) {
  await delay()

  const actor = assertPermission('landed_cost_voucher:submit')
  const result = submitLandedCost(id, actor)

  appendAudit(actor, 'landed_cost.submit', 'landed_cost_voucher', id, `提交到岸成本分摊单 ${id}。`, database().db)
  database().persist()

  return result
}

export async function approveLandedCostVoucher(id: string) {
  await delay()

  const actor = assertPermission('landed_cost_voucher:approve')
  const result = approveLandedCost(id, actor)

  appendAudit(actor, 'landed_cost.approve', 'landed_cost_voucher', id, `批准并过账到岸成本分摊单 ${id}。`, database().db)
  database().persist()

  return result
}

export async function fetchGrniBalances() {
  await delay()
  assertPermission('purchase_receipt:read')

  return listGrni()
}
