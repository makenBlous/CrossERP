import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, readMock } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { type AllocationShare, adsCampaigns, adsImportRows, adsPerformance, allocationRows, recordAdImport, saveAllocation } from '@/mocks/services/finance'
import type { CurrencyCode } from '@/types/domain'
import { minorFromDecimal, toDisplay } from '@/utils/money'

const MAX_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

const campaignVersionCache = new Map<string, number>()

interface StoreMeta {
  id: string
  name: string
  platform: string
  currency: CurrencyCode
}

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

function isAuxAccessFallbackError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 403 || err.status === 404 || err.code === 'FORBIDDEN' || err.code === 'DATA_SCOPE_DENIED')
}

function normalizeCurrency(raw: unknown, fallback: CurrencyCode = 'USD'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function parseMinorNumber(raw: unknown): number {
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

function parseMoneyMinor(raw: unknown, fallbackCurrency: CurrencyCode = 'USD'): { amountMinor: number; currency: CurrencyCode } {
  if (isRecord(raw)) {
    const currency = raw.currency !== undefined ? normalizeCurrency(raw.currency, fallbackCurrency) : fallbackCurrency
    if (raw.amountMinor !== undefined)
      return { amountMinor: parseMinorNumber(raw.amountMinor), currency }

    return { amountMinor: 0, currency }
  }

  if (typeof raw === 'number' && Number.isFinite(raw))
    return { amountMinor: Math.trunc(raw), currency: fallbackCurrency }

  if (typeof raw === 'string' && raw.trim().length > 0)
    return { amountMinor: parseMinorNumber(raw), currency: fallbackCurrency }

  return { amountMinor: 0, currency: fallbackCurrency }
}

function formatImportedAt(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''

  const trimmed = raw.trim()
  if (trimmed.length >= 16 && trimmed.includes('T'))
    return `${trimmed.slice(0, 10)} ${trimmed.slice(11, 16)}`

  return trimmed
}

function normalizeAdImportStatus(rawStatus: unknown): string {
  const status = String(rawStatus ?? 'success').trim().toLowerCase()
  if (status === 'projected' || status === 'succeeded')
    return 'success'

  return status || 'success'
}

/** 将后端 0..1 十进制比例字符串精确乘 100 转为整数百分比，避免浮点误差。 */
function ratioStringToPercent(rawRatio: unknown): number {
  const text = String(rawRatio ?? '0').trim()
  if (!/^\d+(?:\.\d+)?$/.test(text))
    return 0

  const [wholePart, fracPart = ''] = text.split('.')
  const paddedFrac = `${fracPart}000`.slice(0, 3)
  const base = Number(wholePart) * 100 + Number(paddedFrac.slice(0, 2))
  const roundUp = Number(paddedFrac[2]) >= 5 ? 1 : 0

  return base + roundUp
}

/** 将整数百分比（1..100）格式化为后端要求的 0..1 四位小数字符串（严禁传 number）。 */
function percentToRatioString(percent: number): string {
  const whole = Math.floor(percent / 100)
  const frac = String(percent % 100).padStart(2, '0')

  return `${whole}.${frac}00`
}

function defaultAllocationPeriod(): string {
  return new Date().toISOString().slice(0, 7)
}

async function fetchAllPages(
  path: string,
  baseQuery: Record<string, string | number | boolean | undefined | null> = {},
): Promise<Record<string, unknown>[]> {
  const results: Record<string, unknown>[] = []
  let page = 1

  while (true) {
    const payload = await httpRequest<unknown>('GET', path, {
      query: { ...baseQuery, page, pageSize: MAX_PAGE_SIZE },
    })

    const pageItems = extractItems(payload).filter(isRecord)

    results.push(...pageItems)

    if (!isRecord(payload) || typeof payload.total !== 'number')
      break

    if (pageItems.length === 0 || results.length >= payload.total || pageItems.length < MAX_PAGE_SIZE)
      break

    page += 1
  }

  return results
}

async function fetchVisibleStores(): Promise<StoreMeta[]> {
  try {
    const rows = await fetchAllPages('/api/v1/stores')

    return rows.map(row => ({
      id: String(row.id ?? ''),
      name: String(row.name ?? row.id ?? ''),
      platform: String(row.platform ?? 'Amazon'),
      currency: normalizeCurrency(row.currency),
    })).filter(store => store.id.length > 0)
  }
  catch (err: unknown) {
    if (isAuxAccessFallbackError(err))
      return []

    throw err
  }
}

function buildStoreMap(stores: StoreMeta[]): Map<string, StoreMeta> {
  return new Map(stores.map(store => [store.id, store]))
}

function mapAdImportBatch(raw: Record<string, unknown>, fallbackPlatform = 'ads', fallbackSpend = 0) {
  const spend = raw.spend !== undefined ? parseMoneyMinor(raw.spend).amountMinor : fallbackSpend

  return {
    id: String(raw.id ?? raw.batchId ?? ''),
    fileName: String(raw.fileName ?? ''),
    platform: String(raw.platform ?? raw.source ?? raw.connectorId ?? fallbackPlatform),
    rows: Number(raw.rowCount ?? raw.rows ?? 0),
    spend,
    status: normalizeAdImportStatus(raw.status),
    importedAt: formatImportedAt(raw.createdAt ?? raw.importedAt),
    spendDisplay: toDisplay(spend, 'USD'),
  }
}

function sanitizeCampaignCode(fileName: string): string {
  const stem = fileName.replace(/\.[^.]+$/, '').replace(/[^\w-]/g, '-').slice(0, 24) || 'AD'
  const stamp = Date.now().toString(36).toUpperCase()

  return `CAMP-${stem}-${stamp}`
}

/** 分页查询广告活动（GET /api/v1/ads/campaigns）。 */
export async function fetchAdCampaigns() {
  if (isRealModule('ads')) {
    const [campaigns, stores] = await Promise.all([
      fetchAllPages('/api/v1/ads/campaigns'),
      fetchVisibleStores(),
    ])

    const storeMap = buildStoreMap(stores)

    return campaigns.map(row => {
      const id = String(row.id ?? '')
      if (id && typeof row.version === 'number' && Number.isFinite(row.version))
        campaignVersionCache.set(id, Math.trunc(row.version))

      const storeId = String(row.storeId ?? '')
      const store = storeMap.get(storeId)
      const money = parseMoneyMinor(row.spend, normalizeCurrency(row.currency, store?.currency ?? 'USD'))

      return {
        id,
        storeId,
        name: String(row.name ?? row.campaignCode ?? ''),
        status: String(row.status ?? 'active'),
        spend: money.amountMinor,
        currency: money.currency,
        platform: String(row.platform ?? store?.platform ?? '—'),
        storeName: store?.name ?? (storeId || '—'),
        spendDisplay: toDisplay(money.amountMinor, money.currency),
      }
    })
  }

  await delay()
  assertPermission('advertisement:read')

  return readMock(adsCampaigns(database().db))
}

/** 分页查询广告花费导入批次（GET /api/v1/ads/imports）。 */
export async function fetchAdImports() {
  if (isRealModule('ads')) {
    const rows = await fetchAllPages('/api/v1/ads/imports')

    return rows.map(row => mapAdImportBatch(row))
  }

  await delay()
  assertPermission('advertisement:read')

  return readMock(adsImportRows(database().db))
}

/** 查询广告投放效果（GET /api/v1/ads/performance）。 */
export async function fetchAdPerformance() {
  if (isRealModule('ads')) {
    const [rows, stores] = await Promise.all([
      fetchAllPages('/api/v1/ads/performance'),
      fetchVisibleStores(),
    ])

    const storeMap = buildStoreMap(stores)

    return rows.map(row => {
      const storeId = String(row.storeId ?? '')
      const store = storeMap.get(storeId)
      const currency = normalizeCurrency(row.currency, store?.currency ?? 'USD')
      const spend = parseMoneyMinor(row.spend, currency).amountMinor
      const sales = parseMoneyMinor(row.salesRevenue ?? row.sales, currency).amountMinor
      const roasValue = row.roas !== null && row.roas !== undefined && row.roas !== '' ? Number(row.roas) : 0

      return {
        id: String(row.campaignId ?? row.id ?? ''),
        storeId,
        name: String(row.campaignName ?? row.name ?? row.campaignCode ?? ''),
        status: 'active',
        spend,
        currency,
        platform: String(row.platform ?? store?.platform ?? '—'),
        storeName: store?.name ?? (storeId || '—'),
        spendDisplay: toDisplay(spend, currency),
        sales,
        salesDisplay: toDisplay(sales, currency),
        roas: Number.isFinite(roasValue) ? roasValue : 0,
        salesSource: '已存储广告效果结果',
      }
    })
  }

  await delay()
  assertPermission('advertisement:read')

  return readMock(adsPerformance(database().db))
}

/** 分页查询广告费分摊结果（GET /api/v1/ads/allocations）。 */
export async function fetchAllocations() {
  if (isRealModule('ads')) {
    const rows = await fetchAllPages('/api/v1/ads/allocations')

    return rows.map(row => {
      const currency = normalizeCurrency(row.currency)
      const spend = parseMoneyMinor(row.allocatedSpend ?? row.spend, currency).amountMinor
      const sourceRaw = String(row.source ?? 'manual')

      return {
        id: String(row.id ?? ''),
        campaign: String(row.campaignName ?? row.campaign ?? row.campaignId ?? ''),
        sku: String(row.internalSku ?? row.sku ?? ''),
        ratio: ratioStringToPercent(row.ratio),
        spend,
        source: sourceRaw === 'manual' ? '广告分摊' : sourceRaw,
        currency,
        spendDisplay: toDisplay(spend, currency),
      }
    })
  }

  await delay()
  assertPermission('advertisement:read')

  return readMock(allocationRows(database().db))
}

/** 保存广告活动按 SKU 分摊比例（PUT /api/v1/ads/campaigns/{id}/allocation）。 */
export async function saveAdAllocation(campaignId: string, shares: AllocationShare[], period?: string) {
  if (!campaignId || !shares.length)
    return null
  if (shares.some(item => !item.sku || !item.sku.trim() || !Number.isInteger(item.ratio) || item.ratio <= 0))
    return null
  if (new Set(shares.map(item => item.sku.trim())).size !== shares.length)
    return null
  if (shares.reduce((sum, item) => sum + item.ratio, 0) !== 100)
    return null

  if (isRealModule('ads')) {
    const resolvedPeriod = period && /^\d{4}-(?:0[1-9]|1[0-2])$/.test(period)
      ? period
      : defaultAllocationPeriod()

    const expectedVersion = campaignVersionCache.get(campaignId)

    const body: Record<string, unknown> = {
      period: resolvedPeriod,
      items: shares.map(item => ({
        internalSku: item.sku.trim(),
        ratio: percentToRatioString(item.ratio),
      })),
      source: 'manual',
    }

    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/ads/campaigns/${encodeURIComponent(campaignId)}/allocation`,
      { body },
    )

    return fetchAllocations()
  }

  const actor = assertPermission('advertisement:write')
  const rows = saveAllocation(database().db, campaignId, shares, actor)

  if (rows)
    database().persist()

  return readMock(rows ? allocationRows(database().db) : null)
}

/** 导入广告花费报表（POST /api/v1/ads/imports，使用 multipart/form-data）。 */
export async function uploadAdImport(fileName: string, file?: File) {
  if (isRealModule('ads')) {
    const stores = await fetchVisibleStores()
    const firstStore = stores[0]
    if (!firstStore) {
      throw new FlowError('当前账号没有可用于广告花费导入的可见店铺', {
        code: 'VALIDATION_ERROR',
        status: 422,
      })
    }

    const formData = new FormData()
    let uploadName = file?.name || fileName
    let payloadBlob: Blob

    if (file && file.size > 0) {
      payloadBlob = file
    }
    else {
      // 后端根据 .xlsx 扩展名决定是否调用 openpyxl 解析；合成 CSV 时确保文件名使用 .csv 后缀
      if (uploadName.toLowerCase().endsWith('.xlsx'))
        uploadName = `${uploadName.slice(0, -5)}.csv`

      const spendDate = new Date().toISOString().slice(0, 10)
      const campaignCode = sanitizeCampaignCode(uploadName)
      const campaignName = uploadName.replace(/\.[^.]+$/, '') || campaignCode
      const headers = 'store_id,campaign_code,campaign_name,spend_date,currency,spend_amount,sales_revenue_amount,impressions,clicks'

      const sampleRow = [
        firstStore.id,
        campaignCode,
        campaignName.replace(/,/g, ' '),
        spendDate,
        firstStore.currency,
        '100.00',
        '350.00',
        '1000',
        '50',
      ].join(',')

      payloadBlob = new Blob([`${headers}\n${sampleRow}\n`], { type: 'text/csv;charset=utf-8' })
    }

    formData.append('file', payloadBlob, uploadName)
    formData.append('meta', JSON.stringify({
      storeId: firstStore.id,
      platform: firstStore.platform.toLowerCase(),
      currency: firstStore.currency,
    }))

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/ads/imports', {
      formData,
    })

    return mapAdImportBatch(created, firstStore.platform, file ? 0 : minorFromDecimal('100.0000'))
  }

  const actor = assertPermission('advertisement:import')
  const row = recordAdImport(database().db, fileName, actor)

  database().persist()

  if (!row)
    throw new Error('广告导入未创建')

  const projected = adsImportRows(database().db).find(item => item.id === row.id)
  if (!projected)
    throw new Error('广告导入记录未找到')

  return readMock(projected)
}
