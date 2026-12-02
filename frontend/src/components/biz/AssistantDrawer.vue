<script setup lang="ts">
import type { AgentCard, AgentCitation, AgentPart, AgentStepSummary, AgentUiAction } from '@/agent/adapter'
import { createAgentAdapter } from '@/agent/index'
import { submitAgentSuggestion } from '@/api/agent-module'
import { isUuidLike } from '@/api/_lookup-resolver'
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
const pendingFiles = ref<File[]>([])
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
const STORAGE_SIZE_KEY = 'crosserp-assistant-window-size'
const DEFAULT_WIDTH = 440
const DEFAULT_HEIGHT = 680
const MIN_WIDTH = 340
const MIN_HEIGHT = 380

const hydratedUserId = ref<string | null>(null)
const hydrating = ref(false)
const panelWidth = ref(DEFAULT_WIDTH)
const panelHeight = ref(DEFAULT_HEIGHT)
const viewportWidth = ref(typeof window !== 'undefined' ? window.innerWidth : 1280)
const resizing = ref(false)
const isExpandedPreset = ref(false)
const savedCompactSize = ref({ width: DEFAULT_WIDTH, height: DEFAULT_HEIGHT })

const canSuggest = computed(() => can(session.role, 'suggest'))
const showFloatingEntry = computed(() => route.path !== '/agent/chat')

function clampSize(rawWidth: number, rawHeight: number) {
  if (typeof window === 'undefined')
    return { width: rawWidth, height: rawHeight }

  const maxWidth = Math.max(MIN_WIDTH, window.innerWidth - 48)
  const maxHeight = Math.max(MIN_HEIGHT, window.innerHeight - 48)

  return {
    width: Math.min(maxWidth, Math.max(MIN_WIDTH, Math.round(rawWidth))),
    height: Math.min(maxHeight, Math.max(MIN_HEIGHT, Math.round(rawHeight))),
  }
}

function persistWindowSize() {
  if (typeof window === 'undefined')
    return

  window.localStorage.setItem(
    STORAGE_SIZE_KEY,
    JSON.stringify({ width: panelWidth.value, height: panelHeight.value }),
  )
}

function restoreWindowSize() {
  if (typeof window === 'undefined')
    return

  try {
    const raw = window.localStorage.getItem(STORAGE_SIZE_KEY)
    if (!raw)
      return

    const parsed = JSON.parse(raw) as { width?: unknown; height?: unknown }
    if (typeof parsed.width === 'number' && typeof parsed.height === 'number') {
      const next = clampSize(parsed.width, parsed.height)

      panelWidth.value = next.width
      panelHeight.value = next.height
      isExpandedPreset.value = next.width >= 720
    }
  }
  catch {
    // 忽略无效缓存
  }
}

function resetWindowSize() {
  const next = clampSize(DEFAULT_WIDTH, DEFAULT_HEIGHT)

  panelWidth.value = next.width
  panelHeight.value = next.height
  isExpandedPreset.value = false
  persistWindowSize()
}

function toggleExpandPreset() {
  if (isExpandedPreset.value) {
    const restored = clampSize(savedCompactSize.value.width, savedCompactSize.value.height)

    panelWidth.value = restored.width
    panelHeight.value = restored.height
    isExpandedPreset.value = false
    persistWindowSize()

    return
  }

  savedCompactSize.value = { width: panelWidth.value, height: panelHeight.value }

  const expanded = clampSize(820, 840)

  panelWidth.value = expanded.width
  panelHeight.value = expanded.height
  isExpandedPreset.value = true
  persistWindowSize()
}

let activeMoveHandler: ((event: PointerEvent) => void) | null = null
let activeStopHandler: (() => void) | null = null

function stopResize() {
  if (activeMoveHandler) {
    window.removeEventListener('pointermove', activeMoveHandler)
    activeMoveHandler = null
  }
  if (activeStopHandler) {
    window.removeEventListener('pointerup', activeStopHandler)
    window.removeEventListener('pointercancel', activeStopHandler)
    activeStopHandler = null
  }
  if (resizing.value) {
    resizing.value = false
    persistWindowSize()
  }
}

function startResize(mode: 'left' | 'top' | 'corner', event: PointerEvent) {
  if (event.button !== 0)
    return

  event.preventDefault()
  stopResize()

  const startX = event.clientX
  const startY = event.clientY
  const startWidth = panelWidth.value
  const startHeight = panelHeight.value

  resizing.value = true
  isExpandedPreset.value = false

  activeMoveHandler = (moveEvent: PointerEvent) => {
    const rawW = mode === 'left' || mode === 'corner' ? startWidth + (startX - moveEvent.clientX) : startWidth
    const rawH = mode === 'top' || mode === 'corner' ? startHeight + (startY - moveEvent.clientY) : startHeight
    const clamped = clampSize(rawW, rawH)

    panelWidth.value = clamped.width
    panelHeight.value = clamped.height
  }

  activeStopHandler = () => {
    stopResize()
  }

  window.addEventListener('pointermove', activeMoveHandler)
  window.addEventListener('pointerup', activeStopHandler)
  window.addEventListener('pointercancel', activeStopHandler)
}

function onViewportResize() {
  viewportWidth.value = window.innerWidth

  const clamped = clampSize(panelWidth.value, panelHeight.value)

  panelWidth.value = clamped.width
  panelHeight.value = clamped.height
}

const windowStyle = computed(() => {
  if (viewportWidth.value <= 600)
    return {}

  return {
    inlineSize: `${panelWidth.value}px`,
    blockSize: `${panelHeight.value}px`,
  }
})

const THREAD_STORAGE_PREFIX = 'crosserp-assistant-thread-id'

function getThreadStorageKey(userId: string | null): string | null {
  return userId ? `${THREAD_STORAGE_PREFIX}:${userId}` : null
}

function persistThreadId(userId: string | null, threadId: string) {
  if (typeof window === 'undefined')
    return

  const key = getThreadStorageKey(userId)
  if (!key)
    return

  if (threadId.trim())
    window.localStorage.setItem(key, threadId.trim())
  else
    window.localStorage.removeItem(key)
}

function restoreThreadId(userId: string | null): string {
  if (typeof window === 'undefined')
    return ''

  const key = getThreadStorageKey(userId)
  if (!key)
    return ''

  return window.localStorage.getItem(key) ?? ''
}

watch(bubbles, value => {
  if (!hydrating.value && inflight.canPersist(hydratedUserId.value))
    history.save(value)
}, { deep: true })

watch(activeThreadId, value => {
  if (!hydrating.value && inflight.canPersist(hydratedUserId.value))
    persistThreadId(hydratedUserId.value, value)
})

function loadHistory() {
  const userId = session.isLoggedIn ? session.userId : null

  hydrating.value = true
  bubbles.value = userId ? history.load([]) : []
  activeThreadId.value = restoreThreadId(userId)
  hydratedUserId.value = userId
  nextTick(() => {
    hydrating.value = false
  })
}

function startNewAssistantThread() {
  if (sending.value)
    return

  hydrating.value = true
  activeThreadId.value = ''
  persistThreadId(hydratedUserId.value ?? (session.isLoggedIn ? session.userId : null), '')
  bubbles.value = []
  statusText.value = ''
  state.value = 'idle'
  nextTick(() => {
    hydrating.value = false
    if (inflight.canPersist(hydratedUserId.value))
      history.save([])
  })
}

onMounted(() => {
  loadHistory()
  restoreWindowSize()
  window.addEventListener('keydown', onWindowKeydown)
  window.addEventListener('resize', onViewportResize)
})

inflight.watchIdentity(loadHistory)

onBeforeUnmount(() => {
  stopResize()
  window.removeEventListener('keydown', onWindowKeydown)
  window.removeEventListener('resize', onViewportResize)
})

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
      label: `帮我看看${pageLabel}重点`,
      prompt: `请用通俗的白话帮我梳理一下${pageLabel}现在有哪些重点数据和需要我优先关注的事项。`,
      icon: 'tabler-sparkles',
    },
    {
      id: 'page-exceptions',
      label: '排查异常和待处理事项',
      prompt: `请帮我检查${pageLabel}里有没有异常记录或卡住的单据，用大白话告诉我原因和处理建议。`,
      icon: 'tabler-alert-circle',
    },
  ]

  if (canSuggest.value) {
    items.push({
      id: 'draft-suggestion',
      label: '整理一条待审批工作建议',
      prompt: `请结合${pageLabel}的现状帮我起草一条提交给主管审核的处理建议，先不要直接改动正式数据。`,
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

const selectedContextLabel = computed(() => {
  const val = selectedId.value
  if (!val)
    return ''

  return isUuidLike(val) ? '已选中当前业务记录' : val
})

watch(() => uiBridge.handoffPayload.value?.nonce, () => {
  const payload = uiBridge.consumeHandoff()
  if (!payload)
    return

  minimized.value = false
  open.value = true
  activeThreadId.value = payload.threadId
  persistThreadId(hydratedUserId.value ?? (session.isLoggedIn ? session.userId : null), payload.threadId)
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
  if (part.meta?.threadId && part.meta.threadId !== activeThreadId.value)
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

async function sendMessage(text: string, attachedFiles: File[] = []) {
  const cleanedText = text.trim()
  const finalPrompt = cleanedText || (attachedFiles.length > 0 ? '请读取我上传的附件并按内容处理。' : '')
  if (!aiMode.isEnabled || !finalPrompt || sending.value)
    return

  const ticket = inflight.begin()
  const modelLabel = selectedModel.value.trim()
  const pendingUiActions: AgentUiAction[] = []

  const displayText = attachedFiles.length > 0
    ? `${finalPrompt}\n[附件: ${attachedFiles.map(item => item.name).join('、')}]`
    : finalPrompt

  draft.value = ''
  pendingFiles.value = []
  sending.value = true
  state.value = 'loading'
  statusText.value = modelLabel ? `正在使用 ${modelLabel} 分析与联动页面…` : '正在调用页面助理…'
  lastPrompt.value = finalPrompt
  bubbles.value.push({ id: `u-${bubbles.value.length + 1}`, role: 'user', text: displayText, local: true })

  try {
    await adapter.sendMessage({
      pageName: pageName.value,
      route: route.path,
      selectedId: selectedId.value,
      locale: String(locale.value).startsWith('en') ? 'en' : 'zh-CN',
      threadId: activeThreadId.value || null,
      model: modelLabel || null,
      files: attachedFiles,
    }, finalPrompt, part => {
      inflight.writeIfCurrent(ticket, () => pushPart(part, pendingUiActions))
    })
    if (inflight.isLatest(ticket)) {
      state.value = 'idle'
      statusText.value = ''

      const lastAction = pendingUiActions[pendingUiActions.length - 1]
      if (lastAction)
        uiBridge.triggerUiAction(router, route.path, lastAction)
      else if (bubbles.value[bubbles.value.length - 1]?.steps?.length)
        uiBridge.bumpRefresh()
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
  sendMessage(draft.value, [...pendingFiles.value])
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
      :class="{ 'assistant-window--resizing': resizing }"
      :style="windowStyle"
      elevation="12"
      role="dialog"
      :aria-label="t('assistant.title')"
    >
      <div
        v-if="viewportWidth > 600"
        class="assistant-resize-handle assistant-resize-handle--top"
        data-testid="assistant-resize-top"
        title="上下拖动调整高度"
        @pointerdown="startResize('top', $event)"
      />
      <div
        v-if="viewportWidth > 600"
        class="assistant-resize-handle assistant-resize-handle--left"
        data-testid="assistant-resize-left"
        title="左右拖动调整宽度"
        @pointerdown="startResize('left', $event)"
      />
      <div
        v-if="viewportWidth > 600"
        class="assistant-resize-handle assistant-resize-handle--corner"
        data-testid="assistant-resize-corner"
        title="拖动同时调整宽高（双击还原默认尺寸）"
        @pointerdown="startResize('corner', $event)"
        @dblclick.stop="resetWindowSize"
      />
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
          :disabled="sending"
          data-testid="assistant-new-thread"
          title="新建对话"
          aria-label="新建对话"
          @click="startNewAssistantThread"
        >
          <VIcon icon="tabler-message-plus" />
        </VBtn>
        <VBtn
          v-if="viewportWidth > 600"
          icon
          variant="text"
          density="compact"
          data-testid="assistant-toggle-expand"
          :title="isExpandedPreset ? '还原标准尺寸' : '展开宽屏视图'"
          :aria-label="isExpandedPreset ? '还原标准尺寸' : '展开宽屏视图'"
          @click="toggleExpandPreset"
        >
          <VIcon :icon="isExpandedPreset ? 'tabler-arrows-minimize' : 'tabler-arrows-maximize'" />
        </VBtn>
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
      <div class="assistant-window__context px-6 pb-3 text-caption text-medium-emphasis">
        {{ pageName }}
        <span v-if="selectedContextLabel"> · {{ selectedContextLabel }}</span>
        <span v-else> · {{ t('assistant.noSelection') }}</span>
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
        v-model:selected-model="selectedModel"
        v-model:files="pendingFiles"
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
        empty-text="直接用日常口语告诉我您想查什么或想办什么事：查数据、跳页面、填表格、传 Excel 批量建档都能直接帮您办妥。"
        :suggestions="suggestions"
        :model-options="drawerModelOptions"
        model-test-id="drawer-model-select"
        source-label="数据直接来自系统账目 · 安全可控"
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
  flex-direction: column;
  overflow: hidden;
  max-inline-size: calc(100vw - 32px);
  max-block-size: calc(100vh - 32px);
}

.assistant-window--resizing {
  user-select: none;
  transition: none !important;
}

.assistant-resize-handle {
  position: absolute;
  z-index: 25;
  touch-action: none;
}

.assistant-resize-handle--top {
  inset-block-start: 0;
  inset-inline: 16px 16px;
  block-size: 8px;
  cursor: ns-resize;
}

.assistant-resize-handle--left {
  inset-block: 16px 16px;
  inset-inline-start: 0;
  inline-size: 8px;
  cursor: ew-resize;
}

.assistant-resize-handle--corner {
  inset-block-start: 0;
  inset-inline-start: 0;
  inline-size: 16px;
  block-size: 16px;
  cursor: nwse-resize;
}

.assistant-resize-handle--corner::after {
  position: absolute;
  inset-block-start: 5px;
  inset-inline-start: 5px;
  inline-size: 7px;
  block-size: 7px;
  border-inline-start: 2px solid rgba(var(--v-theme-on-surface), .28);
  border-block-start: 2px solid rgba(var(--v-theme-on-surface), .28);
  border-start-start-radius: 3px;
  content: "";
  transition: border-color .15s ease;
}

.assistant-resize-handle--corner:hover::after,
.assistant-resize-handle--top:hover,
.assistant-resize-handle--left:hover {
  border-color: rgba(var(--v-theme-primary), .85);
}

.assistant-resize-handle--top:hover,
.assistant-resize-handle--left:hover {
  background: rgba(var(--v-theme-primary), .12);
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

.assistant-window :deep(.chat-message-hint) {
  display: none;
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
