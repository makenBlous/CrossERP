import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, currentActor, delay, readMock } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import type { CurrencyCode } from '@/types/domain'

const MONEY_SCALE = 10000
const DEFAULT_HORIZON_DAYS = 30
const DEFAULT_FEE_RATE_BP = 1500
const DEFAULT_PRICE_MINOR = 100 * MONEY_SCALE
const DEFAULT_UNIT_COST_MINOR = 40 * MONEY_SCALE
const DEFAULT_DAILY_SALES_SCALED = 1 * MONEY_SCALE

const FORBIDDEN_SIMULATE_PREFIXES = ['Voucher.']

const FORBIDDEN_SIMULATE_ACTIONS = new Set([
  'AccountingPeriod.close',
  'AccountingPeriod.reopen',
  'AccountingPeriod.reopen_requests',
  'ExpenseClaim.pay',
  'EmployeeAdvance.pay',
  'EmployeeAdvance.repay',
  'Clearing.submit',
  'Clearing.post',
  'InventoryDoc.post',
  'InventoryDoc.reverse',
  'StockCount.post',
  'PurchaseReceipt.post',
  'OpeningBatch.activate',
  'VatReturn.submit',
  'ExportRebateCase.submit',
  'ExportRebateCase.receive_refund',
])

const FORBIDDEN_SIMULATE_VERBS = new Set([
  'post',
  'pay',
  'repay',
  'close',
  'reverse',
  'void',
  'export',
  'send',
  'activate',
])

export interface TwinMoney {
  amountMinor: number
  currency: CurrencyCode | string
}

export interface TwinOverviewQuery {
  asOf?: string
}

export interface TwinOverview {
  asOf: string
  stores: number
  skus: number
  warehouses: number
  inventory: {
    onHandQty: number
    reservedQty: number
    availableQty: number
    inventoryValue?: TwinMoney
  }
  inTransit: {
    activeShipments: number
    inTransitQty: number
  }
  funds: {
    transactionCount: number
    netBaseAmount: TwinMoney
  }
  employees: {
    activeCount: number
  }
  openDrifts: number
  freshness: {
    latestSnapshotAt: string | null
    latestImportAt: string | null
  }
}

export interface TwinEntityStateQuery {
  asOf?: string
}

export interface TwinEntityState {
  entityType: string
  entityId: string
  asOf: string
  source: string
  version?: number
  changedAt?: string
  state: Record<string, unknown>
}

export interface TwinSyncSourceStatus {
  source: string
  label: string
  frequency: string
  expectedIntervalSeconds: number
  lastSyncAt: string | null
  lagSeconds: number | null
  openDrifts: number
  fidelity: 'aligned' | 'drifted' | string
  configNotice?: string
}

export interface TwinSyncStatus {
  asOf: string
  totalOpenDrifts: number
  sources: TwinSyncSourceStatus[]
}

export type TwinDriftStatus = 'open' | 'resolving' | 'escalated' | 'accepted' | 'closed'

export interface TwinDrift {
  id: string
  handler?: string
  agentAttempts?: number
  assigneeUserId?: string | null
  moneyImpact?: boolean
  entityType: string
  entityId: string
  storeId?: string | null
  warehouseId?: string | null
  field: string
  systemValue?: unknown
  externalValue?: unknown
  externalSource?: string
  detectedAt?: string
  status: TwinDriftStatus | string
  correctionRef?: string | null
  resolutionNote?: string | null
  escalation?: Record<string, unknown> | null
  version?: number
  createdBy?: string | null
  createdAt?: string
  updatedAt?: string
  provenance?: Record<string, unknown> | null
}

export interface TwinDriftsQuery {
  page?: number
  pageSize?: number
  q?: string
  sort?: string
  status?: string
  kind?: string
}

export interface TwinDriftPage {
  items: TwinDrift[]
  page: number
  pageSize: number
  total: number
}

export interface TwinDriftResolveInput {
  note?: string
  reason?: string
  comment?: string
  expectedVersion?: number
  period?: string
  currency?: string
  amount?: string
}

export interface TwinDriftAcceptInput {
  reason?: string
  expectedVersion?: number
  comment?: string
}

export interface TwinDriftEscalateInput {
  reason?: string
  expectedVersion?: number
  assigneeUserId?: string
  attempts?: unknown[]
  evidence?: unknown[]
  suggestion?: unknown
}

export interface TwinDriftActionResult extends TwinDrift {
  draftKind?: string
  draftId?: string
  notificationId?: string
  audit?: Record<string, unknown>
}

export type TwinSnapshotKind = 'daily' | 'period_close' | 'event' | 'manual'

export interface TwinSnapshot {
  id: string
  asOf: string
  kind: TwinSnapshotKind | string
  hash?: string
  scope?: string[]
  state?: Record<string, unknown>
  version?: number
  createdBy?: string | null
  createdAt?: string
  provenance?: Record<string, unknown> | null
}

export interface TwinSnapshotsQuery {
  page?: number
  pageSize?: number
  q?: string
  sort?: string
}

export interface TwinSnapshotPage {
  items: TwinSnapshot[]
  page: number
  pageSize: number
  total: number
}

export interface TwinSnapshotCreateInput {
  label?: string
  note?: string
  kind?: TwinSnapshotKind
  asOf?: string
  scope?: string[]
}

export interface TwinScenarioAssumptions {
  horizonDays?: number
  currency?: string
  dailySalesQty?: string | number
  feeRate?: string | number
  initialCashMinor?: number
  storeId?: string
  warehouseId?: string
  [key: string]: unknown
}

export interface TwinScenarioCreateInput {
  name?: string
  title?: string
  baseSnapshotId?: string | null
  snapshotId?: string | null
  assumptions?: TwinScenarioAssumptions
  [key: string]: unknown
}

export interface TwinScenarioProjection {
  asOf?: string
  currency: string
  horizonDays?: number
  initialStockQty?: number
  addedStockQty?: number
  totalStockQty: number
  dailySalesQty?: string
  avgPrice?: string
  avgUnitCost?: string
  feeRate?: string
  baseCash?: string
  extraCashOutflow?: string
  extraCost?: string
  stockDays: string
  cashMinor: number
  grossProfitMinor: number
  cash: TwinMoney
  grossProfit: TwinMoney
  storeIds?: string[]
  warehouseIds?: string[]
}

export interface TwinScenarioDiffMetrics {
  currency: string
  stockDaysDelta: string
  cashDeltaMinor: number
  grossProfitDeltaMinor: number
  cashDelta: TwinMoney
  grossProfitDelta: TwinMoney
  totalStockQtyDelta: number
}

export interface TwinSimulatedActionRecord {
  actionId: string
  entity?: string
  params: Record<string, unknown>
  simulatedAt?: string
}

export interface TwinScenarioPromotedRef {
  index?: number
  actionId?: string
  entityType: string
  entityId: string
  status?: string
}

export type TwinScenarioStatus = 'draft' | 'simulated' | 'promoted' | 'archived'

export interface TwinScenario {
  id: string
  name: string
  baseSnapshotId: string | null
  status: TwinScenarioStatus | string
  assumptions: Record<string, unknown>
  simulatedActions: TwinSimulatedActionRecord[]
  results: {
    baseline: TwinScenarioProjection
    projected: TwinScenarioProjection
    diff: TwinScenarioDiffMetrics
  }
  promotedRefs?: TwinScenarioPromotedRef[]
  owner?: string
  version: number
  createdAt?: string
  updatedAt?: string
}

export interface TwinScenarioSimulateActionInput {
  actionId: string
  params?: Record<string, unknown>
}

export interface TwinScenarioSimulateInput {
  actions?: TwinScenarioSimulateActionInput[]
  actionId?: string
  params?: Record<string, unknown>
  expectedVersion?: number
  [key: string]: unknown
}

export interface TwinScenarioDiff {
  scenarioId: string
  name: string
  status: TwinScenarioStatus | string
  baseSnapshotId: string | null
  baseline: TwinScenarioProjection
  projected: TwinScenarioProjection
  stockDaysDelta: string
  cashDeltaMinor: number
  grossProfitDeltaMinor: number
  cashDelta: TwinMoney
  grossProfitDelta: TwinMoney
  totalStockQtyDelta: number
  actionCount: number
}

export interface TwinScenarioPromoteInput {
  actionIndexes?: number[]
  comment?: string
  expectedVersion?: number
  [key: string]: unknown
}

export interface TwinScenarioPromoteResult {
  id: string
  status: TwinScenarioStatus | string
  version: number
  approvalId: string | null
  jobId: string | null
  promotedRefs: TwinScenarioPromotedRef[]
  applied: boolean
  auditLogId?: string
}

export interface TwinScenarioArchiveInput {
  comment?: string
  reason?: string
  expectedVersion?: number
  [key: string]: unknown
}

export interface TwinScenarioArchiveResult {
  id: string
  status: TwinScenarioStatus | string
  version: number
  approvalId: string | null
  jobId: string | null
  auditLogId?: string
}

interface MockEntityStateRecord {
  entityType: string
  entityId: string
  permission: string
  version: number
  changedAt: string
  state: Record<string, unknown>
}

interface MockScenarioInternalState {
  horizonDays: number
  currency: string
  initialStockQty: number
  addedStockQty: number
  dailySalesScaled: number
  avgPriceMinor: number
  avgUnitCostMinor: number
  feeRateBp: number
  baseCashMinor: number
  extraCashOutflowMinor: number
  extraCostMinor: number
  asOf: string
}

interface MockScenarioRecord {
  scenario: TwinScenario
  baselineState: MockScenarioInternalState
  projectedState: MockScenarioInternalState
}

const ASSUMPTION_KEYS = [
  'horizonDays',
  'currency',
  'dailySalesQty',
  'feeRate',
  'initialCashMinor',
  'storeId',
  'warehouseId',
] as const

const MOCK_DRIFTS: TwinDrift[] = [
  {
    id: '00000000-0000-4000-8000-00000000d001',
    handler: 'agent',
    agentAttempts: 1,
    assigneeUserId: null,
    moneyImpact: true,
    entityType: 'StockBalance',
    entityId: '00000000-0000-4000-8000-00000000b001',
    storeId: null,
    warehouseId: '00000000-0000-4000-8000-00000000w001',
    field: 'onHand',
    systemValue: 180,
    externalValue: 174,
    externalSource: 'amazon_fba_inventory',
    detectedAt: '2026-10-28T06:00:00+00:00',
    status: 'open',
    correctionRef: null,
    resolutionNote: null,
    escalation: null,
    version: 1,
    createdAt: '2026-10-28T06:00:00+00:00',
    updatedAt: '2026-10-28T06:00:00+00:00',
  },
  {
    id: '00000000-0000-4000-8000-00000000d002',
    handler: 'agent',
    agentAttempts: 0,
    assigneeUserId: null,
    moneyImpact: true,
    entityType: 'Settlement',
    entityId: '00000000-0000-4000-8000-00000000s002',
    storeId: '00000000-0000-4000-8000-00000000a001',
    warehouseId: null,
    field: 'netAmount',
    systemValue: { amountMinor: 125000000, currency: 'USD' },
    externalValue: { amountMinor: 124650000, currency: 'USD' },
    externalSource: 'amazon_settlement',
    detectedAt: '2026-10-28T05:30:00+00:00',
    status: 'open',
    correctionRef: null,
    resolutionNote: null,
    escalation: null,
    version: 1,
    createdAt: '2026-10-28T05:30:00+00:00',
    updatedAt: '2026-10-28T05:30:00+00:00',
  },
  {
    id: '00000000-0000-4000-8000-00000000d003',
    handler: 'admin',
    agentAttempts: 0,
    assigneeUserId: null,
    moneyImpact: false,
    entityType: 'Shipment',
    entityId: '00000000-0000-4000-8000-00000000f001',
    storeId: null,
    warehouseId: '00000000-0000-4000-8000-00000000w001',
    field: 'eta',
    systemValue: '2026-11-02',
    externalValue: '2026-11-04',
    externalSource: 'carrier_tracking',
    detectedAt: '2026-10-27T18:00:00+00:00',
    status: 'open',
    correctionRef: null,
    resolutionNote: null,
    escalation: null,
    version: 1,
    createdAt: '2026-10-27T18:00:00+00:00',
    updatedAt: '2026-10-27T18:00:00+00:00',
  },
]

const MOCK_SNAPSHOTS: TwinSnapshot[] = [
  {
    id: '00000000-0000-4000-8000-000000005001',
    asOf: '2026-10-28T00:00:00+00:00',
    kind: 'daily',
    hash: '9e4d7a108f23c1b04a52e189c02d71055a2e31b4d8c9712f6e1a2b3c4d5e6f01',
    scope: ['stores:all', 'warehouses:all'],
    version: 1,
    createdAt: '2026-10-28T00:00:05+00:00',
    state: {
      asOf: '2026-10-28T00:00:00+00:00',
      currency: 'CNY',
      horizonDays: 30,
      initialStockQty: 1420,
      addedStockQty: 0,
      totalStockQty: 1420,
      stockDays: '35.5000',
      cashMinor: 6420000000,
      grossProfitMinor: 1850000000,
      cash: { amountMinor: 6420000000, currency: 'CNY' },
      grossProfit: { amountMinor: 1850000000, currency: 'CNY' },
      inventoryValue: { amountMinor: 568000000, currency: 'CNY' },
    },
  },
  {
    id: '00000000-0000-4000-8000-000000005002',
    asOf: '2026-09-30T23:59:59+00:00',
    kind: 'period_close',
    hash: '2b8c6e41f3a90d7e11428c59b024e763a19f08c2b7d4e615a2c3d4e5f6a7b8c9',
    scope: ['stores:all', 'warehouses:all'],
    version: 1,
    createdAt: '2026-10-01T00:05:00+00:00',
    state: {
      asOf: '2026-09-30T23:59:59+00:00',
      currency: 'CNY',
      horizonDays: 30,
      initialStockQty: 1280,
      addedStockQty: 0,
      totalStockQty: 1280,
      stockDays: '32.0000',
      cashMinor: 5890000000,
      grossProfitMinor: 1620000000,
      cash: { amountMinor: 5890000000, currency: 'CNY' },
      grossProfit: { amountMinor: 1620000000, currency: 'CNY' },
      inventoryValue: { amountMinor: 512000000, currency: 'CNY' },
    },
  },
]

const MOCK_ENTITY_STATES: MockEntityStateRecord[] = [
  {
    entityType: 'Store',
    entityId: '00000000-0000-4000-8000-00000000a001',
    permission: 'report:read',
    version: 1,
    changedAt: '2026-10-28T00:00:00+00:00',
    state: {
      id: '00000000-0000-4000-8000-00000000a001',
      platform: 'Amazon',
      marketplace: 'US',
      name: 'Amazon US 主店',
      currency: 'USD',
      legalEntity: 'CrossERP US LLC',
      version: 1,
    },
  },
  {
    entityType: 'StockBalance',
    entityId: '00000000-0000-4000-8000-00000000b001',
    permission: 'stock_ledger:read',
    version: 2,
    changedAt: '2026-10-28T06:00:00+00:00',
    state: {
      id: '00000000-0000-4000-8000-00000000b001',
      warehouseId: '00000000-0000-4000-8000-00000000w001',
      internalSku: 'SKU-ANC-01',
      onHand: 180,
      reserved: 20,
      available: 160,
      isSellable: true,
      balanceValue: { amountMinor: 72000000, currency: 'CNY' },
      version: 2,
    },
  },
]

const MOCK_SCENARIOS = new Map<string, MockScenarioRecord>()
let mockSequence = 100

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function nextMockUuid(prefix: string): string {
  mockSequence += 1

  const suffix = String(mockSequence).padStart(12, '0')

  return `00000000-0000-4000-${prefix}-${suffix}`
}

function formatScaled4(scaled: number): string {
  const sign = scaled < 0 ? '-' : ''
  const abs = Math.abs(Math.trunc(scaled))
  const whole = Math.floor(abs / MONEY_SCALE)
  const frac = String(abs % MONEY_SCALE).padStart(4, '0')

  return `${sign}${whole}.${frac}`
}

function parseScaled4(raw: unknown, fieldName: string): number {
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw))
      throw new FlowError(`${fieldName} 必须是有限数值`, { code: 'VALIDATION_FAILED', status: 422 })

    return Math.round(raw * MONEY_SCALE)
  }

  if (typeof raw === 'string') {
    const cleaned = raw.trim()
    if (!/^[+-]?\d+(?:\.\d+)?$/.test(cleaned))
      throw new FlowError(`${fieldName} 数值格式非法`, { code: 'VALIDATION_FAILED', status: 422 })

    const negative = cleaned.startsWith('-')
    const unsigned = cleaned.replace(/^[+-]/, '')
    const [whole, frac = ''] = unsigned.split('.')
    const padded = `${frac}0000`.slice(0, 4)
    const value = Number(whole) * MONEY_SCALE + Number(padded)

    return negative ? -value : value
  }

  throw new FlowError(`${fieldName} 必须是数字或十进制字符串`, { code: 'VALIDATION_FAILED', status: 422 })
}

function sanitizeJsonNoFloat(value: unknown): unknown {
  if (typeof value === 'number') {
    if (!Number.isFinite(value))
      return '0'

    return Number.isInteger(value) ? value : formatScaled4(Math.round(value * MONEY_SCALE))
  }

  if (Array.isArray(value))
    return value.map(sanitizeJsonNoFloat)

  if (isRecord(value)) {
    const result: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(value)) {
      if (v !== undefined)
        result[k] = sanitizeJsonNoFloat(v)
    }

    return result
  }

  return value
}

function evaluateMockProjection(state: MockScenarioInternalState): TwinScenarioProjection {
  const supplyQty = Math.max(0, state.initialStockQty + state.addedStockQty)

  const stockDaysScaled = state.dailySalesScaled > 0
    ? Math.round((supplyQty * MONEY_SCALE * MONEY_SCALE) / state.dailySalesScaled)
    : 0

  const demandScaled = state.dailySalesScaled * state.horizonDays
  const sellableScaled = Math.min(supplyQty * MONEY_SCALE, demandScaled)
  const revenueMinor = Math.round((sellableScaled * state.avgPriceMinor) / (MONEY_SCALE * MONEY_SCALE))
  const platformFeeMinor = Math.round((revenueMinor * state.feeRateBp) / MONEY_SCALE)
  const cogsMinor = Math.round((sellableScaled * state.avgUnitCostMinor) / (MONEY_SCALE * MONEY_SCALE))
  const grossProfitMinor = revenueMinor - platformFeeMinor - cogsMinor - state.extraCostMinor
  const cashMinor = state.baseCashMinor + revenueMinor - platformFeeMinor - state.extraCashOutflowMinor

  return {
    asOf: state.asOf,
    currency: state.currency,
    horizonDays: state.horizonDays,
    initialStockQty: state.initialStockQty,
    addedStockQty: state.addedStockQty,
    totalStockQty: supplyQty,
    dailySalesQty: formatScaled4(state.dailySalesScaled),
    avgPrice: formatScaled4(state.avgPriceMinor),
    avgUnitCost: formatScaled4(state.avgUnitCostMinor),
    feeRate: formatScaled4(state.feeRateBp),
    baseCash: formatScaled4(state.baseCashMinor),
    extraCashOutflow: formatScaled4(state.extraCashOutflowMinor),
    extraCost: formatScaled4(state.extraCostMinor),
    stockDays: formatScaled4(stockDaysScaled),
    cashMinor,
    grossProfitMinor,
    cash: { amountMinor: cashMinor, currency: state.currency },
    grossProfit: { amountMinor: grossProfitMinor, currency: state.currency },
    storeIds: ['00000000-0000-4000-8000-00000000a001'],
    warehouseIds: ['00000000-0000-4000-8000-00000000w001'],
  }
}

function computeMockDiff(
  baseline: TwinScenarioProjection,
  projected: TwinScenarioProjection,
): TwinScenarioDiffMetrics {
  const baseDays = parseScaled4(baseline.stockDays, 'stockDays')
  const projDays = parseScaled4(projected.stockDays, 'stockDays')
  const cashDeltaMinor = projected.cashMinor - baseline.cashMinor
  const grossProfitDeltaMinor = projected.grossProfitMinor - baseline.grossProfitMinor

  return {
    currency: projected.currency,
    stockDaysDelta: formatScaled4(projDays - baseDays),
    cashDeltaMinor,
    grossProfitDeltaMinor,
    cashDelta: { amountMinor: cashDeltaMinor, currency: projected.currency },
    grossProfitDelta: { amountMinor: grossProfitDeltaMinor, currency: projected.currency },
    totalStockQtyDelta: projected.totalStockQty - baseline.totalStockQty,
  }
}

function isForbiddenSimulateAction(actionId: string): boolean {
  if (FORBIDDEN_SIMULATE_PREFIXES.some(prefix => actionId.startsWith(prefix)))
    return true

  if (FORBIDDEN_SIMULATE_ACTIONS.has(actionId))
    return true

  const parts = actionId.split('.')

  return parts.length > 1 && FORBIDDEN_SIMULATE_VERBS.has(parts[1])
}

function buildScenarioCreateBody(input: TwinScenarioCreateInput): Record<string, unknown> {
  const rawName = typeof input.name === 'string'
    ? input.name
    : typeof input.title === 'string'
      ? input.title
      : ''

  const assumptions: Record<string, unknown> = isRecord(input.assumptions)
    ? { ...input.assumptions }
    : {}

  for (const key of ASSUMPTION_KEYS) {
    if (input[key] !== undefined && assumptions[key] === undefined)
      assumptions[key] = input[key]
  }

  const body: Record<string, unknown> = {
    name: rawName.trim(),
    assumptions: sanitizeJsonNoFloat(assumptions),
  }

  const snapshotId = input.baseSnapshotId !== undefined ? input.baseSnapshotId : input.snapshotId
  if (snapshotId !== undefined)
    body.baseSnapshotId = snapshotId

  return body
}

function buildScenarioSimulateBody(input?: TwinScenarioSimulateInput): Record<string, unknown> {
  const rawActions = Array.isArray(input?.actions)
    ? input.actions
    : typeof input?.actionId === 'string'
      ? [{ actionId: input.actionId, params: isRecord(input.params) ? input.params : {} }]
      : []

  const actions = rawActions.map(item => ({
    actionId: String(item.actionId ?? '').trim(),
    params: isRecord(item.params) ? sanitizeJsonNoFloat(item.params) as Record<string, unknown> : {},
  }))

  const body: Record<string, unknown> = { actions }
  if (typeof input?.expectedVersion === 'number' && Number.isInteger(input.expectedVersion))
    body.expectedVersion = input.expectedVersion

  return body
}

function buildScenarioPromoteBody(input?: TwinScenarioPromoteInput): Record<string, unknown> {
  let actionIndexes: number[] = [0]
  if (Array.isArray(input?.actionIndexes))
    actionIndexes = input.actionIndexes.map(idx => Number(idx))
  else if (Array.isArray(input?.indexes))
    actionIndexes = input.indexes.map(idx => Number(idx))
  else if (typeof input?.index === 'number')
    actionIndexes = [input.index]

  const body: Record<string, unknown> = { actionIndexes }

  const comment = typeof input?.comment === 'string'
    ? input.comment
    : typeof input?.note === 'string'
      ? input.note
      : typeof input?.reason === 'string'
        ? input.reason
        : undefined

  if (comment !== undefined)
    body.comment = comment

  if (typeof input?.expectedVersion === 'number' && Number.isInteger(input.expectedVersion))
    body.expectedVersion = input.expectedVersion

  return body
}

function buildScenarioArchiveBody(input?: TwinScenarioArchiveInput): Record<string, unknown> {
  const body: Record<string, unknown> = {}

  const comment = typeof input?.comment === 'string'
    ? input.comment
    : typeof input?.note === 'string'
      ? input.note
      : undefined

  if (comment !== undefined)
    body.comment = comment

  if (typeof input?.reason === 'string')
    body.reason = input.reason

  if (typeof input?.expectedVersion === 'number' && Number.isInteger(input.expectedVersion))
    body.expectedVersion = input.expectedVersion

  return body
}

function sortMockItems<T>(
  items: T[],
  sort: string | undefined,
  getter: (item: T, field: string) => string | number,
): T[] {
  if (!sort || sort.trim().length === 0)
    return items

  const desc = sort.startsWith('-')
  const field = desc ? sort.slice(1) : sort

  return [...items].sort((left, right) => {
    const lv = getter(left, field)
    const rv = getter(right, field)

    const cmp = typeof lv === 'number' && typeof rv === 'number'
      ? lv - rv
      : String(lv).localeCompare(String(rv))

    return desc ? -cmp : cmp
  })
}

function resolveMockDrift(id: string): TwinDrift {
  const found = MOCK_DRIFTS.find(item => item.id === id)
  if (!found)
    throw new FlowError('孪生偏差不存在', { code: 'NOT_FOUND', status: 404 })

  return found
}

function resolveMockScenarioRecord(id: string): MockScenarioRecord {
  const found = MOCK_SCENARIOS.get(id)
  if (!found)
    throw new FlowError('推演场景不存在', { code: 'NOT_FOUND', status: 404 })

  return found
}

function buildMockBaselineState(
  assumptions: Record<string, unknown>,
  baseSnapshot: TwinSnapshot | null,
): MockScenarioInternalState {
  const snapState = isRecord(baseSnapshot?.state) ? baseSnapshot.state : null
  const rawHorizon = assumptions.horizonDays ?? snapState?.horizonDays ?? DEFAULT_HORIZON_DAYS

  const horizonDays = typeof rawHorizon === 'number' && Number.isInteger(rawHorizon) && rawHorizon >= 1 && rawHorizon <= 366
    ? rawHorizon
    : DEFAULT_HORIZON_DAYS

  const rawCurrency = typeof assumptions.currency === 'string' && assumptions.currency.trim().length === 3
    ? assumptions.currency.trim().toUpperCase()
    : typeof snapState?.currency === 'string'
      ? snapState.currency
      : 'CNY'

  const initialStockQty = typeof snapState?.initialStockQty === 'number' ? snapState.initialStockQty : 1420

  const dailySalesScaled = assumptions.dailySalesQty !== undefined
    ? parseScaled4(assumptions.dailySalesQty, 'assumptions.dailySalesQty')
    : DEFAULT_DAILY_SALES_SCALED * 40

  const feeRateBp = assumptions.feeRate !== undefined
    ? parseScaled4(assumptions.feeRate, 'assumptions.feeRate')
    : DEFAULT_FEE_RATE_BP

  const baseCashMinor = typeof assumptions.initialCashMinor === 'number' && Number.isInteger(assumptions.initialCashMinor)
    ? assumptions.initialCashMinor
    : typeof snapState?.cashMinor === 'number'
      ? snapState.cashMinor
      : 6420000000

  return {
    horizonDays,
    currency: rawCurrency,
    initialStockQty,
    addedStockQty: 0,
    dailySalesScaled,
    avgPriceMinor: DEFAULT_PRICE_MINOR,
    avgUnitCostMinor: DEFAULT_UNIT_COST_MINOR,
    feeRateBp,
    baseCashMinor,
    extraCashOutflowMinor: 0,
    extraCostMinor: 0,
    asOf: baseSnapshot?.asOf ?? new Date().toISOString(),
  }
}

// 真实接口(#1): GET /api/v1/twin/overview
export async function fetchTwinOverview(query?: TwinOverviewQuery): Promise<TwinOverview> {
  if (isRealModule('twin')) {
    const queryParams = query?.asOf ? { asOf: query.asOf } : undefined

    return httpRequest<TwinOverview>('GET', '/api/v1/twin/overview', {
      query: queryParams,
    })
  }

  await delay()
  assertPermission('report:read')

  const openDrifts = MOCK_DRIFTS.filter(
    item => item.status === 'open' || item.status === 'escalated' || item.status === 'resolving',
  ).length

  const inventory: TwinOverview['inventory'] = {
    onHandQty: 1420,
    reservedQty: 185,
    availableQty: 1235,
  }

  if (canPermission('sku.cost:read'))
    inventory.inventoryValue = { amountMinor: 568000000, currency: 'CNY' }

  return readMock({
    asOf: query?.asOf ?? new Date().toISOString(),
    stores: 3,
    skus: 18,
    warehouses: 4,
    inventory,
    inTransit: {
      activeShipments: 2,
      inTransitQty: 360,
    },
    funds: {
      transactionCount: 48,
      netBaseAmount: { amountMinor: 6420000000, currency: 'CNY' },
    },
    employees: {
      activeCount: 12,
    },
    openDrifts,
    freshness: {
      latestSnapshotAt: MOCK_SNAPSHOTS[0]?.asOf ?? null,
      latestImportAt: '2026-10-28T06:00:00+00:00',
    },
  })
}

// 真实接口(#2): GET /api/v1/twin/state/{type}/{id}
export async function fetchTwinEntityState(
  entityType: string,
  entityId: string,
  query?: TwinEntityStateQuery,
): Promise<TwinEntityState> {
  if (isRealModule('twin')) {
    const path = `/api/v1/twin/state/${encodeURIComponent(entityType)}/${encodeURIComponent(entityId)}`

    return httpRequest<TwinEntityState>('GET', path, {
      query: query?.asOf ? { asOf: query.asOf } : undefined,
    })
  }

  await delay()

  const found = MOCK_ENTITY_STATES.find(
    item => item.entityType === entityType && item.entityId === entityId,
  )

  if (!found || !canPermission(found.permission))
    throw new FlowError('实体不存在', { code: 'NOT_FOUND', status: 404 })

  const statePayload = cloneJson(found.state)
  if (!canPermission('sku.cost:read') && 'balanceValue' in statePayload)
    delete statePayload.balanceValue

  return readMock({
    entityType: found.entityType,
    entityId: found.entityId,
    asOf: query?.asOf ?? new Date().toISOString(),
    source: query?.asOf ? 'entity_version' : 'current',
    version: query?.asOf ? found.version : undefined,
    changedAt: query?.asOf ? found.changedAt : undefined,
    state: statePayload,
  })
}

// 真实接口(#3): GET /api/v1/twin/sync-status
export async function fetchTwinSyncStatus(): Promise<TwinSyncStatus> {
  if (isRealModule('twin'))
    return httpRequest<TwinSyncStatus>('GET', '/api/v1/twin/sync-status')

  await delay()
  assertPermission('report:read')

  const openDrifts = MOCK_DRIFTS.filter(
    item => item.status === 'open' || item.status === 'escalated' || item.status === 'resolving',
  )

  const countFor = (types: string[]) => openDrifts.filter(d => types.includes(d.entityType)).length

  const sources: TwinSyncSourceStatus[] = [
    {
      source: 'inventory',
      label: '平台与仓储库存',
      frequency: 'daily',
      expectedIntervalSeconds: 86400,
      lastSyncAt: '2026-10-28T06:00:00+00:00',
      lagSeconds: 1800,
      openDrifts: countFor(['StockBalance', 'InventoryPosition', 'Warehouse']),
      fidelity: countFor(['StockBalance', 'InventoryPosition', 'Warehouse']) > 0 ? 'drifted' : 'aligned',
      configNotice: '同步频率为演示默认配置, 真实使用前需核实',
    },
    {
      source: 'logistics',
      label: '头程物流轨迹',
      frequency: 'every_6h',
      expectedIntervalSeconds: 21600,
      lastSyncAt: '2026-10-28T04:00:00+00:00',
      lagSeconds: 9000,
      openDrifts: countFor(['Shipment']),
      fidelity: countFor(['Shipment']) > 0 ? 'drifted' : 'aligned',
      configNotice: '同步频率为演示默认配置, 真实使用前需核实',
    },
    {
      source: 'bank',
      label: '银行资金流水',
      frequency: 'daily',
      expectedIntervalSeconds: 86400,
      lastSyncAt: '2026-10-28T02:00:00+00:00',
      lagSeconds: 16200,
      openDrifts: countFor(['CashTransaction', 'Voucher', 'ExpenseClaim']),
      fidelity: countFor(['CashTransaction', 'Voucher', 'ExpenseClaim']) > 0 ? 'drifted' : 'aligned',
      configNotice: '同步频率为演示默认配置, 真实使用前需核实',
    },
    {
      source: 'orders',
      label: '平台销售订单',
      frequency: 'daily',
      expectedIntervalSeconds: 86400,
      lastSyncAt: '2026-10-28T05:00:00+00:00',
      lagSeconds: 5400,
      openDrifts: countFor(['SalesOrder', 'Listing', 'Sku']),
      fidelity: countFor(['SalesOrder', 'Listing', 'Sku']) > 0 ? 'drifted' : 'aligned',
      configNotice: '同步频率为演示默认配置, 真实使用前需核实',
    },
    {
      source: 'settlements',
      label: '平台结算账单',
      frequency: 'daily',
      expectedIntervalSeconds: 86400,
      lastSyncAt: '2026-10-28T05:30:00+00:00',
      lagSeconds: 3600,
      openDrifts: countFor(['Settlement', 'PurchaseOrder']),
      fidelity: countFor(['Settlement', 'PurchaseOrder']) > 0 ? 'drifted' : 'aligned',
      configNotice: '同步频率为演示默认配置, 真实使用前需核实',
    },
  ]

  return readMock({
    asOf: new Date().toISOString(),
    totalOpenDrifts: openDrifts.length,
    sources,
  })
}

// 真实接口(#4): GET /api/v1/twin/drifts
export async function fetchTwinDrifts(query?: TwinDriftsQuery): Promise<TwinDriftPage> {
  if (isRealModule('twin')) {
    const queryParams: Record<string, string | number | undefined> = {}
    if (query?.page !== undefined)
      queryParams.page = query.page
    if (query?.pageSize !== undefined)
      queryParams.pageSize = query.pageSize
    if (query?.q !== undefined && query.q.length > 0)
      queryParams.q = query.q
    if (query?.sort !== undefined && query.sort.length > 0)
      queryParams.sort = query.sort
    if (query?.status !== undefined && query.status.length > 0)
      queryParams.status = query.status
    if (query?.kind !== undefined && query.kind.length > 0)
      queryParams.kind = query.kind

    const result = await httpRequest<TwinDriftPage>('GET', '/api/v1/twin/drifts', {
      query: Object.keys(queryParams).length > 0 ? queryParams : undefined,
    })

    if (query?.status || query?.kind) {
      const filtered = result.items.filter(item => {
        if (query.status && item.status !== query.status)
          return false

        return !(query.kind && item.entityType !== query.kind)
      })

      return {
        ...result,
        items: filtered,
        total: filtered.length === result.items.length ? result.total : filtered.length,
      }
    }

    return result
  }

  await delay()
  assertPermission('report:read')

  let items = [...MOCK_DRIFTS]

  if (query?.status)
    items = items.filter(item => item.status === query.status)

  if (query?.kind)
    items = items.filter(item => item.entityType === query.kind)

  if (query?.q && query.q.trim().length > 0) {
    const needle = query.q.trim().toLowerCase()

    items = items.filter(item =>
      item.id.toLowerCase().includes(needle)
      || item.entityType.toLowerCase().includes(needle)
      || item.entityId.toLowerCase().includes(needle)
      || item.field.toLowerCase().includes(needle)
      || String(item.externalSource ?? '').toLowerCase().includes(needle)
      || item.status.toLowerCase().includes(needle),
    )
  }

  items = sortMockItems(items, query?.sort, (item, field) => {
    if (field === 'detectedAt')
      return item.detectedAt ?? ''
    if (field === 'status')
      return item.status
    if (field === 'entityType')
      return item.entityType

    return item.id
  })

  const page = Math.max(1, query?.page ?? 1)
  const pageSize = Math.max(1, query?.pageSize ?? 20)
  const start = (page - 1) * pageSize

  return readMock({
    items: items.slice(start, start + pageSize),
    page,
    pageSize,
    total: items.length,
  })
}

// 真实接口(#5): POST /api/v1/twin/drifts/{id}/resolve
export async function resolveTwinDrift(
  id: string,
  input?: TwinDriftResolveInput,
): Promise<TwinDriftActionResult> {
  if (isRealModule('twin')) {
    const body: Record<string, unknown> = {}
    if (input?.expectedVersion !== undefined)
      body.expectedVersion = input.expectedVersion
    if (input?.note !== undefined)
      body.note = input.note
    if (input?.reason !== undefined)
      body.reason = input.reason
    if (input?.comment !== undefined)
      body.comment = input.comment
    if (input?.period !== undefined)
      body.period = input.period
    if (input?.currency !== undefined)
      body.currency = input.currency
    if (input?.amount !== undefined)
      body.amount = input.amount

    return httpRequest<TwinDriftActionResult>('POST', `/api/v1/twin/drifts/${encodeURIComponent(id)}/resolve`, {
      body,
    })
  }

  await delay()
  assertPermission('stock_reconciliation:create')

  const row = resolveMockDrift(id)
  if (input?.expectedVersion !== undefined && row.version !== input.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (row.status !== 'open' && row.status !== 'escalated')
    throw new FlowError('仅 open 或 escalated 状态的孪生偏差可以纠偏', { code: 'ILLEGAL_TRANSITION', status: 409 })

  const note = input?.note ?? input?.reason ?? input?.comment ?? null
  const now = new Date().toISOString()

  row.status = 'resolving'
  row.handler = 'admin'
  row.resolutionNote = note
  row.version = (row.version ?? 1) + 1
  row.updatedAt = now

  let draftKind: string | undefined
  let draftId: string | undefined
  if (!row.moneyImpact) {
    row.correctionRef = `direct:${row.entityType}:${row.entityId}`
  }
  else if (row.entityType === 'StockBalance' || row.entityType === 'InventoryPosition' || row.entityType === 'Warehouse') {
    draftKind = 'StockCount'
    draftId = nextMockUuid('9101')
    row.correctionRef = `StockCount:${draftId}`
  }
  else {
    draftKind = 'Voucher'
    draftId = nextMockUuid('9102')
    row.correctionRef = `Voucher:${draftId}`
  }

  return readMock({
    ...row,
    ...(draftKind ? { draftKind, draftId } : {}),
  })
}

// 真实接口(#6): POST /api/v1/twin/drifts/{id}/accept
export async function acceptTwinDrift(
  id: string,
  input?: TwinDriftAcceptInput,
): Promise<TwinDriftActionResult> {
  if (isRealModule('twin')) {
    const body: Record<string, unknown> = {
      reason: input?.reason ?? '',
    }

    if (input?.expectedVersion !== undefined)
      body.expectedVersion = input.expectedVersion
    if (input?.comment !== undefined)
      body.comment = input.comment

    return httpRequest<TwinDriftActionResult>('POST', `/api/v1/twin/drifts/${encodeURIComponent(id)}/accept`, {
      body,
    })
  }

  await delay()
  assertPermission('stock_reconciliation:approve')

  const reason = (input?.reason ?? '').trim()
  if (!reason)
    throw new FlowError('reason 不能为空', { code: 'VALIDATION_FAILED', status: 422 })

  const row = resolveMockDrift(id)
  if (input?.expectedVersion !== undefined && row.version !== input.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (row.status !== 'open' && row.status !== 'escalated')
    throw new FlowError('仅 open 或 escalated 状态的孪生偏差可以确认接受', { code: 'ILLEGAL_TRANSITION', status: 409 })

  row.status = 'accepted'
  row.handler = 'admin'
  row.resolutionNote = reason
  row.version = (row.version ?? 1) + 1
  row.updatedAt = new Date().toISOString()

  return readMock({ ...row })
}

// 真实接口(#7): POST /api/v1/twin/drifts/{id}/escalate
export async function escalateTwinDrift(
  id: string,
  input?: TwinDriftEscalateInput,
): Promise<TwinDriftActionResult> {
  if (isRealModule('twin')) {
    const body: Record<string, unknown> = {}
    if (input?.expectedVersion !== undefined)
      body.expectedVersion = input.expectedVersion
    if (input?.assigneeUserId !== undefined)
      body.assigneeUserId = input.assigneeUserId
    if (input?.reason !== undefined)
      body.reason = input.reason
    if (input?.attempts !== undefined)
      body.attempts = input.attempts
    if (input?.evidence !== undefined)
      body.evidence = input.evidence
    if (input?.suggestion !== undefined)
      body.suggestion = input.suggestion

    return httpRequest<TwinDriftActionResult>('POST', `/api/v1/twin/drifts/${encodeURIComponent(id)}/escalate`, {
      body,
    })
  }

  await delay()
  assertPermission('stock_reconciliation:create')

  const row = resolveMockDrift(id)
  if (input?.expectedVersion !== undefined && row.version !== input.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (row.status !== 'open')
    throw new FlowError('仅 open 状态的孪生偏差可以转交升级', { code: 'ILLEGAL_TRANSITION', status: 409 })

  const notificationId = nextMockUuid('9201')
  const actor = currentActor()

  row.status = 'escalated'
  row.handler = 'uploader'
  row.assigneeUserId = input?.assigneeUserId ?? actor.userId
  row.agentAttempts = (row.agentAttempts ?? 0) + (input?.attempts?.length ? input.attempts.length : 1)
  row.escalation = {
    notificationId,
    reason: input?.reason ?? null,
    attempts: input?.attempts ?? [],
    evidence: input?.evidence ?? [],
    suggestion: input?.suggestion ?? null,
  }
  row.version = (row.version ?? 1) + 1
  row.updatedAt = new Date().toISOString()

  return readMock({
    ...row,
    notificationId,
  })
}

// 真实接口(#8): GET /api/v1/twin/snapshots
export async function fetchTwinSnapshots(query?: TwinSnapshotsQuery): Promise<TwinSnapshotPage> {
  if (isRealModule('twin')) {
    const queryParams: Record<string, string | number | undefined> = {}
    if (query?.page !== undefined)
      queryParams.page = query.page
    if (query?.pageSize !== undefined)
      queryParams.pageSize = query.pageSize
    if (query?.q !== undefined && query.q.length > 0)
      queryParams.q = query.q
    if (query?.sort !== undefined && query.sort.length > 0)
      queryParams.sort = query.sort

    return httpRequest<TwinSnapshotPage>('GET', '/api/v1/twin/snapshots', {
      query: Object.keys(queryParams).length > 0 ? queryParams : undefined,
    })
  }

  await delay()
  assertPermission('report:read')

  const canReadCost = canPermission('sku.cost:read')
  let items = MOCK_SNAPSHOTS.map(item => {
    const cloned = cloneJson(item)
    if (!canReadCost && isRecord(cloned.state) && 'inventoryValue' in cloned.state)
      delete cloned.state.inventoryValue

    return cloned
  })

  if (query?.q && query.q.trim().length > 0) {
    const needle = query.q.trim().toLowerCase()

    items = items.filter(item =>
      item.id.toLowerCase().includes(needle)
      || String(item.kind).toLowerCase().includes(needle)
      || String(item.hash ?? '').toLowerCase().includes(needle),
    )
  }

  items = sortMockItems(items, query?.sort, (item, field) => {
    if (field === 'asOf')
      return item.asOf
    if (field === 'createdAt')
      return item.createdAt ?? item.asOf
    if (field === 'kind')
      return item.kind

    return item.id
  })

  const page = Math.max(1, query?.page ?? 1)
  const pageSize = Math.max(1, query?.pageSize ?? 20)
  const start = (page - 1) * pageSize

  return readMock({
    items: items.slice(start, start + pageSize),
    page,
    pageSize,
    total: items.length,
  })
}

// 真实接口(#9): POST /api/v1/twin/snapshots
export async function createTwinSnapshot(input?: TwinSnapshotCreateInput): Promise<TwinSnapshot> {
  if (isRealModule('twin')) {
    const body: Record<string, unknown> = {
      kind: input?.kind ?? 'manual',
    }

    if (input?.asOf !== undefined)
      body.asOf = input.asOf
    if (input?.scope !== undefined)
      body.scope = input.scope
    if (input?.label !== undefined)
      body.label = input.label
    if (input?.note !== undefined)
      body.note = input.note

    return httpRequest<TwinSnapshot>('POST', '/api/v1/twin/snapshots', { body })
  }

  await delay()
  assertPermission('report:create')

  const now = new Date().toISOString()
  const asOf = input?.asOf ?? now
  const id = nextMockUuid('5000')
  const baseline = evaluateMockProjection(buildMockBaselineState({}, null))

  const snapshot: TwinSnapshot = {
    id,
    asOf,
    kind: input?.kind ?? 'manual',
    scope: input?.scope ?? ['stores:all', 'warehouses:all'],
    hash: `mock-${id.replaceAll('-', '')}`,
    version: 1,
    createdAt: now,
    state: baseline as unknown as Record<string, unknown>,
  }

  MOCK_SNAPSHOTS.unshift(snapshot)

  return readMock(snapshot)
}

// 真实接口(#10): POST /api/v1/twin/scenarios
export async function createTwinScenario(
  input: TwinScenarioCreateInput | Record<string, unknown>,
): Promise<TwinScenario> {
  const body = buildScenarioCreateBody(input)

  if (isRealModule('twin'))
    return httpRequest<TwinScenario>('POST', '/api/v1/twin/scenarios', { body })

  await delay()
  assertPermission('report:create')

  const name = String(body.name ?? '').trim()
  if (!name)
    throw new FlowError('推演名称不能为空', { code: 'VALIDATION_FAILED', status: 422 })

  const baseSnapshotId = typeof body.baseSnapshotId === 'string' && body.baseSnapshotId.length > 0
    ? body.baseSnapshotId
    : null

  let baseSnapshot: TwinSnapshot | null = null
  if (baseSnapshotId !== null) {
    baseSnapshot = MOCK_SNAPSHOTS.find(item => item.id === baseSnapshotId) ?? null
    if (!baseSnapshot)
      throw new FlowError('基线快照不存在', { code: 'NOT_FOUND', status: 404 })
  }

  const assumptions = isRecord(body.assumptions) ? body.assumptions : {}
  const baselineState = buildMockBaselineState(assumptions, baseSnapshot)
  const projectedState = { ...baselineState }
  const baseline = evaluateMockProjection(baselineState)
  const diff = computeMockDiff(baseline, baseline)
  const now = new Date().toISOString()
  const id = nextMockUuid('6000')

  const scenario: TwinScenario = {
    id,
    name,
    baseSnapshotId,
    status: 'draft',
    assumptions,
    simulatedActions: [],
    results: {
      baseline,
      projected: cloneJson(baseline),
      diff,
    },
    promotedRefs: [],
    owner: currentActor().userId,
    version: 1,
    createdAt: now,
    updatedAt: now,
  }

  MOCK_SCENARIOS.set(id, {
    scenario,
    baselineState,
    projectedState,
  })

  return readMock(scenario)
}

// 真实接口(#11): GET /api/v1/twin/scenarios/{id}
export async function fetchTwinScenario(id: string): Promise<TwinScenario> {
  if (isRealModule('twin'))
    return httpRequest<TwinScenario>('GET', `/api/v1/twin/scenarios/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('report:read')

  return readMock(resolveMockScenarioRecord(id).scenario)
}

// 真实接口(#12): POST /api/v1/twin/scenarios/{id}/simulate
export async function simulateTwinScenario(
  id: string,
  input?: TwinScenarioSimulateInput | Record<string, unknown>,
): Promise<TwinScenario> {
  const body = buildScenarioSimulateBody(input)

  if (isRealModule('twin')) {
    return httpRequest<TwinScenario>('POST', `/api/v1/twin/scenarios/${encodeURIComponent(id)}/simulate`, {
      body,
    })
  }

  await delay()
  assertPermission('report:create')

  const record = resolveMockScenarioRecord(id)
  const { scenario, projectedState } = record

  if (typeof body.expectedVersion === 'number' && scenario.version !== body.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (scenario.status === 'archived' || scenario.status === 'promoted')
    throw new FlowError('推演场景已归档或已转为草稿，只读禁止推演', { code: 'SCENARIO_READ_ONLY', status: 409 })

  const actions = Array.isArray(body.actions) ? body.actions as TwinScenarioSimulateActionInput[] : []
  if (actions.length === 0)
    throw new FlowError('actions 不能为空', { code: 'VALIDATION_FAILED', status: 422 })

  const nextState = { ...projectedState }
  const now = new Date().toISOString()

  for (const item of actions) {
    const actionId = String(item.actionId ?? '').trim()
    if (!actionId)
      throw new FlowError('actionId 不能为空', { code: 'VALIDATION_FAILED', status: 422 })

    if (isForbiddenSimulateAction(actionId))
      throw new FlowError(`推演副本禁止执行写账、过账或付款动作: ${actionId}`, { code: 'SCENARIO_READ_ONLY', status: 409 })

    const params = isRecord(item.params) ? item.params : {}

    if (actionId === 'PurchaseOrder.create' || actionId === 'ReplenishmentPlan.convert' || actionId === 'ReplenishmentPlan.create') {
      const qty = typeof params.qty === 'number' ? Math.max(0, Math.trunc(params.qty)) : 0

      const unitCostMinor = params.unitPrice !== undefined
        ? parseScaled4(params.unitPrice, 'params.unitPrice')
        : nextState.avgUnitCostMinor

      nextState.addedStockQty += qty
      nextState.extraCashOutflowMinor += qty * unitCostMinor
    }
    else if (actionId === 'StockCount.create' || actionId === 'InventoryDoc.create') {
      const deltaQty = typeof params.deltaQty === 'number' ? Math.trunc(params.deltaQty) : 0

      nextState.addedStockQty += deltaQty
    }
    else if (actionId === 'Listing.update' || actionId === 'Listing.create') {
      if (params.price !== undefined)
        nextState.avgPriceMinor = parseScaled4(params.price, 'params.price')
      else if (params.priceDelta !== undefined)
        nextState.avgPriceMinor = Math.max(1, nextState.avgPriceMinor + parseScaled4(params.priceDelta, 'params.priceDelta'))
    }
    else if (actionId === 'DemandFactor.create' && params.multiplier !== undefined) {
      const mulScaled = parseScaled4(params.multiplier, 'params.multiplier')

      nextState.dailySalesScaled = Math.max(1, Math.round((nextState.dailySalesScaled * mulScaled) / MONEY_SCALE))
    }

    scenario.simulatedActions.push({
      actionId,
      entity: actionId.split('.')[0],
      params: cloneJson(params),
      simulatedAt: now,
    })
  }

  record.projectedState = nextState

  const projected = evaluateMockProjection(nextState)
  const diff = computeMockDiff(scenario.results.baseline, projected)

  scenario.status = 'simulated'
  scenario.results = {
    baseline: scenario.results.baseline,
    projected,
    diff,
  }
  scenario.version += 1
  scenario.updatedAt = now

  return readMock(scenario)
}

// 真实接口(#13): GET /api/v1/twin/scenarios/{id}/diff
export async function fetchTwinScenarioDiff(id: string): Promise<TwinScenarioDiff> {
  if (isRealModule('twin'))
    return httpRequest<TwinScenarioDiff>('GET', `/api/v1/twin/scenarios/${encodeURIComponent(id)}/diff`)

  await delay()
  assertPermission('report:read')

  const { scenario } = resolveMockScenarioRecord(id)
  const { baseline, projected, diff } = scenario.results

  return readMock({
    scenarioId: scenario.id,
    name: scenario.name,
    status: scenario.status,
    baseSnapshotId: scenario.baseSnapshotId,
    baseline,
    projected,
    stockDaysDelta: diff.stockDaysDelta,
    cashDeltaMinor: diff.cashDeltaMinor,
    grossProfitDeltaMinor: diff.grossProfitDeltaMinor,
    cashDelta: diff.cashDelta,
    grossProfitDelta: diff.grossProfitDelta,
    totalStockQtyDelta: diff.totalStockQtyDelta,
    actionCount: scenario.simulatedActions.length,
  })
}

// 真实接口(#14): POST /api/v1/twin/scenarios/{id}/promote
export async function promoteTwinScenario(
  id: string,
  input?: TwinScenarioPromoteInput | Record<string, unknown>,
): Promise<TwinScenarioPromoteResult> {
  const body = buildScenarioPromoteBody(input)

  if (isRealModule('twin')) {
    return httpRequest<TwinScenarioPromoteResult>('POST', `/api/v1/twin/scenarios/${encodeURIComponent(id)}/promote`, {
      body,
    })
  }

  await delay()
  assertPermission('report:submit')

  const { scenario } = resolveMockScenarioRecord(id)
  if (typeof body.expectedVersion === 'number' && scenario.version !== body.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (scenario.status === 'archived')
    throw new FlowError('推演场景已归档，禁止转为真实草稿', { code: 'SCENARIO_READ_ONLY', status: 409 })

  if (scenario.status !== 'simulated')
    throw new FlowError('仅已推演状态可转为真实草稿', { code: 'ILLEGAL_TRANSITION', status: 409 })

  const actionIndexes = body.actionIndexes as number[]

  const promotedRefs: TwinScenarioPromotedRef[] = actionIndexes.map(idx => {
    const action = scenario.simulatedActions[idx]
    if (!action)
      throw new FlowError('actionIndexes 包含越界下标', { code: 'VALIDATION_FAILED', status: 422 })

    return {
      index: idx,
      actionId: action.actionId,
      entityType: action.entity ?? action.actionId.split('.')[0],
      entityId: nextMockUuid('7000'),
      status: 'draft',
    }
  })

  scenario.promotedRefs = promotedRefs
  scenario.status = 'promoted'
  scenario.version += 1
  scenario.updatedAt = new Date().toISOString()

  return readMock({
    id: scenario.id,
    status: scenario.status,
    version: scenario.version,
    approvalId: null,
    jobId: null,
    promotedRefs,
    applied: true,
  })
}

// 真实接口(#15): POST /api/v1/twin/scenarios/{id}/archive
export async function archiveTwinScenario(
  id: string,
  input?: TwinScenarioArchiveInput | Record<string, unknown>,
): Promise<TwinScenarioArchiveResult> {
  const body = buildScenarioArchiveBody(input)

  if (isRealModule('twin')) {
    return httpRequest<TwinScenarioArchiveResult>('POST', `/api/v1/twin/scenarios/${encodeURIComponent(id)}/archive`, {
      body,
    })
  }

  await delay()
  assertPermission('report:write')

  const { scenario } = resolveMockScenarioRecord(id)
  if (typeof body.expectedVersion === 'number' && scenario.version !== body.expectedVersion)
    throw new FlowError('实体版本已变化', { code: 'CONFLICT_VERSION', status: 409 })

  if (scenario.status === 'archived')
    throw new FlowError('推演场景已归档，不可重复归档', { code: 'SCENARIO_READ_ONLY', status: 409 })

  if (scenario.status !== 'draft' && scenario.status !== 'simulated')
    throw new FlowError('当前状态的推演场景不能归档', { code: 'ILLEGAL_TRANSITION', status: 409 })

  scenario.status = 'archived'
  scenario.version += 1
  scenario.updatedAt = new Date().toISOString()

  return readMock({
    id: scenario.id,
    status: scenario.status,
    version: scenario.version,
    approvalId: null,
    jobId: null,
  })
}

/** 数字孪生 15 端点路由注册表，供工作台及构建期路由校验引用。 */
export const TWIN_ROUTE_REGISTRY = [
  { key: 'overview', endpoint: '/api/v1/twin/overview', handler: fetchTwinOverview },
  { key: 'entityState', endpoint: '/api/v1/twin/state/{type}/{id}', handler: fetchTwinEntityState },
  { key: 'syncStatus', endpoint: '/api/v1/twin/sync-status', handler: fetchTwinSyncStatus },
  { key: 'drifts', endpoint: '/api/v1/twin/drifts', handler: fetchTwinDrifts },
  { key: 'resolveDrift', endpoint: '/api/v1/twin/drifts/{id}/resolve', handler: resolveTwinDrift },
  { key: 'acceptDrift', endpoint: '/api/v1/twin/drifts/{id}/accept', handler: acceptTwinDrift },
  { key: 'escalateDrift', endpoint: '/api/v1/twin/drifts/{id}/escalate', handler: escalateTwinDrift },
  { key: 'snapshots', endpoint: '/api/v1/twin/snapshots', handler: fetchTwinSnapshots },
  { key: 'createSnapshot', endpoint: '/api/v1/twin/snapshots', handler: createTwinSnapshot },
  { key: 'createScenario', endpoint: '/api/v1/twin/scenarios', handler: createTwinScenario },
  { key: 'scenario', endpoint: '/api/v1/twin/scenarios/{id}', handler: fetchTwinScenario },
  { key: 'simulateScenario', endpoint: '/api/v1/twin/scenarios/{id}/simulate', handler: simulateTwinScenario },
  { key: 'scenarioDiff', endpoint: '/api/v1/twin/scenarios/{id}/diff', handler: fetchTwinScenarioDiff },
  { key: 'promoteScenario', endpoint: '/api/v1/twin/scenarios/{id}/promote', handler: promoteTwinScenario },
  { key: 'archiveScenario', endpoint: '/api/v1/twin/scenarios/{id}/archive', handler: archiveTwinScenario },
] as const
