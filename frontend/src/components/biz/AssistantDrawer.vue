<script setup lang="ts">
import type { AgentCard, AgentCitation, AgentPart, AgentStepSummary, AgentUiAction } from '@/agent/adapter'
import { createAgentAdapter } from '@/agent/index'
import { submitAgentSuggestion } from '@/api/agent-module'
import { fetchAgentModelConfig } from '@/api/foundation'
import ChatThread from '@/components/chat/ChatThread.vue'
import type { ChatState, ChatSuggestion } from '@/components/chat/types'
import { useChatHistory } from '@/components/chat/useChatHistory'
import { useChatInflight } from '@/components/chat/useChatInflight'
import PermissionGate from '@/components/biz/PermissionGate.vue'
import { useAgentUiBridge } from '@/composables/useAgentUiBridge'
import { usePageContext } from '@/composables/usePageContext'
import { pageCatalog } from '@/config/pages'
import { useSessionStore } from '@/stores/session'
import { useAiModeStore } from '@/stores/ai-mode'
import { can } from '@/utils/permission'

interface Bubble {
  id: string
  role: 'user' | 'assistant'
  text: string
  model?: string
  citations?: AgentCitation[]
  steps?: AgentStepSummary[]
  uiActions?: AgentUiAction[]
  card?: AgentCard
  submitted?: boolean
  local?: boolean
}

const { t, locale } = useI18n({ useScope: 'global' })
const route = useRoute()
const router = useRouter()
const session = useSessionStore()
const aiMode = useAiModeStore()
const uiBridge = useAgentUiBridge()
const pageContext = usePageContext()
const open = uiBridge.drawerOpen
const activeThreadId = ref('')
const minimized = ref(false)
const draft = ref('')
const sending = ref(false)
const bubbles = ref<Bubble[]>([])
const state = ref<ChatState>('idle')
const statusText = ref('')
const lastPrompt = ref('')
const selectedModel = ref('')
const availableModels = ref<string[]>([])
const modelsLoaded = ref(false)
const adapter = createAgentAdapter()

const drawerModelOptions = computed(() => {
  const list = [...availableModels.value]
  const current = selectedModel.value.trim()
  if (current && !list.includes(current))
    list.unshift(current)

  return list
})

const inflight = useChatInflight({
  userId: () => session.userId,
  isLoggedIn: () => session.isLoggedIn,
  role: () => session.role,
  sending,
  state,
  statusText,
})

const history = useChatHistory<Bubble>('assistant', computed(() => session.userId), computed(() => session.isLoggedIn))
const hydratedUserId = ref<string | null>(null)
const hydrating = ref(false)

const canSuggest = computed(() => can(session.role, 'suggest'))
const showFloatingEntry = computed(() => route.path !== '/agent/chat')

watch(bubbles, value => {
  if (!hydrating.value && inflight.canPersist(hydratedUserId.value))
    history.save(value)
}, { deep: true })

function loadHistory() {
  const userId = session.isLoggedIn ? session.userId : null

  hydrating.value = true
  bubbles.value = userId ? history.load([]) : []
  hydratedUserId.value = userId
  nextTick(() => {
    hydrating.value = false
  })
}

onMounted(() => {
  loadHistory()
  window.addEventListener('keydown', onWindowKeydown)
})

inflight.watchIdentity(loadHistory)

onBeforeUnmount(() => window.removeEventListener('keydown', onWindowKeydown))

function onWindowKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value && !sending.value)
    open.value = false
}

async function loadDrawerModels() {
  if (modelsLoaded.value || !session.isLoggedIn)
    return

  try {
    const cfg = await fetchAgentModelConfig()

    availableModels.value = cfg.availableModels.length > 0 ? cfg.availableModels : [cfg.model]
    if (!selectedModel.value)
      selectedModel.value = cfg.model
    modelsLoaded.value = true
  }
  catch {
    // 忽略无权限或未初始化异常
  }
}

function openAssistant() {
  minimized.value = false
  open.value = true
  loadDrawerModels()
}

function closeAssistant() {
  minimized.value = false
  open.value = false
}

function matchPage(path: string) {
  const ranked = [...pageCatalog].filter(item => item.path !== '/*').sort((a, b) => b.path.length - a.path.length)

  return ranked.find(item => {
    const pattern = `^${item.path.replace(/:[^/]+/g, '[^/]+')}$`

    return new RegExp(pattern).test(path)
  })
}

const page = computed(() => matchPage(route.path))
const pageName = computed(() => page.value?.name[String(locale.value).startsWith('en') ? 'en' : 'zh-CN'] ?? route.path)

const suggestions = computed<ChatSuggestion[]>(() => {
  if (!can(session.role, 'view'))
    return []

  const pageLabel = pageName.value || '当前页面'

  const items: ChatSuggestion[] = [
    {
      id: 'page-summary',
      label: `概览${pageLabel}`,
      prompt: `请概览${pageLabel}当前已存储的数据，并标出需要人工关注的地方。`,
      icon: 'tabler-sparkles',
    },
    {
      id: 'page-exceptions',
      label: '找出异常与原因',
      prompt: `请从${pageLabel}相关的已存储记录中找出异常，并说明原因码或来源。`,
      icon: 'tabler-alert-circle',
    },
  ]

  if (canSuggest.value) {
    items.push({
      id: 'draft-suggestion',
      label: '起草待审批建议',
      prompt: `请基于${pageLabel}的已存储数据起草一条待审批建议，不要直接修改业务数据。`,
      icon: 'tabler-bulb',
    })
  }

  return items
})

const selectedId = computed(() => {
  if (pageContext.selectedRecordId.value)
    return pageContext.selectedRecordId.value

  const params = route.params as Record<string, string | string[] | undefined>
  const value = params.id

  return Array.isArray(value) ? value[0] ?? null : value ?? null
})

watch(() => uiBridge.handoffPayload.value?.nonce, () => {
  const payload = uiBridge.consumeHandoff()
  if (!payload)
    return

  minimized.value = false
  open.value = true
  activeThreadId.value = payload.threadId
  if (payload.model)
    selectedModel.value = payload.model
  hydrating.value = true
  bubbles.value = payload.bubbles as unknown as Bubble[]
  nextTick(() => {
    hydrating.value = false
  })
  loadDrawerModels()
})

watch(open, value => {
  if (value) {
    minimized.value = false
    loadDrawerModels()
  }
})

function pushPart(part: AgentPart, pendingUiActions: AgentUiAction[]) {
  if (part.meta?.threadId && !activeThreadId.value)
    activeThreadId.value = part.meta.threadId

  const textVal = part.text ?? ''

  const hasMetaData = Boolean(
    part.meta?.citations?.length
    || part.meta?.steps?.length
    || part.meta?.uiActions?.length
    || part.meta?.model,
  )

  if (!textVal && !part.card && !hasMetaData)
    return

  if (part.meta?.uiActions?.length)
    pendingUiActions.push(...part.meta.uiActions)

  const last = bubbles.value[bubbles.value.length - 1]

  if (part.kind === 'text' && last?.local && last.role === 'assistant' && !last.card) {
    last.text += textVal
    if (part.meta?.model)
      last.model = part.meta.model
    if (part.meta?.citations?.length)
      last.citations = part.meta.citations as AgentCitation[]
    if (part.meta?.steps?.length)
      last.steps = part.meta.steps as AgentStepSummary[]
    if (part.meta?.uiActions?.length)
      last.uiActions = part.meta.uiActions as AgentUiAction[]

    return
  }

  bubbles.value.push({
    id: `a-${bubbles.value.length + 1}`,
    role: 'assistant',
    text: textVal,
    card: part.card,
    model: part.meta?.model,
    citations: part.meta?.citations,
    steps: part.meta?.steps,
    uiActions: part.meta?.uiActions,
    local: true,
  })
}

async function sendMessage(text: string) {
  if (!aiMode.isEnabled || !text || sending.value)
    return

  const ticket = inflight.begin()
  const modelLabel = selectedModel.value.trim()
  const pendingUiActions: AgentUiAction[] = []

  draft.value = ''
  sending.value = true
  state.value = 'loading'
  statusText.value = modelLabel ? `正在使用 ${modelLabel} 分析与联动页面…` : '正在调用页面助理…'
  lastPrompt.value = text
  bubbles.value.push({ id: `u-${bubbles.value.length + 1}`, role: 'user', text, local: true })

  try {
    await adapter.sendMessage({
      pageName: pageName.value,
      route: route.path,
      selectedId: selectedId.value,
      locale: String(locale.value).startsWith('en') ? 'en' : 'zh-CN',
      threadId: activeThreadId.value || null,
      model: modelLabel || null,
    }, text, part => {
      inflight.writeIfCurrent(ticket, () => pushPart(part, pendingUiActions))
    })
    if (inflight.isLatest(ticket)) {
      state.value = 'idle'
      statusText.value = ''

      const lastAction = pendingUiActions[pendingUiActions.length - 1]
      if (lastAction)
        uiBridge.triggerUiAction(router, route.path, lastAction)
    }
  }
  catch (error) {
    if (inflight.isLatest(ticket)) {
      state.value = 'error'
      statusText.value = error instanceof Error ? error.message : t('foundation.errorTitle')
    }
  }
  finally {
    if (inflight.isLatest(ticket))
      sending.value = false
  }
}

function send() {
  sendMessage(draft.value.trim())
}

function retry() {
  sendMessage(lastPrompt.value)
}

function cancel() {
  if (!sending.value) {
    open.value = false

    return
  }

  inflight.invalidate()
  sending.value = false
  state.value = 'cancelled'
  statusText.value = '已取消本次请求。'
}

async function submit(message: { id: string }) {
  const bubble = bubbles.value.find(item => item.id === message.id)

  if (!bubble?.card?.draft || !canSuggest.value)
    return

  await submitAgentSuggestion(bubble.card.draft)
  bubble.submitted = true
}
</script>

<template>
  <div
    v-if="showFloatingEntry"
    @keydown.esc="open = false"
  >
    <VBtn
      v-if="!open"
      class="assistant-fab"
      color="primary"
      icon
      size="large"
      position="fixed"
      :aria-label="t('assistant.open')"
      @click="openAssistant"
    >
      <VIcon icon="tabler-message-chatbot" />
    </VBtn>
    <VCard
      v-if="open && minimized"
      class="assistant-minimized"
      elevation="12"
      role="dialog"
      :aria-label="t('assistant.title')"
    >
      <VCardTitle class="assistant-window__title text-body-1">
        <VIcon
          icon="tabler-message-chatbot"
          size="20"
          class="me-2"
        />
        <span class="text-truncate">{{ t('assistant.title') }}</span>
        <VSpacer />
        <VBtn
          icon
          variant="text"
          density="compact"
          :aria-label="t('assistant.restore')"
          @click="minimized = false"
        >
          <VIcon icon="tabler-maximize" />
        </VBtn>
        <VBtn
          icon
          variant="text"
          density="compact"
          :aria-label="t('assistant.close')"
          @click="closeAssistant"
        >
          <VIcon icon="tabler-x" />
        </VBtn>
      </VCardTitle>
    </VCard>
    <VCard
      v-else-if="open"
      class="assistant-window assistant-drawer"
      elevation="12"
      role="dialog"
      :aria-label="t('assistant.title')"
    >
      <VCardTitle class="assistant-window__title text-body-1">
        <VIcon
          icon="tabler-message-chatbot"
          size="20"
          class="me-2"
        />
        <span class="text-truncate">{{ t('assistant.title') }}</span>
        <VSpacer />
        <VBtn
          icon
          variant="text"
          density="compact"
          :aria-label="t('assistant.minimize')"
          @click="minimized = true"
        >
          <VIcon icon="tabler-minus" />
        </VBtn>
        <VBtn
          icon
          variant="text"
          density="compact"
          :aria-label="t('assistant.close')"
          @click="closeAssistant"
        >
          <VIcon icon="tabler-x" />
        </VBtn>
      </VCardTitle>
      <div class="assistant-window__context px-6 pb-4 text-caption text-medium-emphasis">
        {{ pageName }}
        <span v-if="selectedId"> · {{ selectedId }}</span>
        <span v-else> · {{ t('assistant.noSelection') }}</span>
        <div class="mt-1">
          {{ t('assistant.disclaimer') }}
        </div>
        <div
          v-if="drawerModelOptions.length > 0"
          class="d-flex align-center gap-2 mt-2"
        >
          <span class="text-caption text-medium-emphasis flex-shrink-0">对话模型</span>
          <VSelect
            v-model="selectedModel"
            :items="drawerModelOptions"
            :disabled="sending"
            density="compact"
            variant="outlined"
            hide-details
            data-testid="drawer-model-select"
            class="flex-grow-1"
          />
        </div>
        <VAlert
          v-if="!aiMode.isEnabled"
          class="mt-3"
          density="compact"
          type="info"
          variant="tonal"
        >
          {{ t('assistant.aiClosed') }}
        </VAlert>
      </div>
      <VDivider />
      <ChatThread
        v-model="draft"
        :messages="bubbles"
        :assistant-name="t('assistant.title')"
        :self-name="session.displayName"
        :placeholder="t('assistant.placeholder')"
        :send-label="t('assistant.send')"
        :loading="sending"
        :state="state"
        :status-text="statusText"
        :ai-enabled="aiMode.isEnabled"
        :disabled-reason="t('assistant.aiClosed')"
        :empty-title="`欢迎使用${t('assistant.title')}`"
        empty-text="我能随时帮你查询全站数据、点击角标跳转详情，或直接帮你控制页面、预填并创建业务单据。"
        :suggestions="suggestions"
        source-label="已核验数据源 · 继承当前账户权限"
        @send="send"
        @suggestion="sendMessage"
        @retry="retry"
        @cancel="cancel"
        @navigate-citation="cite => cite.href && uiBridge.navigateWithAssistant(router, route.path, cite.href, cite.label || cite.entityLabel)"
        @trigger-action="act => uiBridge.triggerUiAction(router, route.path, act)"
      >
        <template #message-after="{ message }">
          <VCard
            v-if="message.card"
            class="mt-2"
            variant="tonal"
          >
            <VCardItem>
              <VCardTitle class="text-subtitle-1">
                {{ message.card.kind === 'suggestion' ? t('assistant.suggestion') : t('assistant.query') }}
              </VCardTitle>
              <VCardSubtitle>{{ message.card.title }}</VCardSubtitle>
            </VCardItem>
            <VCardText>
              <div
                v-for="line in message.card.lines"
                :key="line.label"
                class="d-flex justify-space-between gap-4 text-body-2"
              >
                <span>{{ line.label }}</span>
                <span>{{ line.value }}</span>
              </div>
              <PermissionGate
                v-if="message.card.draft"
                action="suggest"
              >
                <VBtn
                  class="mt-3"
                  size="small"
                  :disabled="message.submitted"
                  @click="submit(message)"
                >
                  {{ message.submitted ? t('assistant.submitted') : t('assistant.submit') }}
                </VBtn>
              </PermissionGate>
            </VCardText>
          </VCard>
        </template>
      </ChatThread>
    </VCard>
  </div>
</template>

<style scoped>
.assistant-window,
.assistant-minimized {
  position: fixed;
  z-index: 1006;
  inset-inline-end: 24px;
  bottom: 24px;
  inline-size: min(420px, calc(100vw - 48px));
  border: 1px solid rgba(var(--v-theme-on-surface), .1);
  border-radius: 1rem;
  pointer-events: auto;
}

.assistant-window {
  display: flex;
  block-size: min(680px, calc(100vh - 112px));
  flex-direction: column;
  overflow: hidden;
}

.assistant-window__title {
  display: flex;
  align-items: center;
  min-block-size: 56px;
  flex: 0 0 auto;
  padding-block: .5rem;
}

.assistant-window__context {
  flex: 0 0 auto;
}

.assistant-window :deep(.chat-thread) {
  min-block-size: 0;
  flex: 1 1 auto;
}

.assistant-window :deep(.chat-thread__log) {
  padding-inline: 1rem;
}

.assistant-fab {
  z-index: 1006;
  bottom: 24px;
  inset-inline-end: 24px;
}

.assistant-minimized .assistant-window__title {
  min-block-size: 48px;
  padding-inline: .75rem;
}

@media (max-width: 600px) {
  .assistant-window,
  .assistant-minimized {
    inset-inline-end: 16px;
    bottom: 16px;
    inline-size: calc(100vw - 32px);
  }

  .assistant-fab {
    inset-inline-end: 16px;
    bottom: 16px;
  }
}
</style>
