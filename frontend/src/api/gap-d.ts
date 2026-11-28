import { httpRequest, isRealModule } from '@/api/http'
import { currentActor, database, delay } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { approveGapDLeave, approveGapDPayroll, calculateGapDPayroll, checkoutGapDAsset, configureGapDTool, editGapDContract, gapDAutonomyPolicies, gapDPayrollRules, gapDTools, getGapDPayrollRun, importGapDMcpTool, ingestGapDInbox, listGapDAudit, listGapDRecords, publishGapDPayslips, registerGapDImport, registerGapDMcpServer, returnGapDAsset, reviewGapDPayroll, saveGapDDeduction, saveGapDPayrollRule, saveGapDRecord, saveGapDTool, submitGapDLeave, testGapDTool, toggleGapDTool, transitionGapDEmployeeStatus, updateGapDAiMode, updateGapDAutonomy } from '@/mocks/services/gap-d'
import { useAiModeStore } from '@/stores/ai-mode'
import { useSessionStore } from '@/stores/session'
import type { AgentAutonomyLevel, AiMode } from '@/types/foundation'
import type { GapDAiState, GapDAuditEvent, GapDMcpServer, GapDPageId, GapDPayrollRun, GapDRecord, GapDTool } from '@/types/gap-d'

const AGENT_GAP_D_PAGES = new Set<GapDPageId>([
  'G04',
  'G18',
  'G19',
  'G20',
  'G21',
  'G22',
  'G23',
  'G24',
  'G25',
  'G26',
])

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const autonomyVersions = new Map<string, number>()
const toolVersions = new Map<string, number>()
const mcpServerVersions = new Map<string, number>()
const mcpServerCache = new Map<string, GapDMcpServer>()

function isRealAgentPage(pageId: GapDPageId): boolean {
  return isRealModule('agent') && AGENT_GAP_D_PAGES.has(pageId)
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

function normalizeAutonomyLevel(raw: unknown): AgentAutonomyLevel {
  if (raw === 'L0' || raw === 'L1' || raw === 'L2' || raw === 'L3')
    return raw

  return 'L1'
}

function normalizeAiMode(raw: unknown): AiMode {
  if (raw === 'normal' || raw === 'degraded' || raw === 'off')
    return raw

  return 'normal'
}

function normalizeToolKind(raw: unknown): GapDTool['kind'] {
  if (raw === 'erp' || raw === 'web' || raw === 'mcp' || raw === 'http')
    return raw

  return 'http'
}

function normalizeSideEffect(raw: unknown): GapDTool['sideEffect'] {
  if (raw === 'none' || raw === 'propose' || raw === 'execute_l3')
    return raw

  return 'none'
}

function normalizeMcpTransport(raw: unknown): GapDMcpServer['transport'] {
  return raw === 'stdio' ? 'stdio' : 'http'
}

function normalizeMcpStatus(raw: unknown, enabled: boolean): GapDMcpServer['status'] {
  if (raw === 'connected' || raw === 'error' || raw === 'disabled')
    return raw

  return enabled ? 'connected' : 'disabled'
}

function isMaskedSecret(value: string): boolean {
  return value.includes('***') || value.includes('****') || value.includes('•••')
}

function validateSecretInput(raw: unknown): string | undefined {
  if (typeof raw !== 'string')
    return undefined

  const trimmed = raw.trim()
  if (trimmed.length === 0)
    return undefined

  if (isMaskedSecret(trimmed)) {
    throw new FlowError('不能提交脱敏掩码作为新密钥，请留空保留原值或输入完整新密钥', {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

  return trimmed
}

function mapAutonomyPolicyItem(raw: unknown): (typeof gapDAutonomyPolicies)[number] {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    autonomyVersions.set(id, item.version)

  const level = normalizeAutonomyLevel(item.configuredLevel ?? item.level)
  const hardMaxLevel = normalizeAutonomyLevel(item.hardCapLevel ?? item.hardMaxLevel)
  const requiresHumanConfirm = Boolean(item.requiresHumanConfirm ?? (level !== 'L3'))
  const sideEffect: 'execute_l3' | 'propose' = level === 'L3' && !requiresHumanConfirm ? 'execute_l3' : 'propose'

  return {
    id,
    moduleCode: String(item.moduleCode ?? item.module ?? ''),
    action: String(item.action ?? item.actionPattern ?? ''),
    roleId: String(item.roleId ?? '*'),
    level,
    sideEffect,
    dailyLimit: typeof item.dailyLimit === 'number' ? item.dailyLimit : 0,
    usedToday: typeof item.usedToday === 'number' ? item.usedToday : 0,
    whitelist: typeof item.whitelist === 'boolean' ? item.whitelist : !requiresHumanConfirm,
    hardMaxLevel,
    reason: String(item.reason ?? item.description ?? ''),
  }
}

function mapToolItem(raw: unknown): GapDTool {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    toolVersions.set(id, item.version)

  const sideEffect = normalizeSideEffect(item.sideEffect)
  const configRef = typeof item.configRef === 'string' && item.configRef.length > 0 ? item.configRef : undefined
  const lastTestAt = typeof item.lastTestAt === 'string' && item.lastTestAt.length > 0 ? item.lastTestAt : undefined

  return {
    id,
    name: String(item.name ?? ''),
    kind: normalizeToolKind(item.kind),
    sideEffect,
    enabled: Boolean(item.enabled),
    readOnly: sideEffect === 'none',
    secretConfigured: Boolean(item.hasSecret ?? item.secretConfigured),
    frequencyLimit: typeof item.rateLimitPerMinute === 'number' ? item.rateLimitPerMinute : 60,
    autonomyLevel: normalizeAutonomyLevel(item.maxAutonomyLevel),
    roles: Array.isArray(item.allowedRoles) ? item.allowedRoles.map(String) : [],
    ...(configRef !== undefined ? { endpoint: configRef } : {}),
    ...(lastTestAt !== undefined ? { lastCallAt: lastTestAt } : {}),
  }
}

function mapMcpServerItem(raw: unknown): GapDMcpServer {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    mcpServerVersions.set(id, item.version)

  const enabled = Boolean(item.enabled)
  const importedTools = Array.isArray(item.importedTools) ? item.importedTools.map(String) : []

  const server: GapDMcpServer = {
    id,
    name: String(item.name ?? ''),
    transport: normalizeMcpTransport(item.transport),
    endpoint: String(item.endpointUrl ?? item.endpoint ?? ''),
    status: normalizeMcpStatus(item.status, enabled),
    discoveredTools: importedTools,
    imported: importedTools.length > 0,
  }

  if (id)
    mcpServerCache.set(id, server)

  return server
}

function mapInboxItemToRecord(raw: unknown): GapDRecord {
  const item = isRecord(raw) ? raw : {}
  const extracted = isRecord(item.extracted) ? item.extracted : {}
  const docKind = String(item.docKind ?? 'other')
  const vendor = typeof extracted.vendor === 'string' ? extracted.vendor : ''
  const suggestedAction = typeof extracted.suggestedAction === 'string' ? extracted.suggestedAction : ''
  const detailParts = [docKind, vendor, suggestedAction].filter(part => part.length > 0)
  const parsedAmount = extracted.amount !== undefined && extracted.amount !== null ? Number(extracted.amount) : undefined

  return {
    id: String(item.id ?? ''),
    title: String(item.fileName ?? item.id ?? ''),
    status: String(item.status ?? 'classified'),
    owner: item.userId ? String(item.userId) : undefined,
    ...(parsedAmount !== undefined && Number.isFinite(parsedAmount) ? { amount: parsedAmount } : {}),
    ...(typeof extracted.currency === 'string' ? { currency: extracted.currency } : {}),
    detail: detailParts.join(' · ') || '已收件',
    updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
  }
}

function mapAlertItemToRecord(raw: unknown): GapDRecord {
  const item = isRecord(raw) ? raw : {}
  const usedAmount = item.usedAmount !== undefined && item.usedAmount !== null ? Number(item.usedAmount) : undefined

  return {
    id: String(item.id ?? item.alertId ?? ''),
    title: String(item.kind ?? '主动提醒'),
    status: String(item.status ?? 'open'),
    owner: item.acknowledgedBy ? String(item.acknowledgedBy) : '系统',
    ...(usedAmount !== undefined && Number.isFinite(usedAmount) ? { amount: usedAmount } : {}),
    detail: `已用金额 ${String(item.usedAmount ?? '0')} · Token ${String(item.usedTokens ?? 0)}`,
    updatedAt: String(item.acknowledgedAt ?? item.ts ?? new Date().toISOString()),
  }
}

function mapToolToRecord(tool: GapDTool): GapDRecord {
  return {
    ...tool,
    id: tool.id,
    title: tool.name,
    status: tool.enabled ? '已启用' : '已停用',
    detail: `${tool.readOnly ? '只读' : '可写'} · 频率上限 ${tool.frequencyLimit}/日`,
    updatedAt: tool.lastCallAt ?? new Date().toISOString(),
  }
}

function mapAuditLogToGapDEvent(raw: unknown): GapDAuditEvent {
  const item = isRecord(raw) ? raw : {}
  const ai = isRecord(item.ai) ? item.ai : {}
  const actorType = String(item.actorType ?? 'human')
  const origin: GapDAuditEvent['origin'] = actorType === 'agent' ? 'ai' : (actorType === 'system' ? 'system' : 'human')
  const actorId = item.actorId ? String(item.actorId) : undefined
  const actor = item.agentId ? String(item.agentId) : (actorId ?? actorType)
  const diffText = item.diff !== undefined && item.diff !== null ? JSON.stringify(item.diff) : ''

  return {
    id: String(item.id ?? ''),
    action: String(item.action ?? ''),
    origin,
    ...(ai.agentRunId ? { agentSuggestionId: String(ai.agentRunId) } : {}),
    actor,
    ...(actorId !== undefined ? { actorId } : {}),
    at: String(item.at ?? ''),
    detail: String(item.reason ?? (diffText || item.action || '')),
  }
}

async function resolveToolExpectedVersion(id: string, explicitVersion?: unknown): Promise<number | undefined> {
  if (typeof explicitVersion === 'number' && Number.isFinite(explicitVersion))
    return explicitVersion

  const cached = toolVersions.get(id)
  if (cached !== undefined)
    return cached

  const payload = await httpRequest<unknown>('GET', `/api/v1/agent/tools/${encodeURIComponent(id)}`)
  const item = isRecord(payload) ? payload : {}
  if (typeof item.version === 'number' && Number.isFinite(item.version)) {
    toolVersions.set(id, item.version)

    return item.version
  }

  return undefined
}

async function resolveMcpExpectedVersion(serverId: string): Promise<number | undefined> {
  const cached = mcpServerVersions.get(serverId)
  if (cached !== undefined)
    return cached

  const payload = await httpRequest<unknown>('GET', '/api/v1/agent/mcp-servers', { query: { pageSize: 200 } })

  extractItems(payload).map(mapMcpServerItem)

  return mcpServerVersions.get(serverId)
}

function parseScopeList(detail: string | undefined): { storeIds: string[]; warehouseIds: string[] } {
  if (!detail || detail.trim().length === 0)
    return { storeIds: [], warehouseIds: [] }

  try {
    const parsed: unknown = JSON.parse(detail)
    if (isRecord(parsed)) {
      const storeIds = Array.isArray(parsed.storeIds) ? parsed.storeIds.map(String) : []
      const warehouseIds = Array.isArray(parsed.warehouseIds) ? parsed.warehouseIds.map(String) : []

      return { storeIds, warehouseIds }
    }
  }
  catch {
    // 非 JSON 说明时忽略并走空收窄列表
  }

  return { storeIds: [], warehouseIds: [] }
}

// 真实接口: 智能体页面 G04/G18-G26 走 /api/v1/agent/*；HR*/AM* 仍走原 mock
export async function fetchGapDRecords(pageId: GapDPageId): Promise<GapDRecord[]> {
  if (isRealAgentPage(pageId)) {
    if (pageId === 'G18') {
      const policies = await fetchGapDAutonomyPolicies()

      return policies.map(row => ({
        ...row,
        id: row.id,
        title: row.action,
        status: row.level,
        detail: row.reason,
        updatedAt: new Date().toISOString(),
      }))
    }

    if (pageId === 'G19') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/mode')
      const res = isRecord(payload) ? payload : {}
      const mode = normalizeAiMode(res.mode)
      const changedBy = typeof res.changedBy === 'string' ? res.changedBy : ''
      const reason = typeof res.reason === 'string' ? res.reason : ''

      useAiModeStore().setMode(mode, changedBy || 'system', reason)

      return [
        {
          id: 'ai-mode',
          title: 'AI 总开关',
          status: mode,
          owner: changedBy || '系统',
          detail: reason || '当前 AI 运行模式',
          updatedAt: typeof res.changedAt === 'string' ? res.changedAt : '',
        },
      ]
    }

    if (pageId === 'G20') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/inbox', { query: { pageSize: 100 } })

      return extractItems(payload).map(mapInboxItemToRecord)
    }

    if (pageId === 'G21') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/alerts', { query: { pageSize: 100 } })

      return extractItems(payload).map(mapAlertItemToRecord)
    }

    if (pageId === 'G22') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/trust')
      const res = isRecord(payload) ? payload : {}
      const adoptionRatePercent = String(res.adoptionRatePercent ?? '0.00%')
      const evalPassRatePercent = String(res.evalPassRatePercent ?? '0.00%')
      const undoRatePercent = String(res.undoRatePercent ?? '0.00%')
      const byKind = Array.isArray(res.byKind) ? res.byKind : []

      if (byKind.length > 0) {
        return byKind.map((entry, idx) => {
          const kindRow = isRecord(entry) ? entry : {}

          return {
            id: `trust-${String(kindRow.kind ?? idx)}`,
            title: String(kindRow.kind ?? '智能体建议'),
            status: `采纳率 ${String(kindRow.adoptionRatePercent ?? adoptionRatePercent)}`,
            detail: `总数 ${String(kindRow.total ?? 0)} · 已采纳 ${String(kindRow.adopted ?? 0)} · 撤销率 ${String(kindRow.undoRatePercent ?? undoRatePercent)}`,
            updatedAt: new Date().toISOString(),
            score: adoptionRatePercent,
          }
        })
      }

      return [
        {
          id: 'trust-summary',
          title: '智能体可信度汇总',
          status: `评测通过率 ${evalPassRatePercent}`,
          detail: `建议总数 ${String(res.totalSuggestions ?? 0)} · 采纳率 ${adoptionRatePercent} · 撤销率 ${undoRatePercent}`,
          updatedAt: new Date().toISOString(),
          score: adoptionRatePercent,
        },
      ]
    }

    if (pageId === 'G23') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/scope-narrowing')

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const agentId = String(item.agentId ?? '')
        const storeIds = Array.isArray(item.storeIds) ? item.storeIds.map(String) : []
        const warehouseIds = Array.isArray(item.warehouseIds) ? item.warehouseIds.map(String) : []

        return {
          id: agentId,
          title: agentId,
          status: storeIds.length > 0 || warehouseIds.length > 0 ? '已收窄' : '继承用户范围',
          owner: agentId,
          detail: `店铺 ${storeIds.length} 个 · 仓库 ${warehouseIds.length} 个`,
          updatedAt: new Date().toISOString(),
          storeIds,
          warehouseIds,
        }
      })
    }

    if (pageId === 'G26') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/agent/mcp-servers', { query: { pageSize: 100 } })

      return extractItems(payload).map(raw => {
        const server = mapMcpServerItem(raw)

        return {
          ...server,
          id: server.id,
          title: server.name,
          status: server.status,
          detail: `${server.transport} · ${server.discoveredTools.length} 个工具`,
          updatedAt: new Date().toISOString(),
        }
      })
    }

    const tools = await fetchGapDTools()

    return tools.map(mapToolToRecord)
  }

  await delay()

  return listGapDRecords(pageId, currentActor())
}

// 真实接口(#26): GET /api/v1/agent/autonomy-policies
export async function fetchGapDAutonomyPolicies(): Promise<typeof gapDAutonomyPolicies> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/autonomy-policies', { query: { pageSize: 100 } })

    return extractItems(payload).map(mapAutonomyPolicyItem)
  }

  await delay()

  return structuredClone(gapDAutonomyPolicies)
}

// 真实接口(#26): PATCH /api/v1/agent/autonomy-policies/{id}
export async function saveGapDAutonomy(id: string, level: AgentAutonomyLevel): Promise<(typeof gapDAutonomyPolicies)[number]> {
  if (isRealModule('agent')) {
    let expectedVersion = autonomyVersions.get(id)
    let latestList: typeof gapDAutonomyPolicies = []

    if (expectedVersion === undefined) {
      latestList = await fetchGapDAutonomyPolicies()
      expectedVersion = autonomyVersions.get(id)
    }

    const body: Record<string, unknown> = { configuredLevel: level }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'PATCH',
      `/api/v1/agent/autonomy-policies/${encodeURIComponent(id)}`,
      { body },
    )

    const res = isRecord(payload) ? payload : {}
    if (typeof res.version === 'number' && Number.isFinite(res.version))
      autonomyVersions.set(id, res.version)

    const matched = latestList.find(item => item.id === id)
    const configuredLevel = normalizeAutonomyLevel(res.configuredLevel ?? res.level ?? level)
    const hardCapLevel = normalizeAutonomyLevel(res.hardCapLevel ?? res.hardMaxLevel ?? matched?.hardMaxLevel)

    if (matched) {
      return {
        ...matched,
        level: configuredLevel,
        hardMaxLevel: hardCapLevel,
      }
    }

    return {
      id,
      moduleCode: '',
      action: '',
      roleId: '*',
      level: configuredLevel,
      sideEffect: configuredLevel === 'L3' ? 'execute_l3' : 'propose',
      dailyLimit: 0,
      usedToday: 0,
      whitelist: configuredLevel === 'L3',
      hardMaxLevel: hardCapLevel,
      reason: '',
    }
  }

  await delay()

  const result = updateGapDAutonomy(id, level, currentActor())

  database().persist()

  return result
}

// 真实接口(#23): PUT /api/v1/agent/mode
export async function setGapDAiMode(mode: GapDAiState['mode'], reason: string): Promise<GapDAiState> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('PUT', '/api/v1/agent/mode', {
      body: { mode, reason },
    })

    const res = isRecord(payload) ? payload : {}
    const resolvedMode = normalizeAiMode(res.mode ?? res.status ?? mode)
    const session = useSessionStore()

    const changedBy = typeof res.changedBy === 'string' && res.changedBy.length > 0
      ? res.changedBy
      : (session.userId || 'user')

    const resolvedReason = typeof res.reason === 'string' ? res.reason : reason

    const changedAt = typeof res.changedAt === 'string' && res.changedAt.length > 0
      ? res.changedAt
      : new Date().toISOString()

    useAiModeStore().setMode(resolvedMode, changedBy, resolvedReason)

    return {
      mode: resolvedMode,
      changedAt,
      changedBy,
      reason: resolvedReason,
    }
  }

  await delay()

  const result = updateGapDAiMode(mode, reason, currentActor())

  database().persist()

  return result
}

// 真实接口: GET /api/v1/agent/tools
export async function fetchGapDTools(): Promise<GapDTool[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/tools', { query: { pageSize: 200 } })

    return extractItems(payload).map(mapToolItem)
  }

  await delay()

  return structuredClone(gapDTools)
}

// 真实接口: POST /api/v1/agent/tools
export async function createGapDTool(input: Partial<GapDTool>): Promise<GapDTool> {
  if (isRealModule('agent')) {
    const rawInput = input as Record<string, unknown>
    const validatedSecret = validateSecretInput(rawInput.secret)
    const kind = input.kind ?? 'http'
    const executionMode = kind === 'mcp' ? 'http' : 'in_process'

    const body: Record<string, unknown> = {
      name: input.name?.trim() || '自定义 HTTP 工具',
      kind,
      sideEffect: input.sideEffect ?? 'none',
      enabled: input.enabled ?? false,
      allowedRoles: input.roles ?? ['admin'],
      rateLimitPerMinute: input.frequencyLimit ?? 60,
      maxAutonomyLevel: input.autonomyLevel ?? 'L1',
      executionMode,
    }

    if (input.endpoint !== undefined)
      body.configRef = input.endpoint
    if (validatedSecret !== undefined)
      body.secret = validatedSecret

    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/tools', { body })
    const res = isRecord(payload) ? payload : {}
    const toolPayload = isRecord(res.tool) ? res.tool : res

    return mapToolItem(toolPayload)
  }

  await delay()

  const result = saveGapDTool(input, currentActor())

  database().persist()

  return result
}

// 真实接口: PATCH /api/v1/agent/tools/{id}
export async function setGapDToolEnabled(id: string, enabled: boolean): Promise<GapDTool> {
  if (isRealModule('agent')) {
    const expectedVersion = await resolveToolExpectedVersion(id)
    const body: Record<string, unknown> = { enabled }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>('PATCH', `/api/v1/agent/tools/${encodeURIComponent(id)}`, { body })
    const res = isRecord(payload) ? payload : {}
    const toolPayload = isRecord(res.tool) ? res.tool : res

    return mapToolItem(toolPayload)
  }

  await delay()

  const result = toggleGapDTool(id, enabled, currentActor())

  database().persist()

  return result
}

// 真实接口: PATCH /api/v1/agent/tools/{id}（密钥只写不回显，绝不回写 *** 掩码）
export async function configureGapDToolSettings(id: string, input: Parameters<typeof configureGapDTool>[1]) {
  if (isRealModule('agent')) {
    const rawInput = input as Record<string, unknown>
    const validatedSecret = validateSecretInput(rawInput.secret)
    const expectedVersion = await resolveToolExpectedVersion(id, rawInput.expectedVersion)

    const body: Record<string, unknown> = {}
    if (input.frequencyLimit !== undefined)
      body.rateLimitPerMinute = input.frequencyLimit
    if (validatedSecret !== undefined)
      body.secret = validatedSecret
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>('PATCH', `/api/v1/agent/tools/${encodeURIComponent(id)}`, { body })
    const res = isRecord(payload) ? payload : {}
    const toolPayload = isRecord(res.tool) ? res.tool : res

    return mapToolItem(toolPayload)
  }

  await delay()

  const result = configureGapDTool(id, input, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/agent/tools/{id}/test
export async function testGapDToolCall(id: string) {
  if (isRealModule('agent')) {
    const expectedVersion = await resolveToolExpectedVersion(id)
    const body: Record<string, unknown> = {}
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>('POST', `/api/v1/agent/tools/${encodeURIComponent(id)}/test`, { body })
    const res = isRecord(payload) ? payload : {}
    if (typeof res.version === 'number' && Number.isFinite(res.version))
      toolVersions.set(id, res.version)

    return {
      ok: Boolean(res.ok),
      citation: String(res.lastTestAt ?? res.status ?? 'dry-run'),
      readOnly: true,
    }
  }

  await delay()

  const result = testGapDTool(id, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/agent/inbox
export async function uploadGapDInbox(fileName: string): Promise<GapDRecord> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/inbox', {
      body: {
        fileName: fileName.trim() || 'receipt.json',
        docKind: 'invoice',
      },
    })

    return mapInboxItemToRecord(payload)
  }

  await delay()

  const result = ingestGapDInbox(fileName, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/agent/mcp-servers/{id}/import
export async function importGapDMcp(serverId: string) {
  if (isRealModule('agent')) {
    const expectedVersion = await resolveMcpExpectedVersion(serverId)
    const body: Record<string, unknown> = {}
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/agent/mcp-servers/${encodeURIComponent(serverId)}/import`,
      { body },
    )

    const res = isRecord(payload) ? payload : {}
    if (typeof res.version === 'number' && Number.isFinite(res.version))
      mcpServerVersions.set(serverId, res.version)

    const cached = mcpServerCache.get(serverId)

    const importedTools = Array.isArray(res.importedTools)
      ? res.importedTools.map(item => (isRecord(item) ? String(item.name ?? '') : String(item))).filter(Boolean)
      : (cached?.discoveredTools ?? [])

    const server: GapDMcpServer = {
      id: String(res.id ?? serverId),
      name: String(res.name ?? cached?.name ?? serverId),
      transport: cached?.transport ?? 'http',
      endpoint: cached?.endpoint ?? '',
      status: cached?.status ?? 'disabled',
      discoveredTools: importedTools,
      imported: true,
    }

    mcpServerCache.set(serverId, server)

    return server
  }

  await delay()

  const result = importGapDMcpTool(serverId, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/agent/mcp-servers
export async function registerGapDMcp(input: Parameters<typeof registerGapDMcpServer>[0]) {
  if (isRealModule('agent')) {
    const rawInput = input as Record<string, unknown>
    const authHeader = validateSecretInput(rawInput.authHeader)
    const token = validateSecretInput(rawInput.token)

    const body: Record<string, unknown> = {
      name: input.name,
      transport: input.transport,
      endpointUrl: input.endpoint,
      enabled: false,
    }

    if (authHeader !== undefined)
      body.authHeader = authHeader
    if (token !== undefined)
      body.token = token

    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/mcp-servers', { body })
    const res = isRecord(payload) ? payload : {}
    const serverPayload = isRecord(res.mcpServer) ? res.mcpServer : res

    return mapMcpServerItem(serverPayload)
  }

  await delay()

  const result = registerGapDMcpServer(input, currentActor())

  database().persist()

  return result
}

// 未来: GET /api/v1/hr/payroll-rules
export async function fetchGapDPayrollRules() {
  await delay()

  return structuredClone(gapDPayrollRules)
}

// 未来: POST /api/v1/hr/payroll-runs/calculate
export async function calculateGapDPayrollRun(period: string): Promise<GapDPayrollRun> {
  await delay()

  const result = calculateGapDPayroll(period, currentActor())

  database().persist()

  return result
}

// 未来: GET /api/v1/hr/payroll-runs/{id}
export async function fetchGapDPayrollRun(id: string): Promise<GapDPayrollRun | null> {
  await delay()

  return getGapDPayrollRun(id, currentActor())
}

// 真实接口: GET /api/v1/audit/logs?module=agent
export async function fetchGapDAudit(): Promise<GapDAuditEvent[]> {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/logs', {
      query: { module: 'agent', pageSize: 100 },
    })

    return extractItems(payload).map(mapAuditLogToGapDEvent)
  }

  await delay()

  return structuredClone(listGapDAudit())
}

// 真实接口: G04/G18-G26 走对应智能体写入端点；HR*/AM* 仍走原 mock
export async function saveGapDOperation(pageId: GapDPageId, input: { title: string; detail?: string }) {
  if (isRealAgentPage(pageId)) {
    const title = input.title.trim()

    if (pageId === 'G21') {
      let alertId = title
      if (!UUID_PATTERN.test(alertId)) {
        const listPayload = await httpRequest<unknown>('GET', '/api/v1/agent/alerts', { query: { pageSize: 100 } })
        const alerts = extractItems(listPayload)

        const matched = alerts.find(raw => {
          const item = isRecord(raw) ? raw : {}

          return String(item.id ?? '') === title || String(item.kind ?? '') === title
        }) ?? alerts[0]

        if (isRecord(matched) && typeof matched.id === 'string')
          alertId = matched.id
      }

      const payload = await httpRequest<unknown>(
        'POST',
        `/api/v1/agent/alerts/${encodeURIComponent(alertId)}/ack`,
        { body: input.detail ? { comment: input.detail } : {} },
      )

      return mapAlertItemToRecord(payload)
    }

    if (pageId === 'G23') {
      const { storeIds, warehouseIds } = parseScopeList(input.detail)

      const payload = await httpRequest<unknown>('PUT', '/api/v1/agent/scope-narrowing', {
        body: {
          agentId: title,
          storeIds,
          warehouseIds,
        },
      })

      const res = isRecord(payload) ? payload : {}
      const resolvedAgentId = String(res.agentId ?? title)

      return {
        id: resolvedAgentId,
        title: resolvedAgentId,
        status: storeIds.length > 0 || warehouseIds.length > 0 ? '已收窄' : '继承用户范围',
        owner: resolvedAgentId,
        detail: `店铺 ${storeIds.length} 个 · 仓库 ${warehouseIds.length} 个`,
        updatedAt: new Date().toISOString(),
      }
    }

    if (pageId === 'G22') {
      const payload = await httpRequest<unknown>('POST', '/api/v1/agent/evals', { body: {} })
      const res = isRecord(payload) ? payload : {}

      return {
        id: String(res.id ?? `eval-${Date.now()}`),
        title: title || String(res.model ?? '离线评测'),
        status: String(res.status ?? 'finished'),
        detail: `通过 ${String(res.passed ?? 0)} / ${String(res.total ?? 0)}`,
        updatedAt: String(res.ts ?? new Date().toISOString()),
      }
    }

    if (pageId === 'G04' || pageId === 'G24' || pageId === 'G25') {
      if (pageId !== 'G25' && title.length > 0) {
        const existingTools = await fetchGapDTools()
        const matchedTool = existingTools.find(item => item.id === title || item.name === title)
        if (matchedTool) {
          const tested = await testGapDToolCall(matchedTool.id)

          return {
            id: matchedTool.id,
            title: matchedTool.name,
            status: tested.ok ? '已启用' : '已停用',
            detail: `测试调用：${tested.citation}`,
            updatedAt: new Date().toISOString(),
          }
        }
      }

      const created = await createGapDTool({
        name: title,
        kind: 'http',
        endpoint: input.detail?.trim() || undefined,
      })

      return mapToolToRecord(created)
    }

    if (pageId === 'G20')
      return uploadGapDInbox(title)

    if (pageId === 'G26') {
      const server = await registerGapDMcp({
        name: title,
        transport: 'http',
        endpoint: input.detail?.trim() || '',
        discoveredTools: [],
      })

      return {
        id: server.id,
        title: server.name,
        status: server.status,
        detail: `${server.transport} · ${server.endpoint}`,
        updatedAt: new Date().toISOString(),
      }
    }

    throw new FlowError(`页面 ${pageId} 请使用专用配置接口`, {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

  await delay()

  const result = saveGapDRecord(pageId, input, currentActor())

  database().persist()

  return result
}

export async function transitionEmployeeStatus(employeeId: string, status: Parameters<typeof transitionGapDEmployeeStatus>[1]) {
  await delay()

  const result = transitionGapDEmployeeStatus(employeeId, status, currentActor())

  database().persist()

  return result
}

export async function editContract(contractId: string, input: Parameters<typeof editGapDContract>[1]) {
  await delay()

  const result = editGapDContract(contractId, input, currentActor())

  database().persist()

  return result
}

export async function checkoutAsset(assetId: string, employeeId: string) {
  await delay()

  const result = checkoutGapDAsset(assetId, employeeId, currentActor())

  database().persist()

  return result
}

export async function returnAsset(assetId: string) {
  await delay()

  const result = returnGapDAsset(assetId, currentActor())

  database().persist()

  return result
}

export async function submitLeave(input: Parameters<typeof submitGapDLeave>[0]) {
  await delay()

  const result = submitGapDLeave(input, currentActor())

  database().persist()

  return result
}

export async function approveLeave(id: string) {
  await delay()

  const result = approveGapDLeave(id, currentActor())

  database().persist()

  return result
}

export async function registerMockImport(kind: Parameters<typeof registerGapDImport>[0], fileName: string, rowCount: number) {
  await delay()

  const result = registerGapDImport(kind, fileName, rowCount, currentActor())

  database().persist()

  return result
}

export async function savePayrollRule(input: Parameters<typeof saveGapDPayrollRule>[0]) {
  await delay()

  const result = saveGapDPayrollRule(input, currentActor())

  database().persist()

  return result
}

export async function saveDeduction(input: Parameters<typeof saveGapDDeduction>[0]) {
  await delay()

  const result = saveGapDDeduction(input, currentActor())

  database().persist()

  return result
}

export async function reviewPayroll(runId: string, reason: string) {
  await delay()

  const result = reviewGapDPayroll(runId, reason, currentActor())

  database().persist()

  return result
}

export async function approvePayroll(runId: string) {
  await delay()

  const result = approveGapDPayroll(runId, currentActor())

  database().persist()

  return result
}

export async function publishPayslips(runId: string) {
  await delay()

  const result = publishGapDPayslips(runId, currentActor())

  database().persist()

  return result
}
