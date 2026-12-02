import { UuidLookupMap, isUuidLike, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { decidePendingEntityApproval } from '@/api/_p3-approval'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import {
  type FinCostStatus,
  type GrniRow,
  type LandedCostAllocation,
  type LandedCostVoucher,
  type LedgerRow,
  appendAudit,
  approveLandedCost,
  getLandedCost,
  listGrni,
  listLandedCosts,
  listLedger,
  submitLandedCost,
} from '@/mocks/services/fin-cost'
import type { CurrencyCode } from '@/types/domain'

const MAX_PAGE_SIZE = 200
const CURRENCY_CODES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

export interface CreateLandedCostDraftChargeInput {
  chargeType: 'freight' | 'duty' | 'customs' | 'port' | 'storage' | 'accessory'
  amount: { amountMinor: number; currency: string }
  rate?: string
  rateDate?: string
  basis?: 'chargeable_weight' | 'actual_weight' | 'volume' | 'qty' | 'value' | 'custom'
}

export interface CreateLandedCostDraftLineInput {
  internalSku: string
  batchId?: string
  warehouseId?: string
  weight?: number
  qtyTotal?: number
  qtySold?: number
}

export interface CreateLandedCostDraftInput {
  shipmentId: string
  storeId?: string
  period?: string
  basis?: 'chargeable_weight' | 'actual_weight' | 'volume' | 'qty' | 'value' | 'custom'
  charges?: CreateLandedCostDraftChargeInput[]
  lines?: CreateLandedCostDraftLineInput[]
}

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

function asCurrencyCode(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  const upper = safeText(raw).toUpperCase()
  if (CURRENCY_CODES.includes(upper as CurrencyCode))
    return upper as CurrencyCode

  return fallback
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

async function loadWarehouseNameMap(): Promise<UuidLookupMap<string>> {
  const map = new UuidLookupMap<string>()
  if (!canAttemptAuxRead('warehouse:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')
    for (const row of rows)
      map.set(row.id, row.name)
  }
  catch {
    // 忽略辅助查询失败，采用友好默认名称
  }

  return map
}

async function loadBatchNoMap(): Promise<UuidLookupMap<string>> {
  const map = new UuidLookupMap<string>()
  if (!canAttemptAuxRead('batch:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendBatch>('/api/v1/inventory/batches')
    for (const row of rows)
      map.set(row.id, row.batchNo)
  }
  catch {
    // 忽略辅助查询失败
  }

  return map
}

function mapFinCostStatus(rawStatus: unknown): FinCostStatus {
  const status = safeText(rawStatus).toLowerCase()
  if (status === 'pending' || status === 'posted' || status === 'rejected')
    return status

  return 'draft'
}

function mapDocstatus(rawDocstatus: unknown, status: FinCostStatus): 0 | 1 | 2 {
  if (rawDocstatus === 1)
    return 1

  if (rawDocstatus === 2)
    return 2

  if (rawDocstatus === 0)
    return 0

  return status === 'posted' ? 1 : 0
}

function buildLandedCostTimeline(
  raw: Record<string, unknown>,
  id: string,
  status: FinCostStatus,
  submitterId: string,
  submitterName: string,
): LandedCostVoucher['timeline'] {
  const rawTimeline = Array.isArray(raw.timeline) ? raw.timeline.filter(isRecord) : []
  if (rawTimeline.length > 0) {
    return rawTimeline.map((item, idx) => ({
      id: safeText(item.id, `${id || 'lcv'}-${idx + 1}`),
      at: safeText(item.at),
      title: safeText(item.title),
      detail: safeText(item.detail),
      actorId: safeText(item.actorId),
      actor: safeText(item.actor),
    }))
  }

  const createdAt = safeText(raw.createdAt)
  const updatedAt = safeText(raw.updatedAt) || createdAt

  const entries: LandedCostVoucher['timeline'] = [
    {
      id: `${id || 'lcv'}-created`,
      at: createdAt,
      title: '创建分摊单',
      detail: `分摊单 ${id} 已生成确定性分摊明细。`,
      actorId: submitterId,
      actor: submitterName,
    },
  ]

  if (status !== 'draft') {
    entries.push({
      id: `${id || 'lcv'}-status`,
      at: updatedAt,
      title: status === 'posted' ? '批准并过账' : status === 'pending' ? '提交审批' : '已驳回',
      detail: status === 'posted'
        ? '审批通过，分摊金额已过账至库存与销售成本。'
        : status === 'pending'
          ? '已提交审批，等待财务主管审核。'
          : '审批未通过。',
      actorId: safeText(raw.approvedBy ?? submitterId),
      actor: safeText(raw.approvedByName, submitterName),
    })
  }

  return entries
}

function mapLandedCostVoucher(
  raw: Record<string, unknown>,
  warehouseNames: Map<string, string>,
  batchNos: Map<string, string>,
): LandedCostVoucher {
  const id = safeText(raw.id)
  const status = mapFinCostStatus(raw.status)
  const docstatus = mapDocstatus(raw.docstatus, status)
  const totalCost = isRecord(raw.totalCost) ? raw.totalCost : null

  const rawLines = Array.isArray(raw.lines)
    ? raw.lines.filter(isRecord)
    : Array.isArray(raw.allocations)
      ? raw.allocations.filter(isRecord)
      : []

  const allocations: LandedCostAllocation[] = rawLines.map(line => {
    const warehouseId = safeText(line.warehouseId)
    const batchId = safeText(line.batchId)

    return {
      id: safeText(line.id),
      internalSku: safeText(line.internalSku),
      batch: batchId ? resolveLabelOrFallback(batchNos, batchId, undefined, '常规批次') : '常规批次',
      warehouseName: resolveLabelOrFallback(warehouseNames, warehouseId, line.warehouseName, '默认仓库'),
      chargeableWeight: typeof line.weight === 'number' && Number.isFinite(line.weight)
        ? line.weight
        : typeof line.chargeableWeight === 'number' && Number.isFinite(line.chargeableWeight)
          ? line.chargeableWeight
          : 0,
      amount: moneyMinor(line.allocated ?? line.amount),
      toStock: moneyMinor(line.toStock),
      toCogs: moneyMinor(line.toCogs),
      tailFlag: Boolean(line.tailFlag),
    }
  })

  const submitterId = safeText(raw.submitterId ?? raw.createdBy)
  const submitterName = safeText(raw.submitterName, submitterId || '系统')
  const timeline = buildLandedCostTimeline(raw, id, status, submitterId, submitterName)

  return {
    id,
    no: safeText(raw.no) || `LCV-${id.slice(0, 8).toUpperCase()}`,
    shipmentId: safeText(raw.shipmentId),
    period: safeText(raw.period),
    status,
    docstatus,
    basis: 'chargeable_weight',
    poolAmount: moneyMinor(raw.totalCost ?? raw.poolAmount),
    currency: asCurrencyCode(totalCost?.currency ?? raw.currency, 'CNY'),
    submitterId,
    submitterName,
    approvedById: safeText(raw.approvedById ?? raw.approvedBy) || undefined,
    approvedByName: safeText(raw.approvedByName) || undefined,
    allocations,
    timeline,
  }
}

async function fetchLandedCostDetailRaw(id: string): Promise<Record<string, unknown>> {
  return httpRequest<Record<string, unknown>>(
    'GET',
    `/api/v1/accounting/landed-cost-vouchers/${encodeURIComponent(id)}`,
  )
}

// 真实接口: GET /api/v1/inventory/stock-ledger
export async function fetchStockLedger(): Promise<LedgerRow[]> {
  if (!isRealModule('inv')) {
    await delay()

    const actor = assertPermission('stock_ledger:read')

    return listLedger(actor)
  }

  const [rows, warehouseNames, batchNos, lookups] = await Promise.all([
    fetchAllPages<BackendStockLedgerItem>('/api/v1/inventory/stock-ledger'),
    loadWarehouseNameMap(),
    loadBatchNoMap(),
    resolveLookupBundle(['users']),
  ])

  return rows.map((item): LedgerRow => {
    const rawRef = (item.refId ?? '').trim()
    const formattedRef = !rawRef ? '—' : isUuidLike(rawRef) ? `REF-${rawRef.replace(/-/g, '').slice(0, 8).toUpperCase()}` : rawRef
    const rawActor = (item as unknown as Record<string, unknown>).createdBy ?? (item as unknown as Record<string, unknown>).actorId

    return {
      id: item.id,
      occurredAt: item.postedAt,
      warehouseName: resolveLabelOrFallback(warehouseNames, item.warehouseId, undefined, '默认仓库'),
      internalSku: item.internalSku,
      batch: item.batchId ? resolveLabelOrFallback(batchNos, item.batchId, undefined, '常规批次') : '常规批次',
      qtyDelta: item.qtyDelta,
      amountDelta: item.valueDelta && typeof item.valueDelta.amountMinor === 'number'
        ? Math.trunc(item.valueDelta.amountMinor)
        : undefined,
      balanceQty: item.balanceQty,
      balanceAmount: item.balanceValue && typeof item.balanceValue.amountMinor === 'number'
        ? Math.trunc(item.balanceValue.amountMinor)
        : undefined,
      valuationMethod: 'moving_average',
      refId: formattedRef,
      actorId: resolveLabelOrFallback(lookups.users, rawActor, undefined, '系统成本引擎'),
    }
  })
}

export async function fetchLandedCosts(): Promise<LandedCostVoucher[]> {
  if (isRealModule('gl')) {
    const [rows, warehouseNames, batchNos] = await Promise.all([
      fetchAllPages<Record<string, unknown>>('/api/v1/accounting/landed-cost-vouchers'),
      loadWarehouseNameMap(),
      loadBatchNoMap(),
    ])

    return rows.map(row => mapLandedCostVoucher(row, warehouseNames, batchNos))
  }

  await delay()
  assertPermission('landed_cost_voucher:read')

  return listLandedCosts()
}

export async function fetchLandedCost(id: string): Promise<LandedCostVoucher | null> {
  if (isRealModule('gl')) {
    try {
      const [row, warehouseNames, batchNos] = await Promise.all([
        fetchLandedCostDetailRaw(id),
        loadWarehouseNameMap(),
        loadBatchNoMap(),
      ])

      return mapLandedCostVoucher(row, warehouseNames, batchNos)
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()
  assertPermission('landed_cost_voucher:read')

  return getLandedCost(id)
}

export async function createLandedCostDraft(input: CreateLandedCostDraftInput): Promise<LandedCostVoucher> {
  if (isRealModule('gl')) {
    const body: Record<string, unknown> = {
      shipmentId: input.shipmentId,
    }

    if (input.storeId !== undefined)
      body.storeId = input.storeId

    if (input.period !== undefined)
      body.period = input.period

    if (input.basis !== undefined)
      body.basis = input.basis

    if (input.charges !== undefined)
      body.charges = input.charges

    if (input.lines !== undefined)
      body.lines = input.lines

    const [created, warehouseNames, batchNos] = await Promise.all([
      httpRequest<Record<string, unknown>>('POST', '/api/v1/accounting/landed-cost-vouchers', { body }),
      loadWarehouseNameMap(),
      loadBatchNoMap(),
    ])

    return mapLandedCostVoucher(created, warehouseNames, batchNos)
  }

  await delay()

  const actor = assertPermission('landed_cost_voucher:create')
  const totalMinor = (input.charges ?? []).reduce((sum, item) => sum + item.amount.amountMinor, 0)

  return {
    id: `lcv-${Date.now()}`,
    no: `LCV-${String(Date.now()).slice(-6)}`,
    shipmentId: input.shipmentId,
    period: input.period ?? new Date().toISOString().slice(0, 7),
    status: 'draft',
    docstatus: 0,
    basis: 'chargeable_weight',
    poolAmount: totalMinor,
    currency: 'CNY',
    submitterId: actor.userId,
    submitterName: actor.name,
    allocations: [],
    timeline: [
      {
        id: `tl-${Date.now()}`,
        at: actor.at,
        title: '创建草稿',
        detail: '按计费重创建到岸成本分摊单草稿。',
        actorId: actor.userId,
        actor: actor.name,
      },
    ],
  }
}

export async function submitLandedCostApproval(id: string): Promise<LandedCostVoucher> {
  if (isRealModule('gl')) {
    const current = await fetchLandedCostDetailRaw(id)
    const body: Record<string, unknown> = {}
    if (typeof current.version === 'number' && Number.isFinite(current.version))
      body.expectedVersion = current.version

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/accounting/landed-cost-vouchers/${encodeURIComponent(id)}/submit`,
      { body },
    )

    const [updated, warehouseNames, batchNos] = await Promise.all([
      fetchLandedCostDetailRaw(id),
      loadWarehouseNameMap(),
      loadBatchNoMap(),
    ])

    return mapLandedCostVoucher(updated, warehouseNames, batchNos)
  }

  await delay()

  const actor = assertPermission('landed_cost_voucher:submit')
  const result = submitLandedCost(id, actor)

  appendAudit(actor, 'landed_cost.submit', 'landed_cost_voucher', id, `提交到岸成本分摊单 ${id}。`, database().db)
  database().persist()

  return result
}

export async function approveLandedCostVoucher(id: string): Promise<LandedCostVoucher> {
  if (isRealModule('gl')) {
    const [current, warehouseNames, batchNos] = await Promise.all([
      fetchLandedCostDetailRaw(id),
      loadWarehouseNameMap(),
      loadBatchNoMap(),
    ])

    if (safeText(current.status).toLowerCase() === 'posted')
      return mapLandedCostVoucher(current, warehouseNames, batchNos)

    await decidePendingEntityApproval({
      targetId: id,
      targetTypes: ['LandedCostVoucher', 'landed_cost_voucher'],
      approvalIdHint: safeText(current.approvalId) || undefined,
      decision: 'approve',
      entityLabel: '到岸成本分摊单',
    })

    const updated = await fetchLandedCostDetailRaw(id)

    return mapLandedCostVoucher(updated, warehouseNames, batchNos)
  }

  await delay()

  const actor = assertPermission('landed_cost_voucher:approve')
  const result = approveLandedCost(id, actor)

  appendAudit(actor, 'landed_cost.approve', 'landed_cost_voucher', id, `批准并过账到岸成本分摊单 ${id}。`, database().db)
  database().persist()

  return result
}

export async function fetchGrniBalances(): Promise<GrniRow[]> {
  if (isRealModule('gl')) {
    const [items, bundle] = await Promise.all([
      fetchAllPages<Record<string, unknown>>('/api/v1/accounting/grni'),
      resolveLookupBundle(['suppliers']),
    ])

    return items.map((item): GrniRow => {
      const statusRaw = safeText(item.status).toLowerCase()

      const status: GrniRow['status'] = statusRaw === 'cleared'
        ? 'cleared'
        : statusRaw === 'partial'
          ? 'partial'
          : 'open'

      return {
        id: safeText(item.id ?? item.receiptId),
        receiptNo: safeText(item.receiptNo ?? item.receiptId ?? item.id),
        supplier: resolveLabelOrFallback(bundle.suppliers, item.supplierId, item.supplierName, '合作供应商'),
        receivedAt: safeText(item.occurredAt ?? item.receivedAt).slice(0, 10),
        estimatedAmount: moneyMinor(item.estimatedAmount),
        invoicedAmount: moneyMinor(item.invoicedAmount),
        balanceAmount: moneyMinor(item.balanceAmount),
        offsetProgress: typeof item.offsetProgress === 'number' && Number.isFinite(item.offsetProgress)
          ? item.offsetProgress
          : 0,
        status,
        nextAction: safeText(item.nextAction) || (
          status === 'cleared'
            ? '已完成票到冲暂估'
            : status === 'partial'
              ? '等待剩余采购发票冲销'
              : '等待采购发票到达'
        ),
      }
    })
  }

  await delay()
  assertPermission('purchase_receipt:read')

  return listGrni()
}
