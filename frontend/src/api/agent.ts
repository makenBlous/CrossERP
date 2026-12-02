import { normalizeCitations, normalizeStepsAndUiActions } from '@/agent/http-adapter'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay } from '@/api/mock-client'
import { projectAgentDefinitions, projectAgentRuns, projectChat } from '@/mocks/project'
import type { AgentDefinition, AgentRun, AgentRunStatus, ChatMessage, ChatThread } from '@/types/domain'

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

function mapRunStatus(rawStatus: unknown): AgentRunStatus {
  const value = String(rawStatus ?? '')
  if (value === 'finished' || value === 'succeeded')
    return 'succeeded'

  if (value === 'failed' || value === 'cancelled' || value === 'error')
    return 'failed'

  return 'running'
}

function computeDurationMs(startedAt: string, finishedAt: unknown): number {
  if (!startedAt || typeof finishedAt !== 'string' || finishedAt.length === 0)
    return 0

  const startMs = Date.parse(startedAt)
  const endMs = Date.parse(finishedAt)
  if (Number.isNaN(startMs) || Number.isNaN(endMs))
    return 0

  return Math.max(0, endMs - startMs)
}

function mapAgentDefinition(raw: unknown): AgentDefinition {
  const item = isRecord(raw) ? raw : {}

  const toolIds = Array.isArray(item.toolIds)
    ? item.toolIds.map(String)
    : Array.isArray(item.tools)
      ? item.tools.map(String)
      : []

  const kbSpaceIds = Array.isArray(item.kbSpaceIds) ? item.kbSpaceIds.map(String) : []

  const storeScope = kbSpaceIds.length > 0
    ? `已授权 ${kbSpaceIds.length} 个知识空间`
    : (item.maxAutonomy ? `自主授权 ${String(item.maxAutonomy)}` : '全部店铺')

  return {
    id: String(item.id ?? ''),
    name: String(item.name ?? item.code ?? ''),
    duty: String(item.description ?? item.duty ?? item.roleKind ?? ''),
    model: String(item.modelOverride ?? item.model ?? '系统默认模型'),
    status: item.enabled === false || item.status === 'paused' ? 'paused' : 'active',
    source: '智能引擎',
    tools: toolIds,
    storeScope,
  }
}

function mapAgentRun(raw: unknown): AgentRun {
  const item = isRecord(raw) ? raw : {}
  const pageContext = isRecord(item.pageContext) ? item.pageContext : {}
  const initiator = isRecord(item.initiator) ? item.initiator : {}
  const startedAt = String(item.startedAt ?? item.createdAt ?? '')

  const durationMs = typeof item.durationMs === 'number'
    ? item.durationMs
    : computeDurationMs(startedAt, item.finishedAt)

  return {
    id: String(item.id ?? item.runId ?? ''),
    agentName: String(item.agentName ?? pageContext.agentName ?? initiator.role ?? 'CrossERP 智能体'),
    startedAt,
    durationMs,
    tokens: typeof item.tokens === 'number' ? item.tokens : 0,
    costUsd: typeof item.costUsd === 'number' ? item.costUsd : 0,
    status: mapRunStatus(item.status),
    question: String(item.question ?? ''),
  }
}

function mapChatThread(raw: unknown): ChatThread {
  const item = isRecord(raw) ? raw : {}

  return {
    id: String(item.id ?? item.threadId ?? ''),
    title: String(item.title ?? ''),
    updatedAt: String(item.updatedAt ?? item.lastMessageAt ?? ''),
  }
}

function mapChatMessage(raw: unknown): ChatMessage {
  const item = isRecord(raw) ? raw : {}
  const rawSteps = Array.isArray(item.toolCalls) ? item.toolCalls.filter(isRecord) : []
  const firstStep = rawSteps.find(step => typeof step.toolName === 'string' && step.toolName.length > 0) ?? rawSteps[0]
  const citations = normalizeCitations(item.citations)
  const { steps, uiActions } = normalizeStepsAndUiActions(rawSteps)

  let toolCall: ChatMessage['toolCall']
  if (firstStep) {
    toolCall = {
      name: String(firstStep.toolName ?? firstStep.stepKind ?? 'tool'),
      args: {},
      summary: typeof firstStep.output === 'string'
        ? firstStep.output
        : JSON.stringify(firstStep.output ?? {}),
    }
  }

  return {
    id: String(item.id ?? ''),
    role: item.role === 'user' ? 'user' : 'assistant',
    text: String(item.content ?? item.text ?? ''),
    toolCall,
    citations: citations.length > 0 ? citations : undefined,
    steps: steps.length > 0 ? steps : undefined,
    uiActions: uiActions.length > 0 ? uiActions : undefined,
  }
}

// 真实接口: GET /api/v1/agent/definitions
export async function fetchAgentDefinitions() {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/definitions')

    return extractItems(payload).map(mapAgentDefinition)
  }

  await delay()
  assertPermission('agent_tool:read')

  return projectAgentDefinitions(database().db)
}

// 真实接口: GET /api/v1/agent/runs
export async function fetchAgentRuns() {
  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('GET', '/api/v1/agent/runs')

    return extractItems(payload).map(mapAgentRun)
  }

  await delay()
  assertPermission('agent_tool:read')

  return projectAgentRuns(database().db)
}

// 真实接口: GET /api/v1/agent/threads -> GET /api/v1/agent/threads/{id}/messages
export async function fetchChat() {
  if (isRealModule('agent')) {
    const threadPayload = await httpRequest<unknown>('GET', '/api/v1/agent/threads')
    const threads = extractItems(threadPayload).map(mapChatThread)

    if (threads.length === 0) {
      return {
        threads: [],
        messages: [],
      }
    }

    const firstThreadId = threads[0].id

    const msgPayload = await httpRequest<unknown>(
      'GET',
      `/api/v1/agent/threads/${encodeURIComponent(firstThreadId)}/messages`,
    )

    return {
      threads,
      messages: extractItems(msgPayload).map(mapChatMessage),
    }
  }

  await delay()
  assertPermission('agent_tool:read')

  return projectChat(database().db)
}

// 真实接口: GET /api/v1/agent/threads/{id}/messages
export async function fetchThreadMessages(threadId: string): Promise<ChatMessage[]> {
  if (isRealModule('agent')) {
    const msgPayload = await httpRequest<unknown>(
      'GET',
      `/api/v1/agent/threads/${encodeURIComponent(threadId)}/messages`,
    )

    return extractItems(msgPayload).map(mapChatMessage)
  }

  await delay()
  assertPermission('agent_tool:read')

  return projectChat(database().db).messages
}

// 真实接口: POST /api/v1/agent/threads
export async function createChatThread(title?: string): Promise<ChatThread> {
  const cleanedTitle = title?.trim() || '新对话'

  if (isRealModule('agent')) {
    const payload = await httpRequest<unknown>('POST', '/api/v1/agent/threads', {
      body: { title: cleanedTitle },
    })

    return mapChatThread(payload)
  }

  await delay()
  assertPermission('agent_tool:read')

  return {
    id: `th-${Date.now()}`,
    title: cleanedTitle,
    updatedAt: new Date().toISOString(),
  }
}
