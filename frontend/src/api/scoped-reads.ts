import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, canPermission, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { dataScopesFor, shopsForSubject } from '@/mocks/services/gap-c'
import { type ScopedEmployee, type ScopedExpense, type ScopedOrder, listScopedEmployees, listScopedExpenses, listScopedOrders } from '@/mocks/services/scoped-reads'
import { type MeDataScope, type MePayload, useSessionStore } from '@/stores/session'
import type { CurrencyCode } from '@/types/domain'
import { type Minor, addMinor, minorFromDecimal, mulQty, toDisplay } from '@/utils/money'
import { effectivePermission, roleSubject } from '@/utils/permission-engine'

const MAX_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

export interface ScopedContext {
  userId: string
  dataScopes: {
    orders: string[]
    expenses: string[]
    employees: string[]
  }
  shopsForSubject: string[]
}

interface BackendPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

interface BackendMoney {
  amountMinor: number | string
  currency?: string
}

interface BackendSalesOrderLine {
  qty: number
  unitPrice?: BackendMoney | number | string | null
  currency?: string | null
}

interface BackendSalesOrder {
  id: string
  orderNo: string
  storeId: string
  customerId?: string | null
  refund?: BackendMoney | null
  lines?: BackendSalesOrderLine[]
}

interface BackendExpenseClaimLine {
  category?: string | null
  description?: string | null
}

interface BackendExpenseClaim {
  id: string
  claimNo?: string | null
  employeeId?: string | null
  department?: string | null
  currency?: string | null
  total?: BackendMoney | number | string | null
  lines?: BackendExpenseClaimLine[]
}

interface BackendStoreItem {
  id: string
  name: string
}

interface BackendChannelItem {
  id: string
  storeId: string
  name: string
}

interface BackendHrEmployee {
  id: string
  userId?: string | null
  name?: string | null
  departmentCode?: string | null
  currency?: string | null
  baseSalary?: BackendMoney | string | null
  baseSalaryAmount?: string | number | null
  idNumber?: string | null
  bankAccount?: string | null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isAccessFallbackError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 403 || err.status === 404 || err.code === 'FORBIDDEN' || err.code === 'DATA_SCOPE_DENIED')
}

function normalizeCurrency(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function parseLineUnitPriceMinor(raw: unknown): Minor {
  if (isRecord(raw)) {
    const amountMinor = raw.amountMinor
    if (typeof amountMinor === 'number' && Number.isFinite(amountMinor))
      return Math.trunc(amountMinor)

    if (typeof amountMinor === 'string') {
      const trimmed = amountMinor.trim()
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

  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (typeof raw === 'string') {
    try {
      return minorFromDecimal(raw)
    }
    catch {
      return 0
    }
  }

  return 0
}

function isMaskedField(raw: unknown): boolean {
  if (typeof raw !== 'string')
    return false

  return raw.includes('*') || raw.includes('•')
}

function extractOptionalSalaryDisplay(
  baseSalary: unknown,
  baseSalaryAmount: unknown,
  currency: CurrencyCode,
): number | undefined {
  if (isRecord(baseSalary) && baseSalary.amountMinor !== undefined && baseSalary.amountMinor !== null && !isMaskedField(baseSalary.amountMinor)) {
    const salaryMinor = parseLineUnitPriceMinor(baseSalary)

    return toDisplay(salaryMinor, currency)
  }

  if (typeof baseSalaryAmount === 'number' && Number.isFinite(baseSalaryAmount))
    return baseSalaryAmount

  if (typeof baseSalaryAmount === 'string') {
    const trimmed = baseSalaryAmount.trim()
    if (trimmed.length > 0 && !isMaskedField(trimmed)) {
      const parsed = Number(trimmed)
      if (Number.isFinite(parsed))
        return parsed
    }
  }

  return undefined
}

async function fetchAllPages<T>(path: string): Promise<T[]> {
  const items: T[] = []
  let page = 1

  while (true) {
    const response = await httpRequest<BackendPageResponse<T>>('GET', path, {
      query: {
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

function extractScopeStrings(dataScopes: MeDataScope[], preferredEntities: readonly string[], allowFallbackFirst: boolean): string[] {
  for (const entity of preferredEntities) {
    const matched = dataScopes.find(item => item.entity === entity)
    if (matched && Array.isArray(matched.scopes))
      return matched.scopes.filter((scope): scope is string => typeof scope === 'string')
  }

  if (allowFallbackFirst && dataScopes.length > 0 && Array.isArray(dataScopes[0].scopes))
    return dataScopes[0].scopes.filter((scope): scope is string => typeof scope === 'string')

  return []
}

function extractFilterStoreIds(dataScopes: MeDataScope[]): string[] {
  const storeIds = new Set<string>()

  for (const scope of dataScopes) {
    const rawIds = scope.filters?.storeIds
    if (Array.isArray(rawIds)) {
      for (const item of rawIds) {
        if (typeof item === 'string' && item.trim().length > 0)
          storeIds.add(item.trim())
      }
    }
  }

  return [...storeIds]
}

async function loadRealShopIds(me: MePayload): Promise<string[]> {
  try {
    const stores = await fetchAllPages<BackendStoreItem>('/api/v1/stores')

    return stores.map(store => store.id)
  }
  catch (err: unknown) {
    if (!isAccessFallbackError(err))
      throw err
  }

  if (isRealModule('sales')) {
    try {
      const channels = await fetchAllPages<BackendChannelItem>('/api/v1/sales/channels')

      return channels.map(channel => channel.storeId || channel.id)
    }
    catch (err: unknown) {
      if (!isAccessFallbackError(err))
        throw err
    }
  }

  return extractFilterStoreIds(Array.isArray(me.dataScopes) ? me.dataScopes : [])
}

function subject() {
  const session = useSessionStore()

  return roleSubject(session.role, session.userId)
}

// 真实接口: GET /api/v1/sales/orders
export async function fetchScopedOrders() {
  if (!isRealModule('sales')) {
    await delay()
    assertPermission('sales_order:read')

    return listScopedOrders(subject())
  }

  const orders = await fetchAllPages<BackendSalesOrder>('/api/v1/sales/orders')

  return orders.map((order): ScopedOrder => {
    const lines = Array.isArray(order.lines) ? order.lines : []
    const currency = normalizeCurrency(order.refund?.currency ?? lines[0]?.currency)
    let totalMinor: Minor = 0

    for (const line of lines) {
      const qty = typeof line.qty === 'number' && Number.isFinite(line.qty) ? line.qty : 0
      const unitMinor = parseLineUnitPriceMinor(line.unitPrice)

      totalMinor = addMinor(totalMinor, mulQty(unitMinor, qty))
    }

    return {
      id: order.id,
      orderNo: order.orderNo,
      ownerId: order.customerId ?? '',
      department: '',
      shopId: order.storeId,
      total: toDisplay(totalMinor, currency),
      currency: currency as 'CNY',
    }
  })
}

// 真实接口: GET /api/v1/expense/claims
export async function fetchScopedExpenses() {
  if (!isRealModule('exp')) {
    await delay()
    assertPermission('expense_claim:read')

    return listScopedExpenses(subject())
  }

  const claims = await fetchAllPages<BackendExpenseClaim>('/api/v1/expense/claims')

  return claims.map((claim): ScopedExpense => {
    const currency = normalizeCurrency(
      isRecord(claim.total) ? claim.total.currency ?? claim.currency : claim.currency,
    )

    const totalMinor = parseLineUnitPriceMinor(claim.total)
    const firstLine = Array.isArray(claim.lines) ? claim.lines[0] : undefined
    const title = claim.claimNo || firstLine?.description || firstLine?.category || claim.id

    return {
      id: claim.id,
      title,
      ownerId: claim.employeeId ?? '',
      department: claim.department ?? '',
      shopId: '',
      amount: toDisplay(totalMinor, currency),
      currency: currency as 'CNY',
    }
  })
}

// 真实接口: GET /api/v1/hr/employees
export async function fetchScopedEmployees() {
  if (isRealModule('hr')) {
    try {
      const employees = await fetchAllPages<BackendHrEmployee>('/api/v1/hr/employees')

      return employees.map((emp): Partial<ScopedEmployee> => {
        const currency = normalizeCurrency(
          isRecord(emp.baseSalary) ? emp.baseSalary.currency ?? emp.currency : emp.currency,
        )

        const salary = extractOptionalSalaryDisplay(emp.baseSalary, emp.baseSalaryAmount, currency)

        return {
          id: emp.id,
          name: emp.name ?? '',
          ownerId: emp.userId ?? '',
          department: emp.departmentCode ?? '',
          shopId: '',
          ...(salary !== undefined ? { salary } : {}),
          ...(typeof emp.idNumber === 'string' && emp.idNumber.length > 0 && !isMaskedField(emp.idNumber)
            ? { idCard: emp.idNumber }
            : {}),
          ...(typeof emp.bankAccount === 'string' && emp.bankAccount.length > 0 && !isMaskedField(emp.bankAccount)
            ? { bankAccount: emp.bankAccount }
            : {}),
        }
      })
    }
    catch (err: unknown) {
      if (
        isAccessFallbackError(err)
        && !canPermission('employee_record:read')
        && !canPermission('employee_record:read_own')
      )
        assertPermission('employee_record:read')

      throw err
    }
  }

  await delay()

  if (getRealPermissionSnapshot() !== null) {
    if (!canPermission('employee_record:read') && !canPermission('employee_record:read_own'))
      assertPermission('employee_record:read')

    return listScopedEmployees(subject())
  }

  const current = subject()
  const readAll = effectivePermission(current, 'employee_record:read')

  if (readAll.deniedBy.length > 0 || (!readAll.allowed && !effectivePermission(current, 'employee_record:read_own').allowed))
    assertPermission('employee_record:read')

  return listScopedEmployees(current)
}

// 真实接口: GET /api/v1/auth/me + GET /api/v1/stores
export async function fetchScopedContext(): Promise<ScopedContext> {
  if (!isRealModule('sales') && !isRealModule('exp') && !isRealModule('hr') && !isRealModule('auth')) {
    await delay()

    const current = subject()

    return {
      userId: current.userId,
      dataScopes: {
        orders: dataScopesFor(current, 'sales_order:read'),
        expenses: dataScopesFor(current, 'expense_claim:read'),
        employees: dataScopesFor(current, 'employee_record:read'),
      },
      shopsForSubject: shopsForSubject(current),
    }
  }

  const me = await httpRequest<MePayload>('GET', '/api/v1/auth/me')
  const scopesList = Array.isArray(me.dataScopes) ? me.dataScopes : []
  const shopIds = await loadRealShopIds(me)

  return {
    userId: me.userId,
    dataScopes: {
      orders: extractScopeStrings(scopesList, ['SalesOrder', 'UserAccount'], true),
      expenses: extractScopeStrings(scopesList, ['ExpenseClaim'], false),
      employees: extractScopeStrings(scopesList, ['EmployeeRecord'], false),
    },
    shopsForSubject: shopIds,
  }
}
