import { httpRequest } from '@/api/http'
import { FlowError } from '@/mocks/services/errors'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const PENDING_STATUSES = new Set(['pending', 'awaiting_initiator'])

export interface DecidePendingEntityApprovalOptions {
  targetId: string
  targetTypes?: readonly string[]
  approvalIdHint?: string
  fallbackMatcher?: (item: Record<string, unknown>) => boolean
  decision: 'approve' | 'reject'
  comment?: string
  entityLabel: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function safeText(value: unknown): string {
  if (typeof value === 'string')
    return value.trim()

  if (typeof value === 'number' && Number.isFinite(value))
    return String(value)

  return ''
}

function normalizeTargetType(value: unknown): string {
  return safeText(value).toLowerCase().replaceAll(/[^a-z0-9]/g, '')
}

function extractItems(payload: unknown): unknown[] {
  if (Array.isArray(payload))
    return payload

  if (isRecord(payload)) {
    if (Array.isArray(payload.items))
      return payload.items

    if (Array.isArray(payload.data))
      return payload.data
  }

  return []
}

/** 分页拉取当前可见的全部审批单记录。 */
export async function fetchAllApprovalItems(): Promise<Record<string, unknown>[]> {
  const collected: Record<string, unknown>[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/approvals', {
      query: { page, pageSize: DEFAULT_PAGE_SIZE },
    })

    const items = extractItems(payload).filter(isRecord)

    collected.push(...items)

    if (Array.isArray(payload))
      break

    const total = isRecord(payload) && typeof payload.total === 'number' ? payload.total : items.length
    if (collected.length >= total || items.length < DEFAULT_PAGE_SIZE)
      break
  }

  return collected
}

/** 统一查找未决审批单并经 /approvals/{id}/decide、/initiator-confirm 或 /withdraw 执行决议。 */
export async function decidePendingEntityApproval(
  options: DecidePendingEntityApprovalOptions,
): Promise<Record<string, unknown>> {
  const approvals = await fetchAllApprovalItems()
  const pendingItems = approvals.filter(item => PENDING_STATUSES.has(safeText(item.status)))
  const normalizedTypes = new Set((options.targetTypes ?? []).map(normalizeTargetType))
  const hint = safeText(options.approvalIdHint)

  let matched: Record<string, unknown> | undefined
  if (hint)
    matched = pendingItems.find(item => safeText(item.id) === hint)

  if (!matched && normalizedTypes.size > 0) {
    matched = pendingItems.find(
      item => safeText(item.targetId) === options.targetId
        && normalizedTypes.has(normalizeTargetType(item.targetType)),
    )
  }

  if (!matched)
    matched = pendingItems.find(item => safeText(item.targetId) === options.targetId)

  if (!matched && options.fallbackMatcher)
    matched = pendingItems.find(options.fallbackMatcher)

  if (!matched)
    throw new FlowError(`未找到${options.entityLabel}的待审批记录`, { code: 'NOT_FOUND', status: 404 })

  const approvalId = safeText(matched.id)
  const approvalStatus = safeText(matched.status)
  const payloadHash = safeText(matched.payloadHash)
  const comment = options.comment ?? ''

  if (approvalStatus === 'awaiting_initiator') {
    if (options.decision === 'approve') {
      const confirmBody: Record<string, unknown> = { comment }
      if (payloadHash)
        confirmBody.payloadHash = payloadHash

      const result = await httpRequest<unknown>(
        'POST',
        `/api/v1/approvals/${encodeURIComponent(approvalId)}/initiator-confirm`,
        { body: confirmBody },
      )

      return isRecord(result) ? result : matched
    }

    const withdrawResult = await httpRequest<unknown>(
      'POST',
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/withdraw`,
      { body: {} },
    )

    return isRecord(withdrawResult) ? withdrawResult : matched
  }

  const decideBody: Record<string, unknown> = {
    decision: options.decision,
    comment,
  }

  if (payloadHash)
    decideBody.payloadHash = payloadHash

  const decided = await httpRequest<unknown>(
    'POST',
    `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
    { body: decideBody },
  )

  return isRecord(decided) ? decided : matched
}
