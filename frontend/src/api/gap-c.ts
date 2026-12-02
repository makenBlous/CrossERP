import { type LookupBundle, isUuidLike, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { delay } from '@/api/mock-client'
import { permissionCatalog, roleTemplates } from '@/config/permissions'
import * as service from '@/mocks/services/gap-c'
import { useSessionStore } from '@/stores/session'
import type { CurrencyCode, Role } from '@/types/domain'
import type { DataScopeRuleType, PermissionEffect } from '@/types/foundation'
import type { FieldAccess, GapCAccessReview, GapCAgentTrace, GapCAlert, GapCApprovalKind, GapCApprovalRow, GapCApprovalRule, GapCApprovalStatus, GapCArchiveRun, GapCAuditRow, GapCDataScope, GapCEffectiveRow, GapCFieldPolicy, GapCMatrixCell, GapCMatrixEffect, GapCNotification, GapCPermissionChange, GapCReport, GapCReportBuilder, GapCReportResult, GapCRetention, GapCRoleCopyInput, GapCRoleView, GapCSodRule, GapCSubscription, GapCTemporaryGrant, GapCUser } from '@/types/gap-c'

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

function unwrapData<T = Record<string, unknown>>(payload: unknown): T {
  if (isRecord(payload) && isRecord(payload.data))
    return payload.data as T

  return payload as T
}

function mapApprovalKind(rawType: string): GapCApprovalKind {
  if (rawType === 'expense' || rawType === 'leave' || rawType === 'purchase' || rawType === 'voucher' || rawType === 'agent')
    return rawType

  if (rawType.includes('agent'))
    return 'agent'

  if (rawType.includes('purchase'))
    return 'purchase'

  if (rawType.includes('expense'))
    return 'expense'

  if (rawType.includes('leave'))
    return 'leave'

  return 'voucher'
}

function mapApprovalStatus(rawStatus: string): GapCApprovalStatus {
  if (rawStatus === 'approved' || rawStatus === 'initiator_confirmed' || rawStatus === 'auto_effective')
    return 'approved'

  if (rawStatus === 'rejected' || rawStatus === 'withdrawn')
    return 'rejected'

  if (rawStatus === 'cc')
    return 'cc'

  return 'pending'
}

function mapGapCApprovalRow(raw: unknown): GapCApprovalRow {
  const item = isRecord(raw) ? raw : {}
  const resolution = isRecord(item.resolution) ? item.resolution : {}
  const effect = isRecord(resolution.effect) ? resolution.effect : {}
  const typeStr = String(item.type ?? 'default')

  return {
    id: String(item.id ?? ''),
    kind: mapApprovalKind(typeStr),
    typeLabel: typeStr,
    title: String(item.title ?? item.targetType ?? item.id ?? ''),
    submitter: String(item.submitter ?? ''),
    submitterId: String(item.submitter ?? ''),
    department: String(effect.department ?? ''),
    shopId: String(effect.storeId ?? ''),
    amount: Number(effect.amountMinor ?? effect.amount ?? 0) || 0,
    currency: String(effect.currency ?? 'CNY') as CurrencyCode,
    status: mapApprovalStatus(String(item.status ?? 'pending')),
    origin: item.origin === 'agent' ? 'agent' : 'human',
    agentSuggestionId: item.origin === 'agent' ? String(item.targetId ?? '') : undefined,
    submittedAt: String(item.submittedAt ?? item.initiatorConfirmedAt ?? ''),
    summary: String(resolution.note ?? `${String(item.targetType ?? '')} ${String(item.targetId ?? '')}`.trim()),
    approvalLevel: Number(item.step ?? 0) + 1,
    nextApprover: String(resolution.mode ?? ''),
  }
}

function mapWorkflowRules(rawItems: unknown[]): GapCApprovalRule[] {
  const result: GapCApprovalRule[] = []

  for (const raw of rawItems) {
    const rule = isRecord(raw) ? raw : {}
    const ruleId = String(rule.id ?? '')
    const approvalType = String(rule.approvalType ?? 'default')
    const steps = Array.isArray(rule.steps) ? rule.steps : []

    if (steps.length === 0) {
      result.push({
        id: ruleId,
        type: approvalType,
        level: 1,
        minAmount: 0,
        approver: '默认审批人',
        department: '全部部门',
        imEnabled: Boolean(rule.enabled),
      })

      continue
    }

    steps.forEach((step, index) => {
      const stepObj = isRecord(step) ? step : {}

      result.push({
        id: ruleId,
        type: approvalType,
        level: index + 1,
        minAmount: Number(stepObj.minAmount ?? 0),
        maxAmount: typeof stepObj.maxAmount === 'number' ? stepObj.maxAmount : undefined,
        approver: String(stepObj.role ?? stepObj.userId ?? stepObj.kind ?? '审批人'),
        department: String(stepObj.department ?? '全部部门'),
        imEnabled: Boolean(stepObj.imEnabled ?? rule.enabled),
      })
    })
  }

  return result
}

function mapGapCAuditRow(raw: unknown): GapCAuditRow {
  const item = isRecord(raw) ? raw : {}
  const actorTypeRaw = String(item.actorType ?? 'human')
  const actorType: GapCAuditRow['actorType'] = actorTypeRaw === 'agent' || actorTypeRaw === 'system' ? actorTypeRaw : 'human'
  const rawActorId = item.actorId ? String(item.actorId) : ''
  const agentId = item.agentId ? String(item.agentId) : ''

  return {
    id: String(item.id ?? ''),
    at: String(item.at ?? ''),
    actor: agentId || rawActorId || actorType,
    actorId: rawActorId || agentId || `role:${actorType}`,
    actorIdInferred: !rawActorId,
    actorType,
    onBehalfOf: item.onBehalfOf ? String(item.onBehalfOf) : undefined,
    action: String(item.action ?? ''),
    objectType: String(item.refType ?? ''),
    objectId: String(item.refId ?? ''),
    reason: String(item.reason ?? (item.diff ? JSON.stringify(item.diff) : item.action ?? '')),
    approvalId: item.approvalId ? String(item.approvalId) : undefined,
    ipDevice: String(item.channel ?? 'api'),
    agentSuggestionId: actorType === 'agent' ? String(item.refId ?? '') : undefined,
  }
}

function mapGapCAlert(raw: unknown): GapCAlert {
  const item = isRecord(raw) ? raw : {}
  const kind = String(item.kind ?? '')
  const detail = item.detail
  const severity: GapCAlert['severity'] = kind.includes('tamper') || kind.includes('high') ? 'high' : 'medium'

  return {
    id: String(item.id ?? ''),
    severity,
    title: kind || '安全告警',
    detail: isRecord(detail) ? JSON.stringify(detail) : String(detail ?? ''),
    createdAt: String(item.createdAt ?? ''),
    resolved: String(item.status ?? '') === 'resolved',
  }
}

function mapGapCRetention(rawPayload: unknown): GapCRetention {
  const items = extractItems(rawPayload)
  const first = isRecord(items[0]) ? items[0] : (isRecord(rawPayload) ? rawPayload : {})
  const retainDays = Number(first.retainDays ?? 3650)

  return {
    businessYears: Math.max(1, Math.round(retainDays / 365)),
    aiYears: 3,
    archiveAfterDays: 365,
    lastArchiveAt: String(first.archiveBefore ?? ''),
    immutable: true,
  }
}

function mapGapCArchiveRun(raw: unknown): GapCArchiveRun {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? ''),
    policyId: String(item.chain ?? 'audit_log'),
    startedAt: String(item.createdAt ?? new Date().toISOString()),
    archivedCount: Number(item.rowCount ?? 0),
    status: 'completed',
    note: item.uptoHash ? `uptoHash: ${String(item.uptoHash)}` : '归档完成',
  }
}

function mapGapCFieldPolicy(raw: unknown): GapCFieldPolicy {
  const item = isRecord(raw) ? raw : {}
  const fieldKey = String(item['field_key'] ?? item.fieldKey ?? '')
  const masked = Boolean(item.masked)
  const access: FieldAccess = masked ? 'masked' : 'visible'

  return {
    id: String(item.id ?? ''),
    roleId: 'all',
    roleName: '全局策略',
    objectType: String(item.permission ?? ''),
    fieldKey,
    fieldLabel: fieldKey,
    access,
    sensitive: masked,
  }
}

function mapGapCDataScope(raw: unknown): GapCDataScope {
  const item = isRecord(raw) ? raw : {}
  const scopeType = String(item['scope_type'] ?? item.scopeType ?? 'self') as DataScopeRuleType
  const values = Array.isArray(item.values) ? item.values.map(String) : []

  return {
    id: String(item.id ?? ''),
    roleId: String(item['role_id'] ?? item.roleId ?? ''),
    roleName: String(item.name ?? ''),
    objectType: String(item.entity ?? '*'),
    scope: scopeType,
    values,
    description: `${String(item.name ?? '')} (${scopeType})`,
  }
}

function mapGapCTemporaryGrant(raw: unknown, bundle?: LookupBundle): GapCTemporaryGrant {
  const item = isRecord(raw) ? raw : {}
  const expiresAt = String(item['expires_at'] ?? item.expiresAt ?? '')
  const revokedAt = item['revoked_at'] ?? item.revokedAt
  const expired = Boolean(revokedAt) || (expiresAt.length > 0 && Date.parse(expiresAt) <= Date.now())
  const uid = String(item['user_id'] ?? item.userId ?? '')

  return {
    id: String(item.id ?? ''),
    userId: uid,
    userName: bundle ? resolveLabelOrFallback(bundle.users, uid, item.userName, '系统用户') : (isUuidLike(item.userName) ? '系统用户' : String(item.userName ?? '系统用户')),
    permissionKey: String(item.permission ?? item.permissionKey ?? ''),
    effect: (item.effect === 'deny' ? 'deny' : 'allow') as PermissionEffect,
    reason: String(item.reason ?? ''),
    startsAt: String(item['starts_at'] ?? item.startsAt ?? ''),
    expiresAt,
    status: expired ? 'expired' : 'active',
  }
}

function mapGapCAccessReview(raw: unknown, bundle?: LookupBundle): GapCAccessReview {
  const item = isRecord(raw) ? raw : {}
  const snapshot = isRecord(item.snapshot) ? item.snapshot : {}
  const rawState = String(item.state ?? 'open')
  const status: GapCAccessReview['status'] = rawState === 'confirmed' ? 'confirmed' : rawState === 'revoked' ? 'revoked' : 'pending'
  const uid = String(item['user_id'] ?? item.userId ?? '')
  const revUid = String(item['reviewed_by'] ?? item.reviewedBy ?? '')

  return {
    id: String(item.id ?? ''),
    userId: uid,
    userName: bundle ? resolveLabelOrFallback(bundle.users, uid, snapshot.userName, '系统用户') : (isUuidLike(snapshot.userName) ? '系统用户' : String(snapshot.userName ?? '系统用户')),
    reviewer: revUid ? (bundle ? resolveLabelOrFallback(bundle.users, revUid, undefined, '管理员') : (isUuidLike(revUid) ? '管理员' : revUid)) : '待指派',
    dueAt: String(item['created_at'] ?? item.createdAt ?? ''),
    permissionCount: Number(snapshot.permissionCount ?? 0),
    unusedCount: Number(snapshot.unusedCount ?? 0),
    status,
  }
}

function mapGapCRoleView(raw: unknown): GapCRoleView {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  const name = String(item.name ?? id)
  const template = roleTemplates.find(tpl => tpl.id === id)
  const rawPerms = item.permissions

  const permissions = isRecord(rawPerms)
    ? Object.entries(rawPerms).map(([permissionKey, effect]) => ({
      permissionKey,
      effect: (effect === 'deny' ? 'deny' : 'allow') as PermissionEffect,
      source: id,
    }))
    : (template?.permissions ?? [])

  const dataScopes = Array.isArray(item.dataScopes)
    ? (item.dataScopes.map(String) as DataScopeRuleType[])
    : (template?.defaultDataScopes ?? ['self'])

  return {
    id,
    nameZh: template?.nameZh ?? name,
    nameEn: template?.nameEn ?? name,
    parentIds: Array.isArray(item.parentIds) ? item.parentIds.map(String) : [],
    permissions,
    defaultDataScopes: dataScopes,
    fieldRestrictions: template?.fieldRestrictions ?? {},
    legacyRole: template?.legacyRole,
    erpnextRefs: template?.erpnextRefs ?? [],
    odooRefs: template?.odooRefs ?? [],
    memberCount: Number(item.memberCount ?? 0),
    status: item.active === false ? 'paused' : 'active',
    isCustom: !template,
  }
}

function mapGapCSodRule(raw: unknown): GapCSodRule {
  const item = isRecord(raw) ? raw : {}
  const permissions = Array.isArray(item.permissions) ? item.permissions.map(String) : []

  return {
    id: String(item.id ?? ''),
    firstAction: permissions[0] ?? String(item.name ?? ''),
    secondAction: permissions[1] ?? '',
    objectType: '全部审批单',
    enabled: Boolean(item.enabled),
    reason: String(item.name ?? ''),
  }
}

const REPORT_SOURCE_ENTITY_MAP: Record<string, string> = {
  orders: 'SalesOrder',
  expenses: 'PurchaseOrder',
  employees: 'Supplier',
  audit: 'StockMovement',
}

const REPORT_ENTITY_WHITELIST: Record<string, readonly string[]> = {
  SalesOrder: ['id', 'storeId', 'orderNo', 'orderedAt', 'status', 'fulfillment', 'warehouseId', 'trackingNo', 'shippedAt', 'refund', 'customerId', 'opportunityId', 'shipmentId'],
  InventoryPosition: ['warehouseId', 'warehouseKind', 'internalSku', 'batchId', 'balanceQty', 'balanceValue', 'movingAverageUnitCost'],
  StockMovement: ['id', 'postedAt', 'warehouseId', 'internalSku', 'batchId', 'qtyDelta', 'valueDelta', 'balanceQty', 'balanceValue', 'movingAverageUnitCost', 'refType', 'refId'],
  PurchaseOrder: ['id', 'version', 'supplierId', 'currency', 'rate', 'status', 'total', 'baseTotal', 'updatedAt'],
  Shipment: ['id', 'version', 'status', 'carrierId', 'originWarehouseId', 'destinationWarehouseId', 'eta', 'updatedAt'],
  Supplier: ['id', 'version', 'name', 'currency', 'status', 'updatedAt'],
  PurchaseReceipt: ['id', 'version', 'poId', 'supplierId', 'warehouseId', 'status', 'occurredAt', 'currency', 'total', 'baseTotal', 'updatedAt'],
}

const REPORT_FIELD_ALIASES: Record<string, Record<string, string>> = {
  SalesOrder: {
    orderNo: 'orderNo',
    store: 'storeId',
    storeId: 'storeId',
    owner: 'customerId',
    amount: 'refund',
    status: 'status',
    orderedAt: 'orderedAt',
    shippedAt: 'shippedAt',
    fulfillment: 'fulfillment',
    trackingNo: 'trackingNo',
    refund: 'refund',
  },
  PurchaseOrder: {
    title: 'id',
    department: 'supplierId',
    owner: 'supplierId',
    amount: 'total',
    total: 'total',
    status: 'status',
    currency: 'currency',
    updatedAt: 'updatedAt',
  },
  Supplier: {
    name: 'name',
    department: 'status',
    status: 'status',
    currency: 'currency',
    updatedAt: 'updatedAt',
  },
  StockMovement: {
    action: 'refType',
    refType: 'refType',
    actor: 'internalSku',
    actorId: 'refId',
    object: 'warehouseId',
    at: 'postedAt',
    postedAt: 'postedAt',
    internalSku: 'internalSku',
    qtyDelta: 'qtyDelta',
    balanceQty: 'balanceQty',
  },
}

function mapNotificationCategory(kind: string): GapCNotification['category'] {
  const normalized = kind.toLowerCase()
  if (normalized.includes('approval'))
    return 'approval'

  if (normalized.includes('budget'))
    return 'budget'

  if (normalized.includes('agent') || normalized.includes('ai'))
    return 'agent'

  return 'system'
}

function resolveNotificationHref(refEntity: string, refId: string): string | undefined {
  if (!refEntity)
    return undefined

  if (refEntity === 'Approval')
    return refId ? `/approvals/${refId}` : '/approvals'

  if (refEntity === 'SalesOrder')
    return refId ? `/orders/${refId}` : '/orders'

  if (refEntity === 'PurchaseOrder')
    return refId ? `/procurement/orders/${refId}` : '/procurement/orders'

  if (refEntity === 'InventoryAlert')
    return '/inventory/alerts'

  return undefined
}

function mapGapCNotification(raw: unknown): GapCNotification {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.messageId ?? item.id ?? '')
  const kind = String(item.kind ?? item.category ?? 'system')
  const refEntity = item.refEntity ? String(item.refEntity) : ''
  const refId = item.refId ? String(item.refId) : ''
  const readAt = item.readAt

  const isRead = typeof item.read === 'boolean'
    ? item.read
    : Boolean(readAt) || String(item.status ?? '') === 'read'

  const defaultTitle = refEntity && refId ? `${kind} · ${refEntity}` : (kind || '站内消息')
  const defaultBody = [refEntity, refId].filter(Boolean).join(' / ') || kind

  return {
    id,
    title: String(item.title ?? defaultTitle),
    body: String(item.body ?? item.detail ?? defaultBody),
    category: mapNotificationCategory(kind),
    read: isRead,
    createdAt: String(item.createdAt ?? ''),
    href: typeof item.href === 'string' ? item.href : resolveNotificationHref(refEntity, refId),
  }
}

function mapGapCSubscriptions(subItems: unknown[], ruleItems: unknown[]): GapCSubscription[] {
  const channelMap = new Map<string, { id: string; inApp: boolean; feishu: boolean; wecom: boolean; email: boolean; description: string }>()

  for (const rawRule of ruleItems) {
    if (!isRecord(rawRule))
      continue

    const eventType = String(rawRule.eventType ?? '')
    if (!eventType)
      continue

    const minSeverity = rawRule.minSeverity ? `最低级别：${String(rawRule.minSeverity)}` : '站内事件通知'

    channelMap.set(eventType, {
      id: String(rawRule.id ?? rawRule.ruleId ?? eventType),
      inApp: false,
      feishu: false,
      wecom: false,
      email: false,
      description: rawRule.enabled === false ? `${minSeverity}（规则已停用）` : minSeverity,
    })
  }

  for (const rawSub of subItems) {
    if (!isRecord(rawSub))
      continue

    const eventType = String(rawSub.eventType ?? rawSub.event ?? '')
    if (!eventType)
      continue

    const existing = channelMap.get(eventType) ?? {
      id: String(rawSub.id ?? eventType),
      inApp: false,
      feishu: false,
      wecom: false,
      email: false,
      description: '站内事件通知',
    }

    const channel = String(rawSub.channel ?? '')
    if (channel === 'in_app')
      existing.inApp = true
    else if (channel === 'feishu')
      existing.feishu = true
    else if (channel === 'wecom')
      existing.wecom = true
    else if (channel === 'email')
      existing.email = true

    channelMap.set(eventType, existing)
  }

  return [...channelMap.entries()].map(([event, entry]) => ({
    id: entry.id,
    event,
    description: entry.description,
    inApp: entry.inApp,
    feishu: entry.feishu,
    wecom: entry.wecom,
    email: entry.email,
  }))
}

function mapGapCReport(raw: unknown): GapCReport {
  const item = isRecord(raw) ? raw : {}
  const sourceEntity = String(item.sourceEntity ?? item.module ?? 'SalesOrder')

  const columns = Array.isArray(item.columns)
    ? item.columns.map(col => (isRecord(col) ? String(col.field ?? '') : String(col))).filter(Boolean)
    : []

  return {
    id: String(item.id ?? ''),
    name: String(item.name ?? ''),
    description: String(item.description ?? `来源实体：${sourceEntity}`),
    module: sourceEntity,
    lastRunAt: String(item.updatedAt ?? item.lastRunAt ?? ''),
    permissionKey: String(item.permissionKey ?? 'report:read'),
    columns,
  }
}

function splitCsvLine(line: string): string[] {
  const cells: string[] = []
  let current = ''
  let inQuotes = false

  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i]!
    if (inQuotes) {
      if (ch === '"' && line[i + 1] === '"') {
        current += '"'
        i += 1
      }
      else if (ch === '"') {
        inQuotes = false
      }
      else {
        current += ch
      }
    }
    else if (ch === '"') {
      inQuotes = true
    }
    else if (ch === ',') {
      cells.push(current)
      current = ''
    }
    else {
      current += ch
    }
  }

  cells.push(current)

  return cells
}

function parseReportCsv(csvText: string): Array<Record<string, string | number>> {
  const lines = csvText
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .split('\n')
    .filter(line => line.trim().length > 0)

  if (lines.length < 2)
    return []

  const headers = splitCsvLine(lines[0]!)
  const rows: Array<Record<string, string | number>> = []

  for (let i = 1; i < lines.length; i += 1) {
    const values = splitCsvLine(lines[i]!)
    const rowObj: Record<string, string | number> = {}

    headers.forEach((header, index) => {
      const rawValue = values[index] ?? ''
      const trimmed = rawValue.trim()
      const numeric = trimmed.length > 0 && /^-?\d+(?:\.\d+)?$/.test(trimmed) ? Number(trimmed) : Number.NaN

      rowObj[header] = Number.isFinite(numeric) ? numeric : rawValue
    })

    rows.push(rowObj)
  }

  return rows
}

// 真实接口: GET /api/v1/approvals?scope=all|agent|cc
export async function fetchGapCApprovals(mode: 'all' | 'agent' | 'cc' = 'all'): Promise<GapCApprovalRow[]> {
  if (isRealModule('approvals')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/approvals', {
      query: { scope: mode },
    })

    const mapped = extractItems(payload).map(mapGapCApprovalRow)

    return mapped.filter(item => {
      if (mode === 'agent')
        return item.origin === 'agent'

      if (mode === 'cc')
        return item.status === 'cc'

      return true
    })
  }

  await delay()

  return service.listGapCApprovals(mode)
}

// 真实接口: POST /api/v1/approvals/{id}/decide
export async function decideGapCApproval(id: string, status: 'approved' | 'rejected'): Promise<GapCApprovalRow> {
  if (isRealModule('approvals')) {
    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/approvals/${encodeURIComponent(id)}/decide`,
      {
        body: {
          decision: status === 'approved' ? 'approve' : 'reject',
          comment: '',
        },
      },
    )

    return mapGapCApprovalRow(payload.approval ?? payload)
  }

  await delay()

  return service.decideGapCApproval(id, status)
}

// 真实接口: GET /api/v1/workflow/rules
export async function fetchGapCApprovalRules(): Promise<GapCApprovalRule[]> {
  if (isRealModule('approvals')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/workflow/rules')

    return mapWorkflowRules(extractItems(payload))
  }

  await delay()

  return service.listGapCApprovalRules()
}

// 真实接口: PUT /api/v1/workflow/rules/{id}
export async function saveGapCApprovalRule(rule: GapCApprovalRule): Promise<GapCApprovalRule> {
  if (isRealModule('approvals')) {
    await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/workflow/rules/${encodeURIComponent(rule.id)}`,
      {
        body: {
          steps: [
            {
              kind: 'role',
              role: rule.approver,
              department: rule.department,
              minAmount: rule.minAmount,
              maxAmount: rule.maxAmount,
              imEnabled: rule.imEnabled,
            },
          ],
        },
      },
    )

    return rule
  }

  await delay()

  return service.saveGapCApprovalRule(rule)
}

// 真实接口(#15): GET /api/v1/notify/messages
export async function fetchGapCNotifications(): Promise<GapCNotification[]> {
  if (isRealModule('notify')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/notify/messages', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapGapCNotification)
  }

  await delay()

  return service.listGapCNotifications()
}

// 真实接口(#16): POST /api/v1/notify/messages/{id}/read
export async function markGapCNotificationRead(id: string): Promise<GapCNotification | undefined> {
  if (isRealModule('notify')) {
    const payload = await httpRequest<unknown>('POST', `/api/v1/notify/messages/${encodeURIComponent(id)}/read`, { body: {} })
    const data = isRecord(payload) ? payload : {}

    return mapGapCNotification({
      ...data,
      messageId: data.id ?? id,
      status: data.status ?? 'read',
      read: String(data.status ?? 'read') === 'read',
    })
  }

  await delay()

  return service.markGapCNotificationRead(id)
}

// 真实接口: GET /api/v1/notify/subscriptions
export async function fetchGapCSubscriptions(): Promise<GapCSubscription[]> {
  if (isRealModule('notify')) {
    const [subsResult, rulesResult] = await Promise.allSettled([
      httpRequest<unknown>('GET', '/api/v1/notify/subscriptions', { query: { pageSize: 200 } }),
      httpRequest<unknown>('GET', '/api/v1/notify/rules', { query: { pageSize: 200 } }),
    ])

    if (subsResult.status === 'rejected')
      throw subsResult.reason

    const subItems = extractItems(subsResult.value)
    const ruleItems = rulesResult.status === 'fulfilled' ? extractItems(rulesResult.value) : []

    return mapGapCSubscriptions(subItems, ruleItems)
  }

  await delay()

  return service.listGapCSubscriptions()
}

// 真实接口: PUT /api/v1/notify/subscriptions
export async function saveGapCSubscriptions(items: GapCSubscription[]): Promise<GapCSubscription[]> {
  if (isRealModule('notify')) {
    const currentPayload = await httpRequest<unknown>('GET', '/api/v1/notify/subscriptions', {
      query: { pageSize: 1 },
    })

    const currentObj = isRecord(currentPayload) ? currentPayload : {}
    const listVersion = Number(currentObj.listVersion ?? 0)
    const seen = new Set<string>()
    const payloadItems: Array<{ eventType: string; channel: string }> = []

    const pushItem = (eventType: string, channel: string) => {
      const normalizedEvent = eventType.trim()
      if (!normalizedEvent)
        return

      const key = `${normalizedEvent}::${channel}`
      if (seen.has(key))
        return

      seen.add(key)
      payloadItems.push({ eventType: normalizedEvent, channel })
    }

    for (const sub of items) {
      if (sub.inApp)
        pushItem(sub.event, 'in_app')

      if (sub.feishu)
        pushItem(sub.event, 'feishu')

      if (sub.wecom)
        pushItem(sub.event, 'wecom')

      if (sub.email)
        pushItem(sub.event, 'email')
    }

    const updatedPayload = await httpRequest<unknown>('PUT', '/api/v1/notify/subscriptions', {
      body: {
        listVersion,
        items: payloadItems,
      },
    })

    const updatedItems = extractItems(updatedPayload)

    const rulePlaceholders = items.map(item => ({
      id: item.id,
      eventType: item.event,
      enabled: true,
    }))

    return mapGapCSubscriptions(updatedItems, rulePlaceholders)
  }

  await delay()

  return service.saveGapCSubscriptions(items)
}

// 真实接口: GET /api/v1/reports
export async function fetchGapCReports(): Promise<GapCReport[]> {
  if (isRealModule('reports')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/reports', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapGapCReport)
  }

  await delay()

  return service.listGapCReports()
}

// 真实接口: POST /api/v1/reports/{id}/run
export async function runGapCReport(id: string, period: string): Promise<GapCReportResult> {
  if (isRealModule('reports')) {
    const runBody: Record<string, unknown> = period.trim().length > 0
      ? { comment: period.trim() }
      : {}

    const runPayload = await httpRequest<unknown>('POST', `/api/v1/reports/${encodeURIComponent(id)}/run`, {
      body: runBody,
    })

    const runObj = isRecord(runPayload) ? runPayload : {}
    const runId = String(runObj.runId ?? runObj.id ?? id)
    const rowCount = Number(runObj.rowCount ?? 0)
    let rows: Array<Record<string, string | number>> = []

    if (typeof runObj.runId === 'string' && runObj.runId.length > 0) {
      try {
        const csvText = await httpRequest<string>('GET', `/api/v1/reports/runs/${encodeURIComponent(runObj.runId)}/export`)
        if (typeof csvText === 'string')
          rows = parseReportCsv(csvText)
      }
      catch {
        // 缺少 report:export 权限或未生成可导出文件时保留汇总结果，不阻断报表运行展示。
      }
    }

    return {
      id: runId,
      reportId: id,
      period,
      rows,
      generatedAt: new Date().toISOString(),
      totals: {
        rowCount,
        rows: rows.length,
      },
    }
  }

  await delay()

  return service.runGapCReport(id, period)
}

// 真实接口: POST /api/v1/reports
export async function createGapCReport(input: { name: string; description: string; permissionKey: string; builder: GapCReportBuilder }): Promise<GapCReport> {
  if (isRealModule('reports')) {
    const rawSource = String(input.builder.dataSource ?? 'orders')

    const sourceEntity = REPORT_SOURCE_ENTITY_MAP[rawSource]
      ?? (REPORT_ENTITY_WHITELIST[rawSource] ? rawSource : 'SalesOrder')

    const whitelist = REPORT_ENTITY_WHITELIST[sourceEntity] ?? REPORT_ENTITY_WHITELIST.SalesOrder
    const aliases = REPORT_FIELD_ALIASES[sourceEntity] ?? {}
    const selectedFields: string[] = []
    const seenFields = new Set<string>()

    for (const rawField of input.builder.fields) {
      const mappedField = aliases[rawField] ?? rawField
      if (whitelist.includes(mappedField) && !seenFields.has(mappedField)) {
        seenFields.add(mappedField)
        selectedFields.push(mappedField)
      }
    }

    if (selectedFields.length === 0 && whitelist[0])
      selectedFields.push(whitelist[0])

    const filters: Array<{ field: string; op: 'eq' | 'in' | 'gte' | 'lte'; value: string }> = []

    for (const flt of input.builder.filters) {
      const mappedField = aliases[flt.field] ?? flt.field
      const trimmedValue = String(flt.value ?? '').trim()
      if (!whitelist.includes(mappedField) || !trimmedValue)
        continue

      const op: 'eq' | 'in' | 'gte' | 'lte' = flt.operator === 'gte' || flt.operator === 'lte'
        ? flt.operator
        : 'eq'

      filters.push({
        field: mappedField,
        op,
        value: trimmedValue,
      })
    }

    const payload = await httpRequest<unknown>('POST', '/api/v1/reports', {
      body: {
        name: input.name.trim(),
        sourceEntity,
        columns: selectedFields.map(field => ({ field, aggregate: 'none' })),
        filters,
      },
    })

    return mapGapCReport(payload)
  }

  await delay()

  return service.saveGapCReport(input)
}

// 真实接口(#12): GET /api/v1/audit/logs?actor_type=agent
export async function fetchGapCAudit(): Promise<GapCAuditRow[]> {
  if (isRealModule('audit')) {
    const query: Record<string, string> = {}

    query['actor_type'] = 'agent'

    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/logs', { query })

    return extractItems(payload)
      .filter(raw => !isRecord(raw) || raw.actorType === 'agent' || !raw.actorType)
      .map(mapGapCAuditRow)
  }

  await delay()

  return service.listGapCAudit()
}

// 真实接口: GET /api/v1/audit/agent-trace/{suggestionId}
export async function fetchGapCAgentTrace(id: string): Promise<GapCAgentTrace> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/audit/agent-trace/${encodeURIComponent(id)}`)
    const items = extractItems(payload)
    const first = isRecord(items[0]) ? items[0] : {}
    const ai = isRecord(first.ai) ? first.ai : {}

    return {
      suggestionId: String(payload.suggestionId ?? id),
      question: String(first.reason ?? id),
      runId: String(ai.agentRunId ?? ''),
      actor: String(first.agentId ?? first.actorId ?? 'agent'),
      onBehalfOf: String(first.onBehalfOf ?? ''),
      level: String(ai.autonomyLevel ?? 'L2'),
      confidence: String(ai.confidence ?? 'medium'),
      steps: items.map(raw => {
        const entry = isRecord(raw) ? raw : {}

        return {
          at: String(entry.at ?? ''),
          title: String(entry.action ?? ''),
          detail: String(entry.reason ?? (entry.diff ? JSON.stringify(entry.diff) : '')),
          status: 'ok' as const,
        }
      }),
      outcome: String(first.action ?? ''),
    }
  }

  await delay()

  return service.getGapCAgentTrace(id)
}

// 真实接口: GET /api/v1/audit/alerts
export async function fetchGapCAlerts(): Promise<GapCAlert[]> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/alerts')

    return extractItems(payload).map(mapGapCAlert)
  }

  await delay()

  return service.listGapCAlerts()
}

// 真实接口: POST /api/v1/audit/alerts/{id}/resolve
export async function resolveGapCAlert(id: string): Promise<GapCAlert | undefined> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/audit/alerts/${encodeURIComponent(id)}/resolve`,
      { body: {} },
    )

    return mapGapCAlert(payload)
  }

  await delay()

  return service.resolveGapCAlert(id)
}

// 真实接口: GET /api/v1/audit/retention
export async function fetchGapCRetention(): Promise<GapCRetention> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/retention')

    return mapGapCRetention(payload)
  }

  await delay()

  return service.getGapCRetention()
}

// 真实接口: PUT /api/v1/audit/retention
export async function saveGapCRetention(next: GapCRetention): Promise<GapCRetention> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<Record<string, unknown>>('PUT', '/api/v1/audit/retention', {
      body: {
        chain: 'audit_log',
        retainDays: Math.max(1, Math.round(next.businessYears * 365)),
      },
    })

    return {
      ...next,
      businessYears: Math.max(1, Math.round(Number(payload.retainDays ?? next.businessYears * 365) / 365)),
    }
  }

  await delay()

  return service.saveGapCRetention(next)
}

// 真实接口: POST /api/v1/audit/retention/archive
export async function runGapCArchive(): Promise<GapCArchiveRun> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/audit/retention/archive', { body: {} })

    return mapGapCArchiveRun(payload)
  }

  await delay()

  return service.runGapCArchive()
}

// 真实接口: GET /api/v1/audit/retention/archive-runs
export async function fetchGapCArchiveRuns(): Promise<GapCArchiveRun[]> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/retention/archive-runs')

    return extractItems(payload).map(mapGapCArchiveRun)
  }

  await delay()

  return service.listGapCArchiveRuns()
}

// 真实接口: GET /api/v1/admin/field-policies
export async function fetchGapCFieldPolicies(): Promise<GapCFieldPolicy[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/field-policies')

    return extractItems(payload).map(mapGapCFieldPolicy)
  }

  await delay()

  return service.listGapCFieldPolicies()
}

// 真实接口: PUT /api/v1/admin/field-policies/{id}
export async function saveGapCFieldPolicy(id: string, access: FieldAccess): Promise<GapCFieldPolicy> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('PUT', `/api/v1/admin/field-policies/${encodeURIComponent(id)}`, {
      body: {
        masked: access === 'masked' || access === 'hidden',
        access,
      },
    })

    const mapped = mapGapCFieldPolicy(unwrapData(payload))

    return { ...mapped, access }
  }

  await delay()

  return service.saveGapCFieldPolicy(id, access)
}

// 真实接口: GET /api/v1/admin/data-scopes
export async function fetchGapCDataScopes(): Promise<GapCDataScope[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/data-scopes')

    return extractItems(payload).map(mapGapCDataScope)
  }

  await delay()

  return service.listGapCDataScopes()
}

// 真实接口: PUT /api/v1/admin/data-scopes/{id}
export async function saveGapCDataScope(id: string, scope: GapCDataScope['scope']): Promise<GapCDataScope> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('PUT', `/api/v1/admin/data-scopes/${encodeURIComponent(id)}`, {
      body: { scopeType: scope },
    })

    return mapGapCDataScope(unwrapData(payload))
  }

  await delay()

  return service.saveGapCDataScope(id, scope)
}

// 真实接口: GET /api/v1/admin/temp-grants
export async function fetchGapCTemporaryGrants(): Promise<GapCTemporaryGrant[]> {
  if (isRealModule('iam')) {
    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/admin/temp-grants'),
      resolveLookupBundle(['users']),
    ])

    return extractItems(payload).map(item => mapGapCTemporaryGrant(item, bundle))
  }

  await delay()

  return service.listGapCTemporaryGrants().map(item => ({ ...item, status: item.status as GapCTemporaryGrant['status'] }))
}

// 真实接口: POST /api/v1/admin/temp-grants
export async function createGapCTemporaryGrant(input: Omit<GapCTemporaryGrant, 'id' | 'status'>): Promise<GapCTemporaryGrant> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/admin/temp-grants', {
      body: {
        userId: input.userId,
        permission: input.permissionKey,
        effect: input.effect,
        reason: input.reason,
        expiresAt: input.expiresAt,
      },
    })

    const data = unwrapData<Record<string, unknown>>(payload)

    return {
      ...input,
      id: String(data.id ?? ''),
      status: 'active',
    }
  }

  await delay()

  return service.saveGapCTemporaryGrant(input)
}

// 真实接口: GET /api/v1/admin/access-reviews
export async function fetchGapCAccessReviews(): Promise<GapCAccessReview[]> {
  if (isRealModule('iam')) {
    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/admin/access-reviews'),
      resolveLookupBundle(['users']),
    ])

    return extractItems(payload).map(item => mapGapCAccessReview(item, bundle))
  }

  await delay()

  return service.listGapCAccessReviews()
}

// 真实接口: POST /api/v1/admin/access-reviews/{id}/confirm
export async function confirmGapCAccessReview(id: string): Promise<GapCAccessReview> {
  if (isRealModule('iam')) {
    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('POST', `/api/v1/admin/access-reviews/${encodeURIComponent(id)}/confirm`, {
        body: {},
      }),
      resolveLookupBundle(['users']),
    ])

    return mapGapCAccessReview(unwrapData(payload), bundle)
  }

  await delay()

  return service.confirmGapCAccessReview(id)
}

// 真实接口: GET /api/v1/admin/roles
export async function fetchGapCRoles(): Promise<GapCRoleView[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/roles')

    return extractItems(payload).map(mapGapCRoleView)
  }

  await delay()

  return service.listGapCRoles()
}

// 真实接口: GET /api/v1/admin/roles/{id}
export async function fetchGapCRole(id: string): Promise<GapCRoleView> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', `/api/v1/admin/roles/${encodeURIComponent(id)}`)

    return mapGapCRoleView(payload)
  }

  await delay()

  return service.getGapCRole(id)
}

// 真实接口: POST /api/v1/admin/roles/{id}/copy
export async function copyGapCRole(input: GapCRoleCopyInput): Promise<GapCRoleView> {
  if (isRealModule('iam')) {
    const slug = `${input.sourceRoleId}-copy-${Date.now().toString(36)}`

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/admin/roles/${encodeURIComponent(input.sourceRoleId)}/copy`,
      {
        body: {
          slug,
          name: input.nameZh.trim() || slug,
          dataScopes: input.dataScopes,
          memberUserIds: input.memberUserIds,
        },
      },
    )

    const created = unwrapData<Record<string, unknown>>(payload)

    return mapGapCRoleView({
      ...created,
      parentIds: [input.sourceRoleId],
      dataScopes: input.dataScopes,
      memberCount: input.memberUserIds.length,
    })
  }

  await delay()

  return service.copyGapCRole(input)
}

// 真实接口: GET /api/v1/admin/permission-matrix
export async function fetchGapCMatrix(): Promise<GapCMatrixCell[]> {
  if (isRealModule('iam')) {
    const [matrixPayload, rolesPayload] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/admin/permission-matrix'),
      httpRequest<unknown>('GET', '/api/v1/admin/roles'),
    ])

    const points = extractItems(matrixPayload).filter(isRecord).slice(0, 40)
    const roles = extractItems(rolesPayload).filter(isRecord)
    const cells: GapCMatrixCell[] = []

    for (const role of roles) {
      const roleId = String(role.id ?? '')
      const permissions = isRecord(role.permissions) ? role.permissions : {}

      for (const point of points) {
        const permissionKey = String(point.key ?? '')
        const rawEffect = permissions[permissionKey]
        const effect: GapCMatrixEffect = rawEffect === 'allow' || rawEffect === 'deny' ? rawEffect : 'none'

        cells.push({
          roleId,
          permissionKey,
          effect,
          sensitive: Boolean(point.sensitive),
        })
      }
    }

    return cells
  }

  await delay()

  return service.listGapCMatrix()
}

// 真实接口: GET /api/v1/admin/users
export async function fetchGapCUsers(): Promise<GapCUser[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/users')

    return extractItems(payload).map(raw => {
      const item = isRecord(raw) ? raw : {}
      const roles = Array.isArray(item.roles) ? item.roles.map(String) : []

      return {
        userId: String(item.id ?? ''),
        displayName: String(item.displayName ?? item.username ?? ''),
        role: (roles[0] ?? 'admin') as Role,
        status: item.isActive === false ? 'paused' : 'active',
      }
    })
  }

  await delay()

  return service.listGapCUsers()
}

// 真实接口: PUT /api/v1/admin/permission-matrix
export async function saveGapCMatrix(cells: GapCMatrixCell[], confirmerId?: string): Promise<GapCMatrixCell[]> {
  if (isRealModule('iam')) {
    const payloadCells = cells
      .filter(cell => cell.effect === 'allow' || cell.effect === 'deny')
      .map(cell => ({
        roleId: cell.roleId,
        permissionKey: cell.permissionKey,
        effect: cell.effect,
      }))

    await httpRequest<unknown>('PUT', '/api/v1/admin/permission-matrix', {
      body: {
        cells: payloadCells,
        ...(confirmerId ? { confirmerId } : {}),
      },
    })

    return cells
  }

  await delay()

  return service.saveGapCMatrix(cells, confirmerId)
}

// 真实接口: GET /api/v1/admin/users/{id}/effective-permissions
export async function fetchGapCEffectivePermissions(id?: string): Promise<GapCEffectiveRow[]> {
  if (isRealModule('iam')) {
    const session = useSessionStore()
    const targetUserId = id && !id.startsWith('demo-') ? id : (session.realUserId ?? session.userId)

    const payload = await httpRequest<unknown>(
      'GET',
      `/api/v1/admin/users/${encodeURIComponent(targetUserId)}/effective-permissions`,
    )

    return extractItems(payload).map(raw => {
      const item = isRecord(raw) ? raw : {}
      const permissionKey = String(item.permission ?? '')
      const meta = permissionCatalog.find(point => point.key === permissionKey)

      return {
        permissionKey,
        allowed: Boolean(item.allowed),
        sources: Array.isArray(item.sources) ? item.sources.map(String) : [],
        deniedBy: Array.isArray(item.deniedBy) ? item.deniedBy.map(String) : [],
        dataScopes: Array.isArray(item.dataScopes) ? (item.dataScopes.map(String) as DataScopeRuleType[]) : [],
        labelZh: meta?.labelZh ?? permissionKey,
        module: meta?.module ?? 'System',
        sensitive: Boolean(meta?.sensitive),
      }
    })
  }

  await delay()

  return service.listGapCEffective(id)
}

// 真实接口: GET /api/v1/audit/logs?category=permission
export async function fetchGapCPermissionChanges(): Promise<GapCPermissionChange[]> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/logs', {
      query: { category: 'permission' },
    })

    return extractItems(payload).map(raw => {
      const item = isRecord(raw) ? raw : {}
      const diffText = item.diff !== undefined && item.diff !== null ? JSON.stringify(item.diff) : ''

      return {
        id: String(item.id ?? ''),
        at: String(item.at ?? ''),
        actor: String(item.agentId ?? item.actorId ?? item.actorType ?? 'system'),
        actorId: String(item.actorId ?? item.agentId ?? ''),
        target: String(item.refId ?? item.refType ?? ''),
        action: String(item.action ?? ''),
        before: '—',
        after: String(item.reason ?? diffText),
        sensitive: true,
      }
    })
  }

  await delay()

  return service.listGapCPermissionChanges()
}

// 真实接口: GET /api/v1/admin/sod-rules
export async function fetchGapCSodRules(): Promise<GapCSodRule[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/sod-rules')

    return extractItems(payload).map(mapGapCSodRule)
  }

  await delay()

  return service.listGapCSodRules()
}

// 真实接口: PUT /api/v1/admin/sod-rules/{id}
export async function saveGapCSodRule(id: string, enabled: boolean): Promise<GapCSodRule> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('PUT', `/api/v1/admin/sod-rules/${encodeURIComponent(id)}`, {
      body: { enabled },
    })

    return mapGapCSodRule(unwrapData(payload))
  }

  await delay()

  return service.saveGapCSodRule(id, enabled)
}
