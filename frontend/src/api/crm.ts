import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay } from '@/api/mock-client'
import { pageCatalog } from '@/config/pages'
import { roleTemplates } from '@/config/permissions'
import { projectAccount, projectAccounts } from '@/mocks/project'
import { FlowError } from '@/mocks/services/errors'
import { writeAudit } from '@/mocks/services/audit'
import { nextId } from '@/mocks/services/ids'
import type { CrmActivity, CrmLead, CrmOpportunityView, CrmReview, CrmTicketMessage, LeadStage, RoleOverride } from '@/types/crm-admin'
import type { CrmAccount, CrmAccountDetail, CrmRelatedOrder, CurrencyCode, Role } from '@/types/domain'
import type { CrmAccountEntity, CrmContactEntity, CrmOpportunityEntity, CrmTicketEntity } from '@/types/entities'
import { addMinor, convertMinor, minorFromDecimal, mulQty, toDisplay } from '@/utils/money'

const MAX_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']
const EDITABLE_LEAD_STAGES = new Set(['new', 'qualified', 'lost'])

const accountVersionCache = new Map<string, number>()
const leadVersionCache = new Map<string, number>()
const opportunityVersionCache = new Map<string, number>()
const ticketVersionCache = new Map<string, number>()

export interface CrmOpportunityDetail extends CrmOpportunityView {
  relatedOrders: Array<{ id: string; orderNo: string }>
}

export interface CrmContactDetail extends CrmContactEntity {
  accountName: string
  phone?: string
}

export interface CrmTicketDetail extends CrmTicketEntity {
  orderId: string | null
  account: CrmAccountEntity | undefined
  messages: CrmTicketMessage[]
}

export interface CrmLeadConvertResult {
  lead: CrmLead
  account: CrmAccountEntity
  contact: CrmContactEntity
  opportunity: CrmOpportunityEntity
}

export interface CrmAccountCreateInput {
  name: string
  kind?: string
  country?: string
  currency?: CurrencyCode
  ownerUserId?: string | null
  website?: string
  email?: string
  phone?: string
  note?: string
  tags?: string[]
}

export interface CrmLeadCreateInput {
  name: string
  company?: string
  email?: string
  phone?: string
  source?: string
  ownerUserId?: string | null
}

export interface CrmOpportunityWinInput {
  storeId?: string
  internalSku?: string
  qty?: number
  amount?: { amountMinor: number; currency: CurrencyCode }
  warehouseId?: string
}

export interface CrmActivityCreateInput {
  subject: string
  kind?: string
  scheduledAt?: string
  customerId?: string | null
  leadId?: string | null
  opportunityId?: string | null
  ownerUserId?: string | null
  status?: 'planned' | 'completed' | 'cancelled'
  note?: string
}

export interface CrmTicketReplyInput {
  content: string
  channel?: string
  nextStatus?: 'open' | 'in_progress' | 'resolved' | 'closed'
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

function isNotFoundError(err: unknown): boolean {
  return err instanceof FlowError && (err.status === 404 || err.code === 'NOT_FOUND')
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

function cacheVersion(cache: Map<string, number>, raw: Record<string, unknown>, id: string): void {
  if (id && typeof raw.version === 'number' && Number.isFinite(raw.version))
    cache.set(id, Math.trunc(raw.version))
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

async function tryFetchAllPages(
  path: string,
  baseQuery: Record<string, string | number | boolean | undefined | null> = {},
): Promise<Record<string, unknown>[]> {
  try {
    return await fetchAllPages(path, baseQuery)
  }
  catch (err: unknown) {
    if (isAuxAccessFallbackError(err))
      return []

    throw err
  }
}

async function getDetailOrNull(path: string): Promise<Record<string, unknown> | null> {
  try {
    const payload = await httpRequest<unknown>('GET', path)

    return isRecord(payload) ? payload : null
  }
  catch (err: unknown) {
    if (isNotFoundError(err))
      return null

    throw err
  }
}

async function resolveExpectedVersion(
  cache: Map<string, number>,
  id: string,
  detailPath: string,
): Promise<number | undefined> {
  const cached = cache.get(id)
  if (cached !== undefined)
    return cached

  const detail = await getDetailOrNull(detailPath)
  if (!detail)
    return undefined

  cacheVersion(cache, detail, id)

  return cache.get(id)
}

function normalizeAccountStatus(rawStatus: unknown): string {
  const status = String(rawStatus ?? 'active').trim()
  if (status === 'inactive')
    return '已停用'

  return status || 'active'
}

function normalizeActivityKind(rawKind: unknown): CrmActivity['kind'] {
  const kind = String(rawKind ?? 'call').trim()
  const lower = kind.toLowerCase()
  if (lower === 'call' || kind === '电话')
    return '电话'
  if (lower === 'email' || kind === '邮件')
    return '邮件'
  if (lower === 'meeting' || kind === '会议')
    return '会议'

  return '电话'
}

function normalizeActivityStatus(rawStatus: unknown): CrmActivity['status'] {
  const status = String(rawStatus ?? 'planned').trim().toLowerCase()
  if (status === 'completed' || status === 'done')
    return 'done'

  return 'planned'
}

function normalizeTicketStatusInput(status: string): 'open' | 'in_progress' | 'resolved' | 'closed' {
  const trimmed = status.trim()
  const lower = trimmed.toLowerCase()
  if (lower === 'open' || trimmed === '待处理')
    return 'open'
  if (lower === 'in_progress' || trimmed === '处理中')
    return 'in_progress'
  if (lower === 'resolved' || trimmed === '已解决')
    return 'resolved'
  if (lower === 'closed' || trimmed === '已关闭')
    return 'closed'

  return 'in_progress'
}

function normalizeLeadStage(rawStage: unknown): LeadStage {
  const stage = String(rawStage ?? 'new').trim()
  if (stage === 'new' || stage === 'qualified' || stage === 'proposal' || stage === 'converted')
    return stage

  return 'new'
}

function formatDatePart(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''

  const trimmed = raw.trim()

  return trimmed.length >= 10 ? trimmed.slice(0, 10) : trimmed
}

function formatDateTimeLabel(raw: unknown): string {
  if (typeof raw !== 'string')
    return ''

  const trimmed = raw.trim()
  if (trimmed.length >= 16 && trimmed.includes('T'))
    return `${trimmed.slice(0, 10)} ${trimmed.slice(11, 16)}`

  return trimmed
}

function mapCrmAccountEntity(raw: Record<string, unknown>): CrmAccountEntity {
  const id = String(raw.id ?? '')

  cacheVersion(accountVersionCache, raw, id)

  const tags = Array.isArray(raw.tags)
    ? raw.tags.map(item => String(item))
    : []

  return {
    id,
    name: String(raw.name ?? ''),
    kind: String(raw.kind ?? raw.type ?? 'enterprise'),
    country: String(raw.country ?? ''),
    owner: String(raw.owner ?? raw.ownerName ?? raw.ownerUserId ?? '—'),
    currency: normalizeCurrency(raw.currency),
    status: normalizeAccountStatus(raw.status),
    tags,
    website: String(raw.website ?? ''),
    email: raw.email == null ? '' : String(raw.email),
    phone: raw.phone == null ? '' : String(raw.phone),
    note: String(raw.note ?? ''),
  }
}

function mapCrmAccountSummary(
  raw: Record<string, unknown>,
  opportunities: Record<string, unknown>[],
  tickets: Record<string, unknown>[],
): CrmAccount {
  const entity = mapCrmAccountEntity(raw)

  const pipelineMinor = opportunities
    .filter(item => String(item.customerId ?? item.accountId ?? '') === entity.id)
    .reduce((sum, item) => {
      const money = parseMoneyMinor(item.expectedAmount ?? item.amount, entity.currency)

      return addMinor(sum, convertMinor(money.amountMinor, money.currency, entity.currency))
    }, 0)

  const relatedOrderCount = tickets.filter(
    item => String(item.customerId ?? item.accountId ?? '') === entity.id && Boolean(item.salesOrderId ?? item.orderId ?? item.orderNo),
  ).length

  return {
    id: entity.id,
    name: entity.name,
    type: entity.kind,
    country: entity.country,
    owner: entity.owner,
    currency: entity.currency,
    pipeline: toDisplay(pipelineMinor, entity.currency),
    orders: relatedOrderCount,
    status: entity.status,
    tags: entity.tags,
  }
}

function mapCrmLead(raw: Record<string, unknown>): CrmLead {
  const id = String(raw.id ?? '')

  cacheVersion(leadVersionCache, raw, id)

  const accountId = raw.customerId ?? raw.accountId
  const contactId = raw.contactId
  const opportunityId = raw.opportunityId

  return {
    id,
    name: String(raw.name ?? ''),
    company: String(raw.company ?? ''),
    email: raw.email == null ? '' : String(raw.email),
    source: String(raw.source ?? ''),
    owner: String(raw.owner ?? raw.ownerName ?? raw.ownerUserId ?? '—'),
    stage: normalizeLeadStage(raw.stage),
    accountId: accountId ? String(accountId) : null,
    contactId: contactId ? String(contactId) : null,
    opportunityId: opportunityId ? String(opportunityId) : null,
    createdAt: formatDatePart(raw.createdAt),
  }
}

function mapCrmContact(raw: Record<string, unknown>): CrmContactDetail {
  const accountId = String(raw.customerId ?? raw.accountId ?? '')

  return {
    id: String(raw.id ?? ''),
    accountId,
    name: String(raw.name ?? ''),
    title: String(raw.title ?? ''),
    email: raw.email == null ? '' : String(raw.email),
    ...(raw.phone !== undefined ? { phone: raw.phone == null ? '' : String(raw.phone) } : {}),
    accountName: String(raw.accountName ?? accountId),
  }
}

function mapCrmOpportunityEntity(raw: Record<string, unknown>): CrmOpportunityEntity {
  const id = String(raw.id ?? '')

  cacheVersion(opportunityVersionCache, raw, id)

  const fallbackCurrency = normalizeCurrency(raw.currency)
  const money = parseMoneyMinor(raw.expectedAmount ?? raw.amount, fallbackCurrency)

  return {
    id,
    accountId: String(raw.customerId ?? raw.accountId ?? ''),
    name: String(raw.name ?? ''),
    amount: money.amountMinor,
    currency: money.currency,
    stage: String(raw.stage ?? 'open'),
  }
}

function mapCrmOpportunityView(raw: Record<string, unknown>): CrmOpportunityView {
  const entity = mapCrmOpportunityEntity(raw)

  return {
    id: entity.id,
    accountId: entity.accountId,
    name: entity.name,
    amount: toDisplay(entity.amount, entity.currency),
    currency: entity.currency,
    stage: entity.stage,
    accountName: String(raw.accountName ?? entity.accountId),
  }
}

function mapCrmOpportunityDetail(raw: Record<string, unknown>): CrmOpportunityDetail {
  const view = mapCrmOpportunityView(raw)
  const relatedRaw = Array.isArray(raw.relatedOrders) ? raw.relatedOrders.filter(isRecord) : []

  const relatedOrders = relatedRaw.map(order => ({
    id: String(order.id ?? ''),
    orderNo: String(order.orderNo ?? order.id ?? ''),
  })).filter(order => order.id.length > 0)

  if (relatedOrders.length === 0 && raw.salesOrderId) {
    const orderId = String(raw.salesOrderId)

    relatedOrders.push({
      id: orderId,
      orderNo: String(raw.salesOrderNo ?? orderId),
    })
  }

  return {
    ...view,
    relatedOrders,
  }
}

function mapCrmActivity(raw: Record<string, unknown>): {
  id: string
  subject: string
  kind: CrmActivity['kind']
  at: string
  accountId: string | null
  owner: string
  status: CrmActivity['status']
} {
  const accountId = raw.customerId ?? raw.accountId

  return {
    id: String(raw.id ?? ''),
    subject: String(raw.subject ?? ''),
    kind: normalizeActivityKind(raw.kind),
    at: formatDateTimeLabel(raw.scheduledAt ?? raw.at ?? raw.createdAt),
    accountId: accountId ? String(accountId) : null,
    owner: String(raw.owner ?? raw.ownerName ?? raw.ownerUserId ?? '—'),
    status: normalizeActivityStatus(raw.status),
  }
}

function mapCrmTicketSummary(raw: Record<string, unknown>) {
  const id = String(raw.id ?? '')

  cacheVersion(ticketVersionCache, raw, id)

  const accountId = String(raw.customerId ?? raw.accountId ?? '')

  return {
    id,
    accountId,
    subject: String(raw.subject ?? ''),
    status: String(raw.status ?? 'open'),
    orderNo: raw.orderNo ? String(raw.orderNo) : null,
    accountName: String(raw.accountName ?? (accountId || '—')),
  }
}

function mapTicketReplies(ticketId: string, rawReplies: unknown): CrmTicketMessage[] {
  if (!Array.isArray(rawReplies))
    return []

  return rawReplies
    .filter(isRecord)
    .map((reply, index) => {
      const actorType = typeof reply.actorType === 'string' ? reply.actorType : ''
      const fallbackAuthor = actorType === 'agent' ? '智能体' : '客服'

      return {
        id: String(reply.id ?? `${ticketId}-reply-${index + 1}`),
        ticketId,
        author: String(reply.author ?? reply.authorName ?? reply.authorUserId ?? fallbackAuthor),
        text: String(reply.text ?? reply.content ?? reply.body ?? reply.message ?? ''),
        at: formatDateTimeLabel(reply.at ?? reply.repliedAt),
        internal: Boolean(reply.internal ?? false),
      }
    })
}

function mapCrmTicketDetail(
  raw: Record<string, unknown>,
  accountEntity?: CrmAccountEntity,
): CrmTicketDetail {
  const summary = mapCrmTicketSummary(raw)
  const rawOrderId = raw.salesOrderId ?? raw.orderId
  const rawMessages = Array.isArray(raw.replies) ? raw.replies : raw.messages

  let fallbackAccount: CrmAccountEntity | undefined = accountEntity
  if (!fallbackAccount && summary.accountId) {
    fallbackAccount = {
      id: summary.accountId,
      name: summary.accountName || summary.accountId,
      kind: 'enterprise',
      country: '',
      owner: '—',
      currency: 'USD',
      status: 'active',
      tags: [],
      website: '',
      email: '',
      phone: '',
      note: '',
    }
  }

  return {
    id: summary.id,
    accountId: summary.accountId,
    subject: summary.subject,
    status: summary.status,
    orderNo: summary.orderNo,
    orderId: rawOrderId ? String(rawOrderId) : null,
    account: fallbackAccount,
    messages: mapTicketReplies(summary.id, rawMessages),
  }
}

function mapCrmReview(raw: Record<string, unknown>): {
  id: string
  source: string
  author: string
  rating: number
  title: string
  content: string
  sku: string
  status: CrmReview['status']
} {
  const rawStatus = String(raw.status ?? 'pending').trim().toLowerCase()
  const status: CrmReview['status'] = rawStatus === 'published' ? 'published' : 'pending'

  return {
    id: String(raw.id ?? ''),
    source: String(raw.source ?? ''),
    author: String(raw.author ?? ''),
    rating: Number(raw.rating ?? 0),
    title: String(raw.title ?? ''),
    content: String(raw.content ?? ''),
    sku: String(raw.internalSku ?? raw.sku ?? ''),
    status,
  }
}

function mapOrderRelatedToAccount(raw: Record<string, unknown>, fallbackCurrency: CurrencyCode): CrmRelatedOrder {
  const id = String(raw.id ?? '')
  const currency = normalizeCurrency(raw.currency, fallbackCurrency)
  const lines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []

  const totalMinor = lines.reduce((sum, line) => {
    const qty = Number(line.qty ?? 0)
    const unit = parseMoneyMinor(line.unitPrice, currency).amountMinor

    return addMinor(sum, mulQty(unit, Number.isFinite(qty) ? qty : 0))
  }, 0)

  return {
    id,
    orderNo: String(raw.orderNo ?? id),
    amount: toDisplay(totalMinor, currency),
    currency,
    date: formatDatePart(raw.orderedAt ?? raw.createdAt),
    to: id ? `/orders/${id}` : undefined,
  }
}

function normalizeRolePermissions(rawPermissions: unknown): Record<string, string> {
  if (isRecord(rawPermissions)) {
    const result: Record<string, string> = {}
    for (const [key, value] of Object.entries(rawPermissions))
      result[key] = String(value)

    return result
  }

  if (Array.isArray(rawPermissions)) {
    const result: Record<string, string> = {}
    for (const item of rawPermissions) {
      if (typeof item === 'string')
        result[item] = 'allow'
      else if (isRecord(item) && typeof item.permissionKey === 'string')
        result[item.permissionKey] = String(item.effect ?? 'allow')
    }

    return result
  }

  return {}
}

function collectHiddenPermissionKeys(hiddenGroups: string[], hiddenPageIds: string[]): Set<string> {
  const keys = new Set<string>()

  for (const page of pageCatalog) {
    const isHidden = (page.group !== null && hiddenGroups.includes(page.group)) || hiddenPageIds.includes(page.id)
    if (!isHidden)
      continue

    for (const perm of page.requiredPermissions ?? [])
      keys.add(perm)

    for (const perm of page.requiredAnyPermissions ?? [])
      keys.add(perm)
  }

  return keys
}

function defaultTemplatePermissions(role: Role): Record<string, string> {
  const template = roleTemplates.find(item => item.id === role || item.legacyRole === role)
  if (!template)
    return {}

  const result: Record<string, string> = {}
  for (const item of template.permissions)
    result[item.permissionKey] = item.effect

  return result
}

/** 查询 CRM 客户列表（GET /api/v1/crm/accounts）。 */
export async function fetchAccounts() {
  if (isRealModule('crm')) {
    const [accounts, opportunities, tickets] = await Promise.all([
      fetchAllPages('/api/v1/crm/accounts'),
      tryFetchAllPages('/api/v1/crm/opportunities'),
      tryFetchAllPages('/api/v1/crm/tickets'),
    ])

    return accounts.map(item => mapCrmAccountSummary(item, opportunities, tickets))
  }

  await delay()
  assertPermission('customer:read')

  return projectAccounts(database().db)
}

/** 获取 CRM 客户详情（GET /api/v1/crm/accounts/{id}）。 */
export async function fetchAccount(id: string): Promise<CrmAccountDetail | null> {
  if (isRealModule('crm')) {
    const raw = await getDetailOrNull(`/api/v1/crm/accounts/${encodeURIComponent(id)}`)
    if (!raw)
      return null

    const [contactsRaw, opportunitiesRaw, ticketsRaw, ordersRaw] = await Promise.all([
      tryFetchAllPages('/api/v1/crm/contacts', { customerId: id }),
      tryFetchAllPages('/api/v1/crm/opportunities'),
      tryFetchAllPages('/api/v1/crm/tickets'),
      isRealModule('sales') ? tryFetchAllPages('/api/v1/sales/orders') : Promise.resolve([]),
    ])

    const accountOpps = opportunitiesRaw.filter(item => String(item.customerId ?? item.accountId ?? '') === id)
    const accountTickets = ticketsRaw.filter(item => String(item.customerId ?? item.accountId ?? '') === id)
    const summary = mapCrmAccountSummary(raw, accountOpps, accountTickets)
    const entity = mapCrmAccountEntity(raw)

    const contacts = contactsRaw.map(person => ({
      name: String(person.name ?? ''),
      title: String(person.title ?? ''),
      email: person.email == null ? '' : String(person.email),
    }))

    const opportunities = accountOpps.map(opp => {
      const money = parseMoneyMinor(opp.expectedAmount ?? opp.amount, entity.currency)

      return {
        name: String(opp.name ?? ''),
        amount: toDisplay(money.amountMinor, money.currency),
        currency: money.currency,
        stage: String(opp.stage ?? 'open'),
      }
    })

    const accountOrders = ordersRaw
      .filter(order => String(order.customerId ?? '') === id)
      .map(order => mapOrderRelatedToAccount(order, entity.currency))

    const relatedOrders: CrmRelatedOrder[] = accountOrders.length > 0
      ? accountOrders
      : accountOpps
        .filter(opp => Boolean(opp.salesOrderId))
        .map(opp => {
          const orderId = String(opp.salesOrderId)
          const money = parseMoneyMinor(opp.expectedAmount ?? opp.amount, entity.currency)

          return {
            id: orderId,
            orderNo: String(opp.salesOrderNo ?? orderId),
            amount: toDisplay(money.amountMinor, money.currency),
            currency: money.currency,
            date: formatDatePart(opp.updatedAt ?? opp.createdAt),
            to: `/orders/${orderId}`,
          }
        })

    const tickets = accountTickets.map(ticket => ({
      id: String(ticket.id ?? ''),
      subject: String(ticket.subject ?? ''),
      status: String(ticket.status ?? 'open'),
    }))

    return {
      ...summary,
      website: entity.website,
      email: entity.email,
      phone: entity.phone,
      note: entity.note,
      contacts,
      opportunities,
      relatedOrders,
      tickets,
    }
  }

  await delay()
  assertPermission('customer:read')

  return projectAccount(database().db, id)
}

/** 新建 CRM 客户（POST /api/v1/crm/accounts）。 */
export async function createCrmAccount(input: CrmAccountCreateInput): Promise<CrmAccount> {
  if (isRealModule('crm')) {
    const body: Record<string, unknown> = {
      name: input.name,
    }

    if (input.kind !== undefined)
      body.kind = input.kind
    if (input.country !== undefined)
      body.country = input.country
    if (input.currency !== undefined)
      body.currency = input.currency
    if (input.ownerUserId !== undefined)
      body.ownerUserId = input.ownerUserId
    if (input.website !== undefined)
      body.website = input.website
    if (input.email !== undefined)
      body.email = input.email
    if (input.phone !== undefined)
      body.phone = input.phone
    if (input.note !== undefined)
      body.note = input.note
    if (input.tags !== undefined)
      body.tags = input.tags

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/crm/accounts', { body })

    return mapCrmAccountSummary(payload, [], [])
  }

  await delay()

  const actor = assertPermission('customer:create')
  const db = database().db

  const account: CrmAccountEntity = {
    id: nextId(db, 'acc'),
    name: input.name,
    kind: input.kind ?? 'enterprise',
    country: input.country ?? 'US',
    owner: actor.name,
    currency: input.currency ?? 'USD',
    status: 'active',
    tags: input.tags ?? [],
    website: input.website ?? '',
    email: input.email ?? '',
    phone: input.phone ?? '',
    note: input.note ?? '',
  }

  db.crmAccounts.push(account)
  writeAudit(db, actor, 'create_customer', 'crm_account', account.id, `创建客户 ${account.name}`)
  database().persist()

  return projectAccounts(db).find(item => item.id === account.id) ?? {
    id: account.id,
    name: account.name,
    type: account.kind,
    country: account.country,
    owner: account.owner,
    currency: account.currency,
    pipeline: 0,
    orders: 0,
    status: account.status,
    tags: account.tags,
  }
}

/** 停用 CRM 客户（POST /api/v1/crm/accounts/{id}/deactivate）。 */
export async function deactivateCrmAccount(id: string, reason?: string): Promise<CrmAccount | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      accountVersionCache,
      id,
      `/api/v1/crm/accounts/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = {}
    if (reason && reason.trim().length > 0)
      body.reason = reason.trim()
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/crm/accounts/${encodeURIComponent(id)}/deactivate`,
      { body },
    )

    return mapCrmAccountSummary(payload, [], [])
  }

  await delay()

  const actor = assertPermission('customer:write')
  const db = database().db
  const row = db.crmAccounts.find(item => item.id === id)
  if (!row)
    return null

  row.status = 'inactive'
  writeAudit(db, actor, 'deactivate_customer', 'crm_account', id, reason ?? '停用客户')
  database().persist()

  return projectAccounts(db).find(item => item.id === id) ?? null
}

/** 分页查询销售线索列表（GET /api/v1/crm/leads）。 */
export async function fetchCrmLeads() {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/leads')

    return items.map(mapCrmLead)
  }

  await delay()
  assertPermission('lead:read')

  return database().db.crmLeads ?? []
}

/** 新建销售线索（POST /api/v1/crm/leads）。 */
export async function createCrmLead(input: CrmLeadCreateInput): Promise<CrmLead> {
  if (isRealModule('crm')) {
    const body: Record<string, unknown> = {
      name: input.name,
    }

    if (input.company !== undefined)
      body.company = input.company
    if (input.email !== undefined)
      body.email = input.email
    if (input.phone !== undefined)
      body.phone = input.phone
    if (input.source !== undefined)
      body.source = input.source
    if (input.ownerUserId !== undefined)
      body.ownerUserId = input.ownerUserId

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/crm/leads', { body })

    return mapCrmLead(payload)
  }

  await delay()

  const actor = assertPermission('lead:create')
  const db = database().db
  if (!db.crmLeads)
    db.crmLeads = []

  const lead: CrmLead = {
    id: nextId(db, 'lead'),
    name: input.name,
    company: input.company ?? '',
    email: input.email ?? '',
    source: input.source ?? 'website',
    owner: actor.name,
    stage: 'new',
    accountId: null,
    contactId: null,
    opportunityId: null,
    createdAt: actor.at.slice(0, 10),
  }

  db.crmLeads.push(lead)
  writeAudit(db, actor, 'create_lead', 'crm_lead', lead.id, `创建线索 ${lead.name}`)
  database().persist()

  return lead
}

/** 分页查询商机列表（GET /api/v1/crm/opportunities）。 */
export async function fetchCrmOpportunities() {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/opportunities')

    return items.map(mapCrmOpportunityView)
  }

  await delay()
  assertPermission('lead:read')

  return database().db.crmOpportunities.map(item => ({
    ...item,
    amount: toDisplay(item.amount, item.currency),
    accountName: database().db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId,
  }))
}

/** 分页查询联系人列表（GET /api/v1/crm/contacts，保留服务端脱敏字段）。 */
export async function fetchCrmContacts(): Promise<Array<{
  id: string
  accountId: string
  name: string
  title: string
  email: string
  phone?: string
  accountName: string
}>> {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/contacts')

    return items.map(item => {
      const mapped = mapCrmContact(item)

      return {
        id: mapped.id,
        accountId: mapped.accountId,
        name: mapped.name,
        title: mapped.title,
        email: mapped.email,
        ...(mapped.phone !== undefined ? { phone: mapped.phone } : {}),
        accountName: mapped.accountName,
      }
    })
  }

  await delay()
  assertPermission('contact:read')

  return database().db.crmContacts.map(item => ({
    id: item.id,
    accountId: item.accountId,
    name: item.name,
    title: item.title,
    email: item.email,
    accountName: database().db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId,
  }))
}

/** 分页查询跟进日历列表（GET /api/v1/crm/activities）。 */
export async function fetchCrmActivities(): Promise<Array<{
  id: string
  subject: string
  kind: CrmActivity['kind']
  at: string
  accountId: string | null
  owner: string
  status: CrmActivity['status']
}>> {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/activities')

    return items.map(mapCrmActivity)
  }

  await delay()
  assertPermission('contact:read')

  return (database().db.crmActivities ?? []).map(item => ({
    id: item.id,
    subject: item.subject,
    kind: item.kind,
    at: item.at,
    accountId: item.accountId,
    owner: item.owner,
    status: item.status,
  }))
}

/** 新建跟进提醒（POST /api/v1/crm/activities）。 */
export async function createCrmActivity(input: CrmActivityCreateInput): Promise<CrmActivity> {
  if (isRealModule('crm')) {
    const body: Record<string, unknown> = {
      subject: input.subject,
    }

    if (input.kind !== undefined)
      body.kind = input.kind
    if (input.scheduledAt !== undefined)
      body.scheduledAt = input.scheduledAt
    if (input.customerId !== undefined)
      body.customerId = input.customerId
    if (input.leadId !== undefined)
      body.leadId = input.leadId
    if (input.opportunityId !== undefined)
      body.opportunityId = input.opportunityId
    if (input.ownerUserId !== undefined)
      body.ownerUserId = input.ownerUserId
    if (input.status !== undefined)
      body.status = input.status
    if (input.note !== undefined)
      body.note = input.note

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/crm/activities', { body })

    return mapCrmActivity(payload)
  }

  await delay()

  const actor = assertPermission('customer:write')
  const db = database().db
  if (!db.crmActivities)
    db.crmActivities = []

  const activity: CrmActivity = {
    id: nextId(db, 'act'),
    subject: input.subject,
    kind: normalizeActivityKind(input.kind ?? 'call'),
    at: input.scheduledAt ? formatDateTimeLabel(input.scheduledAt) : actor.at.slice(0, 16),
    accountId: input.customerId ?? null,
    owner: actor.name,
    status: normalizeActivityStatus(input.status ?? 'planned'),
  }

  db.crmActivities.push(activity)
  writeAudit(db, actor, 'create_activity', 'crm_activity', activity.id, `新建跟进 ${activity.subject}`)
  database().persist()

  return activity
}

/** 分页查询售后工单列表（GET /api/v1/crm/tickets）。 */
export async function fetchCrmTickets() {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/tickets')

    return items.map(mapCrmTicketSummary)
  }

  await delay()
  assertPermission('ticket:read')

  const db = database().db

  return db.crmTickets.map(item => ({
    ...item,
    accountName: db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId,
  }))
}

/** 分页查询客户评价列表（GET /api/v1/crm/reviews）。 */
export async function fetchCrmReviews(): Promise<Array<{
  id: string
  source: string
  author: string
  rating: number
  title: string
  content: string
  sku: string
  status: CrmReview['status']
}>> {
  if (isRealModule('crm')) {
    const items = await fetchAllPages('/api/v1/crm/reviews')

    return items.map(mapCrmReview)
  }

  await delay()
  assertPermission('ticket:read')

  return (database().db.crmReviews ?? []).map(item => ({
    id: item.id,
    source: item.source,
    author: item.author,
    rating: item.rating,
    title: item.title,
    content: item.content,
    sku: item.sku,
    status: item.status,
  }))
}

/** 查询 CRM 看板汇总（GET /api/v1/crm/dashboard）。 */
export async function fetchCrmDashboard() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/dashboard')
    const raw = isRecord(payload) ? payload : {}
    const byCurrency = Array.isArray(raw.pipelineByCurrency) ? raw.pipelineByCurrency.filter(isRecord) : []

    let pipelineMinor = 0
    if (byCurrency.length > 0) {
      for (const entry of byCurrency) {
        const currency = normalizeCurrency(entry.currency)
        const amountMinor = parseMinorNumber(entry.amountMinor)

        pipelineMinor = addMinor(pipelineMinor, convertMinor(amountMinor, currency, 'USD'))
      }
    }
    else {
      pipelineMinor = parseMinorNumber(raw.pipelineMinor ?? raw.pipeline ?? raw.totalPipelineAmount)
    }

    return {
      leads: Number(raw.openLeads ?? raw.leads ?? raw.totalLeads ?? 0),
      openTickets: Number(raw.openTickets ?? 0),
      opportunities: Number(raw.openOpportunities ?? raw.opportunities ?? raw.totalOpportunities ?? 0),
      pipeline: toDisplay(pipelineMinor, 'USD'),
    }
  }

  await delay()
  assertPermission('customer:read')

  const db = database().db

  return {
    leads: db.crmLeads?.length ?? 0,
    openTickets: db.crmTickets.filter(item => item.status !== 'resolved').length,
    opportunities: db.crmOpportunities.length,
    pipeline: toDisplay(db.crmOpportunities.reduce((sum, item) => addMinor(sum, convertMinor(item.amount, item.currency, 'USD')), 0), 'USD'),
  }
}

/** 获取销售线索详情（GET /api/v1/crm/leads/{id}）。 */
export async function fetchLead(id: string): Promise<CrmLead | null> {
  if (isRealModule('crm')) {
    const raw = await getDetailOrNull(`/api/v1/crm/leads/${encodeURIComponent(id)}`)

    return raw ? mapCrmLead(raw) : null
  }

  await delay()
  assertPermission('lead:read')

  return database().db.crmLeads?.find(item => item.id === id) ?? null
}

/** 获取商机详情（GET /api/v1/crm/opportunities/{id}）。 */
export async function fetchOpportunity(id: string): Promise<CrmOpportunityDetail | null> {
  if (isRealModule('crm')) {
    const raw = await getDetailOrNull(`/api/v1/crm/opportunities/${encodeURIComponent(id)}`)

    return raw ? mapCrmOpportunityDetail(raw) : null
  }

  await delay()
  assertPermission('lead:read')

  const db = database().db
  const item = db.crmOpportunities.find(row => row.id === id)

  if (!item)
    return null

  return {
    ...item,
    amount: toDisplay(item.amount, item.currency),
    accountName: db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId,
    relatedOrders: db.orders
      .filter(order => order.opportunityId === item.id)
      .map(order => ({ id: order.id, orderNo: order.orderNo })),
  }
}

/** 商机赢单（POST /api/v1/crm/opportunities/{id}/win）。 */
export async function winCrmOpportunity(id: string, input: CrmOpportunityWinInput = {}): Promise<CrmOpportunityDetail | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      opportunityVersionCache,
      id,
      `/api/v1/crm/opportunities/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = {}

    if (input.storeId !== undefined)
      body.storeId = input.storeId
    if (input.internalSku !== undefined)
      body.internalSku = input.internalSku
    if (input.qty !== undefined)
      body.qty = input.qty
    if (input.amount !== undefined)
      body.amount = input.amount
    if (input.warehouseId !== undefined)
      body.warehouseId = input.warehouseId
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/crm/opportunities/${encodeURIComponent(id)}/win`,
      { body },
    )

    return mapCrmOpportunityDetail(payload)
  }

  await delay()

  const actor = assertPermission('customer:write')
  const db = database().db
  const item = db.crmOpportunities.find(row => row.id === id)
  if (!item)
    return null

  item.stage = '赢单'
  writeAudit(db, actor, 'win_opportunity', 'crm_opportunity', id, `商机 ${item.name} 赢单`)
  database().persist()

  return fetchOpportunity(id)
}

/** 商机输单（POST /api/v1/crm/opportunities/{id}/lose）。 */
export async function loseCrmOpportunity(id: string, lossReason: string): Promise<CrmOpportunityDetail | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      opportunityVersionCache,
      id,
      `/api/v1/crm/opportunities/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = {
      lossReason,
    }

    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/crm/opportunities/${encodeURIComponent(id)}/lose`,
      { body },
    )

    return mapCrmOpportunityDetail(payload)
  }

  await delay()

  const actor = assertPermission('customer:write')
  const db = database().db
  const item = db.crmOpportunities.find(row => row.id === id)
  if (!item)
    return null

  item.stage = '输单'
  writeAudit(db, actor, 'lose_opportunity', 'crm_opportunity', id, `商机 ${item.name} 输单：${lossReason}`)
  database().persist()

  return fetchOpportunity(id)
}

/** 获取联系人详情（GET /api/v1/crm/contacts/{id}，保留服务端脱敏字段）。 */
export async function fetchContact(id: string): Promise<CrmContactDetail | null> {
  if (isRealModule('crm')) {
    const raw = await getDetailOrNull(`/api/v1/crm/contacts/${encodeURIComponent(id)}`)

    return raw ? mapCrmContact(raw) : null
  }

  await delay()
  assertPermission('contact:read')

  const db = database().db
  const item = db.crmContacts.find(row => row.id === id)

  return item ? { ...item, accountName: db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId } : null
}

/** 获取售后工单详情（GET /api/v1/crm/tickets/{id}）。 */
export async function fetchTicket(id: string): Promise<CrmTicketDetail | null> {
  if (isRealModule('crm')) {
    const raw = await getDetailOrNull(`/api/v1/crm/tickets/${encodeURIComponent(id)}`)
    if (!raw)
      return null

    const customerId = String(raw.customerId ?? raw.accountId ?? '')
    let accountEntity: CrmAccountEntity | undefined

    if (customerId) {
      try {
        const accountRaw = await getDetailOrNull(`/api/v1/crm/accounts/${encodeURIComponent(customerId)}`)
        if (accountRaw)
          accountEntity = mapCrmAccountEntity(accountRaw)
      }
      catch (err: unknown) {
        if (!isAuxAccessFallbackError(err))
          throw err
      }
    }

    return mapCrmTicketDetail(raw, accountEntity)
  }

  await delay()
  assertPermission('ticket:read')

  const db = database().db
  const item = db.crmTickets.find(row => row.id === id)

  const order = item?.orderNo ? db.orders.find(row => row.orderNo === item.orderNo) : undefined

  if (!item)
    return null

  return {
    ...item,
    orderId: order?.id ?? null,
    account: db.crmAccounts.find(account => account.id === item.accountId),
    messages: (db.crmTicketMessages ?? []).filter(message => message.ticketId === id),
  }
}

/** 更新线索阶段（PATCH /api/v1/crm/leads/{id}/stage，仅支持 new / qualified / lost）。 */
export async function updateCrmLeadStage(id: string, stage: LeadStage | 'lost'): Promise<CrmLead | null> {
  if (isRealModule('crm')) {
    if (!EDITABLE_LEAD_STAGES.has(stage)) {
      throw new FlowError('后端仅支持将线索阶段变更为 new、qualified 或 lost', {
        code: 'VALIDATION_ERROR',
        status: 422,
      })
    }

    const expectedVersion = await resolveExpectedVersion(
      leadVersionCache,
      id,
      `/api/v1/crm/leads/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = { stage }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<Record<string, unknown> | null>(
      'PATCH',
      `/api/v1/crm/leads/${encodeURIComponent(id)}/stage`,
      { body },
    )

    return payload && isRecord(payload) ? mapCrmLead(payload) : null
  }

  await delay()

  const actor = assertPermission('lead:write')

  return database().updateLeadStage(id, stage as LeadStage, actor)
}

/** 线索转化为客户、联系人与商机（POST /api/v1/crm/leads/{id}/convert）。 */
export async function convertCrmLead(id: string): Promise<CrmLeadConvertResult | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      leadVersionCache,
      id,
      `/api/v1/crm/leads/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = {}
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/crm/leads/${encodeURIComponent(id)}/convert`,
      { body },
    )

    if (!isRecord(payload))
      return null

    const rawLead = isRecord(payload.lead) ? payload.lead : payload

    const rawCustomer = isRecord(payload.customer)
      ? payload.customer
      : (isRecord(payload.account) ? payload.account : null)

    const rawContact = isRecord(payload.contact) ? payload.contact : null
    const rawOpportunity = isRecord(payload.opportunity) ? payload.opportunity : null

    if (!rawCustomer || !rawContact || !rawOpportunity)
      return null

    const account = mapCrmAccountEntity(rawCustomer)
    const contactDetail = mapCrmContact(rawContact)

    return {
      lead: mapCrmLead(rawLead),
      account,
      contact: {
        id: contactDetail.id,
        accountId: contactDetail.accountId,
        name: contactDetail.name,
        title: contactDetail.title,
        email: contactDetail.email,
      },
      opportunity: mapCrmOpportunityEntity(rawOpportunity),
    }
  }

  await delay()

  const actor = assertPermission('lead:create')

  return database().convertLead(id, actor)
}

/** 新建内部售后工单（POST /api/v1/crm/tickets）。 */
export async function createCrmTicket(input: { accountId: string
  orderNo: string | null
  subject: string }): Promise<CrmTicketEntity> {
  if (isRealModule('crm')) {
    const body: Record<string, unknown> = {
      ...(input.accountId ? { customerId: input.accountId } : {}),
      ...(input.orderNo ? { orderNo: input.orderNo } : {}),
      subject: input.subject,
    }

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/crm/tickets', { body })
    const summary = mapCrmTicketSummary(payload)

    return {
      id: summary.id,
      accountId: summary.accountId,
      subject: summary.subject,
      status: summary.status,
      orderNo: summary.orderNo,
    }
  }

  await delay()

  const actor = assertPermission('ticket:create')

  return database().addTicket(input, actor)
}

/** 更新售后工单状态（PATCH /api/v1/crm/tickets/{id}/status）。 */
export async function updateCrmTicketStatus(id: string, status: string): Promise<CrmTicketEntity | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      ticketVersionCache,
      id,
      `/api/v1/crm/tickets/${encodeURIComponent(id)}`,
    )

    const normalizedStatus = normalizeTicketStatusInput(status)

    const body: Record<string, unknown> = {
      status: normalizedStatus,
      ...(expectedVersion !== undefined ? { expectedVersion } : {}),
    }

    const payload = await httpRequest<Record<string, unknown> | null>(
      'PATCH',
      `/api/v1/crm/tickets/${encodeURIComponent(id)}/status`,
      { body },
    )

    if (!payload || !isRecord(payload))
      return null

    const summary = mapCrmTicketSummary(payload)

    return {
      id: summary.id,
      accountId: summary.accountId,
      subject: summary.subject,
      status: summary.status,
      orderNo: summary.orderNo,
    }
  }

  await delay()

  const actor = assertPermission('ticket:write')

  return database().updateTicketStatus(id, status, actor)
}

/** 工单对外回复买家（POST /api/v1/crm/tickets/{id}/replies）。 */
export async function replyCrmTicket(id: string, input: CrmTicketReplyInput): Promise<CrmTicketDetail | null> {
  if (isRealModule('crm')) {
    const expectedVersion = await resolveExpectedVersion(
      ticketVersionCache,
      id,
      `/api/v1/crm/tickets/${encodeURIComponent(id)}`,
    )

    const body: Record<string, unknown> = {
      content: input.content,
    }

    if (input.channel !== undefined)
      body.channel = input.channel
    if (input.nextStatus !== undefined)
      body.nextStatus = input.nextStatus
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/crm/tickets/${encodeURIComponent(id)}/replies`,
      { body },
    )

    if (payload.applied === false)
      return fetchTicket(id)

    return mapCrmTicketDetail(payload)
  }

  await delay()

  const actor = assertPermission('ticket:write')
  const db = database().db
  const ticket = db.crmTickets.find(item => item.id === id)
  if (!ticket)
    return null

  if (!db.crmTicketMessages)
    db.crmTicketMessages = []

  db.crmTicketMessages.push({
    id: nextId(db, 'msg'),
    ticketId: id,
    author: actor.name,
    text: input.content,
    at: actor.at,
    internal: false,
  })
  if (input.nextStatus)
    ticket.status = input.nextStatus

  writeAudit(db, actor, 'reply_ticket', 'crm_ticket', id, input.content)
  database().persist()

  return fetchTicket(id)
}

/**
 * @deprecated 后端无独立 role-overrides 路由；真实模式下直接返回空列表，请改用角色权限点接口。
 */
export async function fetchRoleOverrides(): Promise<RoleOverride[]> {
  if (isRealModule('iam'))
    return []

  await delay()
  assertPermission('permission:read')

  return JSON.parse(JSON.stringify(database().db.roleOverrides ?? []))
}

/**
 * @deprecated 请改用角色权限管理接口；真实模式下通过 GET/PUT /api/v1/admin/roles/{role}/permissions 持久化更新。
 */
export async function saveCrmRoleOverride(role: Parameters<ReturnType<typeof database>['saveRoleOverride']>[0], hiddenGroups: string[], hiddenPageIds: string[]) {
  if (isRealModule('iam')) {
    const rolePayload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/admin/roles/${encodeURIComponent(role)}`)
    const permissions = normalizeRolePermissions(rolePayload.permissions)
    const deniedKeys = collectHiddenPermissionKeys(hiddenGroups, hiddenPageIds)

    for (const key of deniedKeys)
      permissions[key] = 'deny'

    await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/admin/roles/${encodeURIComponent(role)}/permissions`,
      { body: { permissions } },
    )

    return
  }

  await delay()
  database().saveRoleOverride(role, hiddenGroups, hiddenPageIds, assertPermission('permission:write'))
}

/**
 * @deprecated 请改用角色权限管理接口；真实模式下通过 GET/PUT /api/v1/admin/roles/{role}/permissions 恢复默认权限。
 */
export async function resetCrmRoleOverride(role: Parameters<ReturnType<typeof database>['resetRoleOverride']>[0]) {
  if (isRealModule('iam')) {
    const rolePayload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/admin/roles/${encodeURIComponent(role)}`)
    const currentPermissions = normalizeRolePermissions(rolePayload.permissions)
    const templatePermissions = defaultTemplatePermissions(role)
    const nextPermissions: Record<string, string> = {}

    if (Object.keys(templatePermissions).length > 0) {
      Object.assign(nextPermissions, templatePermissions)
    }
    else {
      for (const [key, effect] of Object.entries(currentPermissions)) {
        if (effect !== 'deny')
          nextPermissions[key] = effect
      }
    }

    await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/admin/roles/${encodeURIComponent(role)}/permissions`,
      { body: { permissions: nextPermissions } },
    )

    return
  }

  await delay()
  database().resetRoleOverride(role, assertPermission('permission:write'))
}
