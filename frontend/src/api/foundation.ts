import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, delay } from '@/api/mock-client'
import { approvalTypes, autonomyPolicies, channelPlugins, departments, documentLinks, modules, suggestions } from '@/mocks/services/foundation'
import { usePermissionStore } from '@/stores/permissions'
import { type MePayload, useSessionStore } from '@/stores/session'
import type {
  AgentAutonomyPolicy,
  AgentSuggestion,
  AiModeState,
  ApprovalBusinessStatus,
  ApprovalDocStatus,
  ApprovalRule,
  ApprovalTypeDefinition,
  ChannelPlugin,
  Department,
  DocumentLink,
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

// 未来: GET /api/v1/agent/suggestions
export async function listAgentSuggestions(): Promise<AgentSuggestion[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/suggestions')

    return extractItems(payload) as AgentSuggestion[]
  }

  await delay()
  assertPermission('agent_suggestion:read')

  return structuredClone(suggestions)
}

// 未来: GET /api/v1/agent/autonomy-policies
export async function listAutonomyPolicies(): Promise<AgentAutonomyPolicy[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/autonomy-policies')

    return extractItems(payload) as AgentAutonomyPolicy[]
  }

  await delay()
  assertPermission('agent_tool:read')

  return structuredClone(autonomyPolicies)
}

// 未来: PUT /api/v1/agent/autonomy-policies/{id}
export async function saveAutonomyPolicy(policy: AgentAutonomyPolicy, level: AgentAutonomyPolicy['level']): Promise<AgentAutonomyPolicy> {
  if (isRealModule('agent'))
    return httpRequest<AgentAutonomyPolicy>('PUT', `/api/v1/agent/autonomy-policies/${encodeURIComponent(policy.id)}`, { body: { level } })

  await delay()
  assertPermission('agent_tool:write')

  return updateAutonomyPolicy(policy, level)
}

// 未来: GET /api/v1/org/departments
export async function listDepartments(): Promise<Department[]> {
  if (isRealModule('hr')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/org/departments')

    return extractItems(payload) as Department[]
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

// 未来: PUT /api/v1/agent/mode
export async function saveAiMode(state: AiModeState): Promise<AiModeState> {
  if (isRealModule('agent'))
    return httpRequest<AiModeState>('PUT', '/api/v1/agent/mode', { body: state })

  await delay()
  assertPermission('agent_tool:write')

  return { ...state }
}
