import type { AgentAdapter, AgentCard, AgentPageContext, AgentPart } from '@/agent/adapter'
import { getCsrfToken, httpRequest } from '@/api/http'
import { FlowError } from '@/mocks/services/errors'
import { useSessionStore } from '@/stores/session'

interface SseEventBlock {
  event: string
  data: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function generateIdempotencyKey(): string {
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

function buildAgentEndpointUrl(path: string): string {
  const rawBase = import.meta.env?.VITE_API_BASE_URL
  const base = typeof rawBase === 'string' ? rawBase.replace(/\/+$/, '') : ''
  const normalizedPath = path.startsWith('/') ? path : `/${path}`

  return `${base}${normalizedPath}`
}

function parseJsonObject(raw: string): Record<string, unknown> | null {
  const trimmed = raw.trim()
  if (!trimmed || trimmed === '[DONE]')
    return null

  try {
    const parsed: unknown = JSON.parse(trimmed)

    return isRecord(parsed) ? parsed : null
  }
  catch {
    return null
  }
}

function buildResponseError(status: number, statusText: string, rawText: string): FlowError {
  const payload = parseJsonObject(rawText)
  const fallback = statusText.length > 0 ? statusText : `请求失败 (${status})`

  const message = typeof payload?.message === 'string' && payload.message.length > 0
    ? payload.message
    : fallback

  return new FlowError(message, {
    code: typeof payload?.code === 'string' ? payload.code : undefined,
    status,
    details: payload?.details,
    requestId: typeof payload?.requestId === 'string' ? payload.requestId : undefined,
  })
}

function parseSseBlock(blockText: string): SseEventBlock | null {
  const lines = blockText.split(/\r?\n/)
  let eventName = 'message'
  const dataLines: string[] = []

  for (const line of lines) {
    if (!line || line.startsWith(':'))
      continue

    if (line.startsWith('event:')) {
      eventName = line.slice(6).trim()
    }
    else if (line.startsWith('data:')) {
      const value = line.slice(5)

      dataLines.push(value.startsWith(' ') ? value.slice(1) : value)
    }
  }

  if (dataLines.length === 0)
    return null

  return {
    event: eventName,
    data: dataLines.join('\n'),
  }
}

function buildCitationsCard(rawCitations: unknown, locale: AgentPageContext['locale']): AgentCard | null {
  if (!Array.isArray(rawCitations))
    return null

  const items = rawCitations.filter(isRecord)
  if (items.length === 0)
    return null

  return {
    kind: 'query',
    title: locale === 'en' ? 'Sources & Citations' : '数据引用与出处',
    lines: items.map((citation, index) => ({
      label: String(citation.source ?? citation.table ?? citation.title ?? `#${index + 1}`),
      value: String(citation.label ?? citation.summary ?? citation.refId ?? citation.id ?? JSON.stringify(citation)),
    })),
    evidence: items.map(citation => ({
      label: String(citation.label ?? citation.title ?? citation.source ?? '引用'),
      href: typeof citation.href === 'string' ? citation.href : undefined,
      recordId: typeof citation.recordId === 'string'
        ? citation.recordId
        : (typeof citation.id === 'string' ? citation.id : undefined),
    })),
  }
}

function emitCardIfPresent(
  payload: Record<string, unknown>,
  locale: AgentPageContext['locale'],
  emit: (part: AgentPart) => void,
) {
  if (isRecord(payload.card)) {
    emit({ kind: 'card', card: payload.card as unknown as AgentCard })

    return
  }

  const citationsCard = buildCitationsCard(payload.citations, locale)
  if (citationsCard)
    emit({ kind: 'card', card: citationsCard })
}

export class HttpAgentAdapter implements AgentAdapter {
  private threadId: string | null = null
  private threadOwnerId: string | null = null

  private async ensureThreadId(
    context: AgentPageContext,
    message: string,
    userId: string,
  ): Promise<string> {
    if (this.threadOwnerId !== userId) {
      this.threadId = null
      this.threadOwnerId = userId
    }

    if (context.threadId !== undefined) {
      if (context.threadId === null || context.threadId.trim().length === 0) {
        this.threadId = null
      }
      else {
        this.threadId = context.threadId.trim()

        return this.threadId
      }
    }

    if (this.threadId)
      return this.threadId

    const title = message.trim().slice(0, 40) || context.pageName || '智能体对话'

    const created = await httpRequest<unknown>('POST', '/api/v1/agent/threads', {
      body: {
        title,
        pageContext: {
          pageName: context.pageName,
          route: context.route,
          selectedId: context.selectedId,
          locale: context.locale,
        },
      },
    })

    const data = isRecord(created) ? created : {}
    const nextThreadId = String(data.threadId ?? data.id ?? '')

    if (!nextThreadId)
      throw new FlowError('创建智能体会话线程失败')

    this.threadId = nextThreadId

    return nextThreadId
  }

  async sendMessage(context: AgentPageContext, message: string, emit: (part: AgentPart) => void): Promise<void> {
    const session = useSessionStore()
    if (!session.isLoggedIn || !session.userId || !session.role)
      throw new FlowError('当前用户未登录，无法发起智能体问答', { status: 401 })

    const boundUserId = session.userId
    const boundRole = session.role
    const threadId = await this.ensureThreadId(context, message, boundUserId)

    const requestedModel = typeof context.model === 'string' && context.model.trim().length > 0
      ? context.model.trim()
      : undefined

    emit({ kind: 'text', text: '', meta: { threadId } })

    if (!session.isLoggedIn || session.userId !== boundUserId || session.role !== boundRole)
      throw new FlowError('会话已变更，已放弃发起智能体问答')

    const headers: Record<string, string> = {
      'Accept': 'text/event-stream, application/json',
      'Content-Type': 'application/json',
      'Idempotency-Key': generateIdempotencyKey(),
    }

    const csrfToken = getCsrfToken()
    if (csrfToken !== null && csrfToken.length > 0)
      headers['X-CSRF-Token'] = csrfToken

    const requestBody: Record<string, unknown> = {
      content: message,
      initiator: {
        userId: boundUserId,
        role: boundRole,
      },
      stream: true,
    }

    if (requestedModel)
      requestBody.model = requestedModel

    const response = await fetch(
      buildAgentEndpointUrl(`/api/v1/agent/threads/${encodeURIComponent(threadId)}/messages`),
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: JSON.stringify(requestBody),
      },
    )

    if (!response.ok) {
      const errorText = await response.text()

      throw buildResponseError(response.status, response.statusText, errorText)
    }

    if (!session.isLoggedIn || session.userId !== boundUserId || session.role !== boundRole)
      throw new FlowError('会话已变更，已放弃输出回答')

    const contentType = (response.headers.get('content-type') ?? '').toLowerCase()
    if (contentType.includes('text/event-stream')) {
      await this.consumeSseResponse(response, context.locale, emit)

      return
    }

    const rawText = await response.text()
    const payload = parseJsonObject(rawText)
    if (!payload) {
      if (rawText.trim().length > 0)
        emit({ kind: 'text', text: rawText })

      return
    }

    const text = payload.answer ?? payload.content ?? payload.text
    if (typeof text === 'string' && text.length > 0)
      emit({ kind: 'text', text })

    emitCardIfPresent(payload, context.locale, emit)
  }

  private async consumeSseResponse(
    response: Response,
    locale: AgentPageContext['locale'],
    emit: (part: AgentPart) => void,
  ): Promise<void> {
    let emittedText = false

    const handleBlock = (blockText: string) => {
      const block = parseSseBlock(blockText)
      if (!block || block.data.trim() === '[DONE]')
        return

      const payload = parseJsonObject(block.data)

      if (block.event === 'error') {
        const message = typeof payload?.message === 'string' ? payload.message : block.data

        throw new FlowError(message || '智能体流式响应失败')
      }

      if (block.event === 'card') {
        if (payload) {
          const card = isRecord(payload.card) ? payload.card : payload

          emit({ kind: 'card', card: card as unknown as AgentCard })
        }

        return
      }

      if (block.event === 'done') {
        if (payload) {
          const meta = {
            threadId: typeof payload.threadId === 'string' ? payload.threadId : undefined,
            runId: typeof payload.runId === 'string' ? payload.runId : undefined,
            model: typeof payload.model === 'string' ? payload.model : undefined,
          }

          if (!emittedText && typeof payload.answer === 'string' && payload.answer.length > 0) {
            emittedText = true
            emit({ kind: 'text', text: payload.answer, meta })
          }
          else {
            emit({ kind: 'text', text: '', meta })
          }

          emitCardIfPresent(payload, locale, emit)
        }

        return
      }

      if (payload) {
        const piece = payload.content ?? payload.delta ?? payload.text
        if (typeof piece === 'string' && piece.length > 0) {
          emittedText = true
          emit({ kind: 'text', text: piece })
        }

        if (isRecord(payload.card))
          emit({ kind: 'card', card: payload.card as unknown as AgentCard })
      }
      else if (block.data.length > 0) {
        emittedText = true
        emit({ kind: 'text', text: block.data })
      }
    }

    if (!response.body || typeof response.body.getReader !== 'function') {
      const fullText = await response.text()
      for (const part of fullText.split(/\r?\n\r?\n/))
        handleBlock(part)

      return
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    while (true) {
      const { value, done } = await reader.read()
      if (done)
        break

      buffer += decoder.decode(value, { stream: true })

      const parts = buffer.split(/\r?\n\r?\n/)

      buffer = parts.pop() ?? ''

      for (const part of parts)
        handleBlock(part)
    }

    buffer += decoder.decode()
    if (buffer.trim().length > 0) {
      for (const part of buffer.split(/\r?\n\r?\n/))
        handleBlock(part)
    }
  }
}
