import { type LookupBundle, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay } from '@/api/mock-client'
import { projectApprovals } from '@/mocks/project'
import { type ApprovalWorkflowStep, approvalPayloadHash, auditWorkflowEdit } from '@/mocks/services/approvals'
import { FlowError } from '@/mocks/services/errors'
import { projectMyApprovals } from '@/mocks/services/home'
import { useSessionStore } from '@/stores/session'
import type { ApprovalItem, ApprovalLine, ApprovalStatus, CurrencyCode } from '@/types/domain'
import { formatApprovalSummary, formatApprovalTitle, formatApprovalType, formatShortTime } from '@/utils/friendly-labels'
import { roleSubject } from '@/utils/permission-engine'

interface MappedApproval extends ApprovalItem {
  rawStatus: string
  rawSubmitter: string
  onBehalfOf: string | null
  origin: string
  resolution: Record<string, unknown> | null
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

function mapUiStatus(rawStatus: string): ApprovalStatus {
  if (rawStatus === 'approved' || rawStatus === 'initiator_confirmed' || rawStatus === 'auto_effective')
    return 'approved'

  if (rawStatus === 'rejected' || rawStatus === 'withdrawn')
    return 'rejected'

  return 'pending'
}

function mapLines(rawLines: unknown): ApprovalLine[] {
  if (!Array.isArray(rawLines))
    return []

  return rawLines.filter(isRecord).map(line => ({
    account: String(line.account ?? line.subject ?? ''),
    debit: Number(line.debit ?? 0),
    credit: Number(line.credit ?? 0),
  }))
}

const DEMO_USER_ALIAS: Record<string, string> = {
  'demo-admin': '管理员',
  'demo-finance': '财务专员',
  'demo-ops-manager': '跨境运营主管',
  'demo-operator': '运营专员',
  'demo-purchaser': '采购专员',
  'demo-auditor': '内审专员',
}

function resolveSubmitterLabel(rawSubmitter: string, users?: LookupBundle['users']): string {
  const cleaned = rawSubmitter.trim()
  if (!cleaned)
    return '系统自动'

  if (DEMO_USER_ALIAS[cleaned])
    return DEMO_USER_ALIAS[cleaned]

  return resolveLabelOrFallback(users ?? new Map<string, string>(), cleaned, undefined, cleaned)
}

function mapApprovalItem(raw: unknown, users?: LookupBundle['users']): MappedApproval {
  const item = isRecord(raw) ? raw : {}
  const resolution = isRecord(item.resolution) ? item.resolution : null
  const effect = resolution && isRecord(resolution.effect) ? resolution.effect : {}
  const payloadObj = isRecord(item.payload) ? item.payload : {}
  const rawStatus = String(item.status ?? 'pending')
  const targetType = String(item.targetType ?? '')
  const rawType = String(item.type ?? 'default')
  const amountRaw = effect.amountMinor ?? effect.amount ?? payloadObj.amountMinor ?? payloadObj.totalMinor ?? item.amount ?? 0
  const currencyRaw = effect.currency ?? payloadObj.currency ?? item.currency ?? 'CNY'

  const rawTitle = typeof item.title === 'string' ? item.title : undefined
  const rawSummary = String(resolution?.note ?? item.summary ?? payloadObj.note ?? payloadObj.reason ?? '')
  const rawSubmitter = String(item.submitter ?? '')
  const rawTime = String(item.submittedAt ?? item.initiatorConfirmedAt ?? item.createdAt ?? '')

  return {
    id: String(item.id ?? ''),
    title: formatApprovalTitle(targetType, rawTitle),
    type: formatApprovalType(rawType),
    submitter: resolveSubmitterLabel(rawSubmitter, users),
    rawSubmitter,
    submittedAt: formatShortTime(rawTime),
    amount: Number(amountRaw) || 0,
    currency: String(currencyRaw) as CurrencyCode,
    status: mapUiStatus(rawStatus),
    summary: formatApprovalSummary(rawSummary, targetType),
    lines: mapLines(effect.lines ?? item.lines),
    comment: typeof item.comment === 'string' ? item.comment : undefined,
    payloadHash: typeof item.payloadHash === 'string' ? item.payloadHash : undefined,
    rawStatus,
    onBehalfOf: item.onBehalfOf ? String(item.onBehalfOf) : null,
    origin: String(item.origin ?? 'human'),
    resolution,
  }
}

function extractApproverIds(resolution: Record<string, unknown> | null): string[] {
  if (!resolution || !Array.isArray(resolution.snapshot))
    return []

  const ids: string[] = []
  for (const step of resolution.snapshot) {
    if (isRecord(step) && Array.isArray(step.approvers)) {
      for (const approver of step.approvers)
        ids.push(String(approver))
    }
  }

  return ids
}

async function withPayloadHashes(projected = projectApprovals(database().db)) {
  const db = database().db

  return Promise.all(projected.map(async item => ({
    ...item,
    payloadHash: await approvalPayloadHash(db.approvals.find(approval => approval.id === item.id)!),
  })))
}

// 真实接口: GET /api/v1/approvals
export async function fetchApprovals(): Promise<ApprovalItem[]> {
  if (isRealModule('approvals')) {
    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/approvals'),
      resolveLookupBundle(['users']),
    ])

    return extractItems(payload).map(item => mapApprovalItem(item, bundle.users))
  }

  await delay()
  assertPermission('approval:read')

  return withPayloadHashes()
}

/** 首页我的审批：服务层只返回本人发起或当前主体具备合法审批权限的待审批单据。 */
export async function fetchMyApprovals(): Promise<ApprovalItem[]> {
  if (isRealModule('approvals')) {
    const session = useSessionStore()

    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/approvals'),
      resolveLookupBundle(['users']),
    ])

    const mapped = extractItems(payload).map(item => mapApprovalItem(item, bundle.users))
    const currentUserId = session.realUserId ?? session.userId

    return mapped.filter(item => {
      const isMine = item.rawSubmitter === currentUserId || item.onBehalfOf === currentUserId
      if (isMine)
        return true

      if (item.status !== 'pending')
        return false

      const approverIds = extractApproverIds(item.resolution)
      if (approverIds.length > 0)
        return approverIds.includes(currentUserId)

      return true
    })
  }

  await delay()

  const session = useSessionStore()
  const projected = projectMyApprovals(database().db, roleSubject(session.role, session.userId), session.userId, session.displayName)

  return withPayloadHashes(projected)
}

// 真实接口: GET /api/v1/approvals/{id}
export async function fetchApproval(id: string): Promise<ApprovalItem | null> {
  if (isRealModule('approvals')) {
    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', `/api/v1/approvals/${encodeURIComponent(id)}`),
      resolveLookupBundle(['users']),
    ])

    return mapApprovalItem(payload, bundle.users)
  }

  await delay()
  assertPermission('approval:read')

  return (await withPayloadHashes()).find(item => item.id === id) ?? null
}

// 真实接口: GET /api/v1/approvals
export async function fetchSubmittedApprovals(): Promise<ApprovalItem[]> {
  if (isRealModule('approvals')) {
    const session = useSessionStore()

    const [payload, bundle] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/approvals'),
      resolveLookupBundle(['users']),
    ])

    const currentUserId = session.realUserId ?? session.userId

    return extractItems(payload)
      .map(item => mapApprovalItem(item, bundle.users))
      .filter(item => item.rawSubmitter === currentUserId || item.onBehalfOf === currentUserId)
  }

  await delay()
  assertPermission('approval:read')

  return (await withPayloadHashes()).filter(item => item.submitter === '林夏' || item.status !== 'pending')
}

// 真实接口: POST /api/v1/approvals/{id}/decide | /initiator-confirm | /withdraw
export async function decideApproval(
  id: string,
  status: Extract<ApprovalStatus, 'approved' | 'rejected'>,
  comment = '',
  payloadHash?: string,
): Promise<ApprovalItem | null> {
  if (isRealModule('approvals')) {
    const currentRaw = await httpRequest<unknown>('GET', `/api/v1/approvals/${encodeURIComponent(id)}`)
    const current = mapApprovalItem(currentRaw)
    const resolvedHash = payloadHash ?? current.payloadHash

    if (current.rawStatus === 'awaiting_initiator') {
      if (status === 'approved') {
        const confirmed = await httpRequest<Record<string, unknown>>(
          'POST',
          `/api/v1/approvals/${encodeURIComponent(id)}/initiator-confirm`,
          {
            body: {
              comment,
              payloadHash: resolvedHash,
            },
          },
        )

        return mapApprovalItem(confirmed.approval ?? confirmed)
      }

      const withdrawn = await httpRequest<Record<string, unknown>>(
        'POST',
        `/api/v1/approvals/${encodeURIComponent(id)}/withdraw`,
        { body: {} },
      )

      return mapApprovalItem(withdrawn.approval ?? withdrawn)
    }

    const body: Record<string, unknown> = {
      decision: status === 'approved' ? 'approve' : 'reject',
      comment,
    }

    if (resolvedHash)
      body.payloadHash = resolvedHash

    const decided = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/approvals/${encodeURIComponent(id)}/decide`,
      { body },
    )

    return mapApprovalItem(decided.approval ?? decided)
  }

  await delay()

  const actor = assertPermission('approval:approve')

  database().decide(id, status, actor, comment)

  return (await withPayloadHashes()).find(item => item.id === id) ?? null
}

// 真实接口: PUT /api/v1/workflow/rules/{id}
export async function auditApprovalWorkflowEdit(documentType: string, step: ApprovalWorkflowStep) {
  if (isRealModule('approvals')) {
    const rulesPayload = await httpRequest<unknown>('GET', '/api/v1/workflow/rules')
    const rules = extractItems(rulesPayload).filter(isRecord)
    const targetRule = rules.find(rule => rule.approvalType === documentType || rule.id === documentType)

    if (!targetRule || typeof targetRule.id !== 'string') {
      throw new FlowError(`未找到单据类型 ${documentType} 的审批流规则`, {
        code: 'NOT_FOUND',
        status: 404,
      })
    }

    const currentSteps = Array.isArray(targetRule.steps) ? targetRule.steps.filter(isRecord) : []
    const nextStep = { kind: 'role', role: step.role, title: step.title, id: step.id }

    const updatedSteps = currentSteps.some(item => item.id === step.id)
      ? currentSteps.map(item => (item.id === step.id ? { ...item, ...nextStep } : item))
      : [...currentSteps, nextStep]

    await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/workflow/rules/${encodeURIComponent(targetRule.id)}`,
      {
        body: {
          steps: updatedSteps,
          version: Number(targetRule.version ?? 0) + 1,
        },
      },
    )

    return
  }

  const actor = assertPermission('approval:write')

  auditWorkflowEdit(database().db, actor, documentType, step)
  database().persist()
}
