import { httpRequest } from '@/api/http'
import { getRealPermissionSnapshot } from '@/api/mock-client'
import { formatPlatformLabel, formatStoreDisplayName } from '@/utils/friendly-labels'

const HEX32_RE = /^[0-9a-f]{32}$/i
const UUID36_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const ANY_UUID_LIKE_RE = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i
const CACHE_TTL_MS = 15_000

/**
 * 将 32 位无连字符或 36 位带连字符 UUID 统一归一为小写 32 位索引键，
 * 避免因 SQLite 与前端格式差异导致的外键查找失配。
 */
export function normalizeUuidKey(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''
  const trimmed = raw.trim().toLowerCase()
  if (!trimmed)
    return ''
  if (UUID36_RE.test(trimmed))
    return trimmed.replaceAll('-', '')
  if (HEX32_RE.test(trimmed))
    return trimmed

  return trimmed
}

/**
 * 将任意 32/36 位 hex UUID 字符串标准化为 36 位 RFC UUID，非 UUID 原样返回。
 */
export function toStandardUuid(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''
  const trimmed = raw.trim().toLowerCase()
  if (UUID36_RE.test(trimmed))
    return trimmed
  if (HEX32_RE.test(trimmed))
    return `${trimmed.slice(0, 8)}-${trimmed.slice(8, 12)}-${trimmed.slice(12, 16)}-${trimmed.slice(16, 20)}-${trimmed.slice(20)}`

  return raw.trim()
}

export function isUuidLike(raw: unknown): boolean {
  return typeof raw === 'string' && ANY_UUID_LIKE_RE.test(raw.trim())
}

/** 支持 32/36 位 UUID 自动归一化匹配的 Map 封装（完全兼容标准 Map 接口）。 */
export class UuidLookupMap<T = string> extends Map<string, T> {
  override set(key: string, value: T): this {
    const std = toStandardUuid(key)
    if (std)
      super.set(std, value)

    return this
  }

  override get(key: string): T | undefined {
    const std = toStandardUuid(key)

    return std ? super.get(std) : undefined
  }

  override has(key: string): boolean {
    const std = toStandardUuid(key)

    return std ? super.has(std) : false
  }

  entriesList(): T[] {
    return [...this.values()]
  }
}

export interface StoreMeta {
  id: string
  rawName: string
  displayName: string
  platformRaw: string
  platformLabel: string
  marketplaceRaw: string
  marketplaceLabel: string
  currency: string
}

export interface LookupBundle {
  fetchedAt: number
  stores: UuidLookupMap<StoreMeta>
  brands: UuidLookupMap<string>
  categories: UuidLookupMap<string>
  skuTitles: UuidLookupMap<string>
  skuByInternal: Map<string, { id: string; internalSku: string; title: string }>
  warehouses: UuidLookupMap<string>
  suppliers: UuidLookupMap<string>
  carriers: UuidLookupMap<string>
  users: UuidLookupMap<string>
  usersByName: Map<string, string>
  employees: UuidLookupMap<string>
  customers: UuidLookupMap<string>
  departments: UuidLookupMap<string>
}

export type LookupSliceKey =
  | 'stores'
  | 'catalog'
  | 'warehouses'
  | 'suppliers'
  | 'carriers'
  | 'users'
  | 'employees'
  | 'customers'
  | 'departments'

const slicePermMap: Record<LookupSliceKey, string[]> = {
  stores: ['store:read', 'report:read', 'item:read', 'listing:read'],
  catalog: ['item:read', 'listing:read'],
  warehouses: ['warehouse:read', 'stock_ledger:read', 'item:read'],
  suppliers: ['supplier:read', 'purchase_order:read'],
  carriers: ['carrier:read', 'shipment:read'],
  users: ['user:read', 'approval:read', 'audit:read'],
  employees: ['employee:read', 'hr:read'],
  customers: ['crm_account:read', 'crm:read', 'sales_order:read'],
  departments: ['department:read', 'hr:read'],
}

function canReadSlice(slice: LookupSliceKey): boolean {
  const snap = getRealPermissionSnapshot()
  if (snap === null)
    return true

  return slicePermMap[slice].some(p => snap.has(p))
}

function isRec(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null
}

function toItems(payload: unknown): Record<string, unknown>[] {
  if (Array.isArray(payload))
    return payload.filter(isRec)
  if (isRec(payload) && Array.isArray(payload.items))
    return payload.items.filter(isRec)

  return []
}

function formatMarketplaceSite(platform: string, marketplace: string): string {
  const site = marketplace.trim().toUpperCase()
  if (site === 'US')
    return '美国站'
  if (site === 'DE')
    return '德国站'
  if (site === 'GB' || site === 'UK')
    return '英国站'
  if (site === 'JP')
    return '日本站'
  if (site === 'FR')
    return '法国站'
  if (platform.toLowerCase() === 'shopify' || site === 'GLOBAL')
    return '全球独立站'

  return marketplace.trim() || '默认站点'
}

let cachedBundle: LookupBundle | null = null
const loadedSlices = new Set<LookupSliceKey>()
let pendingFetch: Promise<LookupBundle> | null = null

async function safeGet(path: string, query: Record<string, string | number> = { pageSize: 200 }): Promise<Record<string, unknown>[]> {
  try {
    const payload = await httpRequest<unknown>('GET', path, { query })

    return toItems(payload)
  }
  catch {
    return []
  }
}

export function invalidateLookupResolverCache(): void {
  cachedBundle = null
  loadedSlices.clear()
}

export async function resolveLookupBundle(
  slices: LookupSliceKey[] = ['stores', 'catalog', 'warehouses', 'suppliers', 'carriers', 'users', 'employees', 'customers', 'departments'],
): Promise<LookupBundle> {
  const now = Date.now()
  if (!cachedBundle || now - cachedBundle.fetchedAt > CACHE_TTL_MS) {
    cachedBundle = {
      fetchedAt: now,
      stores: new UuidLookupMap<StoreMeta>(),
      brands: new UuidLookupMap<string>(),
      categories: new UuidLookupMap<string>(),
      skuTitles: new UuidLookupMap<string>(),
      skuByInternal: new Map(),
      warehouses: new UuidLookupMap<string>(),
      suppliers: new UuidLookupMap<string>(),
      carriers: new UuidLookupMap<string>(),
      users: new UuidLookupMap<string>(),
      usersByName: new Map(),
      employees: new UuidLookupMap<string>(),
      customers: new UuidLookupMap<string>(),
      departments: new UuidLookupMap<string>(),
    }
    loadedSlices.clear()
  }

  const missing = slices.filter(s => !loadedSlices.has(s) && canReadSlice(s))
  if (missing.length === 0)
    return cachedBundle

  if (pendingFetch)
    return pendingFetch

  const bundle = cachedBundle

  pendingFetch = (async () => {
    const tasks: Array<Promise<void>> = []

    if (missing.includes('stores')) {
      tasks.push(
        safeGet('/api/v1/stores').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const rawName = String(row.name ?? '').trim()
            const platRaw = String(row.platform ?? 'amazon').trim()
            const mktRaw = String(row.marketplace ?? '').trim()

            const meta: StoreMeta = {
              id,
              rawName,
              displayName: formatStoreDisplayName(rawName),
              platformRaw: platRaw,
              platformLabel: formatPlatformLabel(platRaw, mktRaw),
              marketplaceRaw: mktRaw,
              marketplaceLabel: formatMarketplaceSite(platRaw, mktRaw),
              currency: String(row.currency ?? 'USD').toUpperCase(),
            }

            bundle.stores.set(id, meta)
            if (rawName)
              bundle.stores.set(rawName, meta)
          }
          loadedSlices.add('stores')
        }),
      )
    }

    if (missing.includes('catalog')) {
      tasks.push(
        Promise.all([safeGet('/api/v1/catalog/lookups'), safeGet('/api/v1/catalog/skus')]).then(([lookups, skus]) => {
          for (const item of lookups) {
            const kind = String(item.kind ?? '')
            const id = toStandardUuid(item.id || item.value)
            const label = String(item.label ?? '').trim()
            if (!id || !label)
              continue
            if (kind === 'brand')
              bundle.brands.set(id, label)
            else if (kind === 'category')
              bundle.categories.set(id, label)
          }
          for (const s of skus) {
            const id = toStandardUuid(s.id)
            const internalSku = String(s.internalSku ?? '').trim()
            const title = String(s.title ?? '').trim()
            if (id && title)
              bundle.skuTitles.set(id, title)
            if (internalSku && title) {
              bundle.skuTitles.set(internalSku, title)
              bundle.skuByInternal.set(internalSku, { id, internalSku, title })
            }
          }
          loadedSlices.add('catalog')
        }),
      )
    }

    if (missing.includes('warehouses')) {
      tasks.push(
        safeGet('/api/v1/inventory/warehouses').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const name = String(row.name ?? row.code ?? '').trim()
            if (id && name)
              bundle.warehouses.set(id, name)
          }
          loadedSlices.add('warehouses')
        }),
      )
    }

    if (missing.includes('suppliers')) {
      tasks.push(
        safeGet('/api/v1/procurement/suppliers').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const name = String(row.name ?? '').trim()
            if (id && name)
              bundle.suppliers.set(id, name)
          }
          loadedSlices.add('suppliers')
        }),
      )
    }

    if (missing.includes('carriers')) {
      tasks.push(
        safeGet('/api/v1/logistics/carriers').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const name = String(row.name ?? '').trim()
            if (id && name)
              bundle.carriers.set(id, name)
          }
          loadedSlices.add('carriers')
        }),
      )
    }

    if (missing.includes('users')) {
      tasks.push(
        safeGet('/api/v1/admin/users', {}).then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const username = String(row.username ?? '').trim()
            const display = String(row.displayName ?? '').trim() || username
            if (id && display)
              bundle.users.set(id, display)
            if (username && display)
              bundle.usersByName.set(username, display)
          }
          loadedSlices.add('users')
        }),
      )
    }

    if (missing.includes('employees')) {
      tasks.push(
        safeGet('/api/v1/hr/employees').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const name = String(row.name ?? '').trim()
            const eno = String(row.employeeNo ?? '').trim()
            if (id && name)
              bundle.employees.set(id, eno ? `${name} (${eno})` : name)
          }
          loadedSlices.add('employees')
        }),
      )
    }

    if (missing.includes('customers')) {
      tasks.push(
        safeGet('/api/v1/crm/accounts').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const name = String(row.name ?? '').trim()
            if (id && name)
              bundle.customers.set(id, name)
          }
          loadedSlices.add('customers')
        }),
      )
    }

    if (missing.includes('departments')) {
      tasks.push(
        safeGet('/api/v1/hr/departments').then(rows => {
          for (const row of rows) {
            const id = toStandardUuid(row.id)
            const code = String(row.code ?? '').trim()
            const name = String(row.name ?? '').trim()
            if (id && name)
              bundle.departments.set(id, name)
            if (code && name)
              bundle.departments.set(code, name)
          }
          loadedSlices.add('departments')
        }),
      )
    }

    await Promise.allSettled(tasks)
    bundle.fetchedAt = Date.now()
    pendingFetch = null

    return bundle
  })()

  return pendingFetch
}

/** 若命中映射则返回中文名称；若原值为裸 UUID 且未命中则返回友好占位，绝不展示裸 UUID。 */
export function resolveLabelOrFallback(
  map: ReadonlyMap<string, string>,
  rawValue: unknown,
  explicitLabel?: unknown,
  fallbackText = '未关联记录',
): string {
  const explicit = typeof explicitLabel === 'string' ? explicitLabel.trim() : ''
  if (explicit && !isUuidLike(explicit))
    return explicit

  const rawStr = typeof rawValue === 'string' ? rawValue.trim() : ''
  if (!rawStr)
    return fallbackText

  const hit = map.get(rawStr) ?? map.get(toStandardUuid(rawStr)) ?? map.get(normalizeUuidKey(rawStr))
  if (hit)
    return hit

  return isUuidLike(rawStr) ? fallbackText : rawStr
}
