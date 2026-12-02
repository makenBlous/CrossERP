import { isUuidLike, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, readMock } from '@/api/mock-client'
import { auditEvents } from '@/mocks/services/agent-module'
import { writeAudit } from '@/mocks/services/audit'
import { buildChain, verifyChain } from '@/mocks/services/audit-module'
import type { AuditChainEntry } from '@/types/agent-module'
import type { Role } from '@/types/domain'
import type { AuditEvent } from '@/types/entities'

export interface AuditEventFilters {
  actorType?: string
  category?: string
  module?: string
  refId?: string
  q?: string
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

function resolveActorRole(raw: Record<string, unknown>): Role {
  if (typeof raw.actorRole === 'string' && raw.actorRole.length > 0)
    return raw.actorRole as Role

  if (raw.actorType === 'agent')
    return 'operator'

  return 'admin'
}

function formatAuditDiffSummary(diff: unknown): string {
  if (!isRecord(diff))
    return ''

  const pairs = Object.entries(diff)
    .slice(0, 4)
    .map(([key, val]) => {
      if (isRecord(val) && 'from' in val && 'to' in val)
        return `${key}: ${String(val.from)} → ${String(val.to)}`

      return `${key}: ${typeof val === 'object' && val !== null ? '已更新' : String(val)}`
    })

  return pairs.length > 0 ? pairs.join('；') : ''
}

function mapAuditEvent(raw: unknown, userMap?: ReadonlyMap<string, string>): AuditEvent {
  const item = isRecord(raw) ? raw : {}
  const actorType = String(item.actorType ?? 'human')
  const rawActorId = item.actorId ? String(item.actorId) : ''
  const agentId = item.agentId ? String(item.agentId) : ''

  const resolvedActor = resolveLabelOrFallback(
    userMap ?? new Map(),
    rawActorId || agentId,
    item.actorName,
    actorType === 'agent' ? '智能助手' : '系统操作人',
  )

  const actorId = isUuidLike(rawActorId) ? resolvedActor : (rawActorId || (isUuidLike(agentId) ? resolvedActor : agentId) || '系统执行')
  const action = String(item.action ?? '')
  const diffText = formatAuditDiffSummary(item.diff)
  const summary = String(item.reason ?? (diffText || action))
  const rawRefId = String(item.refId ?? '')
  const refId = isUuidLike(rawRefId) ? `DOC-${rawRefId.replace(/-/g, '').slice(0, 8).toUpperCase()}` : rawRefId

  return {
    id: String(item.id ?? ''),
    at: String(item.at ?? ''),
    actorId,
    actor: resolvedActor,
    actorIdInferred: !rawActorId,
    actorRole: resolveActorRole(item),
    confirmerId: item.confirmerId ? String(item.confirmerId) : undefined,
    action,
    refType: String(item.refType ?? ''),
    refId,
    summary,
  }
}

function matchesFilters(raw: unknown, mapped: AuditEvent, filters?: AuditEventFilters): boolean {
  if (!filters)
    return true

  const item = isRecord(raw) ? raw : {}
  if (filters.actorType && String(item.actorType ?? '') !== filters.actorType)
    return false

  if (filters.refId && mapped.refId !== filters.refId)
    return false

  if (filters.category) {
    const category = filters.category.toLowerCase()
    const matchesCategory = mapped.action.toLowerCase().includes(category) || mapped.refType.toLowerCase().includes(category)
    if (!matchesCategory)
      return false
  }

  if (filters.module) {
    const mod = filters.module.toLowerCase()
    const matchesModule = mapped.action.toLowerCase().includes(mod) || mapped.refType.toLowerCase().includes(mod)
    if (!matchesModule)
      return false
  }

  return true
}

// 真实接口(#11): GET /api/v1/audit/logs
export async function fetchAuditEvents(filters?: AuditEventFilters): Promise<AuditEvent[]> {
  if (isRealModule('audit')) {
    const query: Record<string, string | undefined> = {
      q: filters?.q ?? filters?.refId,
      actorType: filters?.actorType,
      category: filters?.category,
      module: filters?.module,
      refId: filters?.refId,
    }

    const [payload, lookups] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/audit/logs', { query }),
      resolveLookupBundle(['users']),
    ])

    const rawItems = extractItems(payload)

    return rawItems
      .map(raw => ({ raw, mapped: mapAuditEvent(raw, lookups.users) }))
      .filter(({ raw, mapped }) => matchesFilters(raw, mapped, filters))
      .map(({ mapped }) => mapped)
  }

  await delay()
  assertPermission('audit_log:read')

  const list = auditEvents(database().db)
  if (!filters)
    return readMock(list)

  const filtered = list.filter(item => {
    if (filters.refId && item.refId !== filters.refId)
      return false

    if (filters.q) {
      const q = filters.q.toLowerCase()

      const hit = item.action.toLowerCase().includes(q)
        || item.refType.toLowerCase().includes(q)
        || item.refId.toLowerCase().includes(q)
        || item.summary.toLowerCase().includes(q)

      if (!hit)
        return false
    }

    return true
  })

  return readMock(filtered)
}

// 真实接口: GET /api/v1/audit/chain
export async function fetchAuditChain(): Promise<AuditChainEntry[]> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<Record<string, unknown>>('GET', '/api/v1/audit/chain')

    if (Array.isArray(payload.items)) {
      return payload.items.map((raw, index) => {
        const entry = isRecord(raw) ? raw : {}

        return {
          index: Number(entry.seq ?? entry.index ?? index),
          eventId: String(entry.id ?? entry.eventId ?? ''),
          prevHash: String(entry.prevHash ?? ''),
          hash: String(entry.hash ?? ''),
        }
      })
    }

    const head = isRecord(payload.head) ? payload.head : null
    if (!head)
      return []

    return [{
      index: Number(head.seq ?? 0),
      eventId: String(head.id ?? ''),
      prevHash: String(head.prevHash ?? ''),
      hash: String(head.hash ?? ''),
    }]
  }

  await delay()
  assertPermission('audit_log:read')

  return readMock(buildChain(database().db))
}

// 真实接口: POST /api/v1/audit/verify
export async function verifyAuditChain(tamperedIndex = -1) {
  if (isRealModule('audit')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/audit/verify', {
      body: tamperedIndex >= 0 ? { tamperedIndex } : {},
    })

    const ok = Boolean(payload.ok)

    return {
      ok,
      brokenIndex: ok ? -1 : 0,
      checked: Number(payload.checked ?? 0),
      firstBadId: payload.firstBadId ? String(payload.firstBadId) : null,
      reason: payload.reason ? String(payload.reason) : null,
      chain: [] as AuditChainEntry[],
    }
  }

  await delay()
  assertPermission('audit_log:read')

  return readMock(verifyChain(database().db, tamperedIndex))
}

// 真实接口: POST /api/v1/audit/exports
export async function recordAuditExport(_format: string, _count: number) {
  if (isRealModule('audit')) {
    return httpRequest<Record<string, unknown>>('POST', '/api/v1/audit/exports', {
      body: { format: 'jsonl' },
    })
  }

  await delay()

  const actor = assertPermission('audit_log:export')

  writeAudit(database().db, actor, 'audit.export', 'audit_package', `export-${Date.now()}`, `导出审计包（${_format}，${_count} 条记录）。`)
  database().persist()
}
