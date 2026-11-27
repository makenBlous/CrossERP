import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay } from '@/api/mock-client'
import { pageCatalog } from '@/config/pages'
import { roleTemplates } from '@/config/permissions'
import { projectAccount, projectAccounts } from '@/mocks/project'
import type { CrmLead, CrmOpportunityView, CrmTicketMessage, LeadStage, RoleOverride } from '@/types/crm-admin'
import type { Role } from '@/types/domain'
import type { CrmAccountEntity, CrmContactEntity, CrmOpportunityEntity, CrmTicketEntity } from '@/types/entities'
import { addMinor, convertMinor, toDisplay } from '@/utils/money'

export interface CrmOpportunityDetail extends CrmOpportunityView {
  relatedOrders: Array<{ id: string; orderNo: string }>
}

export interface CrmContactDetail extends CrmContactEntity {
  accountName: string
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

// 未来(P5): GET /api/v1/crm/accounts
export async function fetchAccounts() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/accounts')

    return extractItems(payload) as ReturnType<typeof projectAccounts>
  }

  await delay()
  assertPermission('customer:read')

  return projectAccounts(database().db)
}

// 未来(P5): GET /api/v1/crm/accounts/{id}
export async function fetchAccount(id: string) {
  if (isRealModule('crm'))
    return httpRequest<ReturnType<typeof projectAccount>>('GET', `/api/v1/crm/accounts/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('customer:read')

  return projectAccount(database().db, id)
}

// 未来(P5): GET /api/v1/crm/leads
export async function fetchCrmLeads() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/leads')

    return extractItems(payload) as NonNullable<ReturnType<typeof database>['db']['crmLeads']>
  }

  await delay()
  assertPermission('lead:read')

  return database().db.crmLeads ?? []
}

// 未来(P5): GET /api/v1/crm/opportunities
export async function fetchCrmOpportunities() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/opportunities')

    return extractItems(payload) as Array<{ id: string; accountId: string; name: string; amount: number; currency: 'USD' | 'CNY' | 'EUR' | 'GBP' | 'JPY'; stage: string; accountName: string }>
  }

  await delay()
  assertPermission('lead:read')

  return database().db.crmOpportunities.map(item => ({ ...item, amount: toDisplay(item.amount, item.currency), accountName: database().db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId }))
}

// 未来(P5): GET /api/v1/crm/contacts
export async function fetchCrmContacts() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/contacts')

    return extractItems(payload) as Array<{ id: string; accountId: string; name: string; title: string; email: string; accountName: string }>
  }

  await delay()
  assertPermission('contact:read')

  return database().db.crmContacts.map(item => ({ ...item, accountName: database().db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId }))
}

// 未来(P5): GET /api/v1/crm/activities
export async function fetchCrmActivities() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/activities')

    return extractItems(payload) as NonNullable<ReturnType<typeof database>['db']['crmActivities']>
  }

  await delay()
  assertPermission('contact:read')

  return database().db.crmActivities ?? []
}

// 未来(P5): GET /api/v1/crm/tickets
export async function fetchCrmTickets() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/tickets')

    return extractItems(payload) as Array<{ id: string; accountId: string; subject: string; status: string; orderNo: string | null; accountName: string }>
  }

  await delay()
  assertPermission('ticket:read')

  const db = database().db

  return db.crmTickets.map(item => ({ ...item, accountName: db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId }))
}

// 未来(P5): GET /api/v1/crm/reviews
export async function fetchCrmReviews() {
  if (isRealModule('crm')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/crm/reviews')

    return extractItems(payload) as NonNullable<ReturnType<typeof database>['db']['crmReviews']>
  }

  await delay()
  assertPermission('ticket:read')

  return database().db.crmReviews ?? []
}

// 未来(P5): GET /api/v1/crm/dashboard
export async function fetchCrmDashboard() {
  if (isRealModule('crm'))
    return httpRequest<{ leads: number; openTickets: number; opportunities: number; pipeline: number }>('GET', '/api/v1/crm/dashboard')

  await delay()
  assertPermission('customer:read')

  const db = database().db

  return { leads: db.crmLeads?.length ?? 0, openTickets: db.crmTickets.filter(item => item.status !== 'resolved').length, opportunities: db.crmOpportunities.length, pipeline: toDisplay(db.crmOpportunities.reduce((sum, item) => addMinor(sum, convertMinor(item.amount, item.currency, 'USD')), 0), 'USD') }
}

// 未来(P5): GET /api/v1/crm/leads/{id}
export async function fetchLead(id: string) {
  if (isRealModule('crm'))
    return httpRequest<NonNullable<ReturnType<typeof database>['db']['crmLeads']>[number] | null>('GET', `/api/v1/crm/leads/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('lead:read')

  return database().db.crmLeads?.find(item => item.id === id) ?? null
}

// 未来(P5): GET /api/v1/crm/opportunities/{id}
export async function fetchOpportunity(id: string): Promise<CrmOpportunityDetail | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmOpportunityDetail | null>('GET', `/api/v1/crm/opportunities/${encodeURIComponent(id)}`)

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

// 未来(P5): GET /api/v1/crm/contacts/{id}
export async function fetchContact(id: string): Promise<CrmContactDetail | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmContactDetail | null>('GET', `/api/v1/crm/contacts/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('contact:read')

  const db = database().db
  const item = db.crmContacts.find(row => row.id === id)

  return item ? { ...item, accountName: db.crmAccounts.find(account => account.id === item.accountId)?.name ?? item.accountId } : null
}

// 未来(P5): GET /api/v1/crm/tickets/{id}
export async function fetchTicket(id: string): Promise<CrmTicketDetail | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmTicketDetail | null>('GET', `/api/v1/crm/tickets/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('ticket:read')

  const db = database().db
  const item = db.crmTickets.find(row => row.id === id)

  const order = item?.orderNo ? db.orders.find(row => row.orderNo === item.orderNo) : undefined

  return item ? { ...item, orderId: order?.id ?? null, account: db.crmAccounts.find(account => account.id === item.accountId), messages: (db.crmTicketMessages ?? []).filter(message => message.ticketId === id) } : null
}

// 未来(P5): PATCH /api/v1/crm/leads/{id}/stage
export async function updateCrmLeadStage(id: string, stage: LeadStage): Promise<CrmLead | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmLead | null>('PATCH', `/api/v1/crm/leads/${encodeURIComponent(id)}/stage`, { body: { stage } })

  await delay()

  const actor = assertPermission('lead:write')

  return database().updateLeadStage(id, stage, actor)
}

// 未来(P5): POST /api/v1/crm/leads/{id}/convert
export async function convertCrmLead(id: string): Promise<CrmLeadConvertResult | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmLeadConvertResult | null>('POST', `/api/v1/crm/leads/${encodeURIComponent(id)}/convert`, { body: {} })

  await delay()

  const actor = assertPermission('lead:create')

  return database().convertLead(id, actor)
}

// 未来(P5): POST /api/v1/crm/tickets
export async function createCrmTicket(input: { accountId: string
  orderNo: string | null
  subject: string }): Promise<CrmTicketEntity> {
  if (isRealModule('crm'))
    return httpRequest<CrmTicketEntity>('POST', '/api/v1/crm/tickets', { body: input })

  await delay()

  const actor = assertPermission('ticket:create')

  return database().addTicket(input, actor)
}

// 未来(P5): PATCH /api/v1/crm/tickets/{id}/status
export async function updateCrmTicketStatus(id: string, status: string): Promise<CrmTicketEntity | null> {
  if (isRealModule('crm'))
    return httpRequest<CrmTicketEntity | null>('PATCH', `/api/v1/crm/tickets/${encodeURIComponent(id)}/status`, { body: { status } })

  await delay()

  const actor = assertPermission('ticket:write')

  return database().updateTicketStatus(id, status, actor)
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
