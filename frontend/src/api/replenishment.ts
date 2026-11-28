import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import {
  approveDemandFactor,
  convertReplenishmentLine,
  fetchLatestReplenishmentPlan,
  fetchReplenishmentPlan,
  fetchReplenishmentPlans,
  getReplenishmentFactors,
  proposeDemandFactor,
  runReplenishmentPlan,
  setReplenishmentFreeze,
} from '@/mocks/services/replenishment'
import type {
  ReplenishmentDemandFactor,
  ReplenishmentFactorStatus,
  ReplenishmentPlan,
  ReplenishmentPlanLine,
  ReplenishmentPlanStatus,
  ReplenishmentPlanSummary,
} from '@/types/replenishment'

const MAX_PAGE_SIZE = 200
const DEFAULT_HORIZON_DAYS = 30
const JOB_POLL_INTERVAL_MS = 300
const JOB_POLL_MAX_ATTEMPTS = 20
const FACTOR_VALID_DAYS = 90

interface BackendPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

interface BackendWarehouse {
  id: string
  name: string
  kind: string
  status: string
}

interface BackendSku {
  internalSku: string
  title: string
}

interface BackendSupplier {
  id: string
  name: string
  currency: string
  status: string
}

interface BackendReplenishmentPlanLine {
  id: string
  internalSku: string
  warehouseId: string
  available: number
  safetyStock: number
  leadTimeDays: number
  suggestedQty: number
  roundedQty: number
  frozen: boolean
  convertedPurchaseOrderId: string | null
}

interface BackendReplenishmentPlan {
  id: string
  version: number
  status: string
  createdAt: string
  createdBy: string
  inputHash: string
  lines: BackendReplenishmentPlanLine[]
}

interface BackendJob {
  id: string
  kind: string
  status: string
  progress: number
  error: string | null
  resultRef: string | null
  createdBy: string
  createdAt: string
}

interface BackendDemandFactor {
  id: string
  version: number
  scope: string
  multiplier: string
  validFrom: string
  validTo: string
  status: string
  proposedBy: string
  createdAt: string
  updatedAt: string
  approvedBy?: string
  approvedAt?: string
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
    // 无仓库权限时回退为仓库 ID 展示
  }

  return map
}

async function loadSkuTitleMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()
  if (!canAttemptAuxRead('item:read'))
    return map

  try {
    const rows = await fetchAllPages<BackendSku>('/api/v1/catalog/skus')
    for (const row of rows)
      map.set(row.internalSku, row.title)
  }
  catch {
    // 无商品权限时回退为 SKU 编码展示
  }

  return map
}

function mapPlanStatus(rawStatus: string, lines: BackendReplenishmentPlanLine[]): ReplenishmentPlanStatus {
  if (rawStatus === 'superseded')
    return 'superseded'

  if (lines.some(line => line.convertedPurchaseOrderId !== null)) {
    const allConverted = lines.every(line => line.convertedPurchaseOrderId !== null || line.roundedQty === 0)
    if (allConverted)
      return 'converted'
  }

  if (lines.length > 0 && lines.every(line => line.frozen || line.roundedQty === 0))
    return 'confirmed'

  if (lines.some(line => line.frozen))
    return 'partially_confirmed'

  return 'calculated'
}

function mapPlanLine(
  planId: string,
  createdAt: string,
  line: BackendReplenishmentPlanLine,
  warehouseNames: Map<string, string>,
  skuTitles: Map<string, string>,
): ReplenishmentPlanLine {
  const suggestedQty = line.roundedQty ?? line.suggestedQty
  const warehouseName = warehouseNames.get(line.warehouseId) ?? line.warehouseId
  const skuTitle = skuTitles.get(line.internalSku) ?? line.internalSku

  return {
    id: line.id,
    planId,
    internalSku: line.internalSku,
    skuTitle,
    warehouseId: line.warehouseId,
    warehouseName,
    lineType: 'buy',
    channel: 'sea',
    rawQty: line.suggestedQty,
    suggestedQty,
    frozen: line.frozen,
    prevQty: null,
    deltaQty: 0,
    mustStockoutQty: 0,
    cappedBy: [],
    belowMoq: false,
    forecastStatus: 'ready',
    unitPriceMinor: null,
    currency: 'CNY',
    availableOnHand: line.available,
    reservedQty: 0,
    pendingInspectionQty: 0,
    inTransitQty: 0,
    poOpenQty: 0,
    shipmentOpenQty: 0,
    supply: [
      {
        bucket: 'on_hand',
        label: '可售现货',
        qty: line.available,
        etaDate: createdAt.slice(0, 10),
        refType: 'balance',
        refId: line.warehouseId,
      },
    ],
    demand: {
      avg7: 0,
      avg14: 0,
      avg30: 0,
      validDays30: 30,
      stockoutDays30: 0,
      dailyScaled: 0,
      safetyDays: 14,
      safetyQty: line.safetyStock,
      leadDays: line.leadTimeDays,
      horizonDays: line.leadTimeDays + 14,
      weights: { w7: 5000, w14: 3000, w30: 2000 },
      seasonNum: 1,
      seasonDen: 1,
      promoNum: 1,
      promoDen: 1,
      factorStatus: 'active',
    },
    cartonSize: 1,
    moq: 0,
    maxPurchaseQty: 0,
    capitalCapMinor: 0,
    sourceSuggestionId: line.convertedPurchaseOrderId ? line.id : undefined,
    convertedDraftId: line.convertedPurchaseOrderId ?? undefined,
  }
}

function mapPlan(
  plan: BackendReplenishmentPlan,
  warehouseNames: Map<string, string>,
  skuTitles: Map<string, string>,
): ReplenishmentPlan {
  const rawLines = Array.isArray(plan.lines) ? plan.lines : []

  return {
    id: plan.id,
    versionNo: plan.version,
    runAt: plan.createdAt,
    runBy: plan.createdBy,
    methodVersion: 'replenishment-v1.0',
    weightVersion: 'w7/w14/w30-50/30/20',
    status: mapPlanStatus(plan.status, rawLines),
    inputsHash: plan.inputHash,
    lines: rawLines.map(line => mapPlanLine(plan.id, plan.createdAt, line, warehouseNames, skuTitles)),
    note: plan.status === 'superseded' ? '上一版本：未冻结行可被新版本替代。' : '',
  }
}

function summarizePlan(plan: ReplenishmentPlan): ReplenishmentPlanSummary {
  const { lines, ...rest } = plan

  return {
    ...rest,
    lineCount: lines.length,
    frozenCount: lines.filter(line => line.frozen).length,
    suggestedQty: lines.reduce((sum, line) => sum + line.suggestedQty, 0),
    mustStockoutQty: lines.reduce((sum, line) => sum + line.mustStockoutQty, 0),
  }
}

function parseMultiplierFraction(raw: string): { num: number; den: number } {
  const trimmed = raw.trim()
  const matched = /^(\d+)(?:\.(\d+))?$/.exec(trimmed)
  if (!matched)
    return { num: 1, den: 1 }

  const whole = matched[1]
  const frac = (matched[2] ?? '').replace(/0+$/, '')
  if (frac.length === 0)
    return { num: Number(whole), den: 1 }

  const den = 10 ** Math.min(frac.length, 6)
  const scaledFrac = frac.slice(0, 6).padEnd(Math.min(frac.length, 6), '0')
  const num = Number(whole) * den + Number(scaledFrac)

  return Number.isFinite(num) && num > 0 ? { num, den } : { num: 1, den: 1 }
}

function mapFactorStatus(rawStatus: string): ReplenishmentFactorStatus {
  if (rawStatus === 'approved' || rawStatus === 'active')
    return 'active'
  if (rawStatus === 'rejected')
    return 'rejected'

  return 'proposed'
}

function mapDemandFactor(row: BackendDemandFactor): ReplenishmentDemandFactor {
  const internalSku = row.scope.startsWith('sku:') ? row.scope.slice(4) : row.scope
  const { num, den } = parseMultiplierFraction(row.multiplier)

  return {
    id: row.id,
    internalSku,
    kind: 'season',
    num,
    den,
    status: mapFactorStatus(row.status),
    origin: 'manual',
    proposedById: row.proposedBy,
    proposedByName: row.proposedBy,
    approvedById: row.approvedBy,
    approvedAt: row.approvedAt,
  }
}

function formatUtcDate(date: Date): string {
  return date.toISOString().slice(0, 10)
}

async function resolveDefaultCnySupplierId(explicitSupplierId?: string): Promise<string> {
  if (explicitSupplierId && explicitSupplierId.trim().length > 0)
    return explicitSupplierId.trim()

  if (!canAttemptAuxRead('supplier:read'))
    throw new FlowError('需要 supplier:read 权限以选择采购供应商', { code: 'PERMISSION_DENIED', status: 403 })

  const suppliers = await fetchAllPages<BackendSupplier>('/api/v1/procurement/suppliers')

  const preferred = suppliers.find(item => item.status === 'active' && item.currency === 'CNY')
    ?? suppliers.find(item => item.currency === 'CNY')
    ?? suppliers.find(item => item.status === 'active')

  if (!preferred)
    throw new FlowError('没有可用的 CNY 供应商，请先维护供应商档案', { code: 'VALIDATION_FAILED', status: 422 })

  return preferred.id
}

// 真实接口: GET /api/v1/inventory/replenishment/plans
export async function listReplenishmentPlans(): Promise<ReplenishmentPlanSummary[]> {
  if (!isRealModule('inv'))
    return fetchReplenishmentPlans()

  const [plans, warehouseNames, skuTitles] = await Promise.all([
    fetchAllPages<BackendReplenishmentPlan>('/api/v1/inventory/replenishment/plans'),
    loadWarehouseNameMap(),
    loadSkuTitleMap(),
  ])

  return plans.map(plan => summarizePlan(mapPlan(plan, warehouseNames, skuTitles)))
}

// 真实接口: GET /api/v1/inventory/replenishment/plans/{id}
export async function getReplenishmentPlanById(id: string): Promise<ReplenishmentPlan | undefined> {
  if (!isRealModule('inv'))
    return fetchReplenishmentPlan(id)

  try {
    const [plan, warehouseNames, skuTitles] = await Promise.all([
      httpRequest<BackendReplenishmentPlan>(
        'GET',
        `/api/v1/inventory/replenishment/plans/${encodeURIComponent(id)}`,
      ),
      loadWarehouseNameMap(),
      loadSkuTitleMap(),
    ])

    return mapPlan(plan, warehouseNames, skuTitles)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return undefined

    throw err
  }
}

// 真实接口: GET /api/v1/inventory/replenishment/plans/latest
export async function getLatestReplenishmentPlan(): Promise<ReplenishmentPlan> {
  if (!isRealModule('inv'))
    return fetchLatestReplenishmentPlan()

  const [plan, warehouseNames, skuTitles] = await Promise.all([
    httpRequest<BackendReplenishmentPlan>('GET', '/api/v1/inventory/replenishment/plans/latest'),
    loadWarehouseNameMap(),
    loadSkuTitleMap(),
  ])

  return mapPlan(plan, warehouseNames, skuTitles)
}

// 真实接口: POST /api/v1/inventory/replenishment/plans (202 Job -> 查询 plans/latest)
export async function runPlan(): Promise<ReplenishmentPlan> {
  if (!isRealModule('inv')) {
    await delay()

    return runReplenishmentPlan()
  }

  const warehouses = await fetchAllPages<BackendWarehouse>('/api/v1/inventory/warehouses')

  const warehouseIds = warehouses
    .filter(item => item.status === 'active' && item.kind.toLowerCase() !== 'transit')
    .slice(0, 50)
    .map(item => item.id)

  if (warehouseIds.length === 0)
    throw new FlowError('没有可用的仓库用于运行补货计划', { code: 'VALIDATION_FAILED', status: 422 })

  let job = await httpRequest<BackendJob>('POST', '/api/v1/inventory/replenishment/plans', {
    body: {
      horizonDays: DEFAULT_HORIZON_DAYS,
      warehouseIds,
    },
  })

  for (let attempt = 0; attempt < JOB_POLL_MAX_ATTEMPTS; attempt += 1) {
    if (job.status !== 'queued' && job.status !== 'running')
      break

    await delay(JOB_POLL_INTERVAL_MS)
    job = await httpRequest<BackendJob>('GET', `/api/v1/jobs/${encodeURIComponent(job.id)}`)
  }

  if (job.status === 'failed' || job.status === 'cancelled')
    throw new FlowError(job.error ?? '补货计划计算失败')

  try {
    return await getLatestReplenishmentPlan()
  }
  catch (err: unknown) {
    if (job.resultRef) {
      const byId = await getReplenishmentPlanById(job.resultRef)
      if (byId)
        return byId
    }

    throw err
  }
}

// 真实接口: PATCH /api/v1/inventory/replenishment/plans/{planId}/lines/{lineId}
export async function freezePlanLine(
  planId: string,
  lineId: string,
  frozen: boolean,
): Promise<ReplenishmentPlanLine> {
  if (!isRealModule('inv')) {
    await delay()

    return setReplenishmentFreeze(planId, lineId, frozen)
  }

  const encodedPlanId = encodeURIComponent(planId)
  const encodedLineId = encodeURIComponent(lineId)

  const [currentPlan, warehouseNames, skuTitles] = await Promise.all([
    httpRequest<BackendReplenishmentPlan>('GET', `/api/v1/inventory/replenishment/plans/${encodedPlanId}`),
    loadWarehouseNameMap(),
    loadSkuTitleMap(),
  ])

  const result = await httpRequest<Record<string, unknown>>(
    'PATCH',
    `/api/v1/inventory/replenishment/plans/${encodedPlanId}/lines/${encodedLineId}`,
    {
      body: {
        expectedVersion: currentPlan.version,
        frozen,
      },
    },
  )

  if (isRecord(result) && isRecord(result.line)) {
    return mapPlanLine(
      planId,
      currentPlan.createdAt,
      result.line as unknown as BackendReplenishmentPlanLine,
      warehouseNames,
      skuTitles,
    )
  }

  const refreshed = await getReplenishmentPlanById(planId)
  const matched = refreshed?.lines.find(item => item.id === lineId)
  if (!matched)
    throw new FlowError('找不到补货计划行', { code: 'NOT_FOUND', status: 404 })

  return matched
}

// 真实接口: POST /api/v1/inventory/replenishment/plans/{planId}/lines/{lineId}/convert
export async function convertPlanLine(
  planId: string,
  lineId: string,
  supplierId?: string,
) {
  if (!isRealModule('inv')) {
    await delay()

    return convertReplenishmentLine(planId, lineId)
  }

  const encodedPlanId = encodeURIComponent(planId)
  const encodedLineId = encodeURIComponent(lineId)

  const [currentPlan, resolvedSupplierId, warehouseNames, skuTitles] = await Promise.all([
    httpRequest<BackendReplenishmentPlan>('GET', `/api/v1/inventory/replenishment/plans/${encodedPlanId}`),
    resolveDefaultCnySupplierId(supplierId),
    loadWarehouseNameMap(),
    loadSkuTitleMap(),
  ])

  const result = await httpRequest<Record<string, unknown>>(
    'POST',
    `/api/v1/inventory/replenishment/plans/${encodedPlanId}/lines/${encodedLineId}/convert`,
    {
      body: {
        expectedVersion: currentPlan.version,
        supplierId: resolvedSupplierId,
      },
    },
  )

  const purchaseOrderId = typeof result.purchaseOrderId === 'string' ? result.purchaseOrderId : ''

  let line: ReplenishmentPlanLine | undefined
  if (isRecord(result.line)) {
    line = mapPlanLine(
      planId,
      currentPlan.createdAt,
      result.line as unknown as BackendReplenishmentPlanLine,
      warehouseNames,
      skuTitles,
    )
  }
  else {
    const refreshed = await getReplenishmentPlanById(planId)

    line = refreshed?.lines.find(item => item.id === lineId)
  }

  if (!line)
    throw new FlowError('找不到补货计划行', { code: 'NOT_FOUND', status: 404 })

  return {
    purchase: { id: purchaseOrderId },
    line,
  }
}

// 真实接口: GET /api/v1/inventory/replenishment/demand-factors
export async function listDemandFactors(sku?: string): Promise<ReplenishmentDemandFactor[]> {
  if (!isRealModule('inv')) {
    await delay()
    assertPermission('material_request:read')

    return getReplenishmentFactors(sku)
  }

  const rows = await fetchAllPages<BackendDemandFactor>(
    '/api/v1/inventory/replenishment/demand-factors',
    sku ? { q: sku } : {},
  )

  const mapped = rows.map(mapDemandFactor)
  if (!sku)
    return mapped

  return mapped.filter(item => item.internalSku === sku)
}

// 真实接口: POST /api/v1/inventory/replenishment/demand-factors
export async function proposeFactor(
  internalSku: string,
  _kind: 'season' | 'promo',
  value: string,
): Promise<ReplenishmentDemandFactor> {
  if (!isRealModule('inv')) {
    await delay()

    return proposeDemandFactor(internalSku, _kind, value)
  }

  const multiplier = value.trim()
  if (!/^\d+(?:\.\d{1,8})?$/.test(multiplier) || Number(multiplier) <= 0)
    throw new FlowError('系数请输入大于 0 的数字（最多 8 位小数）', { code: 'VALIDATION_FAILED', status: 422 })

  const today = new Date()
  const validTo = new Date(today.getTime() + FACTOR_VALID_DAYS * 24 * 60 * 60 * 1000)
  const cleanedSku = internalSku.trim()
  const scope = cleanedSku.includes(':') ? cleanedSku : `sku:${cleanedSku}`

  const created = await httpRequest<BackendDemandFactor>(
    'POST',
    '/api/v1/inventory/replenishment/demand-factors',
    {
      body: {
        scope,
        multiplier,
        validFrom: formatUtcDate(today),
        validTo: formatUtcDate(validTo),
      },
    },
  )

  return mapDemandFactor(created)
}

// 真实接口: POST /api/v1/inventory/replenishment/demand-factors/{id}/approve
export async function approveFactor(id: string): Promise<ReplenishmentDemandFactor> {
  if (!isRealModule('inv')) {
    await delay()

    return approveDemandFactor(id)
  }

  const rows = await fetchAllPages<BackendDemandFactor>('/api/v1/inventory/replenishment/demand-factors')
  const target = rows.find(item => item.id === id)

  const body: Record<string, unknown> = {}
  if (target)
    body.expectedVersion = target.version

  const approved = await httpRequest<BackendDemandFactor>(
    'POST',
    `/api/v1/inventory/replenishment/demand-factors/${encodeURIComponent(id)}/approve`,
    { body },
  )

  return mapDemandFactor(approved)
}
