/* eslint-disable max-statements-per-line */
import { httpRequest, isRealModule } from '@/api/http'
import { assertCan, currentActor, database, delay, readMock } from '@/api/mock-client'
import * as service from '@/mocks/services/gap-e'
import { useSessionStore } from '@/stores/session'
import type { Role } from '@/types/domain'
import type { EmployeeFile, InboxNotification, KbAccessLog, KbDocument, KbExpiryItem, KbFolder, KbQaItem, KbReviewItem, KbSearchResult, KbSpace, KbSpaceMember, KbVersion, OnboardingAnswer, OnboardingChecklistItem } from '@/types/gap-e'

// 未来: GET /api/v1/kb/spaces
export async function fetchKbSpaces(): Promise<KbSpace[]> {
  await delay()

  return readMock(service.listSpaces(database().db, currentActor()))
}

// 未来: GET /api/v1/kb/spaces/{id}
export async function fetchKbSpace(id: string): Promise<KbSpace | null> {
  await delay()

  return readMock(service.getSpace(database().db, id, currentActor()))
}

// 未来: GET /api/v1/kb/docs
export async function fetchKbDocuments(spaceId?: string): Promise<KbDocument[]> {
  await delay()

  return readMock(service.listDocuments(database().db, currentActor(), spaceId))
}

// 未来: GET /api/v1/kb/docs/{id}
export async function fetchKbDocument(id: string): Promise<KbDocument | null> {
  await delay()

  return readMock(service.getDocument(database().db, id, currentActor()))
}

// 未来: GET /api/v1/kb/search
export async function searchKb(query: string): Promise<KbSearchResult[]> {
  await delay()

  return readMock(service.search(database().db, query, currentActor()))
}

// 未来: POST /api/v1/kb/docs
export async function createKbDocument(input: Pick<KbDocument, 'title' | 'content' | 'kind' | 'spaceId' | 'tags' | 'expiresOn'>): Promise<KbDocument> {
  await delay(); assertCan('create')

  const result = service.createDocument(database().db, input, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/docs/{id}/submit
export async function submitKbDocument(id: string): Promise<KbDocument> {
  await delay(); assertCan('update')

  const result = service.submitDocument(database().db, id, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/docs/{id}/versions
export async function createKbVersion(id: string, content: string): Promise<KbDocument> {
  await delay(); assertCan('update')

  const result = service.addVersion(database().db, id, content, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/docs/{id}/archive
export async function archiveKbDocument(id: string): Promise<KbDocument> {
  await delay(); assertCan('update')

  const result = service.archiveDocument(database().db, id, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: GET /api/v1/kb/reviews
export async function fetchKbReviews(): Promise<KbReviewItem[]> {
  await delay()

  return readMock(service.listReviews(database().db, currentActor()))
}

// 未来: POST /api/v1/kb/reviews/{id}/decide
export async function decideKbReview(id: string, decision: 'approve' | 'reject', reason = ''): Promise<KbReviewItem> {
  await delay(); assertCan('approve')

  const result = service.decideReview(database().db, id, decision, reason, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/qa/suggest
export async function suggestKbQa(ticketId: string): Promise<KbQaItem> {
  await delay(); assertCan('suggest')

  const result = service.suggestQa(database().db, ticketId, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: GET /api/v1/kb/qa
export async function fetchKbQa(): Promise<KbQaItem[]> {
  await delay()

  return readMock(service.listQa(database().db, currentActor()))
}

// 未来: GET /api/v1/kb/expiring
export async function fetchKbExpiring(): Promise<KbExpiryItem[]> {
  await delay()

  return readMock(service.listExpiring(database().db, currentActor()))
}

// 未来: POST /api/v1/kb/index/rebuild
export async function rebuildKbIndex(): Promise<number> {
  await delay(); assertCan('update')

  const result = service.rebuildIndex(database().db, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: GET /api/v1/audit/logs?category=kb_sensitive
export async function fetchKbAccessLogs(): Promise<KbAccessLog[]> {
  await delay()

  return readMock(service.listAccessLogs(database().db, currentActor()))
}

// 未来: PUT /api/v1/kb/spaces/{id}/acl
export async function setKbSpaceFinanceOnly(id: string, financeOnly: boolean): Promise<KbSpace | null> {
  await delay(); assertCan('update')

  const result = service.setSpaceFinanceOnly(database().db, id, financeOnly, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/spaces/{id}/folders
export async function createKbFolder(spaceId: string, name: string): Promise<KbFolder> {
  await delay(); assertCan('update')

  const result = service.addFolder(database().db, spaceId, name, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: PATCH /api/v1/kb/folders/{id}
export async function renameKbFolder(id: string, name: string): Promise<KbFolder> {
  await delay(); assertCan('update')

  const result = service.renameFolder(database().db, id, name, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: PUT /api/v1/kb/spaces/{id}/members
export async function saveKbSpaceMembers(spaceId: string, members: KbSpaceMember[], visibleRoles: KbSpace['visibleRoles']): Promise<KbSpace> {
  await delay(); assertCan('update')

  const result = service.saveSpaceMembers(database().db, spaceId, members, visibleRoles, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/docs/{id}/attachments
export async function uploadKbAttachment(documentId: string, file: File): Promise<KbDocument> {
  await delay(); assertCan('update')

  const actor = currentActor()

  service.addDocumentAttachment(database().db, documentId, { fileName: file.name, contentType: file.type || 'application/octet-stream', size: `${Math.max(1, Math.ceil(file.size / 1024))} KB` }, actor)

  const result = service.getDocument(database().db, documentId, actor)

  database().persist()

  return readMock(result!)
}

// 未来: GET /api/v1/kb/personal/{employeeId}
export async function fetchEmployeeFiles(employeeId: string): Promise<EmployeeFile[]> {
  await delay()

  return readMock(service.listEmployeeFiles(database().db, employeeId, currentActor()))
}

// 未来: POST /api/v1/kb/personal/{employeeId}/files/{id}/download
export async function downloadEmployeeFile(employeeId: string, id: string): Promise<EmployeeFile> {
  await delay()

  const result = service.downloadEmployeeFile(database().db, id, employeeId, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/kb/personal/{employeeId}/files
export async function uploadEmployeeFile(employeeId: string, file: File, kind: EmployeeFile['kind']): Promise<EmployeeFile> {
  await delay(); assertCan('update')

  const result = service.uploadEmployeeFile(database().db, employeeId, { name: file.name, kind, size: `${Math.max(1, Math.ceil(file.size / 1024))} KB`, contentType: file.type || 'application/octet-stream' }, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: GET /api/v1/onboarding/me
export async function fetchOnboarding(roleId: string): Promise<OnboardingChecklistItem[]> {
  await delay()

  return readMock(service.listOnboarding(database().db, roleId))
}

// 未来: PUT /api/v1/onboarding/checklists/{id}
export async function saveOnboarding(item: OnboardingChecklistItem): Promise<OnboardingChecklistItem> {
  await delay()

  const result = service.saveOnboardingItem(database().db, item, currentActor())

  database().persist()

  return readMock(result)
}

// 未来: POST /api/v1/onboarding/ask
export async function askOnboarding(question: string): Promise<OnboardingAnswer> {
  await delay()

  return readMock(service.askKnowledge(database().db, question, currentActor()))
}

// 未来: GET /api/v1/kb/docs/{id}/versions
export async function fetchKbVersions(id: string): Promise<KbVersion[]> {
  await delay()

  return readMock((service.getDocument(database().db, id, currentActor())?.versions ?? []))
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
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

function mapInboxNotification(raw: unknown, role: Role): InboxNotification {
  const item = isRecord(raw) ? raw : {}
  const id = String(item.messageId ?? item.id ?? '')
  const kind = String(item.kind ?? item.type ?? 'system')
  const refEntity = item.refEntity ? String(item.refEntity) : ''
  const refId = item.refId ? String(item.refId) : ''

  const isRead = typeof item.isRead === 'boolean'
    ? item.isRead
    : Boolean(item.readAt) || String(item.status ?? '') === 'read'

  const defaultTitle = refEntity && refId ? `${kind} · ${refEntity}` : (kind || '站内消息')
  const defaultDetail = [refEntity, refId].filter(Boolean).join(' / ') || kind

  return {
    id,
    title: String(item.title ?? defaultTitle),
    detail: String(item.detail ?? item.body ?? defaultDetail),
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
