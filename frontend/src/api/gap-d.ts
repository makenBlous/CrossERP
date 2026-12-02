import { type LookupBundle, isUuidLike, resolveLabelOrFallback, resolveLookupBundle } from '@/api/_lookup-resolver'
import { decidePendingEntityApproval } from '@/api/_p3-approval'
import { httpRequest, isRealModule } from '@/api/http'
import { formatDeptLabel } from '@/utils/friendly-labels'
import { currentActor, database, delay } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { approveGapDLeave, approveGapDPayroll, calculateGapDPayroll, checkoutGapDAsset, configureGapDTool, editGapDContract, gapDAutonomyPolicies, gapDPayrollRules, gapDTools, getGapDPayrollRun, importGapDMcpTool, ingestGapDInbox, listGapDAudit, listGapDRecords, publishGapDPayslips, registerGapDImport, registerGapDMcpServer, returnGapDAsset, reviewGapDPayroll, saveGapDDeduction, saveGapDPayrollRule, saveGapDRecord, saveGapDTool, submitGapDLeave, testGapDTool, toggleGapDTool, transitionGapDEmployeeStatus, updateGapDAiMode, updateGapDAutonomy } from '@/mocks/services/gap-d'
import { useAiModeStore } from '@/stores/ai-mode'
import { useSessionStore } from '@/stores/session'
import type { CurrencyCode } from '@/types/domain'
import type { AgentAutonomyLevel, AiMode } from '@/types/foundation'
import type { GapDAiState, GapDAsset, GapDAuditEvent, GapDContract, GapDDeduction, GapDEmployee, GapDImportRecord, GapDLeaveRequest, GapDMcpServer, GapDPageId, GapDPayrollRule, GapDPayrollRun, GapDPayslip, GapDRecord, GapDTool } from '@/types/gap-d'
import { type Minor, minorFromDecimal, toDisplay } from '@/utils/money'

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

const HR_GAP_D_PAGES = new Set<GapDPageId>([
  'HR01',
  'HR02',
  'HR03',
  'HR04',
  'HR05',
  'HR06',
  'HR07',
  'HR08',
  'HR09',
  'HR10',
  'HR11',
  'HR12',
])

const OFFICE_GAP_D_PAGES = new Set<GapDPageId>([
  'AM01',
  'AM02',
  'AM03',
  'AM04',
  'AM05',
])

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

const autonomyVersions = new Map<string, number>()
const toolVersions = new Map<string, number>()
const mcpServerVersions = new Map<string, number>()
const mcpServerCache = new Map<string, GapDMcpServer>()
const payrollRuleVersions = new Map<string, number>()
const payrollRunVersions = new Map<string, number>()
const employeeVersions = new Map<string, number>()
const employeeNames = new Map<string, string>()
const leaveApprovalIds = new Map<string, string>()
const contractVersions = new Map<string, number>()
const assetVersions = new Map<string, number>()

function isRealAgentPage(pageId: GapDPageId): boolean {
  return isRealModule('agent') && AGENT_GAP_D_PAGES.has(pageId)
}

function isRealHrPage(pageId: GapDPageId): boolean {
  return isRealModule('hr') && HR_GAP_D_PAGES.has(pageId)
}

function isRealOfficePage(pageId: GapDPageId): boolean {
  return isRealModule('office') && OFFICE_GAP_D_PAGES.has(pageId)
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

function normalizeCurrencyCode(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function isMaskedFieldValue(raw: unknown): boolean {
  return typeof raw === 'string' && (raw.includes('*') || raw.includes('•'))
}

function extractMinor(raw: unknown): Minor {
  if (isRecord(raw) && raw.amountMinor !== undefined && raw.amountMinor !== null) {
    const val = raw.amountMinor
    if (typeof val === 'number' && Number.isFinite(val))
      return Math.trunc(val)

    if (typeof val === 'string') {
      const trimmed = val.trim()
      if (/^-?\d+$/.test(trimmed))
        return Math.trunc(Number(trimmed))

      try {
        return minorFromDecimal(trimmed)
      }
      catch {
        return 0
      }
    }

    return 0
  }

  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (trimmed.length === 0 || isMaskedFieldValue(trimmed))
      return 0

    try {
      return minorFromDecimal(trimmed)
    }
    catch {
      return 0
    }
  }

  return 0
}

function extractEmployeeSalaryMinor(item: Record<string, unknown>): Minor | undefined {
  const baseSalary = item.baseSalary
  if (isRecord(baseSalary) && baseSalary.amountMinor !== undefined && baseSalary.amountMinor !== null && !isMaskedFieldValue(baseSalary.amountMinor))
    return extractMinor(baseSalary)

  const baseSalaryAmount = item.baseSalaryAmount
  if (typeof baseSalaryAmount === 'number' && Number.isFinite(baseSalaryAmount))
    return minorFromDecimal(String(baseSalaryAmount))

  if (typeof baseSalaryAmount === 'string') {
    const trimmed = baseSalaryAmount.trim()
    if (trimmed.length > 0 && !isMaskedFieldValue(trimmed)) {
      try {
        return minorFromDecimal(trimmed)
      }
      catch {
        return undefined
      }
    }
  }

  return undefined
}

function mapEmployeeStatusToLabel(raw: unknown): GapDEmployee['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'onboarding' || val === '试用')
    return '试用'
  if (val === 'resigned' || val === 'offboarded' || val === '离职')
    return '离职'

  return '在职'
}

function mapEmployeeStatusToBackend(status: GapDEmployee['status']): 'onboarding' | 'active' | 'offboarded' {
  if (status === '离职')
    return 'offboarded'
  if (status === '试用')
    return 'onboarding'

  return 'active'
}

function mapLeaveStatusLabel(raw: unknown): GapDLeaveRequest['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'approved' || val === '已批准')
    return '已批准'
  if (val === 'rejected' || val === 'cancelled' || val === '已驳回')
    return '已驳回'
  if (val === '待人事审批')
    return '待人事审批'

  return '待主管审批'
}

function mapContractStatusLabel(raw: unknown): GapDContract['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'active' || val === '生效')
    return '生效'
  if (val === 'expired' || val === 'terminated' || val === '已终止')
    return '已终止'

  return '草稿'
}

function mapContractStatusToBackend(raw: GapDContract['status'] | undefined): 'draft' | 'active' | 'expired' | undefined {
  if (!raw)
    return undefined
  if (raw === '生效')
    return 'active'
  if (raw === '已终止')
    return 'expired'

  return 'draft'
}

function mapAssetStatusLabel(raw: unknown): GapDAsset['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'assigned' || val === '已领用')
    return '已领用'
  if (val === 'disposed' || val === '已归还')
    return '已归还'

  return '可领用'
}

function mapPayrollRunStatusLabel(raw: unknown): GapDPayrollRun['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'approved' || val === 'published' || val === '已出凭证')
    return '已出凭证'
  if (val === 'reviewed' || val === 'pending' || val === '待审批')
    return '待审批'
  if (val === 'calculated' || val === '待复核')
    return '待复核'

  return '待计算'
}

function mapPayslipStatusLabel(raw: unknown): GapDPayslip['status'] {
  const val = String(raw ?? '').toLowerCase()
  if (val === 'published' || val === '已发布')
    return '已发布'
  if (val === 'approved' || val === '已出凭证')
    return '已出凭证'
  if (val === 'reviewed' || val === 'pending' || val === '待审批')
    return '待审批'

  return '待复核'
}

function recordEmployeeMetadata(item: Record<string, unknown>): void {
  const id = String(item.id ?? '')
  const name = String(item.name ?? '')
  if (id && name)
    employeeNames.set(id, name)
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    employeeVersions.set(id, item.version)
}

function mapEmployeeItemToEntity(raw: unknown): GapDEmployee {
  const item = isRecord(raw) ? raw : {}

  recordEmployeeMetadata(item)

  const salaryAmountMinor = extractEmployeeSalaryMinor(item)

  const idNumber = typeof item.idNumber === 'string' && item.idNumber.length > 0 && !isMaskedFieldValue(item.idNumber)
    ? item.idNumber
    : undefined

  return {
    id: String(item.id ?? ''),
    userId: typeof item.userId === 'string' ? item.userId : '',
    name: String(item.name ?? ''),
    department: String(item.departmentCode ?? item.department ?? ''),
    title: String(item.position ?? ''),
    email: String(item.email ?? ''),
    status: mapEmployeeStatusToLabel(item.employmentStatus ?? item.status),
    managerUserId: typeof item.managerUserId === 'string' ? item.managerUserId : '',
    leaveBalanceDays: typeof item.leaveBalanceDays === 'number' ? item.leaveBalanceDays : 0,
    ...(salaryAmountMinor !== undefined ? { salaryAmountMinor } : {}),
    ...(idNumber !== undefined ? { idNumber } : {}),
  }
}

function mapEmployeeItemToRecord(raw: unknown, lookups?: LookupBundle): GapDRecord {
  const item = isRecord(raw) ? raw : {}
  const emp = mapEmployeeItemToEntity(item)

  const deptName = lookups
    ? formatDeptLabel(resolveLabelOrFallback(lookups.departments, emp.department, undefined, emp.department || '公司部门'))
    : formatDeptLabel(emp.department)

  const detailParts = [item.employeeNo, item.position, deptName].map(v => (typeof v === 'string' ? v.trim() : '')).filter(Boolean)
  const ownerRaw = emp.managerUserId || emp.userId

  const ownerName = ownerRaw && lookups
    ? resolveLabelOrFallback(lookups.users, ownerRaw, undefined, '直属主管')
    : (ownerRaw && !isUuidLike(ownerRaw) ? ownerRaw : '直属主管')

  return {
    ...emp,
    id: emp.id,
    title: emp.name,
    department: deptName,
    status: emp.status,
    owner: ownerName,
    detail: detailParts.join(' · ') || '员工档案',
    updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
  }
}

function mapPayrollRuleItem(raw: unknown): GapDPayrollRule {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    payrollRuleVersions.set(id, item.version)

  return {
    id,
    city: String(item.city ?? ''),
    effectiveFrom: String(item.effectiveFrom ?? ''),
    pensionRate: Number(item.pensionRate ?? 0),
    medicalRate: Number(item.medicalRate ?? 0),
    unemploymentRate: Number(item.unemploymentRate ?? 0),
    housingFundRate: Number(item.housingFundRate ?? 0),
    baseMinAmountMinor: extractMinor(item.baseMinAmount),
    baseMaxAmountMinor: extractMinor(item.baseMaxAmount),
    verified: Boolean(item.verified),
  }
}

function mapPayslipItem(raw: unknown): GapDPayslip {
  const item = isRecord(raw) ? raw : {}
  const employeeId = String(item.employeeId ?? '')
  const employeeUserId = typeof item.employeeUserId === 'string' ? item.employeeUserId : ''
  const cachedName = employeeNames.get(employeeId)

  const rawEmpName = typeof item.employeeName === 'string' && item.employeeName.length > 0
    ? item.employeeName
    : (cachedName || employeeUserId || employeeId)

  const employeeName = isUuidLike(rawEmpName) ? '在职员工' : rawEmpName

  return {
    id: String(item.id ?? ''),
    employeeId,
    employeeUserId,
    employeeName,
    period: String(item.period ?? ''),
    grossAmountMinor: extractMinor(item.grossAmount),
    socialPersonalAmountMinor: extractMinor(item.socialPersonalAmount),
    housingFundPersonalAmountMinor: extractMinor(item.housingFundPersonalAmount),
    taxableCumulativeAmountMinor: extractMinor(item.taxableCumulativeAmount),
    taxAmountMinor: extractMinor(item.taxAmount),
    netAmountMinor: extractMinor(item.netAmount),
    ruleVersion: String(item.ruleVersion ?? ''),
    status: mapPayslipStatusLabel(item.status),
  }
}

function mapPayrollRunItem(raw: unknown): GapDPayrollRun {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  const backendStatus = String(item.status ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    payrollRunVersions.set(id, item.version)

  const payslipsRaw = Array.isArray(item.payslips) ? item.payslips : []
  const payslips = payslipsRaw.map(mapPayslipItem)
  const publishedAt = typeof item.publishedAt === 'string' && item.publishedAt.length > 0 ? item.publishedAt : undefined
  const reviewedBy = typeof item.reviewedBy === 'string' && item.reviewedBy.length > 0 ? item.reviewedBy : undefined

  const rawApprovedBy = typeof item.approvedBy === 'string' ? item.approvedBy.trim() : ''

  const approvedBy = backendStatus === 'approved' || backendStatus === 'published'
    ? (rawApprovedBy && !isUuidLike(rawApprovedBy) ? rawApprovedBy : '财务审批人')
    : undefined

  return {
    id,
    period: String(item.period ?? ''),
    status: mapPayrollRunStatusLabel(backendStatus),
    employeeCount: typeof item.employeeCount === 'number' ? item.employeeCount : payslips.length,
    payslips,
    createdAt: String(item.createdAt ?? new Date().toISOString()),
    ...(reviewedBy !== undefined ? { reviewedBy } : {}),
    ...(approvedBy !== undefined ? { approvedBy } : {}),
    ...(publishedAt !== undefined ? { publishedAt } : {}),
  }
}

function mapLeaveItem(raw: unknown): GapDLeaveRequest {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.approvalId === 'string' && item.approvalId.length > 0)
    leaveApprovalIds.set(id, item.approvalId)

  return {
    id,
    employeeId: String(item.employeeId ?? ''),
    startDate: String(item.startDate ?? ''),
    endDate: String(item.endDate ?? ''),
    days: typeof item.leaveDays === 'number' ? item.leaveDays : Number(item.days ?? 1),
    reason: String(item.reason ?? ''),
    status: mapLeaveStatusLabel(item.status),
    submittedAt: String(item.createdAt ?? item.submittedAt ?? new Date().toISOString()),
    updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
  }
}

function mapDeductionItem(raw: unknown): GapDDeduction {
  const item = isRecord(raw) ? raw : {}
  const employeeId = String(item.employeeId ?? '')
  const cachedName = employeeNames.get(employeeId)

  const rawEmpName = typeof item.employeeName === 'string' && item.employeeName.length > 0
    ? item.employeeName
    : (cachedName || String(item.employeeUserId ?? employeeId))

  const employeeName = isUuidLike(rawEmpName) ? '在职员工' : rawEmpName

  return {
    id: String(item.id ?? ''),
    employeeId,
    employeeName,
    category: String(item.category ?? ''),
    monthlyAmountMinor: extractMinor(item.monthlyAmount),
    effectiveFrom: String(item.effectiveFrom ?? ''),
    ...(typeof item.effectiveTo === 'string' && item.effectiveTo.length > 0 ? { effectiveTo: item.effectiveTo } : {}),
    status: item.status === 'active' ? 'active' : 'pending',
  }
}

function mapContractItem(raw: unknown): GapDContract {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    contractVersions.set(id, item.version)

  return {
    id,
    title: String(item.title ?? ''),
    counterparty: String(item.counterparty ?? ''),
    effectiveFrom: String(item.effectiveFrom ?? ''),
    effectiveTo: String(item.expiresAt ?? item.effectiveTo ?? ''),
    status: mapContractStatusLabel(item.status),
    ...(typeof item.ownerEmployeeId === 'string' && item.ownerEmployeeId.length > 0
      ? { ownerEmployeeId: item.ownerEmployeeId }
      : {}),
    updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
  }
}

function mapAssetItem(raw: unknown): GapDAsset {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  if (id && typeof item.version === 'number' && Number.isFinite(item.version))
    assetVersions.set(id, item.version)

  return {
    id,
    name: String(item.name ?? ''),
    status: mapAssetStatusLabel(item.status),
    ...(typeof item.holderEmployeeId === 'string' && item.holderEmployeeId.length > 0
      ? { holderEmployeeId: item.holderEmployeeId }
      : {}),
    purchaseAmountMinor: extractMinor(item.purchaseAmount),
    monthlyDepreciationAmountMinor: extractMinor(item.monthlyDepreciationAmount),
    updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
  }
}

async function fetchEmployeeRecordsRaw(): Promise<Record<string, unknown>[]> {
  const payload = await httpRequest<unknown>('GET', '/api/v1/hr/employees', { query: { pageSize: 200 } })
  const items = extractItems(payload).filter(isRecord)
  for (const item of items)
    recordEmployeeMetadata(item)

  return items
}

async function ensureEmployeeNamesLoaded(): Promise<void> {
  if (employeeNames.size > 0)
    return

  try {
    await fetchEmployeeRecordsRaw()
  }
  catch {
    // 仅有薪资读权限而无员工档案读权限时忽略名称预加载失败
  }
}

async function resolveRealEmployeeUuid(preferred?: string, preferNonResigned = false): Promise<string> {
  if (preferred && UUID_PATTERN.test(preferred))
    return preferred

  const session = useSessionStore()
  const employees = await fetchEmployeeRecordsRaw()
  const activeStatuses = new Set(['active', 'onboarding', 'transferring'])

  const candidates = preferNonResigned
    ? employees.filter(item => activeStatuses.has(String(item.employmentStatus ?? item.status ?? '')))
    : employees

  const pool = candidates.length > 0 ? candidates : employees

  if (preferred) {
    const byHint = pool.find(item =>
      String(item.id ?? '') === preferred
      || String(item.userId ?? '') === preferred
      || String(item.employeeNo ?? '') === preferred
      || String(item.name ?? '') === preferred,
    )

    if (byHint && typeof byHint.id === 'string')
      return byHint.id
  }

  if (session.userId) {
    const bySession = pool.find(item => String(item.userId ?? '') === session.userId)
    if (bySession && typeof bySession.id === 'string')
      return bySession.id
  }

  const firstActive = pool.find(item =>
    activeStatuses.has(String(item.employmentStatus ?? item.status ?? '')) && typeof item.id === 'string',
  ) ?? pool[0]

  if (firstActive && typeof firstActive.id === 'string' && firstActive.id.length > 0)
    return firstActive.id

  throw new FlowError('未找到可关联的员工档案', { code: 'NOT_FOUND', status: 404 })
}

async function resolvePayrollRunRealId(idOrSlug: string): Promise<string | null> {
  if (UUID_PATTERN.test(idOrSlug))
    return idOrSlug

  const periodMatch = /(\d{4}-\d{2})/.exec(idOrSlug)
  const period = periodMatch?.[1]
  if (!period)
    return null

  const listPayload = await httpRequest<unknown>('GET', '/api/v1/hr/payroll-runs', {
    query: { period, q: period, pageSize: 50 },
  })

  const items = extractItems(listPayload).filter(isRecord)
  const matched = items.find(item => String(item.period ?? '') === period)
  if (matched && typeof matched.id === 'string' && matched.id.length > 0)
    return matched.id

  return null
}

function buildDeterministicAttendanceCsv(
  employees: Record<string, unknown>[],
  fileName: string,
  rowCount: number,
): string {
  const safeCount = Math.max(1, Math.trunc(rowCount))
  const lines = ['employeeId,employeeNo,workDate,status,lateMinutes,overtimeMinutes']

  // 按文件名与行数生成确定性日期偏移，确保重复提交同文件会触发服务端哈希去重
  let nameSeed = 0
  for (let i = 0; i < fileName.length; i += 1)
    nameSeed = (nameSeed * 31 + fileName.charCodeAt(i)) % 360

  const baseDate = new Date(Date.UTC(2026, 0, 1 + nameSeed))

  for (let idx = 0; idx < safeCount; idx += 1) {
    const emp = employees[idx % employees.length]
    const dayOffset = Math.floor(idx / employees.length)
    const dt = new Date(baseDate.getTime() + dayOffset * 86400000)
    const workDate = dt.toISOString().slice(0, 10)
    const employeeId = typeof emp.id === 'string' ? emp.id : ''
    const employeeNo = typeof emp.employeeNo === 'string' ? emp.employeeNo : ''

    lines.push(`${employeeId},${employeeNo},${workDate},present,0,0`)
  }

  return `${lines.join('\n')}\n`
}

function isoDateDaysFromNow(daysOffset: number): string {
  const dt = new Date(Date.now() + daysOffset * 86400000)

  return dt.toISOString().slice(0, 10)
}

// 真实接口: 智能体页面 G04/G18-G26 走 /api/v1/agent/*；HR01-HR12 走 /api/v1/hr/*；AM01-AM05 走 /api/v1/office/*
export async function fetchGapDRecords(pageId: GapDPageId): Promise<GapDRecord[]> {
  if (isRealHrPage(pageId)) {
    const lookups = await resolveLookupBundle(['employees', 'users', 'departments'])

    if (pageId === 'HR01') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/hr/departments', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}

        const headName = typeof item.headUserId === 'string' && item.headUserId.length > 0
          ? resolveLabelOrFallback(lookups.users, item.headUserId, item.headName, '部门负责人')
          : '未指定'

        const parentName = item.parentId
          ? resolveLabelOrFallback(lookups.departments, item.parentId, undefined, '上级部门')
          : ''

        return {
          id: String(item.id ?? ''),
          title: String(item.name ?? item.code ?? ''),
          status: item.status === 'inactive' ? '已停用' : (item.parentId ? '子部门' : '根部门'),
          owner: headName,
          detail: item.parentId
            ? `编码 ${String(item.code ?? '')} · 上级：${parentName}`
            : `编码 ${String(item.code ?? '')} · 组织根节点`,
          updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
          code: item.code,
          parentId: item.parentId,
        }
      })
    }

    if (pageId === 'HR02' || pageId === 'HR03' || pageId === 'HR04') {
      const items = await fetchEmployeeRecordsRaw()

      return items.map(item => mapEmployeeItemToRecord(item, lookups))
    }

    if (pageId === 'HR05') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/hr/attendance', { query: { pageSize: 200 } })

      const attStatusZh: Record<string, string> = {
        present: '正常出勤',
        late: '迟到',
        absent: '缺勤',
        leave: '请假',
        overtime: '加班',
      }

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const rawEmp = item.employeeId ?? item.userId
        const ownerName = resolveLabelOrFallback(lookups.employees, rawEmp, resolveLabelOrFallback(lookups.users, rawEmp, item.employeeName, ''), '在职员工')
        const rawAttStatus = String(item.status ?? 'present').trim().toLowerCase()

        return {
          id: String(item.id ?? ''),
          title: `${String(item.workDate ?? '')} 考勤记录`.trim(),
          status: attStatusZh[rawAttStatus] ?? String(item.status ?? '正常出勤'),
          owner: ownerName,
          department: typeof item.departmentCode === 'string' ? formatDeptLabel(item.departmentCode) : undefined,
          detail: `迟到 ${String(item.lateMinutes ?? 0)} 分钟 · 加班 ${String(item.overtimeMinutes ?? 0)} 分钟`,
          updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
        }
      })
    }

    if (pageId === 'HR06') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/hr/leave-requests', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const leave = mapLeaveItem(raw)

        return {
          id: leave.id,
          title: `${leave.startDate} 至 ${leave.endDate} 请假`,
          status: leave.status,
          owner: resolveLabelOrFallback(lookups.employees, leave.employeeId, undefined, '请假员工'),
          detail: `${leave.days} 天：${leave.reason}`,
          updatedAt: leave.updatedAt,
        }
      })
    }

    if (pageId === 'HR07' || pageId === 'HR08' || pageId === 'HR09') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/hr/payroll-runs', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const run = mapPayrollRunItem(item)
        const currency = normalizeCurrencyCode(item.currency)
        const netDisplay = toDisplay(extractMinor(item.netAmount), currency)

        return {
          id: run.id,
          title: run.period,
          status: run.status,
          owner: `${run.employeeCount} 人`,
          amount: netDisplay,
          currency,
          detail: `实发合计 ¥${netDisplay.toFixed(2)} · 规则 v${String(item.ruleVersion ?? 1)}`,
          updatedAt: String(item.updatedAt ?? run.createdAt),
        }
      })
    }

    if (pageId === 'HR10') {
      const rules = await fetchGapDPayrollRules()

      return rules.map(rule => ({
        id: rule.id,
        title: `${rule.city}（${rule.effectiveFrom}）`,
        status: rule.verified ? '已核实' : '待核实',
        detail: `养老 ${(rule.pensionRate * 100).toFixed(2)}% · 公积金 ${(rule.housingFundRate * 100).toFixed(2)}%`,
        updatedAt: new Date().toISOString(),
      }))
    }

    if (pageId === 'HR11') {
      await ensureEmployeeNamesLoaded()

      const payload = await httpRequest<unknown>('GET', '/api/v1/hr/tax-deductions', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const deduction = mapDeductionItem(item)
        const currency = normalizeCurrencyCode(item.currency)
        const monthlyDisplay = toDisplay(deduction.monthlyAmountMinor, currency)

        return {
          id: deduction.id,
          title: deduction.category,
          status: deduction.status === 'active' ? '生效中' : '待生效',
          owner: deduction.employeeName,
          amount: monthlyDisplay,
          currency,
          detail: `月扣除 ¥${monthlyDisplay.toFixed(2)} · ${deduction.effectiveFrom} 起`,
          updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
        }
      })
    }

    await ensureEmployeeNamesLoaded()

    const payload = await httpRequest<unknown>('GET', '/api/v1/hr/payslips/mine', { query: { pageSize: 200 } })

    return extractItems(payload).map(raw => {
      const item = isRecord(raw) ? raw : {}
      const slip = mapPayslipItem(item)
      const currency = normalizeCurrencyCode(item.currency)
      const netDisplay = toDisplay(slip.netAmountMinor, currency)

      return {
        id: slip.id,
        title: `${slip.period} 工资条`,
        status: slip.status,
        owner: slip.employeeName,
        amount: netDisplay,
        currency,
        detail: `实发 ¥${netDisplay.toFixed(2)}，规则 v${slip.ruleVersion}`,
        updatedAt: String(item.publishedAt ?? item.updatedAt ?? new Date().toISOString()),
      }
    })
  }

  if (isRealOfficePage(pageId)) {
    const lookups = await resolveLookupBundle(['employees', 'users'])

    if (pageId === 'AM01') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/office/contracts', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const contract = mapContractItem(item)
        const currency = normalizeCurrencyCode(item.currency)
        const amountDisplay = item.contractAmount ? toDisplay(extractMinor(item.contractAmount), currency) : undefined

        return {
          id: contract.id,
          title: contract.title,
          status: contract.status,
          owner: contract.counterparty,
          ...(amountDisplay !== undefined ? { amount: amountDisplay, currency } : {}),
          detail: `${contract.effectiveFrom || '—'} 至 ${contract.effectiveTo}`,
          updatedAt: contract.updatedAt,
        }
      })
    }

    if (pageId === 'AM02' || pageId === 'AM03') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/office/assets', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const asset = mapAssetItem(item)
        const currency = normalizeCurrencyCode(item.currency)

        return {
          id: asset.id,
          title: asset.name,
          status: asset.status,
          owner: asset.holderEmployeeId
            ? resolveLabelOrFallback(lookups.employees, asset.holderEmployeeId, undefined, '在职员工')
            : '待领用 / 公共资产',
          amount: toDisplay(asset.purchaseAmountMinor, currency),
          currency,
          detail: `月折旧 ${toDisplay(asset.monthlyDepreciationAmountMinor, currency)}`,
          updatedAt: asset.updatedAt,
        }
      })
    }

    if (pageId === 'AM04') {
      const payload = await httpRequest<unknown>('GET', '/api/v1/office/announcements', { query: { pageSize: 200 } })

      return extractItems(payload).map(raw => {
        const item = isRecord(raw) ? raw : {}
        const id = String(item.id ?? '')

        const createdPublisher = typeof item.createdBy === 'string' && item.createdBy.length > 0
          ? resolveLabelOrFallback(lookups.users, item.createdBy, undefined, '行政专员')
          : '行政部'

        const publisher = typeof item.publishedBy === 'string' && item.publishedBy.length > 0
          ? resolveLabelOrFallback(lookups.users, item.publishedBy, undefined, '行政专员')
          : createdPublisher

        return {
          id,
          title: String(item.title ?? ''),
          status: item.status === 'published' ? '已发布' : '草稿',
          owner: publisher,
          detail: String(item.content ?? item.audience ?? ''),
          updatedAt: String(item.publishedAt ?? item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
        }
      })
    }

    const payload = await httpRequest<unknown>('GET', '/api/v1/office/supplies', { query: { pageSize: 200 } })

    return extractItems(payload).map(raw => {
      const item = isRecord(raw) ? raw : {}
      const onHandQty = Number(item.onHandQty ?? 0)
      const safetyQty = Number(item.safetyQty ?? 0)
      const unit = String(item.unit ?? '')

      return {
        id: String(item.id ?? ''),
        title: String(item.name ?? item.code ?? ''),
        status: onHandQty > 0 ? '可领用' : '缺货',
        owner: '行政仓',
        detail: `库存 ${onHandQty} ${unit}，安全库存 ${safetyQty} ${unit}`,
        updatedAt: String(item.updatedAt ?? item.createdAt ?? new Date().toISOString()),
      }
    })
  }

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

// 真实接口: GET /api/v1/hr/payroll-rules
export async function fetchGapDPayrollRules(): Promise<GapDPayrollRule[]> {
  if (isRealModule('hr')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/hr/payroll-rules', { query: { pageSize: 200 } })

    return extractItems(payload).map(mapPayrollRuleItem)
  }

  await delay()

  return structuredClone(gapDPayrollRules)
}

// 真实接口: POST /api/v1/hr/payroll-rules/{id}/verify
export async function verifyGapDPayrollRule(id: string): Promise<GapDPayrollRule> {
  if (isRealModule('hr')) {
    let expectedVersion = payrollRuleVersions.get(id)
    if (expectedVersion === undefined) {
      await fetchGapDPayrollRules()
      expectedVersion = payrollRuleVersions.get(id)
    }

    const body: Record<string, unknown> = {}
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/hr/payroll-rules/${encodeURIComponent(id)}/verify`,
      { body },
    )

    return mapPayrollRuleItem(payload)
  }

  await delay()

  const target = gapDPayrollRules.find(row => row.id === id)
  if (!target)
    throw new FlowError('薪资规则不存在', { code: 'NOT_FOUND', status: 404 })

  target.verified = true
  database().persist()

  return structuredClone(target)
}

// 真实接口: POST /api/v1/hr/payroll-runs/calculate
export async function calculateGapDPayrollRun(period: string): Promise<GapDPayrollRun> {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const payload = await httpRequest<unknown>('POST', '/api/v1/hr/payroll-runs/calculate', {
      body: {
        period: period.trim(),
        currency: 'CNY',
      },
    })

    const res = isRecord(payload) ? payload : {}
    const runId = String(res.id ?? '')
    if (runId) {
      const detail = await fetchGapDPayrollRun(runId)
      if (detail)
        return detail
    }

    return mapPayrollRunItem(res)
  }

  await delay()

  const result = calculateGapDPayroll(period, currentActor())

  database().persist()

  return result
}

// 真实接口: GET /api/v1/hr/payroll-runs/{id}
export async function fetchGapDPayrollRun(id: string): Promise<GapDPayrollRun | null> {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const realId = await resolvePayrollRunRealId(id)
    if (!realId)
      return null

    try {
      const payload = await httpRequest<unknown>('GET', `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}`)

      return mapPayrollRunItem(payload)
    }
    catch (err: unknown) {
      if (err instanceof FlowError && err.status === 404)
        return null

      throw err
    }
  }

  await delay()

  return getGapDPayrollRun(id, currentActor())
}

// 真实接口: GET /api/v1/audit/logs
export async function fetchGapDAudit(): Promise<GapDAuditEvent[]> {
  if (isRealModule('agent') || isRealModule('hr') || isRealModule('office')) {
    const query: Record<string, string | number> = { pageSize: 100 }
    if (isRealModule('agent') && !isRealModule('hr') && !isRealModule('office'))
      query.module = 'agent'

    const payload = await httpRequest<unknown>('GET', '/api/v1/audit/logs', { query })

    return extractItems(payload).map(mapAuditLogToGapDEvent)
  }

  await delay()

  return structuredClone(listGapDAudit())
}

// 真实接口: G04/G18-G26 走智能体端点；HR01 走 /hr/departments；AM01/AM02/AM04/AM05 走 /office/*
export async function saveGapDOperation(pageId: GapDPageId, input: { title: string; detail?: string }) {
  if (isRealHrPage(pageId)) {
    const title = input.title.trim()

    if (pageId === 'HR01') {
      const code = `DEPT-${Date.now().toString(36).toUpperCase()}`

      const payload = await httpRequest<unknown>('POST', '/api/v1/hr/departments', {
        body: { code, name: title },
      })

      const res = isRecord(payload) ? payload : {}

      return {
        id: String(res.id ?? ''),
        title: String(res.name ?? title),
        status: '根部门',
        owner: typeof res.headUserId === 'string' && res.headUserId.length > 0 ? res.headUserId : '未指定',
        detail: `编码 ${String(res.code ?? code)}`,
        updatedAt: String(res.updatedAt ?? new Date().toISOString()),
      }
    }

    throw new FlowError(`页面 ${pageId} 请使用专用操作接口`, {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

  if (isRealOfficePage(pageId)) {
    const title = input.title.trim()
    const detailText = input.detail?.trim() || ''

    if (pageId === 'AM01') {
      const payload = await httpRequest<unknown>('POST', '/api/v1/office/contracts', {
        body: {
          title,
          counterparty: detailText || '默认合作方',
          effectiveFrom: isoDateDaysFromNow(0),
          expiresAt: isoDateDaysFromNow(365),
          note: detailText,
        },
      })

      const contract = mapContractItem(payload)

      return {
        id: contract.id,
        title: contract.title,
        status: contract.status,
        owner: contract.counterparty,
        detail: `${contract.effectiveFrom || '—'} 至 ${contract.effectiveTo}`,
        updatedAt: contract.updatedAt,
      }
    }

    if (pageId === 'AM02') {
      const payload = await httpRequest<unknown>('POST', '/api/v1/office/assets', {
        body: {
          assetCode: `ASSET-${Date.now().toString(36).toUpperCase()}`,
          name: title,
          category: 'equipment',
          purchaseAmount: { amountMinor: 10000000, currency: 'CNY' },
          usefulLifeMonths: 36,
        },
      })

      const asset = mapAssetItem(payload)

      return {
        id: asset.id,
        title: asset.name,
        status: asset.status,
        owner: asset.holderEmployeeId,
        amount: toDisplay(asset.purchaseAmountMinor, 'CNY'),
        currency: 'CNY',
        detail: detailText || `月折旧 ${toDisplay(asset.monthlyDepreciationAmountMinor, 'CNY')}`,
        updatedAt: asset.updatedAt,
      }
    }

    if (pageId === 'AM04') {
      const payload = await httpRequest<unknown>('POST', '/api/v1/office/announcements', {
        body: {
          title,
          content: detailText,
          audience: 'all',
        },
      })

      const res = isRecord(payload) ? payload : {}
      const id = String(res.id ?? '')

      return {
        id,
        title: String(res.title ?? title),
        status: res.status === 'published' ? '已发布' : '草稿',
        owner: typeof res.createdBy === 'string' && res.createdBy.length > 0 ? res.createdBy : '行政部',
        detail: String(res.content ?? detailText),
        updatedAt: String(res.updatedAt ?? new Date().toISOString()),
      }
    }

    if (pageId === 'AM05') {
      let supplyId = title
      if (!UUID_PATTERN.test(supplyId)) {
        const listPayload = await httpRequest<unknown>('GET', '/api/v1/office/supplies', { query: { pageSize: 200 } })
        const supplies = extractItems(listPayload).filter(isRecord)

        const matched = supplies.find(item =>
          String(item.id ?? '') === title
          || String(item.name ?? '') === title
          || String(item.code ?? '') === title,
        ) ?? supplies.find(item => Number(item.onHandQty ?? 0) > 0) ?? supplies[0]

        if (!matched || typeof matched.id !== 'string' || matched.id.length === 0)
          throw new FlowError('未找到可领用的办公用品', { code: 'NOT_FOUND', status: 404 })

        supplyId = matched.id
      }

      const payload = await httpRequest<unknown>('POST', '/api/v1/office/supply-requests', {
        body: {
          supplyId,
          requestedQty: 1,
          reason: detailText || title,
        },
      })

      const res = isRecord(payload) ? payload : {}

      return {
        id: String(res.id ?? ''),
        title: String(res.supplyName ?? title),
        status: String(res.status ?? 'pending'),
        owner: String(res.requesterUserId ?? ''),
        detail: `申请 ${String(res.requestedQty ?? 1)} 件 · 剩余库存 ${String(res.remainingOnHandQty ?? 0)}`,
        updatedAt: String(res.updatedAt ?? new Date().toISOString()),
      }
    }

    throw new FlowError(`页面 ${pageId} 请使用专用操作接口`, {
      code: 'VALIDATION_FAILED',
      status: 422,
    })
  }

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

// 真实接口: POST /api/v1/hr/employees/{id}/status
export async function transitionEmployeeStatus(employeeId: string, status: Parameters<typeof transitionGapDEmployeeStatus>[1]) {
  if (isRealModule('hr')) {
    const targetStatus = mapEmployeeStatusToBackend(status)
    const realEmployeeId = await resolveRealEmployeeUuid(employeeId, targetStatus === 'offboarded')
    let expectedVersion = employeeVersions.get(realEmployeeId)
    if (expectedVersion === undefined) {
      const empPayload = await httpRequest<unknown>('GET', `/api/v1/hr/employees/${encodeURIComponent(realEmployeeId)}`)
      const empObj = isRecord(empPayload) ? empPayload : {}
      if (typeof empObj.version === 'number' && Number.isFinite(empObj.version)) {
        expectedVersion = empObj.version
        employeeVersions.set(realEmployeeId, expectedVersion)
      }
    }

    const body: Record<string, unknown> = { status: targetStatus }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/hr/employees/${encodeURIComponent(realEmployeeId)}/status`,
      { body },
    )

    return mapEmployeeItemToEntity(payload)
  }

  await delay()

  const result = transitionGapDEmployeeStatus(employeeId, status, currentActor())

  database().persist()

  return result
}

// 真实接口: PATCH /api/v1/office/contracts/{id}
export async function editContract(contractId: string, input: Parameters<typeof editGapDContract>[1]) {
  if (isRealModule('office')) {
    let expectedVersion = contractVersions.get(contractId)
    if (expectedVersion === undefined) {
      const listPayload = await httpRequest<unknown>('GET', '/api/v1/office/contracts', { query: { pageSize: 200 } })

      extractItems(listPayload).map(mapContractItem)
      expectedVersion = contractVersions.get(contractId)
    }

    const body: Record<string, unknown> = {}
    if (input.title !== undefined)
      body.title = input.title
    if (input.counterparty !== undefined)
      body.counterparty = input.counterparty
    if (input.effectiveFrom !== undefined)
      body.effectiveFrom = input.effectiveFrom
    if (input.effectiveTo !== undefined)
      body.expiresAt = input.effectiveTo
    const mappedStatus = mapContractStatusToBackend(input.status)
    if (mappedStatus !== undefined)
      body.status = mappedStatus
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'PATCH',
      `/api/v1/office/contracts/${encodeURIComponent(contractId)}`,
      { body },
    )

    return mapContractItem(payload)
  }

  await delay()

  const result = editGapDContract(contractId, input, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/office/assets/{id}/checkout
export async function checkoutAsset(assetId: string, employeeId: string) {
  if (isRealModule('office')) {
    const holderEmployeeId = await resolveRealEmployeeUuid(employeeId, true)
    let expectedVersion = assetVersions.get(assetId)
    if (expectedVersion === undefined) {
      const assetPayload = await httpRequest<unknown>('GET', `/api/v1/office/assets/${encodeURIComponent(assetId)}`)
      const assetObj = isRecord(assetPayload) ? assetPayload : {}
      if (typeof assetObj.version === 'number' && Number.isFinite(assetObj.version)) {
        expectedVersion = assetObj.version
        assetVersions.set(assetId, expectedVersion)
      }
    }

    const body: Record<string, unknown> = { holderEmployeeId }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/office/assets/${encodeURIComponent(assetId)}/checkout`,
      { body },
    )

    return mapAssetItem(payload)
  }

  await delay()

  const result = checkoutGapDAsset(assetId, employeeId, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/office/assets/{id}/return
export async function returnAsset(assetId: string) {
  if (isRealModule('office')) {
    let expectedVersion = assetVersions.get(assetId)
    if (expectedVersion === undefined) {
      const assetPayload = await httpRequest<unknown>('GET', `/api/v1/office/assets/${encodeURIComponent(assetId)}`)
      const assetObj = isRecord(assetPayload) ? assetPayload : {}
      if (typeof assetObj.version === 'number' && Number.isFinite(assetObj.version)) {
        expectedVersion = assetObj.version
        assetVersions.set(assetId, expectedVersion)
      }
    }

    const body: Record<string, unknown> = {}
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/office/assets/${encodeURIComponent(assetId)}/return`,
      { body },
    )

    return mapAssetItem(payload)
  }

  await delay()

  const result = returnGapDAsset(assetId, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/leave-requests
export async function submitLeave(input: Parameters<typeof submitGapDLeave>[0]) {
  if (isRealModule('hr')) {
    const employeeId = input.employeeId && UUID_PATTERN.test(input.employeeId)
      ? input.employeeId
      : await resolveRealEmployeeUuid(input.employeeId, true)

    const payload = await httpRequest<unknown>('POST', '/api/v1/hr/leave-requests', {
      body: {
        employeeId,
        leaveType: 'annual',
        startDate: input.startDate,
        endDate: input.endDate,
        reason: input.reason.trim(),
      },
    })

    return mapLeaveItem(payload)
  }

  await delay()

  const result = submitGapDLeave(input, currentActor())

  database().persist()

  return result
}

// 真实接口(#7): 通过 _p3-approval.ts 经 POST /api/v1/approvals/{approvalId}/decide 审批请假单
export async function approveLeave(id: string) {
  if (isRealModule('hr')) {
    let approvalIdHint = leaveApprovalIds.get(id)
    if (!approvalIdHint) {
      const listPayload = await httpRequest<unknown>('GET', '/api/v1/hr/leave-requests', { query: { pageSize: 200 } })

      extractItems(listPayload).map(mapLeaveItem)
      approvalIdHint = leaveApprovalIds.get(id)
    }

    await decidePendingEntityApproval({
      targetId: id,
      targetTypes: ['LeaveRequest', 'leaverequest', 'leave_request'],
      approvalIdHint,
      decision: 'approve',
      comment: '批准请假',
      entityLabel: '请假单',
    })

    const refreshed = await httpRequest<unknown>('GET', '/api/v1/hr/leave-requests', { query: { pageSize: 200 } })
    const items = extractItems(refreshed).map(mapLeaveItem)
    const matched = items.find(item => item.id === id)
    if (matched)
      return matched

    return {
      id,
      employeeId: '',
      startDate: '',
      endDate: '',
      days: 1,
      reason: '',
      status: '已批准' as const,
      submittedAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    }
  }

  await delay()

  const result = approveGapDLeave(id, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/attendance/imports
export async function registerMockImport(kind: Parameters<typeof registerGapDImport>[0], fileName: string, rowCount: number): Promise<GapDImportRecord> {
  if (isRealModule('hr') && kind === 'attendance') {
    const safeFileName = fileName.trim() || 'attendance-demo.csv'
    const employees = await fetchEmployeeRecordsRaw()
    if (employees.length === 0)
      throw new FlowError('没有可用于导入考勤的员工档案', { code: 'VALIDATION_FAILED', status: 422 })

    const csvText = buildDeterministicAttendanceCsv(employees, safeFileName, rowCount)
    const formData = new FormData()

    formData.append('file', new Blob([csvText], { type: 'text/csv;charset=utf-8' }), safeFileName)
    formData.append('meta', JSON.stringify({ period: '2026-11', source: 'file' }))

    const payload = await httpRequest<unknown>('POST', '/api/v1/hr/attendance/imports', { formData })
    const res = isRecord(payload) ? payload : {}
    const session = useSessionStore()

    return {
      id: String(res.id ?? res.batchId ?? `import-${Date.now()}`),
      kind: 'attendance',
      fileName: String(res.fileName ?? safeFileName),
      rowCount: typeof res.rowCount === 'number' ? res.rowCount : Math.max(1, Math.trunc(rowCount)),
      status: '已登记',
      createdBy: session.userId || 'user',
      createdAt: new Date().toISOString(),
    }
  }

  await delay()

  const result = registerGapDImport(kind, fileName, rowCount, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/payroll-rules
export async function savePayrollRule(input: Parameters<typeof saveGapDPayrollRule>[0]) {
  if (isRealModule('hr')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/hr/payroll-rules', {
      body: {
        city: input.city.trim(),
        effectiveFrom: input.effectiveFrom,
        pensionRate: String(input.pensionRate),
        medicalRate: String(input.medicalRate),
        unemploymentRate: String(input.unemploymentRate),
        housingFundRate: String(input.housingFundRate),
        baseMinAmount: { amountMinor: Math.trunc(input.baseMinAmountMinor), currency: 'CNY' },
        baseMaxAmount: { amountMinor: Math.trunc(input.baseMaxAmountMinor), currency: 'CNY' },
      },
    })

    return mapPayrollRuleItem(payload)
  }

  await delay()

  const result = saveGapDPayrollRule(input, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/tax-deductions
export async function saveDeduction(input: Parameters<typeof saveGapDDeduction>[0]) {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const employeeId = await resolveRealEmployeeUuid(input.employeeId, true)

    const payload = await httpRequest<unknown>('POST', '/api/v1/hr/tax-deductions', {
      body: {
        employeeId,
        category: input.category.trim(),
        monthlyAmount: {
          amountMinor: Math.trunc(input.monthlyAmountMinor),
          currency: 'CNY',
        },
        currency: 'CNY',
        effectiveFrom: input.effectiveFrom,
        ...(input.effectiveTo ? { effectiveTo: input.effectiveTo } : {}),
      },
    })

    return mapDeductionItem(payload)
  }

  await delay()

  const result = saveGapDDeduction(input, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/payroll-runs/{id}/review
export async function reviewPayroll(runId: string, reason: string) {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const realId = (await resolvePayrollRunRealId(runId)) ?? runId
    let expectedVersion = payrollRunVersions.get(realId)
    if (expectedVersion === undefined) {
      await fetchGapDPayrollRun(realId)
      expectedVersion = payrollRunVersions.get(realId)
    }

    const body: Record<string, unknown> = {
      reviewReason: reason.trim(),
      reason: reason.trim(),
      adjustments: [],
    }

    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}/review`,
      { body },
    )

    return mapPayrollRunItem(payload)
  }

  await delay()

  const result = reviewGapDPayroll(runId, reason, currentActor())

  database().persist()

  return result
}

// 真实接口(#8): 未提交先 POST /hr/payroll-runs/{id}/submit，若产生待审单则经 _p3-approval 调 /approvals/{id}/decide
export async function approvePayroll(runId: string) {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const realId = (await resolvePayrollRunRealId(runId)) ?? runId
    let detailPayload = await httpRequest<unknown>('GET', `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}`)
    let detailObj = isRecord(detailPayload) ? detailPayload : {}
    let backendStatus = String(detailObj.status ?? '')
    let expectedVersion = typeof detailObj.version === 'number' && Number.isFinite(detailObj.version) ? detailObj.version : undefined
    let approvalId = typeof detailObj.approvalId === 'string' && detailObj.approvalId.length > 0 ? detailObj.approvalId : undefined

    if (backendStatus === 'reviewed') {
      const submitBody: Record<string, unknown> = { comment: '提交薪资批次审批' }
      if (expectedVersion !== undefined)
        submitBody.expectedVersion = expectedVersion

      const submitPayload = await httpRequest<unknown>(
        'POST',
        `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}/submit`,
        { body: submitBody },
      )

      detailObj = isRecord(submitPayload) ? submitPayload : {}
      backendStatus = String(detailObj.status ?? backendStatus)
      if (typeof detailObj.version === 'number' && Number.isFinite(detailObj.version))
        expectedVersion = detailObj.version
      if (typeof detailObj.approvalId === 'string' && detailObj.approvalId.length > 0)
        approvalId = detailObj.approvalId
    }

    if (backendStatus === 'pending') {
      await decidePendingEntityApproval({
        targetId: realId,
        targetTypes: ['PayrollRun', 'payrollrun', 'payroll_run'],
        approvalIdHint: approvalId,
        decision: 'approve',
        comment: '财务审批通过',
        entityLabel: '薪资批次',
      })
    }

    detailPayload = await httpRequest<unknown>('GET', `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}`)

    return mapPayrollRunItem(detailPayload)
  }

  await delay()

  const result = approveGapDPayroll(runId, currentActor())

  database().persist()

  return result
}

// 真实接口: POST /api/v1/hr/payroll-runs/{id}/publish-payslips
export async function publishPayslips(runId: string) {
  if (isRealModule('hr')) {
    await ensureEmployeeNamesLoaded()

    const realId = (await resolvePayrollRunRealId(runId)) ?? runId
    let expectedVersion = payrollRunVersions.get(realId)
    if (expectedVersion === undefined) {
      await fetchGapDPayrollRun(realId)
      expectedVersion = payrollRunVersions.get(realId)
    }

    const body: Record<string, unknown> = { allowPlaceholder: true }
    if (expectedVersion !== undefined)
      body.expectedVersion = expectedVersion

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/hr/payroll-runs/${encodeURIComponent(realId)}/publish-payslips`,
      { body },
    )

    return mapPayrollRunItem(payload)
  }

  await delay()

  const result = publishGapDPayslips(runId, currentActor())

  database().persist()

  return result
}
