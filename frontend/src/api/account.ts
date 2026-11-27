import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay } from '@/api/mock-client'
import { changePassword as changePasswordService, listTokens } from '@/mocks/services/crm-admin'
import { FlowError } from '@/mocks/services/errors'
import type { AccountSession, AccountToken } from '@/types/crm-admin'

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

function mapAccountToken(raw: unknown): AccountToken {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? ''),
    name: String(item.name ?? ''),
    prefix: String(item.prefix ?? 'cerp_'),
    createdAt: String(item.createdAt ?? ''),
    lastUsedAt: item.lastUsedAt ? String(item.lastUsedAt) : null,
    revoked: Boolean(item.revokedAt ?? item.revoked),
    ownerUserId: String(item.ownerUserId ?? ''),
  }
}

function mapAccountSession(raw: unknown): AccountSession & Record<string, unknown> {
  const item = isRecord(raw) ? raw : {}
  const current = Boolean(item.current)
  const revokedAt = item.revokedAt ? String(item.revokedAt) : null

  return {
    id: String(item.id ?? ''),
    device: String(item.device ?? (current ? '当前浏览器会话' : 'Web 会话')),
    location: String(item.location ?? (revokedAt ? '已吊销' : '在线会话')),
    ip: String(item.ip ?? String(item.id ?? '').slice(0, 8)),
    lastSeenAt: String(item.lastSeenAt ?? item.createdAt ?? ''),
    current,
  }
}

// 真实接口: GET /api/v1/account/tokens
export async function fetchTokens() {
  if (isRealModule('auth')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/account/tokens')

    return extractItems(payload).map(mapAccountToken)
  }

  await delay()

  const actor = assertPermission('user:read')

  return listTokens(database().db, actor)
}

// 真实接口: GET /api/v1/account/sessions
export async function fetchSessions(): Promise<Array<AccountSession & Record<string, unknown>>> {
  if (isRealModule('auth')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/account/sessions')

    return extractItems(payload).map(mapAccountSession)
  }

  await delay()
  assertPermission('user:read')

  return (database().db.accountSessions ?? []) as Array<AccountSession & Record<string, unknown>>
}

// 真实接口: GET /api/v1/account/profile
export async function fetchProfile(): Promise<Record<string, string>> {
  if (isRealModule('auth')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/account/profile')
    const first = extractItems(payload)[0]
    const record = isRecord(first) ? first : (isRecord(payload) ? payload : {})
    const displayName = String(record.displayName ?? record.username ?? '')
    const username = String(record.username ?? '')
    const locale = String(record.locale ?? 'zh-CN')
    const timezone = String(record.timezone ?? 'Asia/Shanghai')

    return {
      name: displayName,
      email: username,
      title: locale,
      timezone,
      userId: String(record.userId ?? ''),
      username,
      displayName,
      locale,
    }
  }

  await delay()
  assertPermission('user:read')

  return { name: '演示用户', email: 'demo@northwind.example', title: '跨境业务运营', timezone: 'Asia/Shanghai' }
}

// 真实接口: POST /api/v1/account/tokens
export async function createAccountToken(name: string) {
  if (isRealModule('auth')) {
    const payload = await httpRequest<Record<string, unknown>>('POST', '/api/v1/account/tokens', {
      body: { name },
    })

    const plainToken = String(payload.token ?? '')

    const token: AccountToken = {
      id: String(payload.id ?? ''),
      name: String(payload.name ?? name),
      prefix: 'cerp_',
      createdAt: new Date().toISOString(),
      lastUsedAt: null,
      revoked: false,
      ownerUserId: '',
    }

    return {
      token,
      secret: plainToken,
    }
  }

  await delay()

  const actor = assertPermission('user:write')

  return database().createToken(name, actor)
}

// 真实接口: POST /api/v1/account/tokens/{id}/revoke
export async function revokeAccountToken(id: string) {
  if (isRealModule('auth')) {
    return httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/account/tokens/${encodeURIComponent(id)}/revoke`,
      { body: {} },
    )
  }

  await delay()

  const actor = assertPermission('user:write')

  return database().revokeToken(id, actor)
}

// 真实接口: POST /api/v1/account/password
export async function changePassword(input?: { currentPassword: string; newPassword: string }) {
  if (isRealModule('auth')) {
    if (!input || !input.currentPassword || !input.newPassword) {
      throw new FlowError('请输入当前密码和新密码', {
        code: 'VALIDATION_FAILED',
        status: 400,
      })
    }

    await httpRequest<Record<string, unknown>>('POST', '/api/v1/account/password', {
      body: {
        currentPassword: input.currentPassword,
        newPassword: input.newPassword,
      },
    })

    return
  }

  await delay()

  const actor = assertPermission('user:write')

  changePasswordService(database().db, actor)
  database().persist()
}
