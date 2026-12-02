import {
  UuidLookupMap,
  resolveLabelOrFallback,
  resolveLookupBundle,
  toStandardUuid,
} from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import {
  projectBrands,
  projectBundles,
  projectCategories,
  projectCosts,
  projectListing,
  projectListings,
  projectLookups,
  projectMappings,
  projectSkuDetail,
  projectSkuRows,
} from '@/mocks/project-ops'
import type { BundleDraft, CostDraft, ListingDraft, MappingDraft, NamedDraft, SkuDraft } from '@/mocks/services/catalog'
import { FlowError } from '@/mocks/services/errors'
import { useSessionStore } from '@/stores/session'
import type {
  BrandRow,
  BundleRow,
  CategoryRow,
  CostListRow,
  CurrencyCode,
  ListingListRow,
  LookupOption,
  MappingRow,
  SkuCostPoint,
  SkuDetailView,
  SkuListRow,
} from '@/types/domain'
import { formatStoreDisplayName } from '@/utils/friendly-labels'
import { minorFromDecimal, toDisplay } from '@/utils/money'

const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const PERIOD_PATTERN = /^(\d{4})-(0[1-9]|1[0-2])(?:-\d{2})?$/
const MAX_PAGE_SIZE = 200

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

interface BackendLookupItem {
  kind: string
  id: string
  label: string
  value: string
}

interface BackendSku {
  id: string
  internalSku: string
  platformSku: string
  title: string
  titleEn?: string | null
  storeId?: string | null
  brandId?: string | null
  categoryId?: string | null
  active: boolean
  version?: number
  listingCount?: number
  unitCost?: BackendMoney | null
  freightPerUnit?: BackendMoney | null
}

interface BackendCost {
  id: string
  internalSku: string
  period?: string | null
  validFrom?: string | null
  unitCost?: BackendMoney | null
  freightPerUnit?: BackendMoney | null
  source?: string
  status?: string
  version?: number
}

interface BackendListing {
  id: string
  storeId: string
  platformSku: string
  asin?: string | null
  price?: BackendMoney | null
  status: string
  version: number
}

interface BackendCategory {
  id: string
  name: string
  parentId?: string | null
  active: boolean
  version: number
  sortNo?: number
}

interface BackendBrand {
  id: string
  name: string
  active: boolean
  version: number
  skuCount?: number
}

interface BackendMapping {
  id: string
  storeId: string
  platformSku: string
  internalSku: string
  source?: string | null
  state?: string | null
  version?: number
}

interface BackendBundleComponent {
  internalSku: string
  qty: number | string
}

interface BackendBundle {
  id: string
  bundleSku: string
  components: BackendBundleComponent[]
  active: boolean
  version: number
}

export type RealSkuInput = SkuDraft & {
  platformSku?: string
  storeId?: string | null
  active?: boolean
  expectedVersion?: number
}

export type RealCostInput = CostDraft & {
  period?: string
  source?: 'purchase' | 'landed' | 'manual'
  expectedVersion?: number
}

export type RealListingInput = ListingDraft & {
  asin?: string | null
  expectedVersion?: number
}

export type RealNamedInput = NamedDraft & {
  expectedVersion?: number
}

export type RealMappingInput = MappingDraft & {
  confidence?: string
  source?: 'rule' | 'ai' | 'human'
}

export type RealBundleInput = BundleDraft & {
  expectedVersion?: number
}

const skuVersions = new Map<string, number>()
const listingVersions = new Map<string, number>()
const categoryVersions = new Map<string, number>()
const brandVersions = new Map<string, number>()
const mappingVersions = new Map<string, number>()
const bundleVersions = new Map<string, number>()

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isUuid(value: string | null | undefined): value is string {
  return typeof value === 'string' && UUID_PATTERN.test(value.trim())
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

function parseMoneyDisplay(raw: unknown): { amount: number; currency: CurrencyCode } {
  if (!isRecord(raw))
    return { amount: 0, currency: 'CNY' }

  const currency = normalizeCurrency(raw.currency)
  const amountMinor = raw.amountMinor
  if (typeof amountMinor !== 'number' || !Number.isFinite(amountMinor))
    return { amount: 0, currency }

  return {
    amount: toDisplay(Math.trunc(amountMinor), currency),
    currency,
  }
}

function parsePeriod(inputPeriod: string | undefined, validFrom: string): string {
  const raw = (inputPeriod ?? validFrom).trim()
  const matched = PERIOD_PATTERN.exec(raw)
  if (!matched) {
    throw new FlowError('成本期间格式应为 YYYY-MM 或 YYYY-MM-DD', {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

  return `${matched[1]}-${matched[2]}`
}

function normalizeListingStatus(status: string): 'active' | 'inactive' {
  return status.trim() === 'active' ? 'active' : 'inactive'
}

function rememberVersion(cache: Map<string, number>, id: string, version: unknown): void {
  if (typeof version === 'number' && Number.isInteger(version) && version >= 0)
    cache.set(id, version)
}

function rememberResultVersion(cache: Map<string, number>, id: string, result: unknown): void {
  if (!isRecord(result))
    return

  if (typeof result.version === 'number') {
    rememberVersion(cache, id, result.version)

    return
  }

  if (isRecord(result.after) && typeof result.after.version === 'number')
    rememberVersion(cache, id, result.after.version)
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
  return err instanceof FlowError && (err.status === 404 || err.code === 'NOT_FOUND')
}

function resolveDefaultScopedStoreId(lookups: BackendLookupItem[]): string | null {
  const session = useSessionStore()
  const stores = lookups.filter(item => item.kind === 'store' && isUuid(item.id))
  if (stores.length === 0)
    return null

  const scopes = session.dataScopes
  const hasAllStores = scopes.some(scope => scope.scopes.includes('all') || scope.scopes.includes('*'))
  if (hasAllStores)
    return null

  for (const scope of scopes) {
    const storeIds = scope.filters?.storeIds
    if (Array.isArray(storeIds)) {
      const firstValid = storeIds.find(item => typeof item === 'string' && isUuid(item))
      if (typeof firstValid === 'string')
        return firstValid
    }
  }

  if (scopes.length > 0 || stores.length === 1)
    return stores[0].id

  return null
}

async function resolveListingVersion(id: string): Promise<number> {
  const cached = listingVersions.get(id)
  if (cached !== undefined && cached >= 1)
    return cached

  const detail = await httpRequest<BackendListing>('GET', `/api/v1/catalog/listings/${encodeURIComponent(id)}`)

  rememberVersion(listingVersions, detail.id, detail.version)

  return detail.version
}

async function resolveCategoryVersion(id: string): Promise<number> {
  const cached = categoryVersions.get(id)
  if (cached !== undefined && cached >= 1)
    return cached

  await fetchCategories()

  const resolved = categoryVersions.get(id)
  if (resolved !== undefined && resolved >= 1)
    return resolved

  return 1
}

async function resolveBundleVersion(id: string): Promise<number> {
  const cached = bundleVersions.get(id)
  if (cached !== undefined && cached >= 1)
    return cached

  await fetchBundles()

  const resolved = bundleVersions.get(id)
  if (resolved !== undefined && resolved >= 1)
    return resolved

  return 1
}

function groupIdsByVersion(entries: Array<{ id: string; version: number }>): Map<number, string[]> {
  const groups = new Map<number, string[]>()

  for (const entry of entries) {
    const existing = groups.get(entry.version)
    if (existing)
      existing.push(entry.id)
    else
      groups.set(entry.version, [entry.id])
  }

  return groups
}

// 真实接口: GET /api/v1/catalog/skus
export async function fetchSkus(): Promise<SkuListRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item:read')

    return projectSkuRows(database().db)
  }

  const [skus, bundle] = await Promise.all([
    fetchAllPages<BackendSku>('/api/v1/catalog/skus'),
    resolveLookupBundle(['catalog']),
  ])

  return skus.map(sku => {
    rememberVersion(skuVersions, sku.id, sku.version)

    const brandId = toStandardUuid(sku.brandId ?? '')
    const categoryId = toStandardUuid(sku.categoryId ?? '')

    return {
      id: toStandardUuid(sku.id) || sku.id,
      internalSku: sku.internalSku,
      title: sku.title,
      titleEn: sku.titleEn ?? '',
      brandName: resolveLabelOrFallback(bundle.brands, brandId, undefined, '未设置品牌'),
      categoryName: resolveLabelOrFallback(bundle.categories, categoryId, undefined, '未分类'),
      status: sku.active ? 'active' : 'disabled',
      listingCount: typeof sku.listingCount === 'number' ? sku.listingCount : 0,
    }
  })
}

// 真实接口: GET /api/v1/catalog/skus/{id}
export async function fetchSku(id: string): Promise<SkuDetailView | null> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item:read')

    return projectSkuDetail(database().db, id)
  }

  let sku: BackendSku

  try {
    sku = await httpRequest<BackendSku>('GET', `/api/v1/catalog/skus/${encodeURIComponent(id)}`)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }

  rememberVersion(skuVersions, sku.id, sku.version)

  const [bundle, costRows, mappingRows] = await Promise.all([
    resolveLookupBundle(['stores', 'catalog']),
    fetchAllPages<BackendCost>('/api/v1/catalog/costs', { q: sku.internalSku }),
    canAttemptAuxRead('listing:read')
      ? fetchAllPages<BackendMapping>('/api/v1/catalog/mappings', { q: sku.internalSku })
      : Promise.resolve<BackendMapping[]>([]),
  ])

  const brandId = toStandardUuid(sku.brandId ?? '')
  const categoryId = toStandardUuid(sku.categoryId ?? '')

  const costs: SkuCostPoint[] = costRows
    .filter(row => row.internalSku === sku.internalSku)
    .map(row => {
      const unitMoney = parseMoneyDisplay(row.unitCost)
      const freightMoney = parseMoneyDisplay(row.freightPerUnit)

      return {
        id: row.id,
        validFrom: row.period ?? row.validFrom ?? '',
        validTo: '',
        unitCost: unitMoney.amount,
        freight: freightMoney.amount,
        currency: unitMoney.currency,
      }
    })

  const mappings = mappingRows
    .filter(row => row.internalSku === sku.internalSku)
    .map(row => ({
      id: row.id,
      storeName: bundle.stores.get(row.storeId)?.displayName ?? '默认店铺',
      platformSku: row.platformSku,
      status: row.state === 'confirmed' ? 'confirmed' : 'suggested',
    }))

  return {
    id: toStandardUuid(sku.id) || sku.id,
    internalSku: sku.internalSku,
    title: sku.title,
    titleEn: sku.titleEn ?? '',
    brandName: resolveLabelOrFallback(bundle.brands, brandId, undefined, '未设置品牌'),
    brandId,
    categoryName: resolveLabelOrFallback(bundle.categories, categoryId, undefined, '未分类'),
    categoryId,
    status: sku.active ? 'active' : 'disabled',
    costs,
    profits: [],
    orders: [],
    mappings,
  }
}

// 真实接口: POST /api/v1/catalog/skus
export async function createSku(input: RealSkuInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveSku(input, assertPermission('item:create'))
  }

  const internalSku = input.internalSku.trim()
  const platformSku = (input.platformSku ?? internalSku).trim()
  let storeId = input.storeId ?? null

  if (!isUuid(storeId)) {
    const lookups = await fetchAllPages<BackendLookupItem>('/api/v1/catalog/lookups')

    storeId = resolveDefaultScopedStoreId(lookups)
  }

  const body: Record<string, unknown> = {
    internalSku,
    title: input.title.trim(),
    platformSku,
    active: input.active ?? true,
  }

  if (isUuid(storeId))
    body.storeId = storeId

  if (input.titleEn.trim().length > 0)
    body.titleEn = input.titleEn.trim()

  if (isUuid(input.brandId))
    body.brandId = input.brandId

  if (isUuid(input.categoryId))
    body.categoryId = input.categoryId

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/skus', { body })

  if (typeof result.id === 'string')
    rememberResultVersion(skuVersions, result.id, result)

  return result
}

// 真实接口: PATCH /api/v1/catalog/skus/{id}
export async function updateSku(id: string, input: RealSkuInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveSku({ ...input, id }, assertPermission('item:write'))
  }

  const body: Record<string, unknown> = {}

  if (input.internalSku.trim().length > 0)
    body.internalSku = input.internalSku.trim()

  if (input.title.trim().length > 0)
    body.title = input.title.trim()

  if (input.titleEn.trim().length > 0)
    body.titleEn = input.titleEn.trim()

  if (input.platformSku && input.platformSku.trim().length > 0)
    body.platformSku = input.platformSku.trim()

  if (input.storeId !== undefined)
    body.storeId = isUuid(input.storeId) ? input.storeId : null

  if (isUuid(input.brandId))
    body.brandId = input.brandId

  if (isUuid(input.categoryId))
    body.categoryId = input.categoryId

  if (input.active !== undefined)
    body.active = input.active

  const expectedVersion = input.expectedVersion ?? skuVersions.get(id)
  if (expectedVersion !== undefined)
    body.expectedVersion = expectedVersion

  const result = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/catalog/skus/${encodeURIComponent(id)}`, { body })

  rememberResultVersion(skuVersions, id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/skus/status
export async function changeSkuActive(ids: string[], active: boolean): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().setSkuActive(ids, active, assertPermission('item:write'))

    return
  }

  if (ids.length === 0)
    return

  const body: Record<string, unknown> = { ids, active }
  if (ids.length === 1) {
    const version = skuVersions.get(ids[0])
    if (version !== undefined)
      body.expectedVersion = version
  }

  await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/skus/status', { body })
}

// 真实接口: GET /api/v1/catalog/costs
export async function fetchCosts(): Promise<CostListRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item:read')

    return projectCosts(database().db)
  }

  const [costRows, skus] = await Promise.all([
    fetchAllPages<BackendCost>('/api/v1/catalog/costs'),
    fetchAllPages<BackendSku>('/api/v1/catalog/skus'),
  ])

  const skuTitles = new Map<string, string>()

  for (const sku of skus)
    skuTitles.set(sku.internalSku, sku.title)

  return costRows.map(row => {
    const unitMoney = parseMoneyDisplay(row.unitCost)
    const freightMoney = parseMoneyDisplay(row.freightPerUnit)

    return {
      id: row.id,
      internalSku: row.internalSku,
      title: skuTitles.get(row.internalSku) ?? row.internalSku,
      validFrom: row.period ?? row.validFrom ?? '',
      validTo: '',
      unitCost: unitMoney.amount,
      freight: freightMoney.amount,
      currency: unitMoney.currency,
    }
  })
}

// 真实接口: POST /api/v1/catalog/costs
export async function createCost(input: RealCostInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().addSkuCost(input, assertPermission('item:write'))
  }

  const period = parsePeriod(input.period, input.validFrom)
  const amountMinor = minorFromDecimal(input.unitCost)
  const currency = input.currency.trim().toUpperCase()

  const body: Record<string, unknown> = {
    internalSku: input.internalSku.trim(),
    period,
    unitCost: {
      amountMinor,
      currency,
    },
    source: input.source ?? 'manual',
  }

  if (input.expectedVersion !== undefined)
    body.expectedVersion = input.expectedVersion

  return httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/costs', { body })
}

function mapListingRow(
  raw: BackendListing,
  storeMap: UuidLookupMap<{ displayName: string; platformLabel: string; marketplaceLabel: string }>,
  skuByPlatform: Map<string, { skuId: string; internalSku: string; title: string }>,
): ListingListRow {
  rememberVersion(listingVersions, raw.id, raw.version)

  const priceMoney = parseMoneyDisplay(raw.price)
  const stdStoreId = toStandardUuid(raw.storeId)
  const storeMeta = storeMap.get(stdStoreId)

  const mappedSku
    = skuByPlatform.get(`${stdStoreId}:${raw.platformSku}`)
    ?? skuByPlatform.get(`${raw.storeId}:${raw.platformSku}`)
    ?? skuByPlatform.get(raw.platformSku)

  const displayTitle = mappedSku?.title?.trim() || (raw.asin && raw.asin.length > 0 ? raw.asin : raw.platformSku)

  return {
    id: toStandardUuid(raw.id) || raw.id,
    storeId: stdStoreId || raw.storeId,
    storeName: storeMeta?.displayName ?? '默认店铺',
    platform: storeMeta?.platformLabel ?? '亚马逊',
    marketplace: storeMeta?.marketplaceLabel ?? '',
    title: displayTitle,
    platformListingId: raw.platformSku,
    skuId: mappedSku?.skuId ?? '',
    internalSku: mappedSku?.internalSku ?? raw.platformSku,
    status: raw.status,
    price: priceMoney.amount,
    currency: priceMoney.currency,
  }
}

async function loadListingAuxMaps(): Promise<{
  storeMap: UuidLookupMap<{ displayName: string; platformLabel: string; marketplaceLabel: string }>
  skuByPlatform: Map<string, { skuId: string; internalSku: string; title: string }>
}> {
  const storeMap = new UuidLookupMap<{ displayName: string; platformLabel: string; marketplaceLabel: string }>()
  const skuByPlatform = new Map<string, { skuId: string; internalSku: string; title: string }>()

  const [bundle, skus, mappings] = await Promise.all([
    resolveLookupBundle(['stores', 'catalog']),
    canAttemptAuxRead('item:read') ? fetchAllPages<BackendSku>('/api/v1/catalog/skus') : Promise.resolve<BackendSku[]>([]),
    canAttemptAuxRead('listing:read') ? fetchAllPages<BackendMapping>('/api/v1/catalog/mappings') : Promise.resolve<BackendMapping[]>([]),
  ])

  for (const st of bundle.stores.entriesList()) {
    storeMap.set(st.id, {
      displayName: st.displayName,
      platformLabel: st.platformRaw.toLowerCase() === 'shopify' ? '独立站 (Shopify)' : '亚马逊 (Amazon)',
      marketplaceLabel: st.marketplaceLabel,
    })
  }

  const skuByInternal = new Map<string, BackendSku>()

  for (const sku of skus) {
    const skuUuid = toStandardUuid(sku.id) || sku.id

    skuByInternal.set(sku.internalSku, sku)
    if (sku.storeId) {
      const storeUuid = toStandardUuid(sku.storeId) || sku.storeId

      skuByPlatform.set(`${storeUuid}:${sku.platformSku}`, { skuId: skuUuid, internalSku: sku.internalSku, title: sku.title })
    }

    skuByPlatform.set(sku.platformSku, { skuId: skuUuid, internalSku: sku.internalSku, title: sku.title })
  }

  for (const mapping of mappings) {
    const matchedSku = skuByInternal.get(mapping.internalSku)
    const storeUuid = toStandardUuid(mapping.storeId) || mapping.storeId

    skuByPlatform.set(`${storeUuid}:${mapping.platformSku}`, {
      skuId: matchedSku ? (toStandardUuid(matchedSku.id) || matchedSku.id) : '',
      internalSku: mapping.internalSku,
      title: matchedSku?.title ?? mapping.internalSku,
    })
  }

  return { storeMap, skuByPlatform }
}

// 真实接口: GET /api/v1/catalog/listings
export async function fetchListings(): Promise<ListingListRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('listing:read')

    return projectListings(database().db)
  }

  const [rows, aux] = await Promise.all([
    fetchAllPages<BackendListing>('/api/v1/catalog/listings'),
    loadListingAuxMaps(),
  ])

  return rows.map(row => mapListingRow(row, aux.storeMap, aux.skuByPlatform))
}

// 真实接口: GET /api/v1/catalog/listings/{id}
export async function fetchListing(id: string): Promise<ListingListRow | null> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('listing:read')

    return projectListing(database().db, id)
  }

  let row: BackendListing

  try {
    row = await httpRequest<BackendListing>('GET', `/api/v1/catalog/listings/${encodeURIComponent(id)}`)
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }

  const aux = await loadListingAuxMaps()

  return mapListingRow(row, aux.storeMap, aux.skuByPlatform)
}

// 真实接口: POST /api/v1/catalog/listings
export async function createListing(input: RealListingInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveListing(input, assertPermission('listing:create'))
  }

  const platformSku = input.platformListingId.trim()
  const rawAsin = (input.asin ?? (input.title.trim() || platformSku)).trim()

  const body: Record<string, unknown> = {
    storeId: input.storeId.trim(),
    platformSku,
    asin: rawAsin.length > 0 ? rawAsin.slice(0, 64) : null,
    price: {
      amountMinor: minorFromDecimal(input.price),
      currency: input.currency.trim().toUpperCase(),
    },
    status: normalizeListingStatus(input.status),
  }

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/listings', { body })

  if (typeof result.id === 'string')
    rememberResultVersion(listingVersions, result.id, result)

  return result
}

// 真实接口: PATCH /api/v1/catalog/listings/{id}
export async function updateListing(id: string, input: RealListingInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveListing({ ...input, id }, assertPermission('listing:write'))
  }

  const expectedVersion = input.expectedVersion ?? await resolveListingVersion(id)
  const asinSource = input.asin !== undefined ? input.asin : (input.title.trim() || input.platformListingId.trim())

  const body: Record<string, unknown> = {
    status: normalizeListingStatus(input.status),
    asin: asinSource === null ? null : asinSource.slice(0, 64),
    price: {
      amountMinor: minorFromDecimal(input.price),
      currency: input.currency.trim().toUpperCase(),
    },
    expectedVersion,
  }

  const result = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/catalog/listings/${encodeURIComponent(id)}`, { body })

  rememberResultVersion(listingVersions, id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/listings/status
export async function changeListingStatus(ids: string[], status: string): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().setListingStatus(ids, status, assertPermission('listing:write'))

    return
  }

  if (ids.length === 0)
    return

  const normalizedStatus = normalizeListingStatus(status)

  const versionEntries = await Promise.all(
    ids.map(async id => ({
      id,
      version: await resolveListingVersion(id),
    })),
  )

  const grouped = groupIdsByVersion(versionEntries)

  for (const [expectedVersion, groupIds] of grouped.entries()) {
    const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/listings/status', {
      body: {
        ids: groupIds,
        status: normalizedStatus,
        expectedVersion,
      },
    })

    if (Array.isArray(result.items)) {
      for (const item of result.items) {
        if (isRecord(item) && typeof item.id === 'string')
          rememberVersion(listingVersions, item.id, item.version)
      }
    }
  }
}

// 真实接口: GET /api/v1/catalog/categories
export async function fetchCategories(): Promise<CategoryRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item_group:read')

    return projectCategories(database().db)
  }

  const rows = await fetchAllPages<BackendCategory>('/api/v1/catalog/categories')
  const namesById = new UuidLookupMap<string>()

  for (const row of rows) {
    namesById.set(row.id, row.name)
    rememberVersion(categoryVersions, row.id, row.version)
  }

  return rows.map((row, index) => {
    const stdParentId = row.parentId ? toStandardUuid(row.parentId) : ''

    return {
      id: toStandardUuid(row.id) || row.id,
      name: row.name,
      parentId: stdParentId,
      parentName: stdParentId ? (namesById.get(stdParentId) ?? '顶级类目') : '',
      sortNo: typeof row.sortNo === 'number' ? row.sortNo : index + 1,
      status: row.active ? 'active' : 'disabled',
    }
  })
}

// 真实接口: POST /api/v1/catalog/categories
export async function createCategory(input: RealNamedInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveCategory(input, assertPermission('item_group:create'))
  }

  const body: Record<string, unknown> = {
    name: input.name.trim(),
  }

  if (input.parentId !== undefined)
    body.parentId = isUuid(input.parentId) ? input.parentId : null

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/categories', { body })

  if (typeof result.id === 'string')
    rememberResultVersion(categoryVersions, result.id, result)

  return result
}

// 真实接口: PATCH /api/v1/catalog/categories/{id}
export async function updateCategory(id: string, input: RealNamedInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveCategory({ ...input, id }, assertPermission('item_group:write'))
  }

  const expectedVersion = input.expectedVersion ?? await resolveCategoryVersion(id)

  const body: Record<string, unknown> = {
    name: input.name.trim(),
    expectedVersion,
  }

  if (input.parentId !== undefined)
    body.parentId = isUuid(input.parentId) ? input.parentId : null

  const result = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/catalog/categories/${encodeURIComponent(id)}`, { body })

  rememberResultVersion(categoryVersions, id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/categories/status
export async function changeCategoryActive(ids: string[], active: boolean): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().setCategoryActive(ids, active, assertPermission('item_group:write'))

    return
  }

  const status = active ? 'active' : 'inactive'

  for (const id of ids) {
    const expectedVersion = await resolveCategoryVersion(id)

    const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/categories/status', {
      body: {
        id,
        status,
        expectedVersion,
      },
    })

    rememberResultVersion(categoryVersions, id, result)
  }
}

// 真实接口: GET /api/v1/catalog/brands
export async function fetchBrands(): Promise<BrandRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('brand:read')

    return projectBrands(database().db)
  }

  const [rows, skus] = await Promise.all([
    fetchAllPages<BackendBrand>('/api/v1/catalog/brands'),
    fetchAllPages<BackendSku>('/api/v1/catalog/skus'),
  ])

  const countByBrand = new UuidLookupMap<number>()
  for (const sku of skus) {
    const bid = toStandardUuid(sku.brandId ?? '')
    if (bid)
      countByBrand.set(bid, (countByBrand.get(bid) ?? 0) + 1)
  }

  return rows.map(row => {
    rememberVersion(brandVersions, row.id, row.version)

    const computedCount = countByBrand.get(row.id) ?? 0
    const skuCount = typeof row.skuCount === 'number' && row.skuCount > 0 ? row.skuCount : computedCount

    return {
      id: toStandardUuid(row.id) || row.id,
      name: row.name,
      skuCount,
      status: row.active ? 'active' : 'disabled',
    }
  })
}

// 真实接口: POST /api/v1/catalog/brands
export async function createBrand(input: RealNamedInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveBrand(input, assertPermission('brand:create'))
  }

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/brands', {
    body: {
      name: input.name.trim(),
    },
  })

  if (typeof result.id === 'string')
    rememberResultVersion(brandVersions, result.id, result)

  return result
}

// 真实接口: PATCH /api/v1/catalog/brands/{id}
export async function updateBrand(id: string, input: RealNamedInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveBrand({ ...input, id }, assertPermission('brand:write'))
  }

  const body: Record<string, unknown> = {
    name: input.name.trim(),
  }

  const expectedVersion = input.expectedVersion ?? brandVersions.get(id)
  if (expectedVersion !== undefined)
    body.expectedVersion = expectedVersion

  const result = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/catalog/brands/${encodeURIComponent(id)}`, { body })

  rememberResultVersion(brandVersions, id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/brands/status
export async function changeBrandActive(ids: string[], active: boolean): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().setBrandActive(ids, active, assertPermission('brand:write'))

    return
  }

  if (ids.length === 0)
    return

  const body: Record<string, unknown> = { ids, active }
  if (ids.length === 1) {
    const version = brandVersions.get(ids[0])
    if (version !== undefined)
      body.expectedVersion = version
  }

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/brands/status', { body })

  if (ids.length === 1)
    rememberResultVersion(brandVersions, ids[0], result)
}

// 真实接口: GET /api/v1/catalog/mappings
export async function fetchMappings(): Promise<MappingRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('listing:read')

    return projectMappings(database().db)
  }

  const [rows, bundle] = await Promise.all([
    fetchAllPages<BackendMapping>('/api/v1/catalog/mappings'),
    resolveLookupBundle(['stores']),
  ])

  return rows.map(row => {
    rememberVersion(mappingVersions, row.id, row.version)

    const storeMeta = bundle.stores.get(row.storeId)

    return {
      id: toStandardUuid(row.id) || row.id,
      storeId: toStandardUuid(row.storeId) || row.storeId,
      storeName: storeMeta?.displayName ?? '默认店铺',
      platform: storeMeta ? (storeMeta.platformRaw.toLowerCase() === 'shopify' ? '独立站' : '亚马逊') : (row.source === 'human' ? '人工映射' : (row.source ?? '规则匹配')),
      platformSku: row.platformSku,
      internalSku: row.internalSku,
      status: row.state === 'confirmed' ? 'confirmed' : 'suggested',
    }
  })
}

// 真实接口: POST /api/v1/catalog/mappings
export async function createMapping(input: RealMappingInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveMapping(input, assertPermission('item:write'))
  }

  const body: Record<string, unknown> = {
    storeId: input.storeId.trim(),
    platformSku: input.platformSku.trim(),
    internalSku: input.internalSku.trim(),
    confidence: input.confidence ?? 'high',
    source: input.source ?? 'human',
    state: input.status,
  }

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/mappings', { body })

  if (typeof result.id === 'string')
    rememberResultVersion(mappingVersions, result.id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/mappings/confirm
export async function confirmMappingRows(ids: string[]): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().confirmMappings(ids, assertPermission('item:write'))

    return
  }

  for (const id of ids) {
    const body: Record<string, unknown> = { id }
    const expectedVersion = mappingVersions.get(id)
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/mappings/confirm', { body })

    rememberResultVersion(mappingVersions, id, result)
  }
}

// 真实接口: GET /api/v1/catalog/bundles
export async function fetchBundles(): Promise<BundleRow[]> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item:read')

    return projectBundles(database().db)
  }

  const [bundles, skus] = await Promise.all([
    fetchAllPages<BackendBundle>('/api/v1/catalog/bundles'),
    fetchAllPages<BackendSku>('/api/v1/catalog/skus'),
  ])

  const skuTitles = new Map<string, string>()

  for (const sku of skus)
    skuTitles.set(sku.internalSku, sku.title)

  const rows: BundleRow[] = []

  for (const bundle of bundles) {
    rememberVersion(bundleVersions, bundle.id, bundle.version)
    if (!bundle.active)
      continue

    const components = Array.isArray(bundle.components) ? bundle.components : []

    const bundleFriendlyTitle = skuTitles.get(bundle.bundleSku)
      ?? (components.length > 0
        ? `${skuTitles.get(components[0]!.internalSku) ?? components[0]!.internalSku} 组合装`
        : bundle.bundleSku)

    if (components.length === 0) {
      rows.push({
        id: bundle.id,
        parentInternalSku: bundle.bundleSku,
        parentTitle: bundleFriendlyTitle,
        childInternalSku: '',
        childTitle: '',
        qty: 0,
      })
      continue
    }

    for (const component of components) {
      rows.push({
        id: bundle.id,
        parentInternalSku: bundle.bundleSku,
        parentTitle: bundleFriendlyTitle,
        childInternalSku: component.internalSku,
        childTitle: skuTitles.get(component.internalSku) ?? component.internalSku,
        qty: Number(component.qty),
      })
    }
  }

  return rows
}

// 真实接口: POST /api/v1/catalog/bundles
export async function createBundle(input: RealBundleInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveBundle(input, assertPermission('item:write'))
  }

  const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/bundles', {
    body: {
      bundleSku: input.parentInternalSku.trim(),
      components: [
        {
          internalSku: input.childInternalSku.trim(),
          qty: input.qty,
        },
      ],
    },
  })

  if (typeof result.id === 'string')
    rememberResultVersion(bundleVersions, result.id, result)

  return result
}

// 真实接口: PATCH /api/v1/catalog/bundles/{id}
export async function updateBundle(id: string, input: RealBundleInput) {
  if (!isRealModule('catalog')) {
    await delay()

    return database().saveBundle({ ...input, id }, assertPermission('item:write'))
  }

  const expectedVersion = input.expectedVersion ?? await resolveBundleVersion(id)

  const result = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/catalog/bundles/${encodeURIComponent(id)}`, {
    body: {
      expectedVersion,
      bundleSku: input.parentInternalSku.trim(),
      components: [
        {
          internalSku: input.childInternalSku.trim(),
          qty: input.qty,
        },
      ],
    },
  })

  rememberResultVersion(bundleVersions, id, result)

  return result
}

// 真实接口: POST /api/v1/catalog/bundles/deactivate（#27 契约调整：作废替代物理删除）
export async function deleteBundles(ids: string[]): Promise<void> {
  if (!isRealModule('catalog')) {
    await delay()
    database().removeBundles(ids, assertPermission('item:delete'))

    return
  }

  const uniqueIds = [...new Set(ids)]
  if (uniqueIds.length === 0)
    return

  const missingIds = uniqueIds.filter(id => !bundleVersions.has(id))
  if (missingIds.length > 0)
    await fetchBundles()

  const entries = await Promise.all(
    uniqueIds.map(async id => ({
      id,
      version: await resolveBundleVersion(id),
    })),
  )

  const grouped = groupIdsByVersion(entries)

  for (const [expectedVersion, groupIds] of grouped.entries()) {
    const result = await httpRequest<Record<string, unknown>>('POST', '/api/v1/catalog/bundles/deactivate', {
      body: {
        ids: groupIds,
        expectedVersion,
      },
    })

    if (Array.isArray(result.items)) {
      for (const item of result.items) {
        if (isRecord(item) && typeof item.id === 'string')
          rememberVersion(bundleVersions, item.id, item.version)
      }
    }
    else if (groupIds.length === 1) {
      rememberResultVersion(bundleVersions, groupIds[0], result)
    }
  }
}

// 真实接口: GET /api/v1/catalog/lookups
export async function fetchCatalogLookups(): Promise<{
  skus: LookupOption[]
  brands: LookupOption[]
  categories: LookupOption[]
  stores: LookupOption[]
  orders: LookupOption[]
}> {
  if (!isRealModule('catalog')) {
    await delay()
    assertPermission('item:read')

    return projectLookups(database().db)
  }

  const [lookups, skus] = await Promise.all([
    fetchAllPages<BackendLookupItem>('/api/v1/catalog/lookups'),
    fetchAllPages<BackendSku>('/api/v1/catalog/skus'),
  ])

  const brands: LookupOption[] = []
  const categories: LookupOption[] = []
  const stores: LookupOption[] = []

  for (const item of lookups) {
    const stdId = toStandardUuid(item.id || item.value) || item.id
    if (item.kind === 'brand')
      brands.push({ id: stdId, label: item.label })
    else if (item.kind === 'category')
      categories.push({ id: stdId, label: item.label })
    else if (item.kind === 'store')
      stores.push({ id: stdId, label: formatStoreDisplayName(item.label) })
  }

  return {
    skus: skus.map(item => ({ id: toStandardUuid(item.id) || item.id, label: `${item.internalSku} · ${item.title}` })),
    brands,
    categories,
    stores,
    orders: [],
  }
}
