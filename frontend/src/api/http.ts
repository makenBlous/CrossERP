import { FlowError } from '@/mocks/services/errors'

export type RealModuleKey =
  | 'auth'
  | 'platform'
  | 'iam'
  | 'audit'
  | 'approvals'
  | 'catalog'
  | 'ingest'
  | 'finance'
  | 'sales'
  | 'inv'
  | 'proc'
  | 'logi'
  | 'notify'
  | 'dash'
  | 'reports'
  | 'gl'
  | 'tax'
  | 'exp'
  | 'twin'
  | 'agent'
  | 'kb'
  | 'integ'
  | 'hr'
  | 'office'
  | 'crm'
  | 'ads'
  | 'channels'

export const STAGE2_REAL_MODULES: readonly RealModuleKey[] = [
  'auth',
  'platform',
  'iam',
  'audit',
  'approvals',
  'catalog',
  'ingest',
  'finance',
]

export const STAGE4_REAL_MODULES: readonly RealModuleKey[] = [
  ...STAGE2_REAL_MODULES,
  'sales',
  'inv',
  'proc',
  'logi',
  'notify',
  'dash',
  'reports',
]

export const STAGE6_REAL_MODULES: readonly RealModuleKey[] = [
  ...STAGE4_REAL_MODULES,
  'gl',
  'tax',
  'exp',
  'twin',
]

export const STAGE9_REAL_MODULES: readonly RealModuleKey[] = [
  ...STAGE6_REAL_MODULES,
  'agent',
  'kb',
  'integ',
]

export const STAGE11_REAL_MODULES: readonly RealModuleKey[] = [
  ...STAGE9_REAL_MODULES,
  'hr',
  'office',
  'crm',
  'ads',
  'channels',
]

export interface HttpRequestOptions {
  body?: unknown
  formData?: FormData
  query?: Record<string, string | number | boolean | undefined | null>
  idempotencyKey?: string
  signal?: AbortSignal
  skipAuthRedirect?: boolean
  headers?: Record<string, string>
}

interface BackendErrorPayload {
  code?: unknown
  message?: unknown
  details?: unknown
  requestId?: unknown
}

let csrfTokenCache: string | null = null
let unauthorizedHandler: (() => void) | null = null
const pendingControllers = new Set<AbortController>()

/** 判断指定模块是否启用真实后端 /api/v1 接口。 */
export function isRealModule(moduleKey: RealModuleKey): boolean {
  const apiMode = import.meta.env?.VITE_API_MODE
  if (apiMode !== 'real')
    return false

  const rawModules = import.meta.env?.VITE_API_REAL_MODULES
  if (typeof rawModules === 'string' && rawModules.trim().length > 0) {
    const enabled = rawModules
      .split(',')
      .map(item => item.trim())
      .filter(item => item.length > 0)

    return enabled.includes(moduleKey)
  }

  return STAGE11_REAL_MODULES.includes(moduleKey)
}

/** 缓存服务端返回的 CSRF 令牌（供 Cookie 不可直接读取场景回退）。 */
export function setCsrfTokenCache(token: string | null): void {
  csrfTokenCache = token && token.length > 0 ? token : null
}

/** 优先读取 document.cookie 中的 crosserp_csrf，不存在时回读内存缓存。 */
export function getCsrfToken(): string | null {
  if (typeof document !== 'undefined' && typeof document.cookie === 'string') {
    const pairs = document.cookie.split(';')
    for (const pair of pairs) {
      const idx = pair.indexOf('=')
      if (idx <= 0)
        continue

      const name = pair.slice(0, idx).trim()
      if (name !== 'crosserp_csrf')
        continue

      const rawValue = pair.slice(idx + 1).trim()
      if (rawValue.length === 0)
        break

      try {
        return decodeURIComponent(rawValue)
      }
      catch {
        return rawValue
      }
    }
  }

  return csrfTokenCache
}

/** 注册 401 未授权全局回调，由会话 store 注入以避免循环导入。 */
export function registerUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

/** 中止全部进行中的 HTTP 请求并清空追踪集合。 */
export function abortAllPendingRequests(): void {
  const controllers = [...pendingControllers]

  pendingControllers.clear()

  for (const controller of controllers)
    controller.abort()
}

function generateUuidV4(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
    return crypto.randomUUID()

  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes)
  }
  else {
    for (let i = 0; i < bytes.length; i += 1)
      bytes[i] = Math.floor(Math.random() * 256)
  }

  bytes[6] = (bytes[6] & 0x0F) | 0x40
  bytes[8] = (bytes[8] & 0x3F) | 0x80

  const hex = [...bytes].map(b => b.toString(16).padStart(2, '0')).join('')

  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function buildRequestUrl(
  path: string,
  query?: Record<string, string | number | boolean | undefined | null>,
): string {
  const rawBase = import.meta.env?.VITE_API_BASE_URL
  const base = typeof rawBase === 'string' ? rawBase.replace(/\/+$/, '') : ''
  const normalizedPath = path.startsWith('/') ? path : `/${path}`
  const fullPath = `${base}${normalizedPath}`

  if (!query)
    return fullPath

  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null)
      params.append(key, String(value))
  }

  const queryString = params.toString()

  return queryString.length > 0 ? `${fullPath}?${queryString}` : fullPath
}

function defaultLoginHref(): string {
  const rawBase = import.meta.env?.BASE_URL
  const base = typeof rawBase === 'string' && rawBase.length > 0 ? rawBase : '/'

  return `${base.endsWith('/') ? base : `${base}/`}login`
}

function parseErrorPayload(rawText: string): BackendErrorPayload | null {
  if (rawText.trim().length === 0)
    return null

  try {
    const parsed: unknown = JSON.parse(rawText)
    if (typeof parsed === 'object' && parsed !== null)
      return parsed as BackendErrorPayload

    return null
  }
  catch {
    return null
  }
}

function buildFlowError(status: number, statusText: string, rawText: string): FlowError {
  const payload = parseErrorPayload(rawText)
  const fallbackMessage = statusText.length > 0 ? statusText : `请求失败 (${status})`

  const message = typeof payload?.message === 'string' && payload.message.length > 0
    ? payload.message
    : fallbackMessage

  return new FlowError(message, {
    code: typeof payload?.code === 'string' ? payload.code : undefined,
    status,
    details: payload?.details,
    requestId: typeof payload?.requestId === 'string' ? payload.requestId : undefined,
  })
}

/**
 * 统一 HTTP 请求客户端：
 * - 自动携带 Cookie 与写请求 CSRF 令牌；
 * - POST 请求强制注入 Idempotency-Key；
 * - 统一解析后端错误为 FlowError，并在 401 时中止在途请求与跳转登录。
 */
export async function httpRequest<T>(
  method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
  path: string,
  options: HttpRequestOptions = {},
): Promise<T> {
  const controller = new AbortController()

  pendingControllers.add(controller)

  const externalSignal = options.signal

  const handleExternalAbort = () => {
    controller.abort()
  }

  if (externalSignal) {
    if (externalSignal.aborted)
      controller.abort()
    else
      externalSignal.addEventListener('abort', handleExternalAbort, { once: true })
  }

  try {
    const headers: Record<string, string> = {
      Accept: 'application/json',
      ...options.headers,
    }

    if (method !== 'GET') {
      const csrfToken = getCsrfToken()
      if (csrfToken !== null && csrfToken.length > 0)
        headers['X-CSRF-Token'] = csrfToken
    }

    if (method === 'POST') {
      const idempotencyKey = options.idempotencyKey && options.idempotencyKey.length > 0
        ? options.idempotencyKey
        : generateUuidV4()

      headers['Idempotency-Key'] = idempotencyKey
    }

    let requestBody: BodyInit | undefined
    if (options.formData !== undefined) {
      requestBody = options.formData
    }
    else if (options.body !== undefined) {
      if (!('Content-Type' in headers) && !('content-type' in headers))
        headers['Content-Type'] = 'application/json'

      requestBody = JSON.stringify(options.body)
    }

    const response = await fetch(buildRequestUrl(path, options.query), {
      method,
      credentials: 'include',
      headers,
      body: requestBody,
      signal: controller.signal,
    })

    const rawText = await response.text()

    if (!response.ok) {
      const flowError = buildFlowError(response.status, response.statusText, rawText)

      if (response.status === 401 && !options.skipAuthRedirect) {
        abortAllPendingRequests()
        if (unauthorizedHandler)
          unauthorizedHandler()
        else if (typeof window !== 'undefined')
          window.location.replace(defaultLoginHref())
      }

      throw flowError
    }

    if (response.status === 204 || rawText.trim().length === 0)
      return undefined as T

    const contentType = response.headers.get('content-type')
    if (contentType && !contentType.includes('application/json'))
      return rawText as unknown as T

    return JSON.parse(rawText) as T
  }
  finally {
    pendingControllers.delete(controller)
    if (externalSignal)
      externalSignal.removeEventListener('abort', handleExternalAbort)
  }
}
