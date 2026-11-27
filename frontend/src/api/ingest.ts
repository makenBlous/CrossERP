import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, delay } from '@/api/mock-client'

export interface IngestPageQuery {
  page?: number
  pageSize?: number
  q?: string
  sort?: string
}

export interface IngestPageResponse<T> {
  items: T[]
  page: number
  pageSize: number
  total: number
}

export interface IngestBatchCounts {
  landed: number
  valid: number
  duplicate: number
  quarantined: number
  projected: number
}

export interface IngestBatchItem {
  id: string
  source: string
  kind: string
  status: string
  fileSha256: string
  mappingRuleVersion: string
  counts: IngestBatchCounts
  supersedes: string | null
  createdBy: string | null
  onBehalfOf: string | null
  createdAt: string
  version: number
}

export interface IngestRawRecordItem {
  id: string
  batchId: string
  rowNo: number
  payload: Record<string, unknown>
  sha256: string
  receivedAt: string
}

export interface IngestCleansingIssueItem {
  id: string
  batchId: string
  rowNo: number
  kind: string
  field: string | null
  message: string
  suggestion: Record<string, unknown> | null
  status: string
  handler: string | null
  agentAttempts: number
  assigneeUserId: string | null
  moneyImpact: boolean
  version: number
  resolution: Record<string, unknown> | null
  escalation: Record<string, unknown> | null
  createdAt: string
  updatedAt: string | null
}

export interface ResolveIngestIssueInput {
  decision: 'mapping' | 'duplicate' | 'ignore'
  reason?: string | null
  mapping?: Record<string, unknown> | null
  expectedVersion: number
}

export interface EscalateIngestIssueInput {
  reason?: string | null
  attempts?: unknown[]
  evidence?: unknown[]
  suggestion?: unknown
  expectedVersion: number
}

export interface ProjectIngestBatchInput {
  expectedVersion?: number | null
}

export interface SupersedeIngestBatchInput {
  newBatchId: string
  expectedVersion?: number | null
}

export interface MappingRuleBodyPayload {
  columns?: Record<string, string>
  required?: string[]
  amountFields?: string[]
  periodField?: string | null
  directionField?: string | null
}

export interface IngestMappingRuleItem {
  id: string
  ruleKey: string
  kind: string
  version: string
  ruleVersion: string
  body: Record<string, unknown>
  status: string
  verified: boolean
  createdAt: string
  updatedAt: string | null
}

export interface SaveIngestMappingRuleInput {
  expectedVersion: number
  body: MappingRuleBodyPayload
}

export interface DedupCandidateItem {
  candidateId: string
  entityType: string
  ids: string[]
  reason: string
  confidence: string
  status: string
  version: number
  createdAt: string
  updatedAt: string
  provenance: Record<string, unknown>
  mergedTargetId: string | null
}

export interface MergeDedupCandidateInput {
  expectedVersion: number
  targetId: string
}

export interface EntityVersionItem {
  id: string
  entityType: string
  entityId: string
  version: number
  at: string
  actorType: string
  actorId: string | null
  onBehalfOf: string | null
  delegationId: string | null
  actionId: string | null
  batchId: string | null
  ruleVersion: string | null
  diff: Record<string, unknown> | null
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  auditLogId: string | null
}

export interface EntityLineageNode {
  id: string
  kind: string
  label: string
  visible: boolean
}

export interface EntityLineageEdge {
  from: string
  to: string
  via: string
}

export interface EntityLineage {
  entity: {
    type: string
    id: string
  }
  nodes: EntityLineageNode[]
  edges: EntityLineageEdge[]
}

export type IngestActionResult = Record<string, unknown>

function isProvenanceRealMode(): boolean {
  return isRealModule('ingest') || isRealModule('catalog')
}

function toPageQuery(params?: IngestPageQuery): Record<string, string | number | undefined> {
  return {
    page: params?.page,
    pageSize: params?.pageSize,
    q: params?.q,
    sort: params?.sort,
  }
}

function emptyPage<T>(params?: IngestPageQuery): IngestPageResponse<T> {
  return {
    items: [],
    page: params?.page ?? 1,
    pageSize: params?.pageSize ?? 50,
    total: 0,
  }
}

// 真实接口: GET /api/v1/ingest/batches
export async function fetchIngestBatches(
  params?: IngestPageQuery,
): Promise<IngestPageResponse<IngestBatchItem>> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestPageResponse<IngestBatchItem>>('GET', '/api/v1/ingest/batches', {
      query: toPageQuery(params),
    })
  }

  await delay()
  assertPermission('integration:read')

  return emptyPage<IngestBatchItem>(params)
}

// 真实接口: GET /api/v1/ingest/batches/{id}
export async function fetchIngestBatch(id: string): Promise<IngestBatchItem> {
  if (isRealModule('ingest'))
    return httpRequest<IngestBatchItem>('GET', `/api/v1/ingest/batches/${encodeURIComponent(id)}`)

  await delay()
  assertPermission('integration:read')

  return {
    id,
    source: 'file',
    kind: 'mock',
    status: 'landed',
    fileSha256: '',
    mappingRuleVersion: 'v1',
    counts: {
      landed: 0,
      valid: 0,
      duplicate: 0,
      quarantined: 0,
      projected: 0,
    },
    supersedes: null,
    createdBy: null,
    onBehalfOf: null,
    createdAt: new Date(0).toISOString(),
    version: 1,
  }
}

// 真实接口: GET /api/v1/ingest/batches/{id}/raw-records
export async function fetchIngestRawRecords(
  id: string,
  params?: IngestPageQuery,
): Promise<IngestPageResponse<IngestRawRecordItem>> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestPageResponse<IngestRawRecordItem>>(
      'GET',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/raw-records`,
      { query: toPageQuery(params) },
    )
  }

  await delay()
  assertPermission('integration:read')

  return emptyPage<IngestRawRecordItem>(params)
}

// 真实接口: GET /api/v1/ingest/batches/{id}/issues
export async function fetchIngestIssues(
  id: string,
  params?: IngestPageQuery,
): Promise<IngestPageResponse<IngestCleansingIssueItem>> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestPageResponse<IngestCleansingIssueItem>>(
      'GET',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/issues`,
      { query: toPageQuery(params) },
    )
  }

  await delay()
  assertPermission('integration:read')

  return emptyPage<IngestCleansingIssueItem>(params)
}

// 真实接口: POST /api/v1/ingest/batches/{id}/issues/{issueId}/resolve
export async function resolveIngestIssue(
  id: string,
  issueId: string,
  body: ResolveIngestIssueInput,
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'POST',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/issues/${encodeURIComponent(issueId)}/resolve`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:import')

  return {
    id: issueId,
    status: body.decision === 'ignore' ? 'ignored' : 'resolved',
    decision: body.decision,
    version: body.expectedVersion + 1,
  }
}

// 真实接口: POST /api/v1/ingest/batches/{id}/issues/{issueId}/escalate
export async function escalateIngestIssue(
  id: string,
  issueId: string,
  body: EscalateIngestIssueInput,
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'POST',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/issues/${encodeURIComponent(issueId)}/escalate`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:import')

  return {
    id: issueId,
    status: 'escalated',
    version: body.expectedVersion + 1,
  }
}

// 真实接口: POST /api/v1/ingest/batches/{id}/project
export async function projectIngestBatch(
  id: string,
  body: ProjectIngestBatchInput = {},
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'POST',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/project`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:import')

  return {
    id,
    status: 'projected',
    version: (body.expectedVersion ?? 1) + 1,
  }
}

// 真实接口: POST /api/v1/ingest/batches/{id}/supersede
export async function supersedeIngestBatch(
  id: string,
  body: SupersedeIngestBatchInput,
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'POST',
      `/api/v1/ingest/batches/${encodeURIComponent(id)}/supersede`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:import')

  return {
    id,
    status: 'superseded',
    newBatchId: body.newBatchId,
    version: (body.expectedVersion ?? 1) + 1,
  }
}

// 真实接口: GET /api/v1/ingest/mapping-rules
export async function fetchIngestMappingRules(
  params?: IngestPageQuery,
): Promise<IngestPageResponse<IngestMappingRuleItem>> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestPageResponse<IngestMappingRuleItem>>('GET', '/api/v1/ingest/mapping-rules', {
      query: toPageQuery(params),
    })
  }

  await delay()
  assertPermission('integration:read')

  return emptyPage<IngestMappingRuleItem>(params)
}

// 真实接口: PUT /api/v1/ingest/mapping-rules/{id}
export async function saveIngestMappingRule(
  id: string,
  body: SaveIngestMappingRuleInput,
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'PUT',
      `/api/v1/ingest/mapping-rules/${encodeURIComponent(id)}`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:write')

  return {
    id,
    status: 'active',
    version: 1,
    verified: false,
  }
}

// 真实接口: GET /api/v1/ingest/dedup-candidates
export async function fetchDedupCandidates(
  params?: IngestPageQuery,
): Promise<IngestPageResponse<DedupCandidateItem>> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestPageResponse<DedupCandidateItem>>('GET', '/api/v1/ingest/dedup-candidates', {
      query: toPageQuery(params),
    })
  }

  await delay()
  assertPermission('integration:read')

  return emptyPage<DedupCandidateItem>(params)
}

// 真实接口: POST /api/v1/ingest/dedup-candidates/{id}/merge
export async function mergeDedupCandidate(
  id: string,
  body: MergeDedupCandidateInput,
): Promise<IngestActionResult> {
  if (isRealModule('ingest')) {
    return httpRequest<IngestActionResult>(
      'POST',
      `/api/v1/ingest/dedup-candidates/${encodeURIComponent(id)}/merge`,
      { body },
    )
  }

  await delay()
  assertPermission('integration:write')

  return {
    candidateId: id,
    canonicalId: body.targetId,
    status: 'merged',
    version: body.expectedVersion + 1,
  }
}

// 真实接口: GET /api/v1/entities/{type}/{id}/versions
export async function fetchEntityVersions(
  type: string,
  id: string,
  params?: IngestPageQuery,
): Promise<IngestPageResponse<EntityVersionItem>> {
  if (isProvenanceRealMode()) {
    return httpRequest<IngestPageResponse<EntityVersionItem>>(
      'GET',
      `/api/v1/entities/${encodeURIComponent(type)}/${encodeURIComponent(id)}/versions`,
      { query: toPageQuery(params) },
    )
  }

  await delay()

  return emptyPage<EntityVersionItem>(params)
}

// 真实接口: GET /api/v1/entities/{type}/{id}/versions/{version}
export async function fetchEntityVersion(
  type: string,
  id: string,
  version: number,
): Promise<EntityVersionItem> {
  if (isProvenanceRealMode()) {
    return httpRequest<EntityVersionItem>(
      'GET',
      `/api/v1/entities/${encodeURIComponent(type)}/${encodeURIComponent(id)}/versions/${encodeURIComponent(String(version))}`,
    )
  }

  await delay()

  return {
    id: `${type}:${id}:v${version}`,
    entityType: type,
    entityId: id,
    version,
    at: new Date(0).toISOString(),
    actorType: 'human',
    actorId: null,
    onBehalfOf: null,
    delegationId: null,
    actionId: null,
    batchId: null,
    ruleVersion: null,
    diff: null,
    before: null,
    after: null,
    auditLogId: null,
  }
}

// 真实接口: GET /api/v1/entities/{type}/{id}/lineage
export async function fetchEntityLineage(type: string, id: string): Promise<EntityLineage> {
  if (isProvenanceRealMode()) {
    return httpRequest<EntityLineage>(
      'GET',
      `/api/v1/entities/${encodeURIComponent(type)}/${encodeURIComponent(id)}/lineage`,
    )
  }

  await delay()

  return {
    entity: {
      type,
      id,
    },
    nodes: [
      {
        id: `${type}:${id}`,
        kind: 'entity',
        label: type,
        visible: true,
      },
    ],
    edges: [],
  }
}
