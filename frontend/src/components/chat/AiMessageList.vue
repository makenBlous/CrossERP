<script setup lang="ts">
import InlineCitationBadge from './InlineCitationBadge.vue'
import { createCitationRenderTracker, parseSafeMarkdown, tokenizeInlineMarkdown } from './markdown'
import type { ChatDisplayMessage } from './types'
import type { AgentCitation, AgentUiAction } from '@/agent/adapter'

const props = defineProps<{
  messages: ChatDisplayMessage[]
  assistantName: string
  selfName: string
  sourceLabel?: string
}>()

const emit = defineEmits<{
  navigateCitation: [citation: AgentCitation, message: ChatDisplayMessage]
  triggerAction: [action: AgentUiAction, message: ChatDisplayMessage]
}>()

const expandedSteps = reactive<Record<string, boolean>>({})
const expandedSources = reactive<Record<string, boolean>>({})

interface ParsedViewBlock {
  type: 'paragraph' | 'list' | 'code' | 'table' | 'heading' | 'blockquote' | 'hr'
  level?: number
  ordered?: boolean
  language?: string
  tokens?: ReturnType<typeof tokenizeInlineMarkdown>
  text?: string
  itemTokens?: Array<ReturnType<typeof tokenizeInlineMarkdown>>
  headerTokens?: Array<ReturnType<typeof tokenizeInlineMarkdown>>
  rowTokens?: Array<Array<ReturnType<typeof tokenizeInlineMarkdown>>>
}

function buildMessageBlocks(message: ChatDisplayMessage): ParsedViewBlock[] {
  const blocks = parseSafeMarkdown(message.text)
  const citations = message.citations ?? []
  const tracker = createCitationRenderTracker(message.text)

  return blocks.map(block => {
    if (block.type === 'code' || block.type === 'hr') {
      return {
        type: block.type,
        text: block.text,
        language: block.language,
      }
    }
    if (block.type === 'list') {
      return {
        type: 'list',
        ordered: block.ordered,
        itemTokens: block.items.map(item => tokenizeInlineMarkdown(item, citations, tracker)),
      }
    }
    if (block.type === 'table') {
      return {
        type: 'table',
        headerTokens: (block.headers ?? []).map(cell => tokenizeInlineMarkdown(cell, citations, tracker)),
        rowTokens: (block.rows ?? []).map(row => row.map(cell => tokenizeInlineMarkdown(cell, citations, tracker))),
      }
    }

    return {
      type: block.type,
      level: block.level,
      tokens: tokenizeInlineMarkdown(block.text, citations, tracker),
    }
  })
}

function stepLabel(toolName: string): string {
  const labels: Record<string, string> = {
    crosserp_query: '查询业务数据',
    crosserp_ui: '控制页面联动',
    crosserp_execute: '执行业务动作',
    crosserp_lineage: '追溯文件血缘',
    crosserp_describe: '查看实体权限',
    crosserp_dry_run: '预演风险策略',
  }

  return labels[toolName] ?? toolName
}

function toggleSteps(id: string) {
  expandedSteps[id] = !expandedSteps[id]
}

function toggleSources(id: string) {
  expandedSources[id] = !expandedSources[id]
}
</script>

<template>
  <div class="ai-stream">
    <article
      v-for="message in props.messages"
      :key="message.id"
      class="ai-turn"
      :class="message.role === 'user' ? 'ai-turn--user' : 'ai-turn--assistant'"
    >
      <template v-if="message.role === 'user'">
        <div class="ai-user-bubble">
          {{ message.text }}
        </div>
        <span
          v-if="message.time"
          class="ai-turn__time text-caption text-disabled"
        >
          {{ message.time }}
        </span>
      </template>

      <template v-else>
        <div class="ai-assistant-row">
          <div class="ai-assistant-avatar">
            <VIcon
              icon="tabler-sparkles"
              size="18"
            />
          </div>
          <div class="ai-assistant-main">
            <div class="ai-assistant-header">
              <span class="ai-assistant-name">{{ assistantName }}</span>
              <VChip
                v-if="message.model"
                size="x-small"
                variant="tonal"
                color="secondary"
              >
                {{ message.model }}
              </VChip>
              <span
                v-if="sourceLabel"
                class="ai-assistant-source"
              >
                <VIcon
                  icon="tabler-shield-check"
                  size="13"
                />
                {{ sourceLabel }}
              </span>
            </div>

            <div
              v-if="message.steps?.length"
              class="ai-steps-bar"
            >
              <button
                type="button"
                class="ai-steps-toggle"
                @click="toggleSteps(message.id)"
              >
                <VIcon
                  icon="tabler-circle-check"
                  size="14"
                  color="success"
                />
                <span>已执行 {{ message.steps.length }} 项能力</span>
                <VIcon
                  :icon="expandedSteps[message.id] ? 'tabler-chevron-up' : 'tabler-chevron-down'"
                  size="14"
                />
              </button>
              <div
                v-if="expandedSteps[message.id]"
                class="ai-steps-list"
              >
                <div
                  v-for="st in message.steps"
                  :key="st.seq"
                  class="ai-step-item"
                >
                  <VChip
                    size="x-small"
                    :color="st.status === 'failed' ? 'warning' : 'success'"
                    variant="tonal"
                  >
                    {{ stepLabel(st.toolName) }}
                  </VChip>
                  <span
                    v-if="st.summary"
                    class="text-caption text-medium-emphasis text-truncate"
                  >
                    {{ st.summary }}
                  </span>
                  <span
                    v-if="st.latencyMs"
                    class="text-caption text-disabled ms-auto"
                  >
                    {{ st.latencyMs }}ms
                  </span>
                </div>
              </div>
            </div>

            <div
              v-if="message.text"
              class="ai-doc-content"
            >
              <template
                v-for="(block, bIdx) in buildMessageBlocks(message)"
                :key="`${message.id}-${bIdx}`"
              >
                <hr
                  v-if="block.type === 'hr'"
                  class="ai-hr"
                >
                <pre
                  v-else-if="block.type === 'code'"
                  class="ai-code"
                ><code v-text="block.text" /></pre>
                <component
                  :is="`h${Math.min(Math.max(block.level ?? 3, 1), 4) + 1}`"
                  v-else-if="block.type === 'heading'"
                  class="ai-heading"
                >
                  <template
                    v-for="(tok, tIdx) in block.tokens ?? []"
                    :key="tIdx"
                  >
                    <InlineCitationBadge
                      v-if="tok.type === 'citation' && tok.citation"
                      :citation="tok.citation"
                      :display-index="tok.index"
                      @navigate="cite => emit('navigateCitation', cite, message)"
                    />
                    <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                    <code
                      v-else-if="tok.type === 'code'"
                      class="ai-inline-code"
                    >{{ tok.text }}</code>
                    <span v-else>{{ tok.text }}</span>
                  </template>
                </component>
                <blockquote
                  v-else-if="block.type === 'blockquote'"
                  class="ai-blockquote"
                >
                  <template
                    v-for="(tok, tIdx) in block.tokens ?? []"
                    :key="tIdx"
                  >
                    <InlineCitationBadge
                      v-if="tok.type === 'citation' && tok.citation"
                      :citation="tok.citation"
                      :display-index="tok.index"
                      @navigate="cite => emit('navigateCitation', cite, message)"
                    />
                    <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                    <code
                      v-else-if="tok.type === 'code'"
                      class="ai-inline-code"
                    >{{ tok.text }}</code>
                    <span v-else>{{ tok.text }}</span>
                  </template>
                </blockquote>
                <component
                  :is="block.ordered ? 'ol' : 'ul'"
                  v-else-if="block.type === 'list'"
                  class="ai-list"
                >
                  <li
                    v-for="(itemToks, iIdx) in block.itemTokens ?? []"
                    :key="iIdx"
                  >
                    <template
                      v-for="(tok, tIdx) in itemToks"
                      :key="tIdx"
                    >
                      <InlineCitationBadge
                        v-if="tok.type === 'citation' && tok.citation"
                        :citation="tok.citation"
                        :display-index="tok.index"
                        @navigate="cite => emit('navigateCitation', cite, message)"
                      />
                      <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                      <code
                        v-else-if="tok.type === 'code'"
                        class="ai-inline-code"
                      >{{ tok.text }}</code>
                      <span v-else>{{ tok.text }}</span>
                    </template>
                  </li>
                </component>
                <div
                  v-else-if="block.type === 'table'"
                  class="ai-table-wrap"
                >
                  <table class="ai-table">
                    <thead>
                      <tr>
                        <th
                          v-for="(cellToks, hIdx) in block.headerTokens ?? []"
                          :key="hIdx"
                        >
                          <template
                            v-for="(tok, tIdx) in cellToks"
                            :key="tIdx"
                          >
                            <InlineCitationBadge
                              v-if="tok.type === 'citation' && tok.citation"
                              :citation="tok.citation"
                              :display-index="tok.index"
                              @navigate="cite => emit('navigateCitation', cite, message)"
                            />
                            <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                            <code
                              v-else-if="tok.type === 'code'"
                              class="ai-inline-code"
                            >{{ tok.text }}</code>
                            <span v-else>{{ tok.text }}</span>
                          </template>
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="(rowCells, rIdx) in block.rowTokens ?? []"
                        :key="rIdx"
                      >
                        <td
                          v-for="(cellToks, cIdx) in rowCells"
                          :key="cIdx"
                        >
                          <template
                            v-for="(tok, tIdx) in cellToks"
                            :key="tIdx"
                          >
                            <InlineCitationBadge
                              v-if="tok.type === 'citation' && tok.citation"
                              :citation="tok.citation"
                              :display-index="tok.index"
                              @navigate="cite => emit('navigateCitation', cite, message)"
                            />
                            <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                            <code
                              v-else-if="tok.type === 'code'"
                              class="ai-inline-code"
                            >{{ tok.text }}</code>
                            <span v-else>{{ tok.text }}</span>
                          </template>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <p
                  v-else
                  class="ai-paragraph"
                >
                  <template
                    v-for="(tok, tIdx) in block.tokens ?? []"
                    :key="tIdx"
                  >
                    <InlineCitationBadge
                      v-if="tok.type === 'citation' && tok.citation"
                      :citation="tok.citation"
                      :display-index="tok.index"
                      @navigate="cite => emit('navigateCitation', cite, message)"
                    />
                    <strong v-else-if="tok.type === 'bold'">{{ tok.text }}</strong>
                    <code
                      v-else-if="tok.type === 'code'"
                      class="ai-inline-code"
                    >{{ tok.text }}</code>
                    <span v-else>{{ tok.text }}</span>
                  </template>
                </p>
              </template>
            </div>

            <div
              v-if="message.uiActions?.length"
              class="ai-ui-actions mt-3"
            >
              <VAlert
                v-for="(act, aIdx) in message.uiActions"
                :key="`${message.id}-act-${aIdx}`"
                density="compact"
                variant="tonal"
                color="primary"
                class="mb-2"
              >
                <div class="d-flex align-center justify-space-between gap-3 flex-wrap">
                  <div class="d-flex align-center gap-2">
                    <VIcon
                      :icon="act.type === 'open_form' ? 'tabler-forms' : 'tabler-compass'"
                      size="18"
                    />
                    <span class="text-body-2 font-weight-medium">
                      {{ act.title || `页面助理联动：${act.href}` }}
                    </span>
                  </div>
                  <VBtn
                    size="x-small"
                    color="primary"
                    variant="elevated"
                    @click="emit('triggerAction', act, message)"
                  >
                    {{ act.type === 'open_form' ? '打开表单' : '前往页面' }}
                  </VBtn>
                </div>
              </VAlert>
            </div>

            <div
              v-if="message.citations?.length"
              class="ai-sources-bar"
            >
              <button
                type="button"
                class="ai-sources-toggle"
                @click="toggleSources(message.id)"
              >
                <VIcon
                  icon="tabler-database-search"
                  size="14"
                />
                <span>参考数据源 ({{ message.citations.length }})</span>
                <VIcon
                  :icon="expandedSources[message.id] ? 'tabler-chevron-up' : 'tabler-chevron-down'"
                  size="14"
                />
              </button>
              <div
                v-if="expandedSources[message.id]"
                class="ai-sources-chips"
              >
                <span
                  v-for="cite in message.citations"
                  :key="`${cite.table}-${cite.id}-${cite.index}`"
                  class="ai-source-chip-wrap"
                >
                  <InlineCitationBadge
                    :citation="cite"
                    :display-index="cite.index"
                    @navigate="c => emit('navigateCitation', c, message)"
                  />
                  <span class="text-caption text-medium-emphasis">
                    {{ cite.label || cite.entityLabel || cite.table }}
                  </span>
                </span>
              </div>
            </div>

            <slot
              name="after"
              :message="message"
            />
          </div>
        </div>
      </template>
    </article>
  </div>
</template>

<style scoped>
.ai-stream {
  display: flex;
  flex-direction: column;
  gap: 1.5rem;
}

.ai-turn {
  display: flex;
  flex-direction: column;
}

.ai-turn--user {
  align-items: flex-end;
}

.ai-user-bubble {
  max-inline-size: min(82%, 620px);
  padding: .75rem 1.05rem;
  border-radius: 1.15rem 1.15rem .3rem 1.15rem;
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  font-size: .9375rem;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
  box-shadow: 0 2px 10px rgba(var(--v-theme-primary), .16);
}

.ai-turn__time {
  margin-block-start: .25rem;
}

.ai-assistant-row {
  display: flex;
  align-items: flex-start;
  gap: .85rem;
}

.ai-assistant-avatar {
  display: grid;
  flex-shrink: 0;
  place-items: center;
  inline-size: 2rem;
  block-size: 2rem;
  border-radius: .7rem;
  background: linear-gradient(135deg, rgba(var(--v-theme-primary), .16), rgba(var(--v-theme-info), .14));
  color: rgb(var(--v-theme-primary));
  margin-block-start: .1rem;
}

.ai-assistant-main {
  flex: 1 1 auto;
  min-inline-size: 0;
  max-inline-size: 100%;
}

.ai-assistant-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .45rem;
  margin-block-end: .45rem;
}

.ai-assistant-name {
  color: rgb(var(--v-theme-on-surface));
  font-size: .84rem;
  font-weight: 600;
}

.ai-assistant-source {
  display: inline-flex;
  align-items: center;
  gap: .25rem;
  color: rgba(var(--v-theme-on-surface), .52);
  font-size: .72rem;
}

.ai-steps-bar {
  margin-block-end: .55rem;
}

.ai-steps-toggle,
.ai-sources-toggle {
  display: inline-flex;
  align-items: center;
  gap: .35rem;
  padding: .25rem .6rem;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), .03);
  color: rgba(var(--v-theme-on-surface), .74);
  font-size: .75rem;
  cursor: pointer;
}

.ai-steps-list {
  display: flex;
  flex-direction: column;
  gap: .35rem;
  margin-block-start: .45rem;
  padding: .55rem .75rem;
  border-radius: .65rem;
  background: rgba(var(--v-theme-on-surface), .025);
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.ai-step-item {
  display: flex;
  align-items: center;
  gap: .5rem;
}

.ai-doc-content {
  color: rgb(var(--v-theme-on-surface));
  font-size: .9375rem;
  line-height: 1.72;
  word-break: break-word;
}

.ai-heading {
  margin-block: .9rem .45rem;
  font-weight: 700;
  line-height: 1.38;
}

.ai-heading:first-child {
  margin-block-start: .15rem;
}

.ai-paragraph {
  margin-block: 0 .65rem;
  white-space: pre-wrap;
}

.ai-paragraph:last-child {
  margin-block-end: 0;
}

.ai-list {
  margin-block: .25rem .75rem;
  padding-inline-start: 1.35rem;
}

.ai-list li + li {
  margin-block-start: .25rem;
}

.ai-blockquote {
  margin-block: .5rem .75rem;
  margin-inline: 0;
  padding: .45rem .85rem;
  border-inline-start: 3px solid rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), .05);
  border-radius: 0 .5rem .5rem 0;
}

.ai-hr {
  margin-block: .85rem;
  border: none;
  border-block-start: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.ai-inline-code {
  padding: .1rem .35rem;
  border-radius: .35rem;
  background: rgba(var(--v-theme-on-surface), .07);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .84em;
}

.ai-code {
  overflow-x: auto;
  margin-block: .5rem .75rem;
  padding: .75rem .9rem;
  border-radius: .65rem;
  background: rgba(var(--v-theme-on-surface), .05);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .82rem;
}

.ai-table-wrap {
  overflow-x: auto;
  margin-block: .55rem .85rem;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: .65rem;
}

.ai-table {
  inline-size: 100%;
  border-collapse: collapse;
  font-size: .84rem;
}

.ai-table th,
.ai-table td {
  padding: .5rem .7rem;
  border-block-end: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  text-align: start;
}

.ai-table thead th {
  background: rgba(var(--v-theme-on-surface), .04);
  font-weight: 600;
}

.ai-table tbody tr:last-child td {
  border-block-end: none;
}

.ai-sources-bar {
  margin-block-start: .6rem;
}

.ai-sources-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .5rem .85rem;
  margin-block-start: .45rem;
  padding: .5rem .75rem;
  border-radius: .6rem;
  background: rgba(var(--v-theme-on-surface), .025);
}

.ai-source-chip-wrap {
  display: inline-flex;
  align-items: center;
  gap: .25rem;
}
</style>
