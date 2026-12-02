import { UuidLookupMap, resolveLabelOrFallback } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import {
  projectCarriers,
  projectFreightChecks,
  projectRateCards,
  projectShipment,
  projectShipments,
  projectTracking,
} from '@/mocks/project-supply'
import { FlowError } from '@/mocks/services/errors'
import type { CarrierDraft, RateDraft, ShipmentDraft, ShipmentFeeDraft } from '@/mocks/services/logistics'
import type {
  CarrierRow,
  CurrencyCode,
  FreightCheckRow,
  RateCardRow,
  ShipmentDetailView,
  ShipmentRow,
  TimelineItem,
  TrackingRow,
} from '@/types/domain'
import type { Carrier, FreightCheck, Shipment, ShippingRate } from '@/types/entities'
import { FX_TO_USD, minorFromDecimal, toDisplay } from '@/utils/money'

const MAX_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']
const VALID_CHARGE_TYPES = ['freight', 'duty', 'customs', 'port', 'storage', 'accessory'] as const
const POSITIVE_DECIMAL_PATTERN = /^\d+(?:\.\d{1,8})?$/

const SHIPMENTS_ENDPOINT = '/api/v1/logistics/shipments'
const CARRIERS_ENDPOINT = '/api/v1/logistics/carriers'
const RATE_CARDS_ENDPOINT = '/api/v1/logistics/rate-cards'
const TRACKING_ENDPOINT = '/api/v1/logistics/tracking'
const FREIGHT_CHECKS_ENDPOINT = '/api/v1/logistics/fee-checks'
const WAREHOUSES_ENDPOINT = '/api/v1/inventory/warehouses'
const PROC_LOOKUPS_ENDPOINT = '/api/v1/procurement/lookups'
const FX_RATES_ENDPOINT = '/api/v1/finance/fx-rates'
const AUDIT_LOGS_ENDPOINT = '/api/v1/audit/logs'

const PERM_SHIPMENT_READ = 'shipment:read'
const PERM_SHIPMENT_CREATE = 'shipment:create'
const PERM_SHIPMENT_WRITE = 'shipment:write'
const PERM_WAREHOUSE_READ = 'warehouse:read'
const PERM_PO_READ = 'purchase_order:read'
const PERM_REPORT_READ = 'report:read'
const PERM_AUDIT_READ = 'audit_log:read'

const NOT_FOUND_CODE = 'NOT_FOUND'
const VALIDATION_FAILED_CODE = 'VALIDATION_FAILED'

type ChargeType = (typeof VALID_CHARGE_TYPES)[number]
type ChargeBasis = 'chargeable_weight' | 'actual_weight' | 'volume' | 'qty'

interface BackendMoney {
  amountMinor: number
  currency: string
}

interface BackendPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

interface BackendShipmentLine {
  id?: string
  internalSku: string
  qty: number
  batchId?: string | null
}

interface BackendShipmentCharge {
  id?: string
  chargeType: string
  amount: BackendMoney
}

interface BackendShipmentDetail {
  id: string
  no?: string
  version: number
  status: string
  carrierId: string
  originWarehouseId: string
  destinationWarehouseId: string
  lines?: BackendShipmentLine[]
  charges?: BackendShipmentCharge[]
  eta?: string | null
  departedAt?: string | null
  arrivedAt?: string | null
  containerNo?: string | null
  volumetricKg?: string | null
  updatedAt?: string
}

interface BackendShipmentActionResponse {
  id: string
  status: string
  version: number
  approvalId?: string | null
  applied?: boolean
}

interface BackendCarrier {
  id: string
  name: string
  status: string
  version: number
}

interface BackendCarrierStatusResponse {
  id: string
  status: string
  version: number
  updated: number
  items?: BackendCarrier[]
}

export interface BackendRateBand {
  minInclusive: number
  maxExclusive?: number | null
  unitPrice: string
}

interface BackendRateCard {
  id: string
  carrierId: string
  chargeBasis: ChargeBasis
  currency: string
  zone: string
  bands: BackendRateBand[]
  version: number
  createdAt?: string
  updatedAt?: string
}

interface BackendTrackingEvent {
  id: string
  shipmentId: string
  at?: string
  occurredAt?: string
  status: string
  location: string
  tags?: string[]
  description?: string | null
  version: number
}

interface BackendFreightCheck {
  id: string
  shipmentId: string
  expected: BackendMoney
  billed: BackendMoney
  status: string
  resolutionNote?: string | null
  version: number
}

interface BackendFreightCheckSubmitResponse {
  id: string
  status: string
  version: number
  approvalId?: string | null
  applied?: boolean
}

interface BackendWarehouse {
  id: string
  name: string
}

interface BackendLookupItem {
  kind: string
  id: string
  label: string
  value: string
}

interface BackendFxRate {
  period: string
  fromCcy: string
  toCcy: string
  rate: string
}

interface BackendAuditLog {
  id: string
  at: string
  actorType?: string
  actorId?: string | null
  agentId?: string | null
  action: string
  refId?: string | null
  reason?: string | null
}

export type RealShipmentInput = ShipmentDraft & {
  eta?: string
  lines?: Array<{ internalSku: string; qty: number; batchId?: string }>
  chargeCurrency?: CurrencyCode
}

export type RealShipmentFeeInput = ShipmentFeeDraft & {
  rate?: string
  expectedVersion?: number
}

export type RealCarrierInput = CarrierDraft & {
  expectedVersion?: number
}

export type RealRateInput = RateDraft & {
  expectedVersion?: number
  chargeBasis?: ChargeBasis
  bands?: BackendRateBand[]
}

export interface SubmitFreightCheckOptions {
  expectedVersion?: number
  result?: 'matched' | 'disputed'
  comment?: string
  reason?: string
}

const shipmentVersions = new Map<string, number>()
const carrierVersions = new Map<string, number>()
const rateCardVersions = new Map<string, number>()
const freightCheckVersions = new Map<string, number>()

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
}

function normalizeCurrency(raw: unknown): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return 'CNY'
}

function rememberVersion(cache: Map<string, number>, id: string, version: unknown): void {
  if (typeof version === 'number' && Number.isInteger(version) && version >= 0)
    cache.set(id, version)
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

function isNotFoundError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 404 || err.code === NOT_FOUND_CODE)
}

function parseMoneyDisplay(raw: unknown): { amount: number; amountMinor: number; currency: CurrencyCode } {
  if (!isRecord(raw))
    return { amount: 0, amountMinor: 0, currency: 'CNY' }

  const currency = normalizeCurrency(raw.currency)
  const rawMinor = raw.amountMinor
  if (typeof rawMinor !== 'number' || !Number.isFinite(rawMinor))
    return { amount: 0, amountMinor: 0, currency }

  const amountMinor = Math.trunc(rawMinor)

  return {
    amount: toDisplay(amountMinor, currency),
    amountMinor,
    currency,
  }
}

function parseNonNegativeMinor(rawText: string, label: string): number {
  const trimmed = rawText.trim()
  if (!trimmed) {
    throw new FlowError(`请填写${label}`, {
      code: VALIDATION_FAILED_CODE,
      status: 422,
    })
  }

  try {
    const minor = minorFromDecimal(trimmed)
    if (!Number.isSafeInteger(minor) || minor < 0) {
      throw new FlowError(`${label}必须是非负金额`, {
        code: VALIDATION_FAILED_CODE,
        status: 422,
      })
    }

    return minor
  }
  catch (err: unknown) {
    if (err instanceof FlowError)
      throw err

    throw new FlowError(`${label}格式不正确`, {
      code: VALIDATION_FAILED_CODE,
      status: 422,
    })
  }
}

function normalizePositiveDecimal(rawText: string, label: string): string {
  const trimmed = rawText.trim()

  if (!POSITIVE_DECIMAL_PATTERN.test(trimmed) || Number(trimmed) <= 0) {
    throw new FlowError(`${label}必须是大于 0 且最多 8 位小数的正十进制数`, {
      code: VALIDATION_FAILED_CODE,
      status: 422,
    })
  }

  return trimmed
}

function formatDateOnly(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''

  const trimmed = raw.trim()
  if (trimmed.length < 10)
    return trimmed

  return trimmed.slice(0, 10)
}

function formatDateTimeText(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''

  const trimmed = raw.trim()
  if (trimmed.length >= 16)
    return trimmed.slice(0, 16).replace('T', ' ')

  return trimmed
}

function formatShipmentNo(id: string, explicitNo?: unknown): string {
  if (typeof explicitNo === 'string' && explicitNo.trim().length > 0)
    return explicitNo.trim()

  const compact = id.replace(/-/g, '').slice(0, 8).toUpperCase()

  return compact ? `SHP-${compact}` : id
}

function unitToChargeBasis(unit: string): ChargeBasis {
  const normalized = unit.trim().toLowerCase()
  if (normalized === 'actual_weight' || normalized.includes('实重'))
    return 'actual_weight'

  if (normalized === 'volume' || normalized === 'cbm' || normalized === 'm3' || normalized.includes('体积'))
    return 'volume'

  if (normalized === 'qty' || normalized === 'pcs' || normalized === 'piece' || normalized === 'unit' || normalized.includes('件'))
    return 'qty'

  return 'chargeable_weight'
}

function chargeBasisToUnit(basis: ChargeBasis): string {
  if (basis === 'actual_weight')
    return '按实重 (kg)'

  if (basis === 'volume')
    return '按体积 (CBM)'

  if (basis === 'qty')
    return '按件数'

  return '按计费重 (kg)'
}

function formatRateText(value: number): string {
  const fixed = value.toFixed(8).replace(/\.?0+$/, '')

  return fixed.length > 0 ? fixed : '1'
}

function normalizeChargeType(raw: string): ChargeType {
  const cleaned = (raw.trim() || 'freight').toLowerCase()
  if (VALID_CHARGE_TYPES.includes(cleaned as ChargeType))
    return cleaned as ChargeType

  throw new FlowError(`不支持的费用类型：${raw}`, {
    code: VALIDATION_FAILED_CODE,
    status: 422,
  })
}

async function resolveRateToCny(currency: CurrencyCode, explicitRate?: string): Promise<string> {
  if (explicitRate !== undefined && explicitRate.trim().length > 0)
    return normalizePositiveDecimal(explicitRate, '汇率')

  if (canAttemptAuxRead(PERM_REPORT_READ)) {
    try {
      const fxRates = await fetchAllPages<BackendFxRate>(FX_RATES_ENDPOINT)

      const sorted = [...fxRates].sort((left, right) => right.period.localeCompare(left.period))
      const direct = sorted.find(item => item.fromCcy === currency && item.toCcy === 'CNY')
      if (direct && POSITIVE_DECIMAL_PATTERN.test(direct.rate.trim()) && Number(direct.rate) > 0)
        return direct.rate.trim()

      const inverse = sorted.find(item => item.fromCcy === 'CNY' && item.toCcy === currency)
      if (inverse && Number(inverse.rate) > 0)
        return formatRateText(1 / Number(inverse.rate))
    }
    catch {
      // 无汇率表读取权限或暂无配置时回退基准折算汇率
    }
  }

  return formatRateText(FX_TO_USD[currency] / FX_TO_USD.CNY)
}

async function loadCarrierNameMap(): Promise<UuidLookupMap<string>> {
  const map = new UuidLookupMap<string>()

  try {
    const carriers = await fetchAllPages<BackendCarrier>(CARRIERS_ENDPOINT)

    for (const item of carriers) {
      rememberVersion(carrierVersions, item.id, item.version)
      map.set(item.id, item.name)
    }
  }
  catch {
    // 辅助名称查询失败时采用默认中文承运商兜底展示
  }

  return map
}

async function loadWarehouseNameMap(): Promise<UuidLookupMap<string>> {
  const map = new UuidLookupMap<string>()

  if (canAttemptAuxRead(PERM_WAREHOUSE_READ)) {
    try {
      const warehouses = await fetchAllPages<BackendWarehouse>(WAREHOUSES_ENDPOINT)

      for (const item of warehouses)
        map.set(item.id, item.name)

      if (map.entriesList().length > 0)
        return map
    }
    catch {
      // 仓库列表不可读时继续尝试采购下拉数据
    }
  }

  if (canAttemptAuxRead(PERM_PO_READ)) {
    try {
      const lookups = await fetchAllPages<BackendLookupItem>(PROC_LOOKUPS_ENDPOINT)

      for (const item of lookups) {
        if (item.kind === 'warehouse')
          map.set(item.id, item.label)
      }
    }
    catch {
      // 忽略辅助查询失败
    }
  }

  return map
}

async function loadShipmentAuditTimeline(shipmentId: string): Promise<TimelineItem[]> {
  if (!canAttemptAuxRead(PERM_AUDIT_READ))
    return []

  try {
    const response = await httpRequest<BackendPageResponse<BackendAuditLog>>('GET', AUDIT_LOGS_ENDPOINT, {
      query: {
        q: shipmentId,
        page: 1,
        pageSize: 50,
      },
    })

    const logs = Array.isArray(response.items) ? response.items : []

    return logs
      .filter(item => item.refId === shipmentId)
      .map(item => ({
        id: item.id,
        at: formatDateTimeText(item.at),
        title: item.action,
        detail: item.reason || item.action,
        actor: item.agentId || item.actorId || item.actorType || 'system',
      }))
  }
  catch {
    return []
  }
}

const TRACKING_STATUS_ZH: Record<string, string> = {
  planned: '已排期待发运',
  picked_up: '已揽收',
  departed: '已发运启程',
  in_transit: '干线运输中',
  customs_cleared: '已完成清关',
  arrived: '已到港签收',
  delivered: '已派送入仓',
  exception: '物流轨迹异常',
}

function formatTrackingDescription(item: BackendTrackingEvent): string {
  if (typeof item.description === 'string' && item.description.trim().length > 0)
    return item.description.trim()

  const tags = Array.isArray(item.tags) && item.tags.length > 0 ? item.tags.join('、') : ''
  const statusKey = (item.status ?? '').trim().toLowerCase()
  const statusText = TRACKING_STATUS_ZH[statusKey] ?? item.status

  return [statusText, item.location, tags].filter(part => part && part.trim().length > 0).join(' · ')
}

function mapShipmentRow(
  item: BackendShipmentDetail,
  carrierNames: UuidLookupMap<string>,
  warehouseNames: UuidLookupMap<string>,
): ShipmentRow {
  rememberVersion(shipmentVersions, item.id, item.version)

  const lines = Array.isArray(item.lines) ? item.lines : []

  return {
    id: item.id,
    no: formatShipmentNo(item.id, item.no),
    carrierId: item.carrierId,
    carrierName: resolveLabelOrFallback(carrierNames, item.carrierId, undefined, '物流承运商'),
    fromName: resolveLabelOrFallback(warehouseNames, item.originWarehouseId, undefined, '始发仓库'),
    toName: resolveLabelOrFallback(warehouseNames, item.destinationWarehouseId, undefined, '目的仓库'),
    status: item.status,
    departedAt: formatDateOnly(item.departedAt),
    arrivedAt: formatDateOnly(item.arrivedAt),
    skuSummary: lines.map(line => `${line.internalSku} × ${line.qty}`).join('；'),
    containerNo: item.containerNo ?? '',
  }
}

function mapShipmentEntity(item: BackendShipmentDetail): Shipment {
  return {
    id: item.id,
    no: formatShipmentNo(item.id, item.no),
    carrierId: item.carrierId,
    warehouseFrom: item.originWarehouseId,
    warehouseTo: item.destinationWarehouseId,
    status: item.status,
    departedAt: item.departedAt ?? null,
    arrivedAt: item.arrivedAt ?? null,
    containerNo: item.containerNo ?? '',
    volumetricKg: item.volumetricKg ?? '',
  }
}

function mapFreightCheckStatus(backendStatus: string, hasVariance: boolean): string {
  if (backendStatus === 'disputed')
    return 'submitted'

  if (backendStatus === 'matched')
    return 'matched'

  if (backendStatus === 'open')
    return hasVariance ? 'variance' : 'matched'

  return backendStatus
}

function mapFreightCheckRow(
  item: BackendFreightCheck,
  shipmentMap: Map<string, BackendShipmentDetail>,
): FreightCheckRow {
  rememberVersion(freightCheckVersions, item.id, item.version)

  const expected = parseMoneyDisplay(item.expected)
  const billed = parseMoneyDisplay(item.billed)
  const currency = billed.currency || expected.currency
  const varianceMinor = billed.amountMinor - expected.amountMinor
  const shipment = shipmentMap.get(item.shipmentId)

  return {
    id: item.id,
    shipmentId: item.shipmentId,
    shipmentNo: formatShipmentNo(item.shipmentId, shipment?.no),
    billAmount: billed.amount,
    estimateAmount: expected.amount,
    currency,
    variance: toDisplay(varianceMinor, currency),
    status: mapFreightCheckStatus(item.status, varianceMinor !== 0),
  }
}

function extractBandUnitPriceText(band: unknown): string {
  if (!isRecord(band))
    return '0'

  const candidate = band.unitPrice ?? band.unitRate ?? band.unit_price
  if (typeof candidate === 'number' && Number.isFinite(candidate))
    return String(candidate)

  if (typeof candidate === 'string' && candidate.trim().length > 0)
    return candidate.trim()

  return '0'
}

function mapRateCardPrice(bands: BackendRateBand[]): number {
  const firstUnitPrice = extractBandUnitPriceText(bands[0])
  const parsed = Number.parseFloat(firstUnitPrice)

  return Number.isFinite(parsed) ? parsed : 0
}

function mapShippingRateEntity(row: BackendRateCard, validFrom?: string): ShippingRate {
  const firstUnitPrice = extractBandUnitPriceText(row.bands[0])
  let priceMinor = 0

  try {
    priceMinor = minorFromDecimal(firstUnitPrice)
  }
  catch {
    const parsed = Number.parseFloat(firstUnitPrice)

    priceMinor = Number.isFinite(parsed) ? Math.round(parsed * 10000) : 0
  }

  return {
    id: row.id,
    carrierId: row.carrierId,
    dest: row.zone,
    unit: chargeBasisToUnit(row.chargeBasis),
    price: priceMinor,
    currency: normalizeCurrency(row.currency),
    validFrom: validFrom || formatDateOnly(row.updatedAt ?? row.createdAt),
    validTo: null,
  }
}

async function resolveCarrierVersion(id: string, explicitVersion?: number): Promise<number> {
  if (explicitVersion !== undefined)
    return explicitVersion

  const carriers = await fetchAllPages<BackendCarrier>(CARRIERS_ENDPOINT)
  const target = carriers.find(item => item.id === id)

  if (!target) {
    throw new FlowError('承运商不存在', {
      code: NOT_FOUND_CODE,
      status: 404,
    })
  }

  rememberVersion(carrierVersions, target.id, target.version)

  return target.version
}

async function resolveRateCardVersion(id: string, explicitVersion?: number): Promise<number> {
  if (explicitVersion !== undefined)
    return explicitVersion

  const cards = await fetchAllPages<BackendRateCard>(RATE_CARDS_ENDPOINT)
  const target = cards.find(item => item.id === id)

  if (!target) {
    throw new FlowError('运价卡不存在', {
      code: NOT_FOUND_CODE,
      status: 404,
    })
  }

  rememberVersion(rateCardVersions, target.id, target.version)

  return target.version
}

// 真实接口: GET /api/v1/logistics/shipments
export async function fetchShipments(): Promise<ShipmentRow[]> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectShipments(database().db)
  }

  const [shipments, carrierNames, warehouseNames] = await Promise.all([
    fetchAllPages<BackendShipmentDetail>(SHIPMENTS_ENDPOINT),
    loadCarrierNameMap(),
    loadWarehouseNameMap(),
  ])

  return shipments.map(item => mapShipmentRow(item, carrierNames, warehouseNames))
}

// 真实接口: GET /api/v1/logistics/shipments/{id}
export async function fetchShipment(id: string): Promise<ShipmentDetailView | null> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectShipment(database().db, id)
  }

  let detail: BackendShipmentDetail

  try {
    detail = await httpRequest<BackendShipmentDetail>('GET', `${SHIPMENTS_ENDPOINT}/${encodeURIComponent(id)}`)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }

  rememberVersion(shipmentVersions, detail.id, detail.version)

  const [carrierNames, warehouseNames, trackingEvents, timeline] = await Promise.all([
    loadCarrierNameMap(),
    loadWarehouseNameMap(),
    fetchAllPages<BackendTrackingEvent>(TRACKING_ENDPOINT, { q: detail.id }).catch(() => []),
    loadShipmentAuditTimeline(detail.id),
  ])

  const row = mapShipmentRow(detail, carrierNames, warehouseNames)
  const rawLines = Array.isArray(detail.lines) ? detail.lines : []
  const rawCharges = Array.isArray(detail.charges) ? detail.charges : []

  const filteredTracking = trackingEvents
    .filter(item => item.shipmentId === detail.id)
    .map(item => ({
      id: item.id,
      occurredAt: formatDateTimeText(item.occurredAt ?? item.at),
      description: formatTrackingDescription(item),
    }))

  return {
    ...row,
    warehouseFrom: detail.originWarehouseId,
    warehouseTo: detail.destinationWarehouseId,
    volumetricKg: detail.volumetricKg ?? '',
    lines: rawLines.map((line, index) => ({
      id: line.id ?? `${detail.id}-line-${index}`,
      internalSku: line.internalSku,
      qty: line.qty,
    })),
    charges: rawCharges.map((charge, index) => {
      const money = parseMoneyDisplay(charge.amount)

      return {
        id: charge.id ?? `${detail.id}-charge-${index}`,
        chargeType: charge.chargeType,
        amount: money.amount,
        currency: money.currency,
      }
    }),
    tracking: filteredTracking,
    timeline,
    related: [],
  }
}

// 真实接口: POST /api/v1/logistics/shipments
export async function createShipment(input: RealShipmentInput): Promise<Shipment> {
  if (!isRealModule('logi')) {
    await delay()

    return database().createShipment(input, assertPermission(PERM_SHIPMENT_CREATE))
  }

  const chargeText = input.chargeAmount.trim()
  const chargeMinor = chargeText.length > 0 ? parseNonNegativeMinor(chargeText, '头程费用') : 0

  const lines = input.lines && input.lines.length > 0
    ? input.lines
    : [{ internalSku: input.internalSku.trim(), qty: input.qty }]

  const body: Record<string, unknown> = {
    carrierId: input.carrierId.trim(),
    originWarehouseId: input.warehouseFrom.trim(),
    destinationWarehouseId: input.warehouseTo.trim(),
    lines,
  }

  if (input.eta && input.eta.trim().length > 0)
    body.eta = input.eta.trim()

  const created = await httpRequest<BackendShipmentDetail>('POST', SHIPMENTS_ENDPOINT, { body })

  rememberVersion(shipmentVersions, created.id, created.version)

  if (chargeMinor > 0 && canAttemptAuxRead(PERM_SHIPMENT_WRITE)) {
    const currency = normalizeCurrency(input.chargeCurrency ?? 'CNY')

    const chargeItem: Record<string, unknown> = {
      chargeType: 'freight',
      amount: {
        amountMinor: chargeMinor,
        currency,
      },
    }

    if (currency !== 'CNY')
      chargeItem.rate = await resolveRateToCny(currency)

    const chargeResult = await httpRequest<BackendShipmentActionResponse>(
      'POST',
      `${SHIPMENTS_ENDPOINT}/${encodeURIComponent(created.id)}/charges`,
      {
        body: {
          expectedVersion: created.version,
          charges: [chargeItem],
        },
      },
    )

    if (chargeResult.applied !== false)
      rememberVersion(shipmentVersions, created.id, chargeResult.version)
  }

  return mapShipmentEntity(created)
}

// 真实接口: POST /api/v1/logistics/shipments/{id}/charges
export async function saveShipmentFee(input: RealShipmentFeeInput): Promise<Shipment> {
  if (!isRealModule('logi')) {
    await delay()

    return database().saveShipmentFee(input, assertPermission(PERM_SHIPMENT_WRITE))
  }

  const shipmentId = input.shipmentId.trim()
  const chargeType = normalizeChargeType(input.chargeType)
  const amountMinor = parseNonNegativeMinor(input.amount, '费用金额')
  const currency = normalizeCurrency(input.currency)

  const current = await httpRequest<BackendShipmentDetail>(
    'GET',
    `${SHIPMENTS_ENDPOINT}/${encodeURIComponent(shipmentId)}`,
  )

  rememberVersion(shipmentVersions, current.id, current.version)

  const expectedVersion = input.expectedVersion ?? current.version

  const chargeItem: Record<string, unknown> = {
    chargeType,
    amount: {
      amountMinor,
      currency,
    },
  }

  if (currency !== 'CNY')
    chargeItem.rate = await resolveRateToCny(currency, input.rate)

  const result = await httpRequest<BackendShipmentActionResponse>(
    'POST',
    `${SHIPMENTS_ENDPOINT}/${encodeURIComponent(shipmentId)}/charges`,
    {
      body: {
        expectedVersion,
        charges: [chargeItem],
      },
    },
  )

  if (result.applied !== false)
    rememberVersion(shipmentVersions, shipmentId, result.version)

  return mapShipmentEntity({
    ...current,
    status: result.status || current.status,
    version: result.applied === false ? current.version : result.version,
    containerNo: input.containerNo.trim() || current.containerNo,
    volumetricKg: input.volumetricKg.trim() || current.volumetricKg,
  })
}

// 真实接口: GET /api/v1/logistics/carriers
export async function fetchCarriers(): Promise<CarrierRow[]> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectCarriers(database().db)
  }

  const [carriers, rateCards] = await Promise.all([
    fetchAllPages<BackendCarrier>(CARRIERS_ENDPOINT),
    fetchAllPages<BackendRateCard>(RATE_CARDS_ENDPOINT).catch(() => []),
  ])

  const rateCounts = new Map<string, number>()

  for (const card of rateCards) {
    rememberVersion(rateCardVersions, card.id, card.version)
    rateCounts.set(card.carrierId, (rateCounts.get(card.carrierId) ?? 0) + 1)
  }

  return carriers.map(item => {
    rememberVersion(carrierVersions, item.id, item.version)

    return {
      id: item.id,
      name: item.name,
      status: item.status === 'active' ? 'active' : 'disabled',
      rateCount: rateCounts.get(item.id) ?? 0,
    }
  })
}

// 真实接口: POST /api/v1/logistics/carriers
export async function createCarrier(input: CarrierDraft): Promise<Carrier> {
  if (!isRealModule('logi')) {
    await delay()

    return database().saveCarrier(input, assertPermission(PERM_SHIPMENT_CREATE))
  }

  const created = await httpRequest<BackendCarrier>('POST', CARRIERS_ENDPOINT, {
    body: {
      name: input.name.trim(),
    },
  })

  rememberVersion(carrierVersions, created.id, created.version)

  return {
    id: created.id,
    name: created.name,
    active: created.status === 'active',
  }
}

// 真实接口: PATCH /api/v1/logistics/carriers/{id}
export async function updateCarrier(id: string, input: RealCarrierInput): Promise<Carrier> {
  if (!isRealModule('logi')) {
    await delay()

    return database().saveCarrier({ ...input, id }, assertPermission(PERM_SHIPMENT_WRITE))
  }

  const expectedVersion = await resolveCarrierVersion(id, input.expectedVersion)

  const updated = await httpRequest<BackendCarrier>(
    'PATCH',
    `${CARRIERS_ENDPOINT}/${encodeURIComponent(id)}`,
    {
      body: {
        expectedVersion,
        name: input.name.trim(),
      },
    },
  )

  rememberVersion(carrierVersions, updated.id, updated.version)

  return {
    id: updated.id,
    name: updated.name,
    active: updated.status === 'active',
  }
}

// 真实接口: POST /api/v1/logistics/carriers/status
export async function changeCarrierActive(ids: string[], active: boolean): Promise<void> {
  if (!isRealModule('logi')) {
    await delay()
    database().setCarrierActive(ids, active, assertPermission(PERM_SHIPMENT_WRITE))

    return
  }

  const uniqueIds = [...new Set(ids.map(item => item.trim()).filter(item => item.length > 0))]
  if (uniqueIds.length === 0)
    return

  const carriers = await fetchAllPages<BackendCarrier>(CARRIERS_ENDPOINT)
  const versionMap = new Map<string, number>()

  for (const item of carriers) {
    rememberVersion(carrierVersions, item.id, item.version)
    versionMap.set(item.id, item.version)
  }

  const versions = uniqueIds.map(id => {
    const version = versionMap.get(id) ?? carrierVersions.get(id)
    if (version === undefined) {
      throw new FlowError(`承运商不存在：${id}`, {
        code: NOT_FOUND_CODE,
        status: 404,
      })
    }

    return {
      id,
      expectedVersion: version,
    }
  })

  const result = await httpRequest<BackendCarrierStatusResponse>('POST', `${CARRIERS_ENDPOINT}/status`, {
    body: {
      ids: uniqueIds,
      status: active ? 'active' : 'inactive',
      versions,
    },
  })

  if (Array.isArray(result.items)) {
    for (const item of result.items)
      rememberVersion(carrierVersions, item.id, item.version)
  }
}

// 真实接口: GET /api/v1/logistics/rate-cards
export async function fetchRateCards(): Promise<RateCardRow[]> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectRateCards(database().db)
  }

  const [cards, carrierNames] = await Promise.all([
    fetchAllPages<BackendRateCard>(RATE_CARDS_ENDPOINT),
    loadCarrierNameMap(),
  ])

  return cards.map(item => {
    rememberVersion(rateCardVersions, item.id, item.version)

    return {
      id: item.id,
      carrierId: item.carrierId,
      carrierName: resolveLabelOrFallback(carrierNames, item.carrierId, undefined, '物流承运商'),
      dest: item.zone,
      unit: chargeBasisToUnit(item.chargeBasis),
      price: mapRateCardPrice(Array.isArray(item.bands) ? item.bands : []),
      currency: normalizeCurrency(item.currency),
      validFrom: formatDateOnly(item.updatedAt ?? item.createdAt),
      validTo: '',
    }
  })
}

// 真实接口: POST /api/v1/logistics/rate-cards
export async function createRateCard(input: RealRateInput): Promise<ShippingRate> {
  if (!isRealModule('logi')) {
    await delay()

    return database().saveRateCard(input, assertPermission(PERM_SHIPMENT_CREATE))
  }

  const bands = input.bands && input.bands.length > 0
    ? input.bands
    : [{ minInclusive: 0, unitPrice: normalizePositiveDecimal(input.price, '单价') }]

  const created = await httpRequest<BackendRateCard>('POST', RATE_CARDS_ENDPOINT, {
    body: {
      carrierId: input.carrierId.trim(),
      chargeBasis: input.chargeBasis ?? unitToChargeBasis(input.unit),
      currency: normalizeCurrency(input.currency),
      zone: input.dest.trim(),
      bands,
    },
  })

  rememberVersion(rateCardVersions, created.id, created.version)

  return mapShippingRateEntity(created, input.validFrom)
}

// 真实接口: PATCH /api/v1/logistics/rate-cards/{id}
export async function updateRateCard(id: string, input: RealRateInput): Promise<ShippingRate> {
  if (!isRealModule('logi')) {
    await delay()

    return database().saveRateCard({ ...input, id }, assertPermission(PERM_SHIPMENT_WRITE))
  }

  const expectedVersion = await resolveRateCardVersion(id, input.expectedVersion)

  const bands = input.bands && input.bands.length > 0
    ? input.bands
    : [{ minInclusive: 0, unitPrice: normalizePositiveDecimal(input.price, '单价') }]

  const updated = await httpRequest<BackendRateCard>(
    'PATCH',
    `${RATE_CARDS_ENDPOINT}/${encodeURIComponent(id)}`,
    {
      body: {
        expectedVersion,
        chargeBasis: input.chargeBasis ?? unitToChargeBasis(input.unit),
        currency: normalizeCurrency(input.currency),
        zone: input.dest.trim(),
        bands,
      },
    },
  )

  rememberVersion(rateCardVersions, updated.id, updated.version)

  return mapShippingRateEntity(updated, input.validFrom)
}

// 真实接口: GET /api/v1/logistics/tracking
export async function fetchTracking(): Promise<TrackingRow[]> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectTracking(database().db)
  }

  const [events, shipments] = await Promise.all([
    fetchAllPages<BackendTrackingEvent>(TRACKING_ENDPOINT),
    fetchAllPages<BackendShipmentDetail>(SHIPMENTS_ENDPOINT).catch(() => []),
  ])

  const shipmentMap = new Map<string, BackendShipmentDetail>()

  for (const item of shipments) {
    rememberVersion(shipmentVersions, item.id, item.version)
    shipmentMap.set(item.id, item)
  }

  return events.map(item => {
    const shipment = shipmentMap.get(item.shipmentId)

    return {
      id: item.id,
      shipmentId: item.shipmentId,
      shipmentNo: formatShipmentNo(item.shipmentId, shipment?.no),
      occurredAt: formatDateTimeText(item.occurredAt ?? item.at),
      description: formatTrackingDescription(item),
      status: shipment?.status ?? item.status,
    }
  })
}

// 真实接口: GET /api/v1/logistics/fee-checks
export async function fetchFreightChecks(): Promise<FreightCheckRow[]> {
  if (!isRealModule('logi')) {
    await delay()
    assertPermission(PERM_SHIPMENT_READ)

    return projectFreightChecks(database().db)
  }

  const [checks, shipments] = await Promise.all([
    fetchAllPages<BackendFreightCheck>(FREIGHT_CHECKS_ENDPOINT),
    fetchAllPages<BackendShipmentDetail>(SHIPMENTS_ENDPOINT).catch(() => []),
  ])

  const shipmentMap = new Map<string, BackendShipmentDetail>()

  for (const item of shipments) {
    rememberVersion(shipmentVersions, item.id, item.version)
    shipmentMap.set(item.id, item)
  }

  return checks.map(item => mapFreightCheckRow(item, shipmentMap))
}

// 真实接口: POST /api/v1/logistics/fee-checks/{id}/submit
export async function submitFreightCheck(
  id: string,
  options: SubmitFreightCheckOptions = {},
): Promise<FreightCheck> {
  if (!isRealModule('logi')) {
    await delay()

    return database().submitFreightCheck(id, assertPermission(PERM_SHIPMENT_WRITE))
  }

  const checks = await fetchAllPages<BackendFreightCheck>(FREIGHT_CHECKS_ENDPOINT)
  const current = checks.find(item => item.id === id)

  if (!current) {
    throw new FlowError('运费核对单不存在', {
      code: NOT_FOUND_CODE,
      status: 404,
    })
  }

  rememberVersion(freightCheckVersions, current.id, current.version)

  const expected = parseMoneyDisplay(current.expected)
  const billed = parseMoneyDisplay(current.billed)
  const currency = billed.currency || expected.currency
  const expectedVersion = options.expectedVersion ?? current.version
  const defaultResult = billed.amountMinor === expected.amountMinor ? 'matched' : 'disputed'

  const body: Record<string, unknown> = {
    expectedVersion,
    result: options.result ?? defaultResult,
  }

  if (options.comment && options.comment.trim().length > 0)
    body.comment = options.comment.trim()

  if (options.reason && options.reason.trim().length > 0)
    body.reason = options.reason.trim()

  const submitted = await httpRequest<BackendFreightCheckSubmitResponse>(
    'POST',
    `${FREIGHT_CHECKS_ENDPOINT}/${encodeURIComponent(id)}/submit`,
    { body },
  )

  if (submitted.applied !== false)
    rememberVersion(freightCheckVersions, current.id, submitted.version)

  const varianceMinor = billed.amountMinor - expected.amountMinor

  const nextStatus = submitted.applied === false
    ? mapFreightCheckStatus(current.status, varianceMinor !== 0)
    : mapFreightCheckStatus(submitted.status, varianceMinor !== 0)

  return {
    id: current.id,
    shipmentId: current.shipmentId,
    billAmount: billed.amountMinor,
    estimateAmount: expected.amountMinor,
    currency,
    variance: varianceMinor,
    status: nextStatus,
  }
}
