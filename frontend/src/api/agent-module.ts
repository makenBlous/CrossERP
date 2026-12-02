import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, currentActor, database, delay, readMock } from '@/api/mock-client'
import { addSuggestionStep, listAgentTasks, listEvalCases, listEvalRuns, listKnowledgeDocuments, listPromptVersions, listRunSteps, listSecurityEvents, listUsageCalls, recordAgentRun } from '@/mocks/services/agent-module'
import { FlowError } from '@/mocks/services/errors'
import { useSessionStore } from '@/stores/session'
import type { AgentRunStep, AgentTask, EvalCase, EvalRun, KnowledgeDocument, PromptVersion, SecurityEvent, UsageCall } from '@/types/agent-module'
import type { AgentRun, AgentRunStatus, CurrencyCode, Role } from '@/types/domain'
import type { Actor, ApprovalEntity } from '@/types/entities'
import { minorFromDecimal } from '@/utils/money'
import { requireActorPermission } from '@/utils/service-permissions'

const SESSION_CHANGED = '会话已变更，已放弃写入'
const AGENT_SUGGESTION_CREATE_PERM = 'agent_suggestion:create'
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export interface SuggestionDraft {
  title: string
  summary: string
  amount: string
  currency: CurrencyCode
  storeId: string | null
  targetType: string
  targetId: string
}

export interface AgentDailySummaryItem {
  id: string
  action: string
  entityType: string
  entityId: string
  riskTier: string
  at: string
  reversibleUntil: string
  undoId: string
}

export interface AgentDailySummary {
  date: string
  count: number
  message: string
  items: AgentDailySummaryItem[]
}

export interface AgentSuggestionUndoResult {
  undone: boolean
  undoId: string
  entityType?: string
  entityId?: string
  restored?: Record<string, unknown>
}

interface BoundInitiator {
  userId: string
  role: Actor['role']
  actor: Actor & { id: string }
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

const VALID_SECURITY_EVENTS: ReadonlyArray<SecurityEvent['event']> = [
  'login_success',
  'login_failure',
  'lockout',
  'token_created',
  'role_changed',
  'denied_access',
]

function normalizeSecurityEvent(rawEvent: string): SecurityEvent['event'] {
  if (VALID_SECURITY_EVENTS.includes(rawEvent as SecurityEvent['event']))
    return rawEvent as SecurityEvent['event']

  const lower = rawEvent.toLowerCase()
  if (lower.includes('fail'))
    return 'login_failure'

  if (lower.includes('lock'))
    return 'lockout'

  if (lower.includes('token'))
    return 'token_created'

  if (lower.includes('permission') || lower.includes('role'))
    return 'role_changed'

  if (lower.includes('denied') || lower.includes('forbid'))
    return 'denied_access'

  return 'login_success'
}

function mapSecurityEvent(raw: unknown): SecurityEvent {
  const item = isRecord(raw) ? raw : {}
  const detail = isRecord(item.detail) ? item.detail : {}
  const eventRaw = String(item.event ?? 'login_success')
  const detailKeys = Object.keys(detail)

  return {
    id: String(item.id ?? ''),
    at: String(item.at ?? ''),
    actor: String(detail.username ?? (detail.actorName ?? '系统操作')),
    actorRole: (typeof detail.role === 'string' && detail.role.length > 0 ? detail.role : 'admin') as Role,
    event: normalizeSecurityEvent(eventRaw),
    summary: String(detail.summary ?? detail.reason ?? (detailKeys.length > 0 ? JSON.stringify(detail) : eventRaw)),
    ip: String(detail.ip ?? '—'),
  }
}

function mapAgentTask(raw: unknown): AgentTask {
  const item = isRecord(raw) ? raw : {}
  const config = isRecord(item.config) ? item.config : {}
  const scope = Array.isArray(item.delegationScope) ? item.delegationScope.map(String) : []
  const configSteps = Array.isArray(config.steps) ? config.steps.map(String) : []
  const rawStatus = String(item.status ?? '')
  const isPaused = item.enabled === false || rawStatus === 'paused' || rawStatus === 'disabled'

  return {
    id: String(item.id ?? item.taskId ?? ''),
    name: String(item.name ?? ''),
    agentId: String(item.agentDefinitionId ?? item.agentId ?? item.taskKind ?? ''),
    schedule: String(item.scheduleCron ?? item.schedule ?? item.taskKind ?? 'manual'),
    status: isPaused ? 'paused' : 'active',
    nextRun: String(item.nextRun ?? item.nextRunAt ?? item.lastRunAt ?? item.updatedAt ?? '—'),
    steps: scope.length > 0 ? scope : configSteps,
    lastRunId: item.lastRunId ? String(item.lastRunId) : null,
  }
}

function detectDocumentFormat(item: Record<string, unknown>): KnowledgeDocument['format'] {
  const rawFormat = String(item.format ?? '').toUpperCase()
  if (rawFormat === 'PDF' || rawFormat === 'DOCX' || rawFormat === 'Markdown')
    return rawFormat

  const slug = String(item.slug ?? item.title ?? '').toLowerCase()
  const attachments = Array.isArray(item.attachments) ? item.attachments : []

  const firstAttachment = attachments.find(isRecord)
  const fileName = String(firstAttachment?.filename ?? firstAttachment?.name ?? slug).toLowerCase()

  if (fileName.endsWith('.pdf'))
    return 'PDF'

  if (fileName.endsWith('.docx') || fileName.endsWith('.doc'))
    return 'DOCX'

  return 'Markdown'
}

function mapKnowledgeDocumentStatus(rawStatus: unknown): KnowledgeDocument['status'] {
  const status = String(rawStatus ?? '')
  if (status === 'published' || status === 'indexed')
    return 'indexed'

  if (status === 'archived' || status === 'disabled')
    return 'disabled'

  return 'processing'
}

function mapKnowledgeDocument(raw: unknown): KnowledgeDocument {
  const item = isRecord(raw) ? raw : {}
  const sources = Array.isArray(item.sources) ? item.sources : []

  const chunks = typeof item.chunks === 'number'
    ? item.chunks
    : Math.max(1, sources.length > 0 ? sources.length : Number(item.currentVersionNo ?? 1))

  return {
    id: String(item.id ?? ''),
    knowledgeBaseId: String(item.spaceId ?? item.knowledgeBaseId ?? ''),
    name: String(item.title ?? item.name ?? item.slug ?? ''),
    format: detectDocumentFormat(item),
    chunks,
    status: mapKnowledgeDocumentStatus(item.status),
    updatedAt: String(item.updatedAt ?? item.createdAt ?? ''),
  }
}

function mapPromptVersion(raw: unknown): PromptVersion {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? item.promptId ?? ''),
    version: String(item.version ?? ''),
    name: String(item.name ?? ''),
    hash: String(item.sha256 ?? item.hash ?? ''),
    createdAt: String(item.createdAt ?? ''),
    author: String(item.author ?? item.createdBy ?? 'system'),
    active: typeof item.active === 'boolean' ? item.active : item.status === 'active',
    content: String(item.content ?? ''),
  }
}

function mapEvalRun(raw: unknown): EvalRun {
  const item = isRecord(raw) ? raw : {}
  const baseline = typeof item.baseline === 'number' ? item.baseline : 90

  const passRate = typeof item.passRateBps === 'number'
    ? Math.round(item.passRateBps / 100)
    : (typeof item.passRate === 'number' ? item.passRate : 0)

  const rawStatus = String(item.status ?? '')
  let status: EvalRun['status'] = 'warning'
  if (rawStatus === 'running')
    status = 'running'
  else if (rawStatus === 'passed' || passRate >= baseline)
    status = 'passed'

  const gitSha = typeof item.gitSha === 'string' && item.gitSha.length > 0
    ? `Eval ${item.gitSha.slice(0, 7)}`
    : '离线评测'

  return {
    id: String(item.id ?? item.evalId ?? ''),
    name: String(item.name ?? gitSha),
    model: String(item.model ?? ''),
    createdAt: String(item.ts ?? item.createdAt ?? ''),
    passRate,
    passed: Number(item.passed ?? 0),
    total: Number(item.total ?? 0),
    baseline,
    status,
  }
}

function mapEvalCase(raw: unknown, evalId: string): EvalCase {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.caseId ?? item.id ?? ''),
    runId: String(item.runId ?? evalId),
    question: String(item.name ?? item.question ?? ''),
    expected: String(item.expected ?? ''),
    actual: String(item.actual ?? ''),
    passed: Boolean(item.passed),
    citation: String(item.detail ?? item.citation ?? item.category ?? ''),
  }
}

function mapStepKind(rawKind: unknown): AgentRunStep['kind'] {
  const kind = String(rawKind ?? '')
  if (kind === 'plan' || kind === 'tool' || kind === 'suggestion' || kind === 'answer')
    return kind

  if (kind === 'llm' || kind === 'message')
    return 'answer'

  return 'tool'
}

function serializeStepIo(value: unknown): string | undefined {
  if (value === undefined || value === null)
    return undefined

  return typeof value === 'string' ? value : JSON.stringify(value)
}

function mapAgentRunStep(raw: unknown, fallbackRunId: string): AgentRunStep {
  const item = isRecord(raw) ? raw : {}
  const status = String(item.status ?? '')
  const latencySuffix = typeof item.latencyMs === 'number' ? ` (${item.latencyMs}ms)` : ''

  return {
    id: String(item.id ?? ''),
    runId: String(item.runId ?? fallbackRunId),
    kind: mapStepKind(item.stepKind ?? item.kind),
    title: String(item.toolName ?? item.title ?? item.stepKind ?? 'step'),
    detail: String(item.detail ?? `${status}${latencySuffix}`.trim()),
    at: String(item.createdAt ?? item.at ?? ''),
    input: serializeStepIo(item.input),
    output: serializeStepIo(item.output),
    redacted: typeof item.redacted === 'boolean' ? item.redacted : undefined,
  }
}

function mapUsageCall(raw: unknown): UsageCall {
  const item = isRecord(raw) ? raw : {}
  const inputTokens = Number(item.inputTokens ?? 0)
  const outputTokens = Number(item.outputTokens ?? 0)
  const totalTokens = typeof item.totalTokens === 'number' ? item.totalTokens : inputTokens + outputTokens

  const costUsd = item.costEstimate !== null && item.costEstimate !== undefined
    ? Number(item.costEstimate)
    : (typeof item.costMinor === 'number' ? item.costMinor / 10000 : 0)

  const rawStatus = String(item.status ?? '')
  let injectionCheck: UsageCall['injectionCheck'] = 'passed'
  if (rawStatus === 'blocked' || (typeof item.refusalReason === 'string' && item.refusalReason.length > 0))
    injectionCheck = 'blocked'
  else if (rawStatus === 'review')
    injectionCheck = 'review'

  return {
    id: String(item.id ?? item.callId ?? ''),
    runId: String(item.runId ?? item.traceId ?? item.requestId ?? item.callId ?? ''),
    model: String(item.model ?? ''),
    createdAt: String(item.ts ?? item.createdAt ?? ''),
    inputTokens,
    outputTokens,
    totalTokens,
    costUsd: Number.isNaN(costUsd) ? 0 : costUsd,
    redactionFlags: Array.isArray(item.redactionFlags)
      ? item.redactionFlags.map(String)
      : (item.redacted === true ? ['redacted'] : []),
    injectionCheck,
  }
}

function mapRunStatus(rawStatus: unknown): AgentRunStatus {
  const value = String(rawStatus ?? '')
  if (value === 'finished' || value === 'succeeded')
    return 'succeeded'

  if (value === 'failed' || value === 'cancelled' || value === 'error')
    return 'failed'

  return 'running'
}

function mapApprovalStatus(rawState: unknown): ApprovalEntity['status'] {
  const state = String(rawState ?? 'pending')
  if (state === 'approved' || state === 'initiator_confirmed' || state === 'auto_effective')
    return 'approved'

  if (state === 'rejected' || state === 'withdrawn')
    return 'rejected'

  return 'pending'
}

function mapDailySummaryItem(raw: unknown): AgentDailySummaryItem {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? ''),
    action: String(item.action ?? ''),
    entityType: String(item.entityType ?? ''),
    entityId: String(item.entityId ?? ''),
    riskTier: String(item.riskTier ?? ''),
    at: String(item.at ?? ''),
    reversibleUntil: String(item.reversibleUntil ?? ''),
    undoId: String(item.undoId ?? ''),
  }
}

function permissionDenied(permissionKey: string) {
  return new FlowError(`当前用户没有权限：${permissionKey}`)
}

/** 发起时拍下普通对象快照。延迟返回后只允许这个发起者落库。 */
function bindInitiator(permissionKey: string, enforceLocalRole = true): BoundInitiator {
  const session = useSessionStore()

  if (!session.isLoggedIn || !session.userId || !session.role)
    throw permissionDenied(permissionKey)

  const live = currentActor()

  const actor: Actor & { id: string } = {
    userId: live.userId,
    id: live.userId,
    name: live.name,
    role: live.role,
    at: live.at,
  }

  if (!actor.userId || !actor.role)
    throw permissionDenied(permissionKey)

  if (enforceLocalRole)
    requireActorPermission(actor, permissionKey)

  return { userId: actor.userId, role: actor.role, actor }
}

function assertInitiatorUnchanged(bound: BoundInitiator) {
  const session = useSessionStore()

  const sameIdentity = session.isLoggedIn
    && session.userId === bound.userId
    && session.role === bound.role
    && session.userId === bound.actor.userId

  // 身份变化不是权限不足：放弃写入，不用返回时的新身份落库。
  if (!sameIdentity)
    throw new FlowError(SESSION_CHANGED)
}

// 真实接口: GET /api/v1/agent/tasks
export async function fetchAgentTasks(): Promise<AgentTask[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/tasks')

    return extractItems(payload).map(mapAgentTask)
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listAgentTasks(database().db))
}

// 真实接口: GET /api/v1/agent/tasks/{id}
export async function fetchAgentTask(id: string): Promise<AgentTask | null> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', `/api/v1/agent/tasks/${encodeURIComponent(id)}`)

    return isRecord(payload) ? mapAgentTask(payload) : null
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listAgentTasks(database().db).find(row => row.id === id) ?? null)
}

// 真实接口(契约 #21): GET /api/v1/kb/docs（按空间过滤）
export async function fetchKnowledgeDocuments(knowledgeBaseId?: string): Promise<KnowledgeDocument[]> {
  if (isRealModule('kb') || isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/kb/docs', {
      query: knowledgeBaseId ? { spaceId: knowledgeBaseId } : undefined,
    })

    return extractItems(payload).map(mapKnowledgeDocument)
  }

  await delay()
  assertPermission('document:read')

  return readMock(listKnowledgeDocuments(database().db, knowledgeBaseId))
}

// 真实接口: GET /api/v1/agent/prompts
export async function fetchPromptVersions(): Promise<PromptVersion[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/prompts')

    return extractItems(payload).map(mapPromptVersion)
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listPromptVersions(database().db))
}

// 真实接口: GET /api/v1/agent/evals
export async function fetchEvalRuns(): Promise<EvalRun[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/evals')

    return extractItems(payload).map(mapEvalRun)
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listEvalRuns(database().db))
}

// 真实接口: GET /api/v1/agent/evals/{id}/cases
export async function fetchEvalCases(id: string): Promise<EvalCase[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', `/api/v1/agent/evals/${encodeURIComponent(id)}/cases`)

    return extractItems(payload).map(item => mapEvalCase(item, id))
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listEvalCases(database().db, id))
}

// 真实接口: GET /api/v1/agent/runs/{id}/steps
export async function fetchRunSteps(id: string): Promise<AgentRunStep[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', `/api/v1/agent/runs/${encodeURIComponent(id)}/steps`)

    return extractItems(payload).map(item => mapAgentRunStep(item, id))
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listRunSteps(database().db, id))
}

// 真实接口: GET /api/v1/agent/usage/calls
export async function fetchUsageCalls(): Promise<UsageCall[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/usage/calls')

    return extractItems(payload).map(mapUsageCall)
  }

  await delay()
  assertPermission('agent_tool:read')

  return readMock(listUsageCalls(database().db))
}

// 真实接口(#14): GET /api/v1/audit/security-events
export async function fetchSecurityEvents(): Promise<SecurityEvent[]> {
  if (isRealModule('audit')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/security-events')

    return extractItems(payload).map(mapSecurityEvent)
  }

  await delay()
  assertPermission('audit_log:read')

  return readMock(listSecurityEvents(database().db))
}

// 真实接口: POST /api/v1/agent/runs
export async function recordAgentQuestion(question: string, agentName?: string): Promise<AgentRun> {
  if (isRealModule('agent')) {
    const initiator = bindInitiator('system:read', false)

    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/runs', {
      body: {
        question,
        initiator: {
          userId: initiator.userId,
          role: initiator.role,
        },
        pageContext: agentName ? { agentName } : {},
      },
    })

    assertInitiatorUnchanged(initiator)

    const result = isRecord(payload) ? payload : {}

    return {
      id: String(result.runId ?? result.id ?? ''),
      agentName: agentName ?? String(result.model ?? 'CrossERP 智能体'),
      startedAt: new Date().toISOString(),
      durationMs: 0,
      tokens: 0,
      costUsd: 0,
      status: mapRunStatus(result.status),
      question,
    }
  }

  const initiator = bindInitiator('agent_tool:read')

  await delay()
  assertInitiatorUnchanged(initiator)

  const run = recordAgentRun(database().db, { question, agentName }, initiator.actor)

  database().persist()

  return readMock(run)
}

// 真实接口: POST /api/v1/agent/runs/{id}/suggestion-step
export async function recordSuggestionStep(runId: string, approvalId: string) {
  if (isRealModule('agent')) {
    const initiator = bindInitiator('agent_tool:write', false)

    await httpRequest<unknown>(
      'POST',
      `/api/v1/agent/runs/${encodeURIComponent(runId)}/suggestion-step`,
      {
        body: {
          kind: 'agent.suggestion',
          module: 'agent',
          autonomyLevel: 'L2',
          confidence: 'medium',
          payload: { approvalId },
          evidence: [],
        },
      },
    )

    assertInitiatorUnchanged(initiator)

    return
  }

  const initiator = bindInitiator('agent_tool:write')

  await delay()
  assertInitiatorUnchanged(initiator)

  addSuggestionStep(database().db, runId, approvalId, initiator.actor)
  database().persist()
}

// 真实接口(契约 #9): POST /api/v1/agent/suggestions。只生成待审批建议，不审批、不写账。
export async function submitAgentSuggestion(input: SuggestionDraft): Promise<ApprovalEntity> {
  if (isRealModule('agent')) {
    const initiator = bindInitiator(AGENT_SUGGESTION_CREATE_PERM, false)
    const amountMinor = minorFromDecimal(input.amount)

    const body: Record<string, unknown> = {
      kind: input.targetType.trim().slice(0, 64) || 'agent.suggestion',
      module: 'agent',
      autonomyLevel: 'L2',
      confidence: 'medium',
      payload: {
        title: input.title,
        summary: input.summary,
        amountMinor,
        amount: input.amount,
        currency: input.currency,
        storeId: input.storeId,
        targetType: input.targetType,
        targetId: input.targetId,
      },
      evidence: input.targetId
        ? [{ targetType: input.targetType, targetId: input.targetId }]
        : [],
    }

    if (UUID_PATTERN.test(initiator.userId))
      body.onBehalfOf = initiator.userId

    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/suggestions', { body })

    assertInitiatorUnchanged(initiator)

    const result = isRecord(payload) ? payload : {}

    return {
      id: String(result.approvalId ?? result.id ?? ''),
      targetType: input.targetType,
      targetId: input.targetId || String(result.suggestionId ?? ''),
      title: input.title,
      type: 'agent_suggestion',
      submitter: initiator.actor.name || initiator.userId,
      submittedAt: new Date().toISOString(),
      amount: amountMinor,
      currency: input.currency,
      status: mapApprovalStatus(result.approvalState),
      summary: input.summary,
      storeId: input.storeId,
      lines: [],
    }
  }

  const initiator = bindInitiator(AGENT_SUGGESTION_CREATE_PERM)

  await delay()
  assertInitiatorUnchanged(initiator)

  return database().suggest(input, initiator.actor)
}

// 真实接口: GET /api/v1/agent/daily-summary
export async function fetchAgentDailySummary(day?: string): Promise<AgentDailySummary> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/daily-summary', {
      query: day ? { day } : undefined,
    })

    const data = isRecord(payload) ? payload : {}
    const items = extractItems(data).map(mapDailySummaryItem)

    return {
      date: String(data.date ?? day ?? new Date().toISOString().slice(0, 10)),
      count: typeof data.count === 'number' ? data.count : items.length,
      message: String(data.message ?? `AI 今天替你做了 ${items.length} 件事`),
      items,
    }
  }

  await delay()
  assertPermission('agent_tool:read')

  return {
    date: day ?? new Date().toISOString().slice(0, 10),
    count: 0,
    message: 'AI 今天替你做了 0 件事',
    items: [],
  }
}

// 真实接口: POST /api/v1/agent/suggestions/{id}/undo
export async function undoAgentSuggestion(id: string, reason?: string): Promise<AgentSuggestionUndoResult> {
  if (isRealModule('agent')) {
    const initiator = bindInitiator(AGENT_SUGGESTION_CREATE_PERM, false)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/agent/suggestions/${encodeURIComponent(id)}/undo`,
      {
        body: reason && reason.trim().length > 0 ? { reason: reason.trim() } : undefined,
      },
    )

    assertInitiatorUnchanged(initiator)

    const result = isRecord(payload) ? payload : {}

    return {
      undone: result.undone !== false,
      undoId: String(result.undoId ?? id),
      entityType: typeof result.entityType === 'string' ? result.entityType : undefined,
      entityId: typeof result.entityId === 'string' ? result.entityId : undefined,
      restored: isRecord(result.restored) ? result.restored : undefined,
    }
  }

  const initiator = bindInitiator(AGENT_SUGGESTION_CREATE_PERM)

  await delay()
  assertInitiatorUnchanged(initiator)

  return {
    undone: true,
    undoId: id,
  }
}
