<script setup lang="ts">
import AiMessageList from './AiMessageList.vue'
import ChatStatusLine from './ChatStatusLine.vue'
import type { ChatDisplayMessage, ChatState, ChatSuggestion } from './types'
import type { AgentCitation, AgentUiAction } from '@/agent/adapter'
import ChatMessageForm from '@/views/apps/chat/ChatMessageForm.vue'

const props = withDefaults(defineProps<{
  messages: ChatDisplayMessage[]
  assistantName: string
  selfName: string
  placeholder: string
  sendLabel: string
  loading?: boolean
  state?: ChatState
  statusText?: string
  aiEnabled?: boolean
  disabledReason?: string
  emptyTitle?: string
  emptyText?: string
  suggestions?: ChatSuggestion[]
  sourceLabel?: string
  modelOptions?: string[]
  modelLoading?: boolean
  modelTestId?: string
}>(), {
  loading: false,
  state: 'idle',
  statusText: '',
  aiEnabled: true,
  disabledReason: '',
  emptyTitle: 'CrossERP 页面助理已就绪',
  emptyText: '可直接查询全站经营/订单/库存数据、悬停角标溯源并跳转详情，也可让助理直接控制页面或建档操作。',
  suggestions: () => [],
  sourceLabel: '已核验业务数据源',
  modelOptions: () => [],
  modelLoading: false,
  modelTestId: 'composer-model-select',
})

const emit = defineEmits<{
  send: []
  retry: []
  cancel: []
  suggestion: [prompt: string]
  navigateCitation: [citation: AgentCitation, message: ChatDisplayMessage]
  triggerAction: [action: AgentUiAction, message: ChatDisplayMessage]
}>()

const draft = defineModel<string>({ required: true })
const selectedModel = defineModel<string>('selectedModel', { default: '' })
const files = defineModel<File[]>('files', { default: () => [] })
const log = ref<HTMLElement | null>(null)
const copiedMessageId = ref<string | null>(null)

async function scrollToLatest() {
  await nextTick()
  if (!log.value)
    return

  log.value.scrollTop = props.messages.length ? log.value.scrollHeight : 0
}

watch(() => props.messages.map(message => `${message.id}:${message.text}`).join('|'), scrollToLatest)
watch(() => props.loading, scrollToLatest)
onMounted(scrollToLatest)

async function copyMessage(message: ChatDisplayMessage) {
  if (!navigator.clipboard)
    return

  await navigator.clipboard.writeText(message.text)
  copiedMessageId.value = message.id
  window.setTimeout(() => {
    if (copiedMessageId.value === message.id)
      copiedMessageId.value = null
  }, 1600)
}
</script>

<template>
  <section class="chat-thread">
    <div
      ref="log"
      class="chat-thread__log"
      aria-live="polite"
    >
      <div
        v-if="!messages.length"
        class="chat-thread__hero"
      >
        <div class="chat-thread__empty">
          <div class="chat-thread__empty-icon">
            <VIcon
              icon="tabler-sparkles"
              size="30"
            />
          </div>
          <div>
            <p class="chat-thread__empty-title">
              {{ emptyTitle }}
            </p>
            <p class="chat-thread__empty-text">
              {{ emptyText }}
            </p>
          </div>
        </div>
        <div
          v-if="suggestions.length"
          class="chat-thread__suggestions-grid"
        >
          <button
            v-for="suggestion in suggestions"
            :key="suggestion.id"
            type="button"
            class="chat-suggestion-card"
            :disabled="!aiEnabled"
            @click="emit('suggestion', suggestion.prompt)"
          >
            <VIcon
              v-if="suggestion.icon"
              :icon="suggestion.icon"
              size="18"
              color="primary"
              class="flex-shrink-0"
            />
            <span class="chat-suggestion-card__label">{{ suggestion.label }}</span>
            <VIcon
              icon="tabler-arrow-up-right"
              size="15"
              class="ms-auto text-disabled"
            />
          </button>
        </div>
      </div>

      <AiMessageList
        v-if="messages.length"
        :messages="messages"
        :assistant-name="assistantName"
        :self-name="selfName"
        :source-label="sourceLabel"
        @navigate-citation="(cite, msg) => emit('navigateCitation', cite, msg)"
        @trigger-action="(act, msg) => emit('triggerAction', act, msg)"
      >
        <template #after="{ message }">
          <slot
            name="message-after"
            :message="message"
          />
          <div
            v-if="message.role === 'assistant'"
            class="chat-thread__message-actions"
          >
            <VBtn
              variant="text"
              size="x-small"
              :aria-label="copiedMessageId === message.id ? '已复制' : '复制回复'"
              @click="copyMessage(message)"
            >
              <VIcon
                :icon="copiedMessageId === message.id ? 'tabler-check' : 'tabler-copy'"
                size="15"
              />
              <span>{{ copiedMessageId === message.id ? '已复制' : '复制' }}</span>
            </VBtn>
            <VBtn
              variant="text"
              size="x-small"
              aria-label="重新生成"
              @click="emit('retry')"
            >
              <VIcon
                icon="tabler-refresh"
                size="15"
              />
              <span>重新生成</span>
            </VBtn>
          </div>
        </template>
      </AiMessageList>

      <ChatStatusLine
        :state="state"
        :text="statusText"
        @retry="emit('retry')"
        @cancel="emit('cancel')"
      />
    </div>
    <ChatMessageForm
      v-model="draft"
      v-model:selected-model="selectedModel"
      v-model:files="files"
      :placeholder="placeholder"
      :send-label="sendLabel"
      :loading="loading"
      :disabled="!aiEnabled"
      :disabled-hint="disabledReason"
      :model-options="modelOptions"
      :model-loading="modelLoading"
      :model-test-id="modelTestId"
      @send="emit('send')"
      @cancel="emit('cancel')"
    >
      <template #composer-tools>
        <slot name="composer-tools" />
      </template>
    </ChatMessageForm>
  </section>
</template>

<style scoped>
.chat-thread {
  display: flex;
  min-block-size: 0;
  block-size: 100%;
  flex-direction: column;
  background: rgb(var(--v-theme-surface));
}

.chat-thread__log {
  flex: 1 1 auto;
  min-block-size: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 1.5rem clamp(.9rem, 3vw, 2.5rem) .65rem;
  scroll-behavior: smooth;
}

.chat-thread__hero {
  max-inline-size: 740px;
  margin-inline: auto;
  padding-block: 1.5rem;
}

.chat-thread__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: .85rem;
  margin-block-end: 1.5rem;
  text-align: center;
}

.chat-thread__empty-icon {
  display: grid;
  place-items: center;
  inline-size: 3.5rem;
  block-size: 3.5rem;
  border-radius: 1.1rem;
  background: linear-gradient(135deg, rgba(var(--v-theme-primary), .16), rgba(var(--v-theme-info), .14));
  color: rgb(var(--v-theme-primary));
}

.chat-thread__empty-title {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 1.15rem;
  font-weight: 700;
}

.chat-thread__empty-text {
  max-inline-size: 36rem;
  margin: .35rem 0 0;
  color: rgba(var(--v-theme-on-surface), .62);
  font-size: .875rem;
  line-height: 1.6;
}

.chat-thread__suggestions-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: .7rem;
}

.chat-suggestion-card {
  display: flex;
  align-items: center;
  gap: .6rem;
  padding: .75rem .95rem;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: .85rem;
  background: rgba(var(--v-theme-on-surface), .02);
  color: rgb(var(--v-theme-on-surface));
  font-size: .85rem;
  font-weight: 500;
  text-align: start;
  cursor: pointer;
  transition: border-color .15s ease, background-color .15s ease;
}

.chat-suggestion-card:hover:not(:disabled) {
  border-color: rgba(var(--v-theme-primary), .48);
  background: rgba(var(--v-theme-primary), .05);
}

.chat-suggestion-card:disabled {
  opacity: .5;
  cursor: not-allowed;
}

.chat-suggestion-card__label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-thread__message-actions {
  display: flex;
  gap: .2rem;
  margin-block: .45rem 0;
  color: rgba(var(--v-theme-on-surface), .52);
}

@media (max-width: 600px) {
  .chat-thread__log { padding-inline: .75rem; }
  .chat-thread__message-actions span { display: none; }
}
</style>
