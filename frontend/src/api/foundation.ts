import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, delay } from '@/api/mock-client'
import { approvalTypes, autonomyPolicies, channelPlugins, departments, documentLinks, modules, suggestions } from '@/mocks/services/foundation'
import { FlowError } from '@/mocks/services/errors'
import { useAiModeStore } from '@/stores/ai-mode'
import { usePermissionStore } from '@/stores/permissions'
import { type MePayload, useSessionStore } from '@/stores/session'
import type {
  AgentAutonomyLevel,
  AgentAutonomyPolicy,
  AgentSideEffect,
  AgentSuggestion,
  AiMode,
  AiModeState,
  ApprovalBusinessStatus,
  ApprovalDocStatus,
  ApprovalRule,
  ApprovalTypeDefinition,
  ChannelPlugin,
  Department,
  DocumentLink,
  DocumentOrigin,
  ModuleSwitch,
} from '@/types/foundation'
import { updateAutonomyPolicy } from '@/utils/autonomy'
import { roleSubject } from '@/utils/permission-engine'

export interface WorkflowRuleResolveQuery {
  entity?: string
  action?: string
  approvalType?: string
  targetType?: string
  targetId?: string
}

export interface WorkflowRuleResolveResult {
  mode: 'approver' | 'no_approver_auto' | string
  approvers: unknown[]
  note: string
  ruleVersion: number | null
  snapshot: unknown
}

export interface AgentModelConfig {
  baseUrl: string
  model: string
  apiKeyConfigured: boolean
  hasApiKey: boolean
  maskedApiKey: string | null
  temperature: number | null
  maxTokens: number | null
  revision: number
  lastTestAt: string | null
  lastTestOk: boolean | null
  availableModels: string[]
}

export interface AgentModelConfigSaveInput {
  baseUrl: string
  model: string
  apiKey?: string | null
  temperature?: number | null
  maxTokens?: number | null
  expectedRevision?: number
}

export interface AgentModelConfigTestInput {
  reason?: string
  fetchModels?: boolean
  baseUrl?: string
  model?: string
  apiKey?: string
}

export interface AgentModelConfigTestResult {
  id: string
  ok: boolean
  status: string
  message: string
  lastTestAt: string | null
  version: number
  auditLogId?: string | null
  models: string[]
}

const autonomyPolicyVersions = new Map<string, number>()
let cachedModelRevision: number | undefined

const mockModelConfig: AgentModelConfig = {
  baseUrl: 'offline://deterministic',
  model: 'deterministic-worker-v1',
  apiKeyConfigured: false,
  hasApiKey: false,
  maskedApiKey: null,
  temperature: null,
  maxTokens: null,
  revision: 0,
  lastTestAt: null,
  lastTestOk: null,
  availableModels: ['deterministic-worker-v1'],
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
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

function normalizeAiMode(raw: unknown): AiMode {
  if (raw === 'normal' || raw === 'degraded' || raw === 'off')
    return raw

  return 'normal'
}

function normalizeAutonomyLevel(raw: unknown): AgentAutonomyLevel {
  if (raw === 'L0' || raw === 'L1' || raw === 'L2' || raw === 'L3')
    return raw

  return 'L1'
}

function normalizeSideEffect(
  raw: unknown,
  level: AgentAutonomyLevel,
  requiresHumanConfirm: boolean,
): AgentSideEffect {
  if (raw === 'none' || raw === 'propose' || raw === 'execute_l3')
    return raw

  if (level === 'L3' && !requiresHumanConfirm)
    return 'execute_l3'

  if (level === 'L2' || requiresHumanConfirm)
    return 'propose'

  return 'none'
}

function normalizeSuggestionConfidence(raw: unknown): AgentSuggestion['confidence'] {
  if (raw === 'high' || raw === 'medium' || raw === 'low')
    return raw

  if (typeof raw === 'number' && Number.isFinite(raw)) {
    if (raw >= 0.8)
      return 'high'
    if (raw >= 0.5)
      return 'medium'

    return 'low'
  }

  return 'medium'
}

function normalizeSuggestionStatus(raw: unknown): AgentSuggestion['status'] {
  const value = String(raw ?? 'open')
  if (value === 'open' || value === 'submitted' || value === 'pending')
    return 'open'
  if (value === 'accepted' || value === 'executed' || value === 'approved')
    return 'accepted'
  if (value === 'modified')
    return 'modified'
  if (value === 'rejected' || value === 'dismissed' || value === 'undone')
    return 'rejected'
  if (value === 'expired')
    return 'expired'

  return 'open'
}

function normalizeOrigin(raw: unknown): DocumentOrigin {
  if (raw === 'human' || raw === 'agent' || raw === 'system' || raw === 'import')
    return raw

  return 'agent'
}

function isMaskedSecret(value: string): boolean {
  return value.includes('***') || value.includes('****') || value.includes('•••')
}

function maskSecretFingerprint(value: string): string {
  const cleaned = value.trim()
  if (cleaned.length <= 8)
    return '****'

  return `${cleaned.slice(0, 3)}****${cleaned.slice(-4)}`
}

function mapAiModeState(raw: unknown): AiModeState {
  const item = isRecord(raw) ? raw : {}

  return {
    mode: normalizeAiMode(item.mode),
    changedAt: typeof item.changedAt === 'string' ? item.changedAt : '',
    changedBy: typeof item.changedBy === 'string' ? item.changedBy : '',
    reason: typeof item.reason === 'string' ? item.reason : '',
  }
}

function mapAutonomyPolicy(raw: unknown): AgentAutonomyPolicy {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    autonomyPolicyVersions.set(id, item.version)

  const level = normalizeAutonomyLevel(item.configuredLevel ?? item.level)
  const hardMaxLevel = normalizeAutonomyLevel(item.hardCapLevel ?? item.hardMaxLevel)
  const requiresHumanConfirm = Boolean(item.requiresHumanConfirm ?? (level !== 'L3'))

  return {
    id,
    moduleCode: String(item.moduleCode ?? item.module ?? ''),
    action: String(item.action ?? item.actionPattern ?? ''),
    roleId: String(item.roleId ?? '*'),
    level,
    sideEffect: normalizeSideEffect(item.sideEffect, level, requiresHumanConfirm),
    dailyLimit: typeof item.dailyLimit === 'number' ? item.dailyLimit : 0,
    usedToday: typeof item.usedToday === 'number' ? item.usedToday : 0,
    whitelist: typeof item.whitelist === 'boolean' ? item.whitelist : !requiresHumanConfirm,
    hardMaxLevel,
    reason: String(item.reason ?? item.description ?? ''),
  }
}

function mapAgentSuggestion(raw: unknown): AgentSuggestion {
  const item = isRecord(raw) ? raw : {}
  const payload = isRecord(item.payload) ? item.payload : {}
  const evidenceRaw = Array.isArray(item.evidence) ? item.evidence : []

  const evidence = evidenceRaw.map(entry => {
    const row = isRecord(entry) ? entry : {}

    const recordId = row.recordId !== undefined
      ? String(row.recordId)
      : (row.id !== undefined ? String(row.id) : undefined)

    return {
      label: String(row.label ?? row.title ?? row.source ?? row.kind ?? '依据'),
      ...(typeof row.href === 'string' ? { href: row.href } : {}),
      ...(recordId !== undefined ? { recordId } : {}),
    }
  })

  const docType = typeof payload.docType === 'string'
    ? payload.docType
    : (typeof item.docType === 'string' ? item.docType : undefined)

  const docId = typeof payload.docId === 'string'
    ? payload.docId
    : (typeof item.docId === 'string' ? item.docId : undefined)

  const id = String(item.id ?? '')

  return {
    id,
    title: String(item.title ?? payload.title ?? item.kind ?? id),
    summary: String(
      item.summary
      ?? payload.summary
      ?? payload.detail
      ?? (item.module ? `${String(item.module)} · ${String(item.kind ?? '')}` : ''),
    ),
    origin: normalizeOrigin(payload.origin ?? item.origin),
    agentSuggestionId: String(item.agentSuggestionId ?? item.agentRunId ?? id),
    onBehalfOfUserId: String(item.onBehalfOfUserId ?? item.onBehalfOf ?? ''),
    level: normalizeAutonomyLevel(item.level ?? item.autonomyLevel),
    confidence: normalizeSuggestionConfidence(item.confidence),
    evidence,
    status: normalizeSuggestionStatus(item.status),
    expiresAt: String(item.expiresAt ?? item.undoDeadline ?? item.updatedAt ?? item.createdAt ?? ''),
    ...(docType !== undefined ? { docType } : {}),
    ...(docId !== undefined ? { docId } : {}),
  }
}

function mapAgentModelConfig(raw: unknown): AgentModelConfig {
  const item = isRecord(raw) ? raw : {}
  const hasApiKey = Boolean(item.hasApiKey ?? item.apiKeyConfigured)
  const revision = typeof item.revision === 'number' && Number.isFinite(item.revision) ? item.revision : 0
  const model = String(item.model ?? 'deterministic-worker-v1')

  const rawModels = Array.isArray(item.availableModels)
    ? item.availableModels.filter((entry): entry is string => typeof entry === 'string' && entry.trim().length > 0)
    : []

  const availableModels = rawModels.includes(model) || model.length === 0 ? rawModels : [model, ...rawModels]

  cachedModelRevision = revision

  return {
    baseUrl: String(item.baseUrl ?? 'offline://deterministic'),
    model,
    apiKeyConfigured: hasApiKey,
    hasApiKey,
    maskedApiKey: typeof item.maskedApiKey === 'string' ? item.maskedApiKey : null,
    temperature: typeof item.temperature === 'number' ? item.temperature : null,
    maxTokens: typeof item.maxTokens === 'number' ? item.maxTokens : null,
    revision,
    lastTestAt: typeof item.lastTestAt === 'string' ? item.lastTestAt : null,
    lastTestOk: typeof item.lastTestOk === 'boolean' ? item.lastTestOk : null,
    availableModels,
  }
}

function mapApprovalType(raw: unknown): ApprovalTypeDefinition {
  const item = isRecord(raw) ? raw : {}
  const template = isRecord(item.template) ? item.template : {}
  const code = String(item.code ?? '')
  const docStatusRaw = item.docStatus
  const docStatus: ApprovalDocStatus = docStatusRaw === 1 || docStatusRaw === 2 ? docStatusRaw : 0

  const businessRaw = item.businessStatus
  const validBusinessStatuses: ApprovalBusinessStatus[] = ['draft', 'pending', 'approved', 'rejected', 'cancelled']

  const businessStatus: ApprovalBusinessStatus = typeof businessRaw === 'string' && validBusinessStatuses.includes(businessRaw as ApprovalBusinessStatus)
    ? (businessRaw as ApprovalBusinessStatus)
    : 'draft'

  const rulesSource = Array.isArray(item.rules) ? item.rules : (Array.isArray(template.rules) ? template.rules : [])

  return {
    id: String(item.id ?? code),
    code,
    nameZh: String(item.nameZh ?? item.name ?? code),
    nameEn: String(item.nameEn ?? item.name ?? code),
    docType: String(item.docType ?? template.docType ?? code),
    docStatus,
    businessStatus,
    rules: rulesSource as ApprovalRule[],
    defaultImApprovalEnabled: Boolean(item.defaultImApprovalEnabled ?? template.defaultImApprovalEnabled ?? false),
    imAmountThreshold: typeof item.imAmountThreshold === 'number' ? item.imAmountThreshold : undefined,
  }
}

function mapDocumentLink(raw: unknown): DocumentLink {
  const item = isRecord(raw) ? raw : {}
  const fromObj = isRecord(item.from) ? item.from : {}
  const toObj = isRecord(item.to) ? item.to : {}
  const relationRaw = item.relation
  const validRelations: DocumentLink['relation'][] = ['source', 'derived', 'related', 'approval']

  const relation: DocumentLink['relation'] = typeof relationRaw === 'string' && validRelations.includes(relationRaw as DocumentLink['relation'])
    ? (relationRaw as DocumentLink['relation'])
    : 'related'

  return {
    id: String(item.id ?? ''),
    fromDocType: String(item.fromDocType ?? fromObj.type ?? ''),
    fromDocId: String(item.fromDocId ?? fromObj.id ?? ''),
    toDocType: String(item.toDocType ?? toObj.type ?? ''),
    toDocId: String(item.toDocId ?? toObj.id ?? ''),
    relation,
    label: String(item.label ?? relation),
  }
}

function mapModuleSwitch(raw: unknown): ModuleSwitch {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? item.module ?? '')
  const phaseRaw = item.defaultPhase
  const defaultPhase: ModuleSwitch['defaultPhase'] = phaseRaw === 'v1' || phaseRaw === 'later' ? phaseRaw : 'now'

  return {
    id,
    nameZh: String(item.nameZh ?? item.name ?? id),
    nameEn: String(item.nameEn ?? item.module ?? id),
    enabled: Boolean(item.enabled),
    defaultPhase,
  }
}

function mapDepartment(raw: unknown): Department {
  const item = isRecord(raw) ? raw : {}
  const status = typeof item.status === 'string' ? item.status : 'active'

  const managerUserId = typeof item.headUserId === 'string' && item.headUserId.length > 0
    ? item.headUserId
    : (typeof item.managerUserId === 'string' && item.managerUserId.length > 0 ? item.managerUserId : null)

  return {
    id: String(item.id ?? ''),
    code: String(item.code ?? ''),
    name: String(item.name ?? ''),
    parentId: typeof item.parentId === 'string' && item.parentId.length > 0 ? item.parentId : null,
    managerUserId,
    active: typeof item.active === 'boolean' ? item.active : status === 'active',
  }
}

export async function fetchCurrentMe(): Promise<MePayload> {
  if (isRealModule('auth'))
    return httpRequest<MePayload>('GET', '/api/v1/auth/me')

  await delay()

  const session = useSessionStore()
  const permissions = usePermissionStore()
  const effective = permissions.effective(roleSubject(session.role, session.userId))

  return {
    userId: session.userId,
    displayName: session.displayName,
    roles: [session.role],
    permissions: effective.filter(item => item.allowed).map(item => item.permissionKey),
    dataScopes: session.dataScopes,
    fieldPolicies: [],
    aiMode: 'normal',
    locale: 'zh-CN',
    timezone: 'Asia/Shanghai',
    baseCurrency: 'CNY',
    csrfToken: null,
  }
}

export async function resolveWorkflowRule(
  entityOrQuery: string | WorkflowRuleResolveQuery,
  action?: string,
): Promise<WorkflowRuleResolveResult> {
  let query: Record<string, string | undefined>

  if (typeof entityOrQuery === 'string') {
    query = {
      targetType: entityOrQuery,
      approvalType: action && action.length > 0 ? action : 'default',
    }
  }
  else {
    const resolvedAction = entityOrQuery.action && entityOrQuery.action.length > 0
      ? entityOrQuery.action
      : 'default'

    query = {
      approvalType: entityOrQuery.approvalType ?? resolvedAction,
      targetType: entityOrQuery.targetType ?? entityOrQuery.entity,
      targetId: entityOrQuery.targetId,
    }
  }

  if (isRealModule('approvals'))
    return httpRequest<WorkflowRuleResolveResult>('GET', '/api/v1/workflow/rules/resolve', { query })

  await delay()

  return {
    mode: 'approver',
    approvers: [],
    note: 'mock 审批预检',
    ruleVersion: 1,
    snapshot: null,
  }
}

// 真实接口: GET /api/v1/approvals/types
export async function listApprovalTypes(): Promise<ApprovalTypeDefinition[]> {
  if (isRealModule('approvals')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/approvals/types')

    return extractItems(payload).map(mapApprovalType)
  }

  await delay()
  assertPermission('approval:read')

  return structuredClone(approvalTypes)
}

// 真实接口: GET /api/v1/agent/suggestions
export async function listAgentSuggestions(): Promise<AgentSuggestion[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/suggestions')

    return extractItems(payload).map(mapAgentSuggestion)
  }

  await delay()
  assertPermission('agent_suggestion:read')

  return structuredClone(suggestions)
}

// 真实接口: GET /api/v1/agent/autonomy-policies
export async function listAutonomyPolicies(): Promise<AgentAutonomyPolicy[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/autonomy-policies')

    return extractItems(payload).map(mapAutonomyPolicy)
  }

  await delay()
  assertPermission('agent_tool:read')

  return structuredClone(autonomyPolicies)
}

// 真实接口(#25): PATCH /api/v1/agent/autonomy-policies/{id}
export async function saveAutonomyPolicy(policy: AgentAutonomyPolicy, level: AgentAutonomyPolicy['level']): Promise<AgentAutonomyPolicy> {
  if (isRealModule('agent')) {
    const rawVersion = (policy as { version?: unknown }).version
    let expectedVersion = typeof rawVersion === 'number' && Number.isFinite(rawVersion)
      ? rawVersion
      : autonomyPolicyVersions.get(policy.id)

    if (expectedVersion === undefined) {
      await listAutonomyPolicies()
      expectedVersion = autonomyPolicyVersions.get(policy.id)
    }

    const body: Record<string, unknown> = { configuredLevel: level }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'PATCH',
      `/api/v1/agent/autonomy-policies/${encodeURIComponent(policy.id)}`,
      { body },
    )

    const res = isRecord(payload) ? payload : {}
    if (typeof res.version === 'number' && Number.isFinite(res.version))
      autonomyPolicyVersions.set(policy.id, res.version)

    return {
      ...policy,
      level: normalizeAutonomyLevel(res.configuredLevel ?? res.level ?? level),
      hardMaxLevel: normalizeAutonomyLevel(res.hardCapLevel ?? res.hardMaxLevel ?? policy.hardMaxLevel),
    }
  }

  await delay()
  assertPermission('agent_tool:write')

  return updateAutonomyPolicy(policy, level)
}

// 真实接口(#20): GET /api/v1/hr/departments
export async function listDepartments(): Promise<Department[]> {
  if (isRealModule('hr')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/hr/departments', {
      query: { pageSize: 200 },
    })

    return extractItems(payload).map(mapDepartment)
  }

  await delay()
  assertPermission('employee_record:read')

  return structuredClone(departments)
}

// 真实接口: GET /api/v1/documents/links
export async function listDocumentLinks(): Promise<DocumentLink[]> {
  if (isRealModule('platform')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/documents/links')

    return extractItems(payload).map(mapDocumentLink)
  }

  await delay()
  assertPermission('document:read')

  return structuredClone(documentLinks)
}

// 未来: GET /api/v1/notify/channels
export async function listChannelPlugins(): Promise<ChannelPlugin[]> {
  if (isRealModule('notify')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/notify/channels')

    return extractItems(payload) as ChannelPlugin[]
  }

  await delay()
  assertPermission('notification:read')

  return channelPlugins
}

// 真实接口: GET /api/v1/admin/modules
export async function listModuleSwitches(): Promise<ModuleSwitch[]> {
  if (isRealModule('iam')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/admin/modules')

    return extractItems(payload).map(mapModuleSwitch)
  }

  await delay()
  assertPermission('permission:read')

  return structuredClone(modules)
}

// 真实接口(#24): GET /api/v1/agent/mode
export async function fetchAiMode(): Promise<AiModeState> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/mode')
    const mapped = mapAiModeState(payload)

    useAiModeStore().setMode(mapped.mode, mapped.changedBy, mapped.reason)

    return mapped
  }

  await delay()

  const store = useAiModeStore()

  return {
    mode: store.mode,
    changedAt: store.changedAt,
    changedBy: store.changedBy,
    reason: store.reason,
  }
}

// 真实接口(#24): PUT /api/v1/agent/mode
export async function saveAiMode(state: AiModeState): Promise<AiModeState> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('PUT', '/api/v1/agent/mode', {
      body: {
        mode: state.mode,
        reason: state.reason,
      },
    })

    const res = isRecord(payload) ? payload : {}
    const mode = normalizeAiMode(res.mode ?? res.status ?? state.mode)
    const session = useSessionStore()

    const changedBy = typeof res.changedBy === 'string' && res.changedBy.length > 0
      ? res.changedBy
      : (state.changedBy || session.userId || 'user')

    const reason = typeof res.reason === 'string' ? res.reason : state.reason

    const changedAt = typeof res.changedAt === 'string' && res.changedAt.length > 0
      ? res.changedAt
      : new Date().toISOString()

    useAiModeStore().setMode(mode, changedBy, reason)

    return {
      mode,
      changedAt,
      changedBy,
      reason,
    }
  }

  await delay()
  assertPermission('agent_tool:write')

  return { ...state }
}

// 真实接口: GET /api/v1/agent/model-config（绝不回显明文或密文密钥）
export async function fetchAgentModelConfig(): Promise<AgentModelConfig> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/model-config')

    return mapAgentModelConfig(payload)
  }

  await delay()
  assertPermission('agent_tool:read')

  return structuredClone(mockModelConfig)
}

// 真实接口: PUT /api/v1/agent/model-config（禁止回写 *** 掩码）
export async function saveAgentModelConfig(input: AgentModelConfigSaveInput): Promise<AgentModelConfig> {
  const trimmedKey = typeof input.apiKey === 'string' ? input.apiKey.trim() : ''
  if (trimmedKey.length > 0 && isMaskedSecret(trimmedKey)) {
    throw new FlowError('不能提交脱敏掩码作为新密钥，请留空保留原值或输入完整新密钥', {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

  if (isRealModule('agent')) {
    const body: Record<string, unknown> = {
      baseUrl: input.baseUrl,
      model: input.model,
    }

    if (trimmedKey.length > 0)
      body.apiKey = trimmedKey
    if (input.temperature !== undefined)
      body.temperature = input.temperature
    if (input.maxTokens !== undefined)
      body.maxTokens = input.maxTokens

    const expectedRevision = input.expectedRevision ?? cachedModelRevision
    if (expectedRevision !== undefined)
      body.expectedRevision = expectedRevision

    const payload = await httpRequest<unknown>('PUT', '/api/v1/agent/model-config', { body })

    return mapAgentModelConfig(payload)
  }

  await delay()
  assertPermission('agent_tool:write')

  mockModelConfig.baseUrl = input.baseUrl
  mockModelConfig.model = input.model
  if (trimmedKey.length > 0) {
    mockModelConfig.apiKeyConfigured = true
    mockModelConfig.hasApiKey = true
    mockModelConfig.maskedApiKey = maskSecretFingerprint(trimmedKey)
  }
  if (input.temperature !== undefined)
    mockModelConfig.temperature = input.temperature
  if (input.maxTokens !== undefined)
    mockModelConfig.maxTokens = input.maxTokens
  mockModelConfig.revision += 1

  return structuredClone(mockModelConfig)
}

// 真实接口: POST /api/v1/agent/model-config/test
export async function testAgentModelConfig(input?: AgentModelConfigTestInput): Promise<AgentModelConfigTestResult> {
  const trimmedKey = typeof input?.apiKey === 'string' ? input.apiKey.trim() : ''

  if (isRealModule('agent')) {
    const body: Record<string, unknown> = {}
    if (input?.reason && input.reason.trim().length > 0)
      body.reason = input.reason.trim()
    if (input?.fetchModels !== undefined)
      body.fetchModels = input.fetchModels
    if (input?.baseUrl && input.baseUrl.trim().length > 0)
      body.baseUrl = input.baseUrl.trim()
    if (input?.model && input.model.trim().length > 0)
      body.model = input.model.trim()
    if (trimmedKey.length > 0 && !isMaskedSecret(trimmedKey))
      body.apiKey = trimmedKey

    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/model-config/test', { body })
    const res = isRecord(payload) ? payload : {}

    const models = Array.isArray(res.models)
      ? res.models.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      : []

    return {
      id: String(res.id ?? 'default'),
      ok: Boolean(res.ok),
      status: String(res.status ?? (res.ok ? 'succeeded' : 'failed')),
      message: String(res.message ?? ''),
      lastTestAt: typeof res.lastTestAt === 'string' ? res.lastTestAt : null,
      version: typeof res.version === 'number' ? res.version : 0,
      auditLogId: typeof res.auditLogId === 'string' ? res.auditLogId : null,
      models,
    }
  }

  await delay()
  assertPermission('agent_tool:write')

  const testedAt = new Date().toISOString()

  if (input?.fetchModels) {
    const targetUrl = input.baseUrl?.trim() ?? mockModelConfig.baseUrl

    const mockModels = targetUrl.startsWith('offline://')
      ? ['deterministic-worker-v1']
      : ['qwen-plus', 'qwen-max', 'qwen-turbo', 'deepseek-v3']

    return {
      id: 'default',
      ok: true,
      status: 'succeeded',
      message: `已获取 ${mockModels.length} 个推荐模型`,
      lastTestAt: testedAt,
      version: mockModelConfig.revision,
      auditLogId: null,
      models: mockModels,
    }
  }

  mockModelConfig.lastTestAt = testedAt
  mockModelConfig.lastTestOk = true

  return {
    id: 'default',
    ok: true,
    status: 'succeeded',
    message: '离线确定性模式自检通过',
    lastTestAt: testedAt,
    version: mockModelConfig.revision,
    auditLogId: null,
    models: [],
  }
}

/** 从已配置或表单填写的远端服务地址拉取可用模型列表。 */
export async function fetchRemoteAgentModels(input: {
  baseUrl: string
  apiKey?: string
}): Promise<AgentModelConfigTestResult> {
  const cleanedKey = typeof input.apiKey === 'string' ? input.apiKey.trim() : ''

  return testAgentModelConfig({
    fetchModels: true,
    baseUrl: input.baseUrl.trim(),
    apiKey: cleanedKey.length > 0 && !isMaskedSecret(cleanedKey) ? cleanedKey : undefined,
    reason: '获取远端可用模型列表',
  })
}
