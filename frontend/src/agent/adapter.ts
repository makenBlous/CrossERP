// Vuexy 的 apps/chat 只渲染消息，没有只读查询/待审批建议的适配器。页面不直接调模型。
import type { SuggestionDraft } from '@/api/workflows'
import type { AgentAutonomyLevel, AgentCardEvidence } from '@/types/foundation'

export interface AgentPageContext {
  pageName: string
  route: string
  selectedId: string | null
  locale: 'zh-CN' | 'en'
  threadId?: string | null
  model?: string | null
  files?: File[]
}

export interface AgentCardLine {
  label: string
  value: string
}

export interface AgentCard {
  kind: 'query' | 'suggestion'
  title: string
  lines: AgentCardLine[]
  draft?: SuggestionDraft
  level?: AgentAutonomyLevel
  confidence?: 'high' | 'medium' | 'low'
  evidence?: AgentCardEvidence[]
  suggestionId?: string
  expiresAt?: string
}

export interface AgentCitation {
  index: number
  table: string
  id: string
  field: string
  value: string
  entityLabel?: string
  label?: string
  summary?: string
  href?: string
}

export interface AgentStepSummary {
  seq: number
  toolName: string
  status: string
  latencyMs?: number
  summary?: string
}

export interface AgentUiAction {
  type: 'navigate' | 'open_form'
  href: string
  title?: string
  keyword?: string | null
  selectedId?: string | null
  formTarget?: string
  fields?: Record<string, unknown>
}

export interface AgentPartMeta {
  threadId?: string
  runId?: string
  model?: string
  citations?: AgentCitation[]
  steps?: AgentStepSummary[]
  uiActions?: AgentUiAction[]
}

export interface AgentPart {
  kind: 'text' | 'card'
  text?: string
  card?: AgentCard
  meta?: AgentPartMeta
}

export interface AgentAdapter {
  sendMessage(
    context: AgentPageContext,
    message: string,
    emit: (part: AgentPart) => void,
  ): Promise<void>
}
