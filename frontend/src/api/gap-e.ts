/* eslint-disable max-statements-per-line */
import { httpRequest, isRealModule } from '@/api/http'
import { formatNotificationKind } from '@/utils/friendly-labels'
import { assertCan, currentActor, database, delay, readMock } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import * as service from '@/mocks/services/gap-e'
import { useSessionStore } from '@/stores/session'
import type { Role } from '@/types/domain'
import type {
  EmployeeFile,
  InboxNotification,
  KbAccessLog,
  KbAttachment,
  KbDocKind,
  KbDocStatus,
  KbDocument,
  KbExpiryItem,
  KbFolder,
  KbQaItem,
  KbReviewItem,
  KbSearchResult,
  KbSpace,
  KbSpaceMember,
  KbVersion,
  OnboardingAnswer,
  OnboardingChecklistItem,
} from '@/types/gap-e'

const DEFAULT_PAGE_SIZE = 200
const MAX_PAGES = 50
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/
const VALID_DOC_KINDS: readonly KbDocKind[] = ['policy', 'sop', 'help', 'qa', 'ticket_lesson', 'contract', 'id_copy', 'certificate']

export interface KbDocSourceItem {
  kind: string
  ref: string
  rowNo: number | null
  sha256: string | null
  title: string | null
  visible: boolean
}

export interface KbCompileRuleEntry {
  pageId: string
  spaceId: string
  slug: string
  title: string
  versionNo: number
  entityType: string | null
  entityId: string | null
  trigger?: string
  sources: KbDocSourceItem[]
}

export interface KbCompileRun {
  id: string
  runId: string
  spaceId: string | null
  status: string
  compiledCount: number
  ruleEntries: KbCompileRuleEntry[]
  triggeredBy: string
  createdAt: string
  finishedAt: string | null
  trigger?: string
}

export interface KbLintFinding {
  id: string
  findingId: string
  spaceId: string
  spaceName: string
  pageId: string | null
  findingKind: string
  severity: string
  message: string
  entityRef: Record<string, unknown>
  status: string
  dismissedBy: string | null
  createdAt: string
  updatedAt: string
}

export interface KbLintRunSummary {
  applied: boolean
  checkedPages: number
  createdCount: number
  fixedCount: number
  openCount: number
  items: KbLintFinding[]
}

export interface KbGraphNode {
  id: string
  kind: string
  label: string
  spaceId?: string
  status?: string
  entityType?: string
  entityId?: string
}

export interface KbGraphEdge {
  source: string
  target: string
  relation: string
}

export interface KbGraphView {
  nodes: KbGraphNode[]
  edges: KbGraphEdge[]
  nodeCount: number
  edgeCount: number
}

export interface KbEntityPageItem {
  id: string
  spaceId: string
  spaceName: string
  slug: string
  title: string
  status: string
  version: number
  contentMd: string
  sources: KbDocSourceItem[]
  tags: string[]
  updatedAt: string
}

export interface KbEntityPageView {
  entityType: string
  entityId: string
  pages: KbEntityPageItem[]
  total: number
  graphSummary: KbGraphView
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID_RE.test(value.trim())
}

function isNotFoundError(error: unknown): boolean {
  return error instanceof FlowError && error.status === 404
}

function formatByteSize(rawSize: unknown): string {
  if (typeof rawSize === 'number' && Number.isFinite(rawSize))
    return `${Math.max(1, Math.ceil(rawSize / 1024))} KB`

  if (typeof rawSize === 'string' && rawSize.trim().length > 0)
    return rawSize.trim()

  return '1 KB'
}

function normalizeExpiresAtInput(expiresOn: string | null): string | null {
  if (!expiresOn || !expiresOn.trim())
    return null

  const trimmed = expiresOn.trim()
  if (DATE_ONLY_RE.test(trimmed))
    return `${trimmed}T00:00:00Z`

  return trimmed
}

function normalizeDateDisplay(rawDate: unknown): string | null {
  if (typeof rawDate !== 'string' || !rawDate.trim())
    return null

  const trimmed = rawDate.trim()

  return trimmed.length >= 10 && DATE_ONLY_RE.test(trimmed.slice(0, 10)) ? trimmed.slice(0, 10) : trimmed
}

function normalizeDocKind(rawKind: unknown): KbDocKind {
  if (typeof rawKind === 'string' && VALID_DOC_KINDS.includes(rawKind as KbDocKind))
    return rawKind as KbDocKind

  return 'policy'
}

function normalizeDocStatus(rawStatus: unknown): KbDocStatus {
  const value = String(rawStatus ?? 'draft')
  if (value === 'draft' || value === 'in_review' || value === 'published' || value === 'archived')
    return value

  return 'draft'
}

function extractPagedItems(payload: unknown): { items: unknown[]; total: number | null } {
  if (Array.isArray(payload))
    return { items: payload, total: payload.length }

  if (isRecord(payload) && Array.isArray(payload.items)) {
    return {
      items: payload.items,
      total: typeof payload.total === 'number' ? payload.total : null,
    }
  }

  return { items: [], total: 0 }
}

async function fetchAllPages(
  path: string,
  baseQuery?: Record<string, string | number | boolean | undefined | null>,
): Promise<unknown[]> {
  const all: unknown[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const payload = await httpRequest<unknown>('GET', path, {
      query: {
        ...baseQuery,
        page,
        pageSize: DEFAULT_PAGE_SIZE,
      },
    })

    const { items, total } = extractPagedItems(payload)

    all.push(...items)

    if (items.length < DEFAULT_PAGE_SIZE || (total !== null && all.length >= total))
      break
  }

  return all
}

function mapKbFolder(raw: unknown, fallbackSpaceId = ''): KbFolder {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? item.folderId ?? ''),
    spaceId: String(item.spaceId ?? fallbackSpaceId),
    name: String(item.name ?? ''),
    parentId: item.parentId ? String(item.parentId) : null,
  }
}

function mapKbSpaceMember(raw: unknown, spaceId: string, defaultRole: Role): KbSpaceMember {
  if (isRecord(raw)) {
    const rawScope = String(raw.scope ?? 'read')
    const scope = rawScope === 'edit' || rawScope === 'admin' ? rawScope : 'read'

    return {
      id: String(raw.id ?? ''),
      spaceId: String(raw.spaceId ?? spaceId),
      name: String(raw.name ?? raw.id ?? ''),
      role: (raw.role ? String(raw.role) : defaultRole) as Role,
      scope,
    }
  }

  const uid = String(raw ?? '')

  return {
    id: uid,
    spaceId,
    name: uid,
    role: defaultRole,
    scope: 'read',
  }
}

function mapKbSpace(raw: unknown): KbSpace {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? '')
  const acl = isRecord(item.acl) ? item.acl : {}
  const viewRoles = Array.isArray(acl.viewRoles) ? acl.viewRoles.map(String) as Role[] : []
  const defaultRole: Role = viewRoles[0] ?? 'operator'
  const rawMembers = Array.isArray(item.members) ? item.members : []
  const members = rawMembers.map(member => mapKbSpaceMember(member, id, defaultRole))
  const rawFolders = Array.isArray(item.folders) ? item.folders : []
  const folders = rawFolders.map(folder => mapKbFolder(folder, id))
  const financeOnly = Boolean(acl.financeOnly) || item.visibility === 'finance_only' || Boolean(item.financeOnly)
  const description = String(item.description ?? acl.department ?? item.code ?? '')

  return {
    id,
    name: String(item.name ?? ''),
    description,
    memberCount: typeof item.memberCount === 'number' ? item.memberCount : members.length,
    financeOnly,
    visibleRoles: viewRoles.length > 0 ? viewRoles : undefined,
    folders,
    members,
    updatedAt: String(item.updatedAt ?? item.createdAt ?? ''),
  }
}

function mapKbAttachment(raw: unknown): KbAttachment {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? item.fileId ?? ''),
    fileName: String(item.fileName ?? ''),
    contentType: String(item.contentType ?? 'application/octet-stream'),
    size: formatByteSize(item.size),
    uploadedBy: String(item.uploadedBy ?? ''),
    uploadedAt: String(item.uploadedAt ?? ''),
  }
}

function mapKbVersion(raw: unknown, fallbackDocId = ''): KbVersion {
  const item = isRecord(raw) ? raw : {}
  const fallbackStatus: KbDocStatus = item.isActive === false ? 'archived' : 'published'

  return {
    id: String(item.id ?? ''),
    docId: String(item.pageId ?? item.docId ?? fallbackDocId),
    version: Number(item.versionNo ?? item.version ?? 1),
    content: String(item.contentMd ?? item.content ?? ''),
    author: String(item.createdBy ?? item.author ?? ''),
    createdAt: String(item.createdAt ?? ''),
    status: item.status ? normalizeDocStatus(item.status) : fallbackStatus,
  }
}

function mapKbDocument(raw: unknown): KbDocument {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.id ?? item.pageId ?? '')
  const rawTags = Array.isArray(item.tags) ? item.tags.map(String) : []
  const rawAttachments = Array.isArray(item.attachments) ? item.attachments.map(mapKbAttachment) : []
  const rawVersions = Array.isArray(item.versions) ? item.versions.map(v => mapKbVersion(v, id)) : []
  const rawSources = Array.isArray(item.sources) ? item.sources : []
  const firstSource = isRecord(rawSources[0]) ? rawSources[0] : null
  const createdBy = item.createdBy ? String(item.createdBy) : (item.ownerId ? String(item.ownerId) : undefined)

  return {
    id,
    spaceId: String(item.spaceId ?? ''),
    title: String(item.title ?? ''),
    content: String(item.contentMd ?? item.content ?? ''),
    kind: normalizeDocKind(item.kind ?? item.entityType),
    status: normalizeDocStatus(item.status),
    tags: rawTags,
    sensitive: Boolean(item.sensitive ?? false),
    expiresOn: normalizeDateDisplay(item.expiresAt ?? item.expiresOn),
    owner: String(item.owner ?? item.createdByName ?? createdBy ?? ''),
    ownerId: createdBy,
    currentVersion: Number(item.currentVersionNo ?? item.currentVersion ?? 1),
    versions: rawVersions,
    attachments: rawAttachments,
    sourceRef: firstSource && firstSource.ref ? String(firstSource.ref) : undefined,
    updatedAt: String(item.updatedAt ?? item.createdAt ?? ''),
  }
}

function mapKbReview(raw: unknown): KbReviewItem {
  const item = isRecord(raw) ? raw : {}
  const rawStatus = String(item.status ?? 'pending')

  let status: KbReviewItem['status'] = 'pending'
  if (rawStatus === 'approved' || rawStatus === 'auto_published')
    status = 'approved'
  else if (rawStatus === 'rejected' || rawStatus === 'cancelled')
    status = 'rejected'

  const versionNo = item.versionNo !== undefined && item.versionNo !== null ? `v${item.versionNo}` : ''
  const pageStatus = item.pageStatus ? String(item.pageStatus) : ''
  const defaultSummary = [versionNo, pageStatus].filter(Boolean).join(' · ')
  const submittedBy = String(item.submittedBy ?? '')

  return {
    id: String(item.id ?? ''),
    type: item.type === 'qa' ? 'qa' : 'document',
    targetId: String(item.pageId ?? item.targetId ?? ''),
    title: String(item.pageTitle ?? item.title ?? ''),
    summary: String(item.summary ?? defaultSummary),
    submittedBy,
    submittedByName: String(item.submittedByName ?? submittedBy),
    submittedAt: String(item.createdAt ?? item.submittedAt ?? ''),
    status,
    reason: item.decisionNote ? String(item.decisionNote) : (item.reason ? String(item.reason) : undefined),
  }
}

function mapKbQa(raw: unknown): KbQaItem {
  const item = isRecord(raw) ? raw : {}
  const version = Number(item.version ?? item.citationVersion ?? 1)
  const spaceName = item.spaceName ? String(item.spaceName) : ''
  const defaultLabel = spaceName ? `${spaceName} · v${version}` : `v${version}`

  return {
    id: String(item.id ?? item.qaId ?? ''),
    question: String(item.question ?? ''),
    answer: String(item.answerMd ?? item.answer ?? ''),
    citationDocId: String(item.pageId ?? item.citationDocId ?? ''),
    citationVersion: version,
    citationLabel: String(item.citationLabel ?? defaultLabel),
    status: item.status === 'published' ? 'published' : 'pending',
    sourceRef: item.sourceRef ? String(item.sourceRef) : undefined,
    tags: Array.isArray(item.tags) ? item.tags.map(String) : [],
  }
}

function mapKbSearchResult(raw: unknown): KbSearchResult {
  const item = isRecord(raw) ? raw : {}
  const docId = String(item.docId ?? item.pageId ?? item.id ?? '')
  const excerpt = String(item.excerpt ?? item.paragraph ?? '')

  return {
    id: String(item.id ?? `${docId}-${item.version ?? 1}`),
    title: String(item.title ?? ''),
    excerpt,
    spaceName: String(item.spaceName ?? ''),
    docId,
    version: Number(item.version ?? 1),
    paragraph: String(item.paragraph ?? excerpt),
  }
}

function mapKbExpiryItem(raw: unknown): KbExpiryItem {
  const item = isRecord(raw) ? raw : {}
  const docId = String(item.docId ?? item.id ?? '')
  const expiryStatus = String(item.expiryStatus ?? item.status ?? 'upcoming')

  return {
    id: String(item.id ?? docId),
    docId,
    title: String(item.title ?? ''),
    kind: normalizeDocKind(item.kind),
    expiresOn: normalizeDateDisplay(item.expiresAt ?? item.expiresOn) ?? '',
    daysRemaining: Number(item.daysRemaining ?? 0),
    owner: String(item.owner ?? item.spaceName ?? ''),
    status: expiryStatus === 'expired' ? 'expired' : 'upcoming',
  }
}

function isKbAuditRecord(raw: unknown): boolean {
  if (!isRecord(raw))
    return false

  const action = String(raw.action ?? '').toLowerCase()
  const refType = String(raw.refType ?? '').toLowerCase()

  return (
    action.startsWith('kb')
    || action.startsWith('knowledge')
    || action.startsWith('personalfile')
    || action.startsWith('onboarding')
    || refType.startsWith('kb')
    || refType.startsWith('knowledge')
    || refType === 'personalfile'
    || refType === 'onboardingchecklist'
  )
}

function mapKbAccessLog(raw: unknown): KbAccessLog {
  const item = isRecord(raw) ? raw : {}
  const diff = isRecord(item.diff) ? item.diff : {}
  const after = isRecord(diff.after) ? diff.after : {}
  const ai = isRecord(item.ai) ? item.ai : {}
  const isAi = item.actorType === 'agent' || Boolean(item.agentId)
  const rawAction = String(item.action ?? '')
  const loweredAction = rawAction.toLowerCase()

  let action: KbAccessLog['action'] = 'view'
  if (isAi)
    action = 'ai_read'
  else if (loweredAction.includes('download'))
    action = 'download'

  return {
    id: String(item.id ?? ''),
    docId: String(diff.pageId ?? diff.docId ?? diff.fileRecordId ?? item.refId ?? ''),
    title: String(after.title ?? after.fileName ?? diff.title ?? rawAction ?? item.refType ?? ''),
    actor: String(item.agentId ?? item.actorId ?? item.actorType ?? 'system'),
    actorRole: (item.actorRole ? String(item.actorRole) : 'viewer') as Role,
    action,
    at: String(item.at ?? ''),
    origin: isAi ? 'ai' : 'human',
    agentSuggestionId: ai.agentRunId ? String(ai.agentRunId) : undefined,
  }
}

function mapEmployeeFile(raw: unknown, fallbackEmployeeId = ''): EmployeeFile {
  const item = isRecord(raw) ? raw : {}
  const rawKind = String(item.category ?? item.kind ?? 'contract')
  const kind: EmployeeFile['kind'] = rawKind === 'id_copy' || rawKind === 'certificate' ? rawKind : 'contract'

  return {
    id: String(item.id ?? ''),
    employeeId: String(item.employeeId ?? fallbackEmployeeId),
    name: String(item.fileName ?? item.title ?? item.name ?? ''),
    kind,
    expiresOn: normalizeDateDisplay(item.expiresOn),
    sensitive: true,
    uploadedAt: String(item.createdAt ?? item.uploadedAt ?? ''),
    size: formatByteSize(item.sizeBytes ?? item.size),
    contentType: item.contentType ? String(item.contentType) : undefined,
    uploadedBy: item.uploadedBy ? String(item.uploadedBy) : undefined,
  }
}

function mapOnboardingItem(raw: unknown, roleId: string): OnboardingChecklistItem {
  const item = isRecord(raw) ? raw : {}
  const docId = item.docId ? String(item.docId) : ''

  return {
    id: String(item.id ?? ''),
    roleId,
    title: String(item.title ?? ''),
    description: String(item.description ?? ''),
    route: String(item.route ?? (docId ? `/kb/docs/${docId}` : '/kb')),
    done: Boolean(item.done),
  }
}

function mapKbDocSource(raw: unknown): KbDocSourceItem {
  const item = isRecord(raw) ? raw : {}

  return {
    kind: String(item.kind ?? ''),
    ref: String(item.ref ?? ''),
    rowNo: typeof item.rowNo === 'number' ? item.rowNo : null,
    sha256: item.sha256 ? String(item.sha256) : null,
    title: item.title ? String(item.title) : null,
    visible: Boolean(item.visible ?? true),
  }
}

function mapKbCompileRun(raw: unknown): KbCompileRun {
  const item = isRecord(raw) ? raw : {}
  const rawEntries = Array.isArray(item.ruleEntries) ? item.ruleEntries : []

  return {
    id: String(item.id ?? item.runId ?? ''),
    runId: String(item.runId ?? item.id ?? ''),
    spaceId: item.spaceId ? String(item.spaceId) : null,
    status: String(item.status ?? 'finished'),
    compiledCount: Number(item.compiledCount ?? rawEntries.length),
    ruleEntries: rawEntries.map(rawEntry => {
      const entry = isRecord(rawEntry) ? rawEntry : {}

      return {
        pageId: String(entry.pageId ?? ''),
        spaceId: String(entry.spaceId ?? ''),
        slug: String(entry.slug ?? ''),
        title: String(entry.title ?? ''),
        versionNo: Number(entry.versionNo ?? 1),
        entityType: entry.entityType ? String(entry.entityType) : null,
        entityId: entry.entityId ? String(entry.entityId) : null,
        trigger: entry.trigger ? String(entry.trigger) : undefined,
        sources: Array.isArray(entry.sources) ? entry.sources.map(mapKbDocSource) : [],
      }
    }),
    triggeredBy: String(item.triggeredBy ?? ''),
    createdAt: String(item.createdAt ?? ''),
    finishedAt: item.finishedAt ? String(item.finishedAt) : null,
    trigger: item.trigger ? String(item.trigger) : undefined,
  }
}

function mapKbLintFinding(raw: unknown): KbLintFinding {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? item.findingId ?? ''),
    findingId: String(item.findingId ?? item.id ?? ''),
    spaceId: String(item.spaceId ?? ''),
    spaceName: String(item.spaceName ?? ''),
    pageId: item.pageId ? String(item.pageId) : null,
    findingKind: String(item.findingKind ?? ''),
    severity: String(item.severity ?? 'medium'),
    message: String(item.message ?? ''),
    entityRef: isRecord(item.entityRef) ? item.entityRef : {},
    status: String(item.status ?? 'open'),
    dismissedBy: item.dismissedBy ? String(item.dismissedBy) : null,
    createdAt: String(item.createdAt ?? ''),
    updatedAt: String(item.updatedAt ?? ''),
  }
}

function mapKbGraph(raw: unknown): KbGraphView {
  const item = isRecord(raw) ? raw : {}
  const rawNodes = Array.isArray(item.nodes) ? item.nodes : []
  const rawEdges = Array.isArray(item.edges) ? item.edges : []

  const nodes: KbGraphNode[] = rawNodes.map(rawNode => {
    const node = isRecord(rawNode) ? rawNode : {}

    return {
      id: String(node.id ?? ''),
      kind: String(node.kind ?? 'page'),
      label: String(node.label ?? ''),
      spaceId: node.spaceId ? String(node.spaceId) : undefined,
      status: node.status ? String(node.status) : undefined,
      entityType: node.entityType ? String(node.entityType) : undefined,
      entityId: node.entityId ? String(node.entityId) : undefined,
    }
  })

  const edges: KbGraphEdge[] = rawEdges.map(rawEdge => {
    const edge = isRecord(rawEdge) ? rawEdge : {}

    return {
      source: String(edge.source ?? ''),
      target: String(edge.target ?? ''),
      relation: String(edge.relation ?? ''),
    }
  })

  return {
    nodes,
    edges,
    nodeCount: typeof item.nodeCount === 'number' ? item.nodeCount : nodes.length,
    edgeCount: typeof item.edgeCount === 'number' ? item.edgeCount : edges.length,
  }
}

async function fetchRawDocDetail(id: string): Promise<Record<string, unknown>> {
  return httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/docs/${encodeURIComponent(id)}`)
}

// 真实接口: GET /api/v1/kb/spaces
export async function fetchKbSpaces(): Promise<KbSpace[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/spaces')

    return items.map(mapKbSpace)
  }

  await delay()

  return readMock(service.listSpaces(database().db, currentActor()))
}

// 真实接口: GET /api/v1/kb/spaces/{id}
export async function fetchKbSpace(id: string): Promise<KbSpace | null> {
  if (isRealModule('kb')) {
    try {
      const payload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/spaces/${encodeURIComponent(id)}`)

      return mapKbSpace(payload)
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()

  return readMock(service.getSpace(database().db, id, currentActor()))
}

// 真实接口: GET /api/v1/kb/docs
export async function fetchKbDocuments(spaceId?: string): Promise<KbDocument[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/docs', spaceId ? { spaceId } : undefined)

    return items.map(mapKbDocument)
  }

  await delay()

  return readMock(service.listDocuments(database().db, currentActor(), spaceId))
}

// 真实接口: GET /api/v1/kb/docs/{id}
export async function fetchKbDocument(id: string): Promise<KbDocument | null> {
  if (isRealModule('kb')) {
    try {
      const payload = await fetchRawDocDetail(id)

      return mapKbDocument(payload)
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()

  return readMock(service.getDocument(database().db, id, currentActor()))
}

// 真实接口: GET /api/v1/kb/search
export async function searchKb(query: string): Promise<KbSearchResult[]> {
  if (isRealModule('kb')) {
    const trimmed = query.trim()
    const items = await fetchAllPages('/api/v1/kb/search', trimmed ? { q: trimmed } : undefined)

    return items.map(mapKbSearchResult)
  }

  await delay()

  return readMock(service.search(database().db, query, currentActor()))
}

// 真实接口: POST /api/v1/kb/docs
export async function createKbDocument(input: Pick<KbDocument, 'title' | 'content' | 'kind' | 'spaceId' | 'tags' | 'expiresOn'>): Promise<KbDocument> {
  if (isRealModule('kb')) {
    const cleanTags = input.tags.map(tag => tag.trim()).filter(Boolean)

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/kb/docs', {
      body: {
        spaceId: input.spaceId,
        title: input.title,
        contentMd: input.content,
        expiresAt: normalizeExpiresAtInput(input.expiresOn),
        tags: [...new Set(cleanTags)],
      },
    })

    return mapKbDocument(payload)
  }

  await delay(); assertCan('create')

  const result = service.createDocument(database().db, input, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/docs/{id}/submit
export async function submitKbDocument(id: string): Promise<KbDocument> {
  if (isRealModule('kb')) {
    const current = await fetchRawDocDetail(id)
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/docs/${encodeURIComponent(id)}/submit`, {
      body: expectedVersion !== undefined ? { expectedVersion } : {},
    })

    if (typeof payload.title === 'string' && typeof payload.spaceId === 'string')
      return mapKbDocument(payload)

    const refreshed = await fetchRawDocDetail(id)

    return mapKbDocument(refreshed)
  }

  await delay(); assertCan('update')

  const result = service.submitDocument(database().db, id, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/docs/{id}/versions
export async function createKbVersion(id: string, content: string): Promise<KbDocument> {
  if (isRealModule('kb')) {
    const current = await fetchRawDocDetail(id)
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/docs/${encodeURIComponent(id)}/versions`, {
      body: {
        contentMd: content,
        ...(expectedVersion !== undefined ? { expectedVersion } : {}),
      },
    })

    return mapKbDocument(payload)
  }

  await delay(); assertCan('update')

  const result = service.addVersion(database().db, id, content, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/docs/{id}/archive
export async function archiveKbDocument(id: string): Promise<KbDocument> {
  if (isRealModule('kb')) {
    const current = await fetchRawDocDetail(id)
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/docs/${encodeURIComponent(id)}/archive`, {
      body: expectedVersion !== undefined ? { expectedVersion } : {},
    })

    return mapKbDocument(payload)
  }

  await delay(); assertCan('update')

  const result = service.archiveDocument(database().db, id, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: GET /api/v1/kb/reviews
export async function fetchKbReviews(): Promise<KbReviewItem[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/reviews')

    return items.map(mapKbReview)
  }

  await delay()

  return readMock(service.listReviews(database().db, currentActor()))
}

// 真实接口: POST /api/v1/kb/reviews/{id}/decide
export async function decideKbReview(id: string, decision: 'approve' | 'reject', reason = ''): Promise<KbReviewItem> {
  if (isRealModule('kb')) {
    const trimmedReason = reason.trim()

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/reviews/${encodeURIComponent(id)}/decide`, {
      body: {
        decision,
        ...(trimmedReason ? { comment: trimmedReason } : {}),
      },
    })

    return mapKbReview(payload)
  }

  await delay(); assertCan('approve')

  const result = service.decideReview(database().db, id, decision, reason, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/qa/suggest
export async function suggestKbQa(ticketId: string): Promise<KbQaItem> {
  if (isRealModule('kb')) {
    const spaces = await fetchKbSpaces()
    const targetSpace = spaces[0]
    if (!targetSpace)
      throw new FlowError('暂无可用知识空间用于提炼问答', { status: 400 })

    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/kb/qa/suggest', {
      body: {
        spaceId: targetSpace.id,
        ticketId,
      },
    })

    return mapKbQa(payload)
  }

  await delay(); assertCan('suggest')

  const result = service.suggestQa(database().db, ticketId, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: GET /api/v1/kb/qa
export async function fetchKbQa(): Promise<KbQaItem[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/qa')

    return items.map(mapKbQa)
  }

  await delay()

  return readMock(service.listQa(database().db, currentActor()))
}

// 真实接口: GET /api/v1/kb/expiring
export async function fetchKbExpiring(): Promise<KbExpiryItem[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/expiring')

    return items.map(mapKbExpiryItem)
  }

  await delay()

  return readMock(service.listExpiring(database().db, currentActor()))
}

// 真实接口: POST /api/v1/kb/index/rebuild
export async function rebuildKbIndex(): Promise<number> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/kb/index/rebuild', {
      body: {},
    })

    return Number(payload.indexedTotal ?? payload.rebuiltPages ?? payload.spaceCount ?? 1)
  }

  await delay(); assertCan('update')

  const result = service.rebuildIndex(database().db, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: GET /api/v1/audit/logs?module=kb
export async function fetchKbAccessLogs(): Promise<KbAccessLog[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/audit/logs', { module: 'kb' })

    return items.filter(isKbAuditRecord).map(mapKbAccessLog)
  }

  await delay()

  return readMock(service.listAccessLogs(database().db, currentActor()))
}

// 真实接口: PUT /api/v1/kb/spaces/{id}/acl
export async function setKbSpaceFinanceOnly(id: string, financeOnly: boolean): Promise<KbSpace | null> {
  if (isRealModule('kb')) {
    let current: Record<string, unknown>

    try {
      current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/spaces/${encodeURIComponent(id)}`)
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }

    const currentAcl = isRecord(current.acl) ? current.acl : {}
    const currentViewRoles = Array.isArray(currentAcl.viewRoles) ? currentAcl.viewRoles.map(String).filter(Boolean) : []
    const currentEditRoles = Array.isArray(currentAcl.editRoles) ? currentAcl.editRoles.map(String).filter(Boolean) : []
    const currentDownloadRoles = Array.isArray(currentAcl.downloadRoles) ? currentAcl.downloadRoles.map(String).filter(Boolean) : []
    const currentDepartment = typeof currentAcl.department === 'string' ? currentAcl.department : null
    const reviewerUserIds = Array.isArray(current.reviewerUserIds) ? current.reviewerUserIds.map(String).filter(isUuid) : undefined
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined
    const viewRoles = financeOnly && currentViewRoles.length === 0 ? ['finance'] : currentViewRoles

    const payload = await httpRequest<Record<string, unknown>>('PUT', `/api/v1/kb/spaces/${encodeURIComponent(id)}/acl`, {
      body: {
        viewRoles,
        editRoles: currentEditRoles,
        downloadRoles: currentDownloadRoles,
        financeOnly,
        department: currentDepartment,
        ...(reviewerUserIds !== undefined ? { reviewerUserIds } : {}),
        ...(expectedVersion !== undefined ? { expectedVersion } : {}),
      },
    })

    return mapKbSpace(payload)
  }

  await delay(); assertCan('update')

  const result = service.setSpaceFinanceOnly(database().db, id, financeOnly, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/spaces/{id}/folders
export async function createKbFolder(spaceId: string, name: string): Promise<KbFolder> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/spaces/${encodeURIComponent(spaceId)}/folders`, {
      body: {
        name: name.trim(),
      },
    })

    return mapKbFolder(payload, spaceId)
  }

  await delay(); assertCan('update')

  const result = service.addFolder(database().db, spaceId, name, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: PATCH /api/v1/kb/folders/{id}
export async function renameKbFolder(id: string, name: string): Promise<KbFolder> {
  if (isRealModule('kb')) {
    let expectedVersion: number | undefined
    const spaces = await fetchAllPages('/api/v1/kb/spaces')

    for (const rawSpace of spaces) {
      if (!isRecord(rawSpace) || !Array.isArray(rawSpace.folders))
        continue

      const target = rawSpace.folders.find(rawFolder => isRecord(rawFolder) && String(rawFolder.id ?? rawFolder.folderId ?? '') === id)
      if (isRecord(target) && typeof target.version === 'number') {
        expectedVersion = target.version
        break
      }
    }

    const payload = await httpRequest<Record<string, unknown>>('PATCH', `/api/v1/kb/folders/${encodeURIComponent(id)}`, {
      body: {
        name: name.trim(),
        ...(expectedVersion !== undefined ? { expectedVersion } : {}),
      },
    })

    return mapKbFolder(payload)
  }

  await delay(); assertCan('update')

  const result = service.renameFolder(database().db, id, name, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: PUT /api/v1/kb/spaces/{id}/members
export async function saveKbSpaceMembers(spaceId: string, members: KbSpaceMember[], visibleRoles: KbSpace['visibleRoles']): Promise<KbSpace> {
  if (isRealModule('kb')) {
    const current = await httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/spaces/${encodeURIComponent(spaceId)}`)
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined
    const memberIds = [...new Set(members.map(member => member.id.trim()).filter(isUuid))]
    const viewRoles = visibleRoles ? [...new Set(visibleRoles.map(role => String(role).trim()).filter(Boolean))] : undefined

    const payload = await httpRequest<Record<string, unknown>>('PUT', `/api/v1/kb/spaces/${encodeURIComponent(spaceId)}/members`, {
      body: {
        members: memberIds,
        ...(viewRoles !== undefined ? { viewRoles } : {}),
        ...(expectedVersion !== undefined ? { expectedVersion } : {}),
      },
    })

    return mapKbSpace(payload)
  }

  await delay(); assertCan('update')

  const result = service.saveSpaceMembers(database().db, spaceId, members, visibleRoles, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/docs/{id}/attachments
export async function uploadKbAttachment(documentId: string, file: File): Promise<KbDocument> {
  if (isRealModule('kb')) {
    const current = await fetchRawDocDetail(documentId)
    const expectedVersion = typeof current.version === 'number' ? current.version : undefined
    const formData = new FormData()

    formData.append('file', file)

    if (expectedVersion !== undefined)
      formData.append('meta', JSON.stringify({ expectedVersion }))

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/docs/${encodeURIComponent(documentId)}/attachments`, {
      formData,
    })

    return mapKbDocument(payload)
  }

  await delay(); assertCan('update')

  const actor = currentActor()

  service.addDocumentAttachment(database().db, documentId, { fileName: file.name, contentType: file.type || 'application/octet-stream', size: `${Math.max(1, Math.ceil(file.size / 1024))} KB` }, actor)

  const result = service.getDocument(database().db, documentId, actor)

  database().persist()

  return readMock(result!)
}

// 真实接口: GET /api/v1/kb/personal/{employeeId}
export async function fetchEmployeeFiles(employeeId: string): Promise<EmployeeFile[]> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/personal/${encodeURIComponent(employeeId)}`)
    const files = Array.isArray(payload.files) ? payload.files : []

    return files.map(item => mapEmployeeFile(item, employeeId))
  }

  await delay()

  return readMock(service.listEmployeeFiles(database().db, employeeId, currentActor()))
}

// 真实接口: POST /api/v1/kb/personal/{employeeId}/files/{id}/download
export async function downloadEmployeeFile(employeeId: string, id: string): Promise<EmployeeFile> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/kb/personal/${encodeURIComponent(employeeId)}/files/${encodeURIComponent(id)}/download`,
      { body: {} },
    )

    return mapEmployeeFile(payload, employeeId)
  }

  await delay()

  const result = service.downloadEmployeeFile(database().db, id, employeeId, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/kb/personal/{employeeId}/files
export async function uploadEmployeeFile(employeeId: string, file: File, kind: EmployeeFile['kind']): Promise<EmployeeFile> {
  if (isRealModule('kb')) {
    const formData = new FormData()

    formData.append('file', file)
    formData.append('meta', JSON.stringify({
      title: file.name,
      category: kind,
    }))

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/personal/${encodeURIComponent(employeeId)}/files`, {
      formData,
    })

    return mapEmployeeFile(payload, employeeId)
  }

  await delay(); assertCan('update')

  const result = service.uploadEmployeeFile(database().db, employeeId, { name: file.name, kind, size: `${Math.max(1, Math.ceil(file.size / 1024))} KB`, contentType: file.type || 'application/octet-stream' }, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: GET /api/v1/onboarding/me
export async function fetchOnboarding(roleId: string): Promise<OnboardingChecklistItem[]> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('GET', '/api/v1/onboarding/me')
    const checklist = isRecord(payload.checklist) ? payload.checklist : {}
    const checklistRole = String(checklist.roleSlug ?? payload.roleSlug ?? roleId)
    const items = Array.isArray(checklist.items) ? checklist.items : []

    return items.map(item => mapOnboardingItem(item, checklistRole))
  }

  await delay()

  return readMock(service.listOnboarding(database().db, roleId))
}

// 真实接口: PUT /api/v1/onboarding/checklists/{id}
export async function saveOnboarding(item: OnboardingChecklistItem): Promise<OnboardingChecklistItem> {
  if (isRealModule('kb')) {
    const me = await httpRequest<Record<string, unknown>>('GET', '/api/v1/onboarding/me')
    const checklist = isRecord(me.checklist) ? me.checklist : {}
    const checklistId = checklist.id ?? checklist.checklistId
    if (typeof checklistId !== 'string' || !checklistId)
      throw new FlowError('当前角色暂无可更新的上手清单模板', { status: 404 })

    const expectedVersion = typeof checklist.version === 'number' ? checklist.version : undefined
    const existingItems = Array.isArray(checklist.items) ? checklist.items : []

    const serializedItems = existingItems.map(raw => {
      const entry = isRecord(raw) ? raw : {}

      return {
        id: String(entry.id ?? ''),
        title: String(entry.title ?? ''),
        description: entry.description ? String(entry.description) : null,
        route: entry.route ? String(entry.route) : null,
        done: Boolean(entry.done),
        ...(isUuid(entry.docId) ? { docId: entry.docId } : {}),
      }
    })

    const nextEntry = {
      id: item.id,
      title: item.title,
      description: item.description || null,
      route: item.route || null,
      done: item.done,
    }

    const idx = serializedItems.findIndex(entry => entry.id === item.id)
    if (idx >= 0)
      serializedItems[idx] = { ...serializedItems[idx], ...nextEntry }
    else
      serializedItems.push(nextEntry)

    const completedCount = serializedItems.filter(entry => entry.done).length

    await httpRequest<Record<string, unknown>>('PUT', `/api/v1/onboarding/checklists/${encodeURIComponent(checklistId)}`, {
      body: {
        roleSlug: item.roleId || String(checklist.roleSlug ?? me.roleSlug ?? 'employee'),
        items: serializedItems,
        progress: {
          completed: completedCount,
          total: serializedItems.length,
        },
        ...(expectedVersion !== undefined ? { expectedVersion } : {}),
      },
    })

    return item
  }

  await delay()

  const result = service.saveOnboardingItem(database().db, item, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/onboarding/ask
export async function askOnboarding(question: string): Promise<OnboardingAnswer> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/onboarding/ask', {
      body: { question },
    })

    const rawCitations = Array.isArray(payload.citations) ? payload.citations : []

    return {
      answer: String(payload.answer ?? ''),
      citations: rawCitations.map(raw => {
        const citation = isRecord(raw) ? raw : {}
        const docId = String(citation.docId ?? citation.id ?? '')

        return {
          label: String(citation.label ?? citation.title ?? docId),
          href: String(citation.href ?? (docId ? `/kb/docs/${docId}` : '/kb')),
          docId,
          version: Number(citation.version ?? 1),
        }
      }),
    }
  }

  await delay()

  return readMock(service.askKnowledge(database().db, question, currentActor()))
}

// 真实接口: GET /api/v1/kb/docs/{id}/versions
export async function fetchKbVersions(id: string): Promise<KbVersion[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages(`/api/v1/kb/docs/${encodeURIComponent(id)}/versions`)

    return items.map(item => mapKbVersion(item, id))
  }

  await delay()

  return readMock((service.getDocument(database().db, id, currentActor())?.versions ?? []))
}

// 真实接口: GET /api/v1/kb/docs/{id}/sources
export async function fetchKbDocSources(id: string): Promise<KbDocSourceItem[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages(`/api/v1/kb/docs/${encodeURIComponent(id)}/sources`)

    return items.map(mapKbDocSource)
  }

  await delay()

  const doc = service.getDocument(database().db, id, currentActor())
  if (!doc || !doc.sourceRef)
    return readMock([])

  return readMock([{
    kind: 'ticket',
    ref: doc.sourceRef,
    rowNo: null,
    sha256: null,
    title: doc.title,
    visible: true,
  }])
}

// 真实接口: POST /api/v1/kb/compile-runs
export async function triggerKbCompileRun(input: { spaceId?: string; trigger?: 'source' | 'entity_event' | 'manual' } = {}): Promise<KbCompileRun> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/kb/compile-runs', {
      body: {
        ...(input.spaceId ? { spaceId: input.spaceId } : {}),
        trigger: input.trigger ?? 'manual',
      },
    })

    return mapKbCompileRun(payload)
  }

  await delay(); assertCan('update')

  const actor = currentActor()
  const docs = service.listDocuments(database().db, actor, input.spaceId).filter(doc => doc.status === 'published')

  return readMock({
    id: `compile-${Date.now()}`,
    runId: `compile-${Date.now()}`,
    spaceId: input.spaceId ?? null,
    status: 'finished',
    compiledCount: docs.length,
    ruleEntries: docs.map(doc => ({
      pageId: doc.id,
      spaceId: doc.spaceId,
      slug: doc.id,
      title: doc.title,
      versionNo: doc.currentVersion,
      entityType: null,
      entityId: null,
      trigger: input.trigger ?? 'manual',
      sources: [],
    })),
    triggeredBy: actor.userId,
    createdAt: actor.at,
    finishedAt: actor.at,
    trigger: input.trigger ?? 'manual',
  })
}

// 真实接口: GET /api/v1/kb/compile-runs/{id}
export async function fetchKbCompileRun(id: string): Promise<KbCompileRun | null> {
  if (isRealModule('kb')) {
    try {
      const payload = await httpRequest<Record<string, unknown>>('GET', `/api/v1/kb/compile-runs/${encodeURIComponent(id)}`)

      return mapKbCompileRun(payload)
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()

  return readMock(null)
}

// 真实接口: GET /api/v1/kb/lint-findings
export async function fetchKbLintFindings(query?: { q?: string; sort?: string }): Promise<KbLintFinding[]> {
  if (isRealModule('kb')) {
    const items = await fetchAllPages('/api/v1/kb/lint-findings', {
      ...(query?.q ? { q: query.q } : {}),
      ...(query?.sort ? { sort: query.sort } : {}),
    })

    return items.map(mapKbLintFinding)
  }

  await delay()

  return readMock([])
}

// 真实接口: POST /api/v1/kb/lint-runs
export async function triggerKbLintRun(spaceId?: string): Promise<KbLintRunSummary> {
  if (isRealModule('kb')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/kb/lint-runs', {
      body: spaceId ? { spaceId } : {},
    })

    const rawItems = Array.isArray(payload.items) ? payload.items : []
    const items = rawItems.map(mapKbLintFinding)

    return {
      applied: Boolean(payload.applied ?? true),
      checkedPages: Number(payload.checkedPages ?? 0),
      createdCount: Number(payload.createdCount ?? 0),
      fixedCount: Number(payload.fixedCount ?? 0),
      openCount: Number(payload.openCount ?? items.length),
      items,
    }
  }

  await delay(); assertCan('update')

  const docs = service.listDocuments(database().db, currentActor(), spaceId)

  return readMock({
    applied: true,
    checkedPages: docs.length,
    createdCount: 0,
    fixedCount: 0,
    openCount: 0,
    items: [],
  })
}

// 真实接口: POST /api/v1/kb/lint-findings/{id}/dismiss
export async function dismissKbLintFinding(id: string, reason = ''): Promise<KbLintFinding> {
  if (isRealModule('kb')) {
    const trimmed = reason.trim()

    const payload = await httpRequest<Record<string, unknown>>('POST', `/api/v1/kb/lint-findings/${encodeURIComponent(id)}/dismiss`, {
      body: trimmed ? { reason: trimmed } : {},
    })

    return mapKbLintFinding(payload)
  }

  await delay(); assertCan('update')

  const actor = currentActor()

  return readMock({
    id,
    findingId: id,
    spaceId: '',
    spaceName: '',
    pageId: null,
    findingKind: 'stale',
    severity: 'medium',
    message: reason,
    entityRef: reason ? { dismissReason: reason } : {},
    status: 'dismissed',
    dismissedBy: actor.userId,
    createdAt: actor.at,
    updatedAt: actor.at,
  })
}

// 真实接口: GET /api/v1/kb/entity-pages/{type}/{id}
export async function fetchKbEntityPage(type: string, id: string): Promise<KbEntityPageView | null> {
  if (isRealModule('kb')) {
    try {
      const payload = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/kb/entity-pages/${encodeURIComponent(type)}/${encodeURIComponent(id)}`,
      )

      const rawPages = Array.isArray(payload.pages) ? payload.pages : []

      const pages: KbEntityPageItem[] = rawPages.map(rawPage => {
        const page = isRecord(rawPage) ? rawPage : {}

        return {
          id: String(page.id ?? ''),
          spaceId: String(page.spaceId ?? ''),
          spaceName: String(page.spaceName ?? ''),
          slug: String(page.slug ?? ''),
          title: String(page.title ?? ''),
          status: String(page.status ?? 'draft'),
          version: Number(page.version ?? 1),
          contentMd: String(page.contentMd ?? ''),
          sources: Array.isArray(page.sources) ? page.sources.map(mapKbDocSource) : [],
          tags: Array.isArray(page.tags) ? page.tags.map(String) : [],
          updatedAt: String(page.updatedAt ?? ''),
        }
      })

      return {
        entityType: String(payload.entityType ?? type),
        entityId: String(payload.entityId ?? id),
        pages,
        total: typeof payload.total === 'number' ? payload.total : pages.length,
        graphSummary: mapKbGraph(payload.graphSummary),
      }
    }
    catch (error) {
      if (isNotFoundError(error))
        return null

      throw error
    }
  }

  await delay()

  return readMock({
    entityType: type,
    entityId: id,
    pages: [],
    total: 0,
    graphSummary: {
      nodes: [],
      edges: [],
      nodeCount: 0,
      edgeCount: 0,
    },
  })
}

// 真实接口: GET /api/v1/kb/graph
export async function fetchKbGraph(q?: string): Promise<KbGraphView> {
  if (isRealModule('kb')) {
    const trimmed = q?.trim()

    const payload = await httpRequest<Record<string, unknown>>('GET', '/api/v1/kb/graph', {
      query: trimmed ? { q: trimmed } : undefined,
    })

    return mapKbGraph(payload)
  }

  await delay()

  const actor = currentActor()
  const spaces = service.listSpaces(database().db, actor)
  const docs = service.listDocuments(database().db, actor)

  const nodes: KbGraphNode[] = [
    ...spaces.map(space => ({
      id: `space:${space.id}`,
      kind: 'space',
      label: space.name,
      spaceId: space.id,
    })),
    ...docs.map(doc => ({
      id: `page:${doc.id}`,
      kind: 'page',
      label: doc.title,
      spaceId: doc.spaceId,
      status: doc.status,
    })),
  ]

  const edges: KbGraphEdge[] = docs.map(doc => ({
    source: `space:${doc.spaceId}`,
    target: `page:${doc.id}`,
    relation: 'contains',
  }))

  return readMock({
    nodes,
    edges,
    nodeCount: nodes.length,
    edgeCount: edges.length,
  })
}

function extractNotifyItems(payload: unknown): unknown[] {
  if (Array.isArray(payload))
    return payload

  if (isRecord(payload) && Array.isArray(payload.items))
    return payload.items

  return []
}

function mapInboxType(kind: string): InboxNotification['type'] {
  const normalized = kind.toLowerCase()
  if (normalized.includes('expir') || normalized.includes('alert') || normalized.includes('warn'))
    return 'expiry'

  if (normalized.includes('review') || normalized.includes('approval'))
    return 'review'

  return 'system'
}

function resolveInboxHref(refEntity: string, refId: string): string | undefined {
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

const ENTITY_LABEL_MAP: Record<string, string> = {
  Approval: '审批单据',
  SalesOrder: '销售订单',
  PurchaseOrder: '采购订单',
  InventoryAlert: '库存预警',
  OrderException: '异常订单',
  Shipment: '头程运单',
  Batch: '商品批次',
}

function mapInboxNotification(raw: unknown, role: Role): InboxNotification {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.messageId ?? item.id ?? '')
  const kind = String(item.kind ?? item.type ?? 'system')
  const refEntity = item.refEntity ? String(item.refEntity) : ''
  const refId = item.refId ? String(item.refId) : ''

  const isRead = typeof item.isRead === 'boolean'
    ? item.isRead
    : Boolean(item.readAt) || String(item.status ?? '') === 'read'

  const kindLabel = formatNotificationKind(kind)
  const entityLabel = ENTITY_LABEL_MAP[refEntity] ?? '业务事项'
  const defaultTitle = refEntity ? `${kindLabel} · ${entityLabel}` : kindLabel
  const defaultDetail = refEntity ? `涉及${entityLabel}，请点击进入对应页面核查处理` : kindLabel

  const rawTitle = typeof item.title === 'string' ? item.title.trim() : ''

  const rawDetail = typeof item.detail === 'string'
    ? item.detail.trim()
    : (typeof item.body === 'string' ? item.body.trim() : '')

  const cleanDetail = rawDetail.replace(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi, '').trim()

  return {
    id,
    title: rawTitle && !rawTitle.includes('_') ? rawTitle : defaultTitle,
    detail: cleanDetail && !cleanDetail.startsWith(kind) ? cleanDetail : defaultDetail,
    type: mapInboxType(kind),
    href: typeof item.href === 'string' ? item.href : resolveInboxHref(refEntity, refId),
    at: String(item.createdAt ?? item.at ?? ''),
    isRead,
    role,
  }
}

// 真实接口: GET /api/v1/notify/messages
export async function fetchInboxNotifications(): Promise<InboxNotification[]> {
  if (isRealModule('notify')) {
    const session = useSessionStore()

    const payload = await httpRequest<unknown>('GET', '/api/v1/notify/messages', {
      query: { pageSize: 200 },
    })

    const role = session.realRoles[0] ?? session.role

    return extractNotifyItems(payload).map(item => mapInboxNotification(item, role))
  }

  await delay()

  const result = service.listNotifications(database().db, currentActor())

  database().persist()

  return readMock(result)
}

// 真实接口: POST /api/v1/notify/messages/{id}/read
export async function markInboxNotificationRead(id: string): Promise<InboxNotification> {
  if (isRealModule('notify')) {
    const session = useSessionStore()

    const payload = await httpRequest<unknown>('POST', `/api/v1/notify/messages/${encodeURIComponent(id)}/read`, {
      body: {},
    })

    const data = isRecord(payload) ? payload : {}
    const role = session.realRoles[0] ?? session.role

    return mapInboxNotification({
      ...data,
      messageId: data.id ?? id,
      status: data.status ?? 'read',
      isRead: String(data.status ?? 'read') === 'read',
    }, role)
  }

  await delay()

  const result = service.markNotificationRead(database().db, id, currentActor())

  database().persist()

  return readMock(result)
}
