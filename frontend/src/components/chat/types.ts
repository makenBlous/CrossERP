import type { AgentCard, AgentCitation, AgentStepSummary, AgentUiAction } from '@/agent/adapter'

export type ChatRole = 'user' | 'assistant'

export type { AgentCitation, AgentStepSummary, AgentUiAction, AgentCard }

export interface ChatSuggestion {
  id: string
  label: string
  prompt: string
  icon?: string
}

export interface ChatDisplayMessage {
  id: string
  role: ChatRole
  text: string
  time?: string
  model?: string
  citations?: AgentCitation[]
  steps?: AgentStepSummary[]
  uiActions?: AgentUiAction[]
  toolCall?: {
    name: string
    summary: string
  }
  card?: ChatCard
  submitted?: boolean
}

export interface ChatCard {
  kind: string
  title: string
  lines: Array<{ label: string; value: string }>
  draft?: unknown
}

export type ChatState = 'idle' | 'loading' | 'error' | 'cancelled'
