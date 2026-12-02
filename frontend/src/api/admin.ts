import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, currentActor, database, delay } from '@/api/mock-client'
import { pageCatalog } from '@/config/pages'
import { roleTemplates } from '@/config/permissions'
import { FlowError } from '@/mocks/services/errors'
import { writeAudit } from '@/mocks/services/audit'
import type { AdminDictionary, AdminIntegration, AdminModule, AdminNotification, AdminSetting, RoleOverride } from '@/types/crm-admin'
import type { Role } from '@/types/domain'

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

function inferUserRole(roles: string[], rawRole: unknown, username: string, displayName: string): string {
  if (roles[0])
    return roles[0]

  const explicit = typeof rawRole === 'string' ? rawRole.trim() : ''
  if (explicit && explicit !== 'user')
    return explicit

  const hint = `${username} ${displayName}`.toLowerCase()
  if (hint.includes('admin') || hint.includes('管理'))
    return 'admin'
  if (hint.includes('auditor') || hint.includes('审计'))
    return 'auditor'
  if (hint.includes('finance') || hint.includes('财务') || hint.includes('会计') || hint.includes('出纳'))
    return 'finance'
  if (hint.includes('viewer') || hint.includes('访客') || hint.includes('只读'))
    return 'viewer'
  if (hint.includes('operator') || hint.includes('ops') || hint.includes('purchas') || hint.includes('warehouse') || hint.includes('运营') || hint.includes('采购') || hint.includes('仓'))
    return 'operator'

  return explicit || 'user'
}

function mapAdminUser(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const roles = Array.isArray(item.roles) ? item.roles.map(String) : []
  const username = String(item.username ?? '')
  const displayName = String(item.displayName ?? item.name ?? username)
  const isActive = item.isActive !== false

  return {
    id: String(item.id ?? ''),
    name: displayName,
    email: String(item.email ?? username),
    role: inferUserRole(roles, item.role, username, displayName),
    status: isActive ? 'active' : 'paused',
    stores: String(item.stores ?? '按数据范围策略'),
    username,
    displayName,
    isActive,
    permissionVersion: Number(item.permissionVersion ?? 0),
  }
}

function mapAdminModule(raw: unknown): AdminModule {
  const item = isRecord(raw) ? raw : {}
  const config = isRecord(item.config) ? item.config : {}
  const id = String(item.module ?? item.id ?? '')

  return {
    id,
    name: String(item.name ?? config.name ?? id),
    description: String(item.description ?? config.description ?? ''),
    enabled: Boolean(item.enabled),
  }
}

function mapRoleItem(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const role = String(item.id ?? item.role ?? '')

  return {
    role,
    label: String(item.name ?? item.label ?? role),
  }
}

function mapPermissionItem(raw: unknown) {
  const item = isRecord(raw) ? raw : {}
  const code = String(item.key ?? item.code ?? '')

  return {
    id: String(item.id ?? code),
    code,
    name: String(item.labelZh ?? item.name ?? item.labelEn ?? code),
  }
}

function mapDictionaries(rawItems: unknown[]): Array<AdminDictionary & Record<string, unknown>> {
  const result: Array<AdminDictionary & Record<string, unknown>> = []

  for (const raw of rawItems) {
    const item = isRecord(raw) ? raw : {}
    const group = String(item.key ?? item.group ?? '')
    const values = Array.isArray(item.values) ? item.values : []

    if (values.length === 0) {
      if (group) {
        result.push({
          id: String(item.id ?? group),
          group,
          code: String(item.code ?? group),
          label: String(item.label ?? group),
          active: item.active !== false,
        })
      }

      continue
    }

    values.forEach((entry, index) => {
      if (isRecord(entry)) {
        const code = String(entry.code ?? entry.value ?? `${group}-${index}`)

        result.push({
          id: String(entry.id ?? `${group}:${code}`),
          group,
          code,
          label: String(entry.label ?? entry.name ?? code),
          active: entry.active !== false,
        })
      }
      else {
        const code = String(entry)

        result.push({
          id: `${group}:${code}`,
          group,
          code,
          label: code,
          active: true,
        })
      }
    })
  }

  return result
}

function mapSettings(rawItems: unknown[]): Array<AdminSetting & Record<string, unknown>> {
  const result: Array<AdminSetting & Record<string, unknown>> = []

  for (const raw of rawItems) {
    const item = isRecord(raw) ? raw : {}
    const key = String(item.key ?? '')
    const rawValue = item.value

    if (key === 'system' && isRecord(rawValue) && Object.keys(rawValue).length > 0) {
      for (const [subKey, subVal] of Object.entries(rawValue)) {
        result.push({
          id: `system:${subKey}`,
          key: subKey,
          label: subKey,
          value: typeof subVal === 'boolean' || typeof subVal === 'string' ? subVal : JSON.stringify(subVal),
          description: '系统参数',
        })
      }

      continue
    }

    if (key) {
      result.push({
        id: String(item.id ?? key),
        key,
        label: String(item.label ?? key),
        value: typeof rawValue === 'boolean' || typeof rawValue === 'string' ? rawValue : JSON.stringify(rawValue ?? ''),
        description: String(item.description ?? ''),
      })
    }
  }

  return result
}

function mapAdminNotification(raw: unknown): AdminNotification & Record<string, unknown> {
  const item = isRecord(raw) ? raw : {}
  const after = isRecord(item.after) ? item.after : null
  const source = after && item.eventType === undefined && item.event === undefined ? after : item
  const id = String(source.id ?? source.ruleId ?? item.id ?? '')
  const eventType = String(source.eventType ?? source.event ?? '')
  const channels = Array.isArray(source.channels) ? source.channels.map(String) : []
  const channel = String(source.channel ?? (channels.length > 0 ? channels.join(', ') : 'in_app'))
  const minSeverity = typeof source.minSeverity === 'string' ? source.minSeverity : undefined
  const target = String(source.target ?? (minSeverity ? `最低级别：${minSeverity}` : '站内订阅'))

  return {
    id,
    ruleId: String(source.ruleId ?? id),
    channel,
    event: eventType,
    eventType,
    enabled: Boolean(source.enabled),
    target,
    ...(minSeverity ? { minSeverity } : {}),
    version: Number(source.version ?? item.version ?? 0),
  }
}

// 真实接口: GET /api/v1/admin/users
export async function fetchAdminUsers() {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/users')

    return extractItems(payload).map(mapAdminUser)
  }

  await delay()
  assertPermission('user_admin:read')

  const names = ['林夏', '周衡', '陈宁', 'Nina Wu', '王可', 'Ethan Li', '赵敏', '审计员']
  const roles = ['admin', 'operator', 'operator', 'finance', 'viewer', 'operator', 'finance', 'auditor']

  return names.map((name, index) => ({
    id: `usr-${index + 1}`,
    name,
    email: `${name.toLowerCase().replaceAll(' ', '.')}@northwind.example`,
    role: roles[index],
    status: index === 6 ? 'paused' : 'active',
    stores: index % 3 === 0 ? '全部店铺' : index % 2 === 0 ? 'Amazon US、Shopify' : 'Amazon UK、DE',
  }))
}

export interface PlatformAuthConnectPayload {
  accountAlias: string
  credential: string
  scopes?: string[]
  reason?: string
}

function formatIntegrationTimestamp(raw: unknown): string {
  if (typeof raw !== 'string' || raw.trim().length === 0)
    return '未同步'

  return raw.trim().slice(0, 19).replace('T', ' ')
}

function normalizeIntegrationStatus(rawStatus: unknown): AdminIntegration['status'] {
  if (rawStatus === 'connected')
    return 'connected'

  if (rawStatus === 'disabled')
    return 'disabled'

  return 'needs_attention'
}

function buildConnectorMetaMap(rawItems: unknown[]): Map<string, Record<string, unknown>> {
  const map = new Map<string, Record<string, unknown>>()

  for (const raw of rawItems) {
    if (!isRecord(raw))
      continue

    const key = String(raw.key ?? raw.id ?? '').trim()
    if (key)
      map.set(key, raw)
  }

  return map
}

function mapPlatformAuthIntegration(
  raw: unknown,
  connectorMap?: Map<string, Record<string, unknown>>,
): AdminIntegration & Record<string, unknown> {
  const item = isRecord(raw) ? raw : {}
  const platform = String(item.platform ?? '')
  const connector = connectorMap?.get(platform)
  const rawStatus = String(item.status ?? 'disconnected')

  const accountAlias = typeof item.accountAlias === 'string' && item.accountAlias.trim().length > 0
    ? item.accountAlias.trim()
    : ''

  const maskedCredential = typeof item.maskedCredential === 'string' && item.maskedCredential.trim().length > 0
    ? item.maskedCredential.trim()
    : null

  const scopes = Array.isArray(item.scopes) ? item.scopes.map(String) : []
  const capabilities = Array.isArray(connector?.capabilities) ? connector.capabilities.map(String) : []
  const formats = Array.isArray(connector?.formats) ? connector.formats.map(String) : []

  return {
    id: String(item.id ?? platform),
    name: String(item.displayName ?? connector?.name ?? platform),
    platform,
    status: normalizeIntegrationStatus(rawStatus),
    account: accountAlias || '未授权',
    lastSync: formatIntegrationTimestamp(item.updatedAt ?? item.connectedAt),
    authStatus: rawStatus,
    accountAlias: accountAlias || null,
    hasCredential: Boolean(item.hasCredential),
    maskedCredential,
    scopes,
    capabilities,
    formats,
    connectorKind: typeof connector?.kind === 'string' ? connector.kind : 'api',
    underlyingConnector: typeof connector?.underlyingConnector === 'string' ? connector.underlyingConnector : null,
    connectedBy: typeof item.connectedBy === 'string' ? item.connectedBy : null,
    connectedAt: typeof item.connectedAt === 'string' ? item.connectedAt : null,
    updatedAt: typeof item.updatedAt === 'string' ? item.updatedAt : null,
  }
}

// 真实接口(#19): GET /api/v1/integrations/platform-auths + GET /api/v1/integrations/connectors
export async function fetchIntegrations(): Promise<Array<AdminIntegration & Record<string, unknown>>> {
  if (isRealModule('integ')) {
    const [authsPayload, connectorsPayload] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/integrations/platform-auths', {
        query: { page: 1, pageSize: 50 },
      }),
      httpRequest<unknown>('GET', '/api/v1/integrations/connectors', {
        query: { page: 1, pageSize: 50 },
      }).catch(() => null),
    ])

    const connectorMap = buildConnectorMetaMap(extractItems(connectorsPayload))

    return extractItems(authsPayload).map(item => mapPlatformAuthIntegration(item, connectorMap))
  }

  await delay()
  assertPermission('integration:read')

  return (database().db.adminIntegrations ?? []) as Array<AdminIntegration & Record<string, unknown>>
}

// 真实接口: POST /api/v1/integrations/platform-auths/{platform}/connect
export async function connectPlatformAuth(
  platform: string,
  body: PlatformAuthConnectPayload,
): Promise<AdminIntegration & Record<string, unknown>> {
  const cleanPlatform = platform.trim()
  if (!cleanPlatform) {
    throw new FlowError('平台标识不能为空', {
      code: 'VALIDATION_ERROR',
      status: 422,
    })
  }

  const accountAlias = String(body.accountAlias ?? '').trim()
  if (!accountAlias) {
    throw new FlowError('账号别名不能为空', {
      code: 'VALIDATION_ERROR',
      status: 422,
    })
  }

  const credential = String(body.credential ?? '').trim()
  if (!credential || credential.includes('***')) {
    throw new FlowError('请提供有效的新凭据，禁止提交脱敏占位符', {
      code: 'VALIDATION_ERROR',
      status: 422,
    })
  }

  if (isRealModule('integ')) {
    const requestBody: Record<string, unknown> = {
      accountAlias,
      credential,
    }

    if (Array.isArray(body.scopes)) {
      const scopes = body.scopes.map(s => String(s).trim()).filter(Boolean)
      if (scopes.length > 0)
        requestBody.scopes = scopes
    }

    if (typeof body.reason === 'string' && body.reason.trim().length > 0)
      requestBody.reason = body.reason.trim()

    const updated = await httpRequest<unknown>(
      'POST',
      `/api/v1/integrations/platform-auths/${encodeURIComponent(cleanPlatform)}/connect`,
      { body: requestBody },
    )

    return mapPlatformAuthIntegration(updated)
  }

  await delay()

  const actor = assertPermission('integration:write')
  const db = database().db
  const list = db.adminIntegrations ?? []
  const now = new Date().toISOString().slice(0, 16).replace('T', ' ')
  const existing = list.find(item => item.platform.toLowerCase() === cleanPlatform.toLowerCase() || item.id === cleanPlatform)

  if (existing) {
    existing.status = 'connected'
    existing.account = accountAlias
    existing.lastSync = now
    writeAudit(db, actor, 'platform_auth.connected', 'platform_auth', existing.id, `连接平台 ${existing.platform}（${accountAlias}）`)
    database().persist()

    return existing as AdminIntegration & Record<string, unknown>
  }

  const created: AdminIntegration = {
    id: `int-${cleanPlatform}`,
    name: cleanPlatform,
    platform: cleanPlatform,
    status: 'connected',
    account: accountAlias,
    lastSync: now,
  }

  list.push(created)
  db.adminIntegrations = list
  writeAudit(db, actor, 'platform_auth.connected', 'platform_auth', created.id, `连接平台 ${cleanPlatform}（${accountAlias}）`)
  database().persist()

  return created as AdminIntegration & Record<string, unknown>
}

// 真实接口: DELETE /api/v1/integrations/platform-auths/{platform}
export async function disconnectPlatformAuth(
  platform: string,
  expectedVersion?: number,
): Promise<AdminIntegration & Record<string, unknown>> {
  const cleanPlatform = platform.trim()
  if (!cleanPlatform) {
    throw new FlowError('平台标识不能为空', {
      code: 'VALIDATION_ERROR',
      status: 422,
    })
  }

  if (expectedVersion !== undefined && (!Number.isInteger(expectedVersion) || expectedVersion < 0)) {
    throw new FlowError('expectedVersion 必须是非负整数', {
      code: 'VALIDATION_ERROR',
      status: 422,
    })
  }

  if (isRealModule('integ')) {
    const updated = await httpRequest<unknown>(
      'DELETE',
      `/api/v1/integrations/platform-auths/${encodeURIComponent(cleanPlatform)}`,
    )

    return mapPlatformAuthIntegration(updated)
  }

  await delay()

  const actor = assertPermission('integration:write')
  const db = database().db
  const list = db.adminIntegrations ?? []
  const existing = list.find(item => item.platform.toLowerCase() === cleanPlatform.toLowerCase() || item.id === cleanPlatform)

  if (!existing) {
    throw new FlowError(`平台 ${cleanPlatform} 尚未配置授权`, {
      code: 'NOT_FOUND',
      status: 404,
    })
  }

  existing.status = 'disabled'
  existing.lastSync = new Date().toISOString().slice(0, 16).replace('T', ' ')
  writeAudit(db, actor, 'platform_auth.disconnected', 'platform_auth', existing.id, `断开平台 ${existing.platform} 授权`)
  database().persist()

  return existing as AdminIntegration & Record<string, unknown>
}

// 真实接口: GET /api/v1/admin/modules
export async function fetchModules(): Promise<Array<AdminModule & Record<string, unknown>>> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/modules')

    return extractItems(payload).map(mapAdminModule) as Array<AdminModule & Record<string, unknown>>
  }

  await delay()
  assertPermission('permission:read')

  return (database().db.adminModules ?? []) as Array<AdminModule & Record<string, unknown>>
}

// 真实接口: GET /api/v1/admin/roles
export async function fetchRoles() {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/roles')

    return extractItems(payload).map(mapRoleItem)
  }

  await delay()
  assertPermission('permission:read')

  return ['admin', 'operator', 'finance', 'viewer', 'auditor'].map(role => ({ role, label: { admin: '管理员', operator: '运营', finance: '财务', viewer: '只读', auditor: '审计' }[role] }))
}

// 真实接口: GET /api/v1/admin/permissions
export async function fetchPermissions() {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/permissions')

    return extractItems(payload).map(mapPermissionItem)
  }

  await delay()
  assertPermission('permission:read')

  return ['view', 'create', 'update', 'delete', 'approve', 'export', 'ship', 'receive', 'suggest'].map((code, index) => ({ id: `perm-${index + 1}`, code, name: { view: '查看', create: '新建', update: '修改', delete: '删除', approve: '审批', export: '导出', ship: '发货', receive: '收货', suggest: '提交建议' }[code] }))
}

// 真实接口: GET /api/v1/admin/dictionaries
export async function fetchDictionaries(): Promise<Array<AdminDictionary & Record<string, unknown>>> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/dictionaries')

    return mapDictionaries(extractItems(payload))
  }

  await delay()
  assertPermission('permission:read')

  return (database().db.adminDicts ?? []) as Array<AdminDictionary & Record<string, unknown>>
}

// 真实接口(#17): GET /api/v1/notify/rules
export async function fetchNotifications(): Promise<Array<AdminNotification & Record<string, unknown>>> {
  if (isRealModule('notify')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/notify/rules', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapAdminNotification)
  }

  await delay()
  assertPermission('notification:read')

  return (database().db.adminNotifications ?? []) as Array<AdminNotification & Record<string, unknown>>
}

// 真实接口(#18): PATCH /api/v1/notify/rules/{id}
export async function updateNotification(id: string, enabled: boolean): Promise<AdminNotification> {
  if (isRealModule('notify')) {
    const listPayload = await httpRequest<unknown>('GET', '/api/v1/notify/rules', {
      query: { pageSize: 200 },
    })

    const targetRule = extractItems(listPayload)
      .filter(isRecord)
      .find(item => String(item.id ?? item.ruleId ?? '') === id)

    if (!targetRule) {
      throw new FlowError('通知规则不存在', {
        code: 'NOT_FOUND',
        status: 404,
      })
    }

    const eventType = String(targetRule.eventType ?? targetRule.event ?? '').trim()
    const expectedVersion = Number(targetRule.version ?? 0)

    const minSeverity = targetRule.minSeverity === 'info' || targetRule.minSeverity === 'warning'
      ? targetRule.minSeverity
      : undefined

    const body: Record<string, unknown> = {
      enabled,
      expectedVersion,
      eventType,
    }

    if (minSeverity !== undefined)
      body.minSeverity = minSeverity

    const updated = await httpRequest<unknown>('PATCH', `/api/v1/notify/rules/${encodeURIComponent(id)}`, {
      body,
    })

    return mapAdminNotification(updated)
  }

  await delay()

  const actor = currentActor()
  if (actor.role !== 'admin')
    throw new Error('只有管理员可以修改通知规则')

  const item = (database().db.adminNotifications ?? []).find(row => row.id === id)
  if (!item)
    throw new Error('通知规则不存在')

  item.enabled = enabled
  writeAudit(database().db, actor, 'admin.notification.updated', 'notification_rule', id, `${item.event}：${enabled ? '启用' : '停用'}`)
  database().persist()

  return item
}

// 真实接口: GET /api/v1/admin/settings
export async function fetchSettings(): Promise<Array<AdminSetting & Record<string, unknown>>> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/settings')

    return mapSettings(extractItems(payload))
  }

  await delay()
  assertPermission('permission:read')

  return (database().db.adminSettings ?? []) as Array<AdminSetting & Record<string, unknown>>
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
export async function saveRoleVisibility(role: Role, hiddenGroups: string[], hiddenPageIds: string[]) {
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
export async function resetRoleVisibility(role: Role) {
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
