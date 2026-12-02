<script setup lang="ts">
import { useDisplay } from 'vuetify'
import { PerfectScrollbar } from 'vue3-perfect-scrollbar'
import { createAgentAdapter } from '@/agent/index'
import type { AgentCard, AgentCitation, AgentPart, AgentStepSummary, AgentUiAction } from '@/agent/adapter'
import { fetchChat, fetchThreadMessages } from '@/api/agent'
import { recordSuggestionStep, submitAgentSuggestion } from '@/api/agent-module'
import { fetchAgentModelConfig, fetchRemoteAgentModels, saveAgentModelConfig } from '@/api/foundation'
import ChatThread from '@/components/chat/ChatThread.vue'
import type { ChatState, ChatSuggestion } from '@/components/chat/types'
import { useChatHistory } from '@/components/chat/useChatHistory'
import { useChatInflight } from '@/components/chat/useChatInflight'
import { useAgentUiBridge } from '@/composables/useAgentUiBridge'
import { useAiModeStore } from '@/stores/ai-mode'
import { useSessionStore } from '@/stores/session'
import type { ChatMessage, ChatThread as ChatThreadModel } from '@/types/domain'
import { can } from '@/utils/permission'

definePage({ meta: { layoutWrapperClasses: 'layout-content-height-fixed' } })

interface Bubble extends ChatMessage {
  card?: AgentCard
  submitted?: boolean
  local?: boolean
}

const { t, locale } = useI18n({ useScope: 'global' })
const router = useRouter()
const session = useSessionStore()
const aiMode = useAiModeStore()
const uiBridge = useAgentUiBridge()
const vuetifyDisplays = useDisplay()
const { isLeftSidebarOpen } = useResponsiveLeftSidebar(vuetifyDisplays.smAndDown)
const threads = ref<ChatThreadModel[]>([])
const bubbles = ref<Bubble[]>([])
const draft = ref('')
const pendingFiles = ref<File[]>([])
const query = ref('')
const activeId = ref('')
const sending = ref(false)
const state = ref<ChatState>('idle')
const statusText = ref('')
const lastPrompt = ref('')
const latestRunId = ref<string | null>(null)
const selectedModel = ref('')
const availableModels = ref<string[]>([])
const defaultModel = ref('')
const modelBaseUrl = ref('')
const modelRevision = ref<number | undefined>(undefined)
const SIDEBAR_WIDTH_KEY = 'crosserp-chat-sidebar-width'
const DEFAULT_SIDEBAR_WIDTH = 340
const MIN_SIDEBAR_WIDTH = 240
const MAX_SIDEBAR_WIDTH = 560

const modelLoading = ref(false)
const savingDefaultModel = ref(false)
const modelFeedback = ref('')
const sidebarWidth = ref(DEFAULT_SIDEBAR_WIDTH)
const sidebarResizing = ref(false)
const adapter = createAgentAdapter()

let sidebarMoveHandler: ((event: PointerEvent) => void) | null = null
let sidebarStopHandler: (() => void) | null = null

function clampSidebarWidth(rawWidth: number) {
  if (typeof window === 'undefined')
    return rawWidth

  const upper = Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, window.innerWidth - 360))

  return Math.min(upper, Math.max(MIN_SIDEBAR_WIDTH, Math.round(rawWidth)))
}

function stopSidebarResize() {
  if (sidebarMoveHandler) {
    window.removeEventListener('pointermove', sidebarMoveHandler)
    sidebarMoveHandler = null
  }
  if (sidebarStopHandler) {
    window.removeEventListener('pointerup', sidebarStopHandler)
    window.removeEventListener('pointercancel', sidebarStopHandler)
    sidebarStopHandler = null
  }
  if (sidebarResizing.value) {
    sidebarResizing.value = false
    if (typeof window !== 'undefined')
      window.localStorage.setItem(SIDEBAR_WIDTH_KEY, String(sidebarWidth.value))
  }
}

function startSidebarResize(event: PointerEvent) {
  if (event.button !== 0)
    return

  event.preventDefault()
  stopSidebarResize()

  const startX = event.clientX
  const startWidth = sidebarWidth.value

  sidebarResizing.value = true

  sidebarMoveHandler = (moveEvent: PointerEvent) => {
    sidebarWidth.value = clampSidebarWidth(startWidth + (moveEvent.clientX - startX))
  }

  sidebarStopHandler = () => {
    stopSidebarResize()
  }

  window.addEventListener('pointermove', sidebarMoveHandler)
  window.addEventListener('pointerup', sidebarStopHandler)
  window.addEventListener('pointercancel', sidebarStopHandler)
}

function resetSidebarWidth() {
  sidebarWidth.value = DEFAULT_SIDEBAR_WIDTH
  if (typeof window !== 'undefined')
    window.localStorage.setItem(SIDEBAR_WIDTH_KEY, String(sidebarWidth.value))
}

const inflight = useChatInflight({
  userId: () => session.userId,
  isLoggedIn: () => session.isLoggedIn,
  role: () => session.role,
  sending,
  state,
  statusText,
})

const history = useChatHistory<Bubble>(
  computed(() => activeId.value ? `agent-center:${activeId.value}` : 'agent-center:new'),
  computed(() => session.userId),
  computed(() => session.isLoggedIn),
)

const hydratedUserId = ref<string | null>(null)
const hydrating = ref(false)
const canSuggest = computed(() => can(session.role, 'suggest'))
const canManageModels = computed(() => can(session.role, 'update'))

const modelOptions = computed(() => {
  const list = [...availableModels.value]
  const current = selectedModel.value.trim()
  if (current && !list.includes(current))
    list.unshift(current)

  return list
})

const chatSuggestions = computed<ChatSuggestion[]>(() => {
  const items: ChatSuggestion[] = [
    {
      id: 'cup-profit-sales',
      label: '看看哪款保温杯最赚钱',
      prompt: '请帮我查一下哪款保温杯卖得最好、大概赚了多少钱，顺便带我去销售利润详情页看看。',
      icon: 'tabler-chart-line',
    },
    {
      id: 'jump-order-exc',
      label: '查看 9901 异常订单并打开处理页',
      prompt: '请帮我看看目前有哪些异常订单，并直接打开尾号 9901 那笔异常订单带我核对。',
      icon: 'tabler-alert-triangle',
    },
    {
      id: 'prefill-sku-form',
      label: '帮我打开新品登记表填好信息',
      prompt: '帮我在商品管理页面打开新建商品的表格，先填好：名称“户外尼龙战术腰带”、品牌 UrbanTrail、分类“通勤收纳”。',
      icon: 'tabler-forms',
    },
    {
      id: 'purchase-order-help',
      label: '给工厂下 100 件保温杯采购单',
      prompt: '帮我向星耀不锈钢厂开立一张采购单，采购 100 件 500ml 黑色保温杯，单价按 26 元人民币算。',
      icon: 'tabler-shopping-cart-plus',
    },
  ]

  if (canSuggest.value) {
    items.push(
      {
        id: 'create-sku-direct',
        label: '直接帮我新建一款冷水壶',
        prompt: '请直接帮我登记一款新商品：货号 INT-GLASS-01，叫“高硼硅耐热冷水壶 1.5L”，品牌 AeroSip，分类“保温杯壶”，弄完带我看看。',
        icon: 'tabler-plus',
      },
      {
        id: 'smart-sku-delete',
        label: '帮我清理多余新品或下架老品',
        prompt: '帮我检查并清理掉没开单测试商品，或者告诉我怎么把已有销售记录的老商品安全停用下架。',
        icon: 'tabler-trash-off',
      },
    )
  }

  return items
})

const activeThread = computed(() => threads.value.find(item => item.id === activeId.value))
const visibleThreads = computed(() => threads.value.filter(item => item.title.toLowerCase().includes(query.value.trim().toLowerCase())))

watch(bubbles, value => {
  if (!hydrating.value && inflight.canPersist(hydratedUserId.value))
    history.save(value)
}, { deep: true })

async function loadModelChoices() {
  if (!session.isLoggedIn)
    return

  modelLoading.value = true
  try {
    const cfg = await fetchAgentModelConfig()

    defaultModel.value = cfg.model
    modelBaseUrl.value = cfg.baseUrl
    modelRevision.value = cfg.revision
    availableModels.value = cfg.availableModels.length > 0 ? cfg.availableModels : [cfg.model]
    if (!selectedModel.value || !availableModels.value.includes(selectedModel.value))
      selectedModel.value = cfg.model

    if (
      canManageModels.value
      && cfg.hasApiKey
      && !cfg.baseUrl.startsWith('offline://')
      && cfg.availableModels.length <= 1
    ) {
      const remote = await fetchRemoteAgentModels({ baseUrl: cfg.baseUrl })
      if (remote.ok && remote.models.length > 0)
        availableModels.value = remote.models
    }
  }
  catch {
    // 非管理员或首次未配置时保留空列表，不阻断页面交互
  }
  finally {
    modelLoading.value = false
  }
}

async function refreshRemoteModels() {
  if (!modelBaseUrl.value || modelBaseUrl.value.startsWith('offline://'))
    return

  modelLoading.value = true
  modelFeedback.value = ''
  try {
    const remote = await fetchRemoteAgentModels({ baseUrl: modelBaseUrl.value })
    if (remote.ok && remote.models.length > 0) {
      availableModels.value = remote.models
      modelFeedback.value = `已同步 ${remote.models.length} 个对话模型`
    }
  }
  catch (err) {
    modelFeedback.value = err instanceof Error ? err.message : '拉取远端模型失败'
  }
  finally {
    modelLoading.value = false
  }
}

async function saveAsDefaultModel() {
  const chosen = selectedModel.value.trim()
  if (!chosen || !modelBaseUrl.value || savingDefaultModel.value)
    return

  savingDefaultModel.value = true
  modelFeedback.value = ''
  try {
    const saved = await saveAgentModelConfig({
      baseUrl: modelBaseUrl.value,
      model: chosen,
      expectedRevision: modelRevision.value,
    })

    defaultModel.value = saved.model
    modelRevision.value = saved.revision
    if (saved.availableModels.length > 0)
      availableModels.value = saved.availableModels
    modelFeedback.value = `默认模型已切换为 ${saved.model}`
  }
  catch (err) {
    modelFeedback.value = err instanceof Error ? err.message : '保存默认模型失败'
  }
  finally {
    savingDefaultModel.value = false
  }
}

async function selectThread(threadId: string) {
  if (sending.value)
    return

  if (vuetifyDisplays.smAndDown.value)
    isLeftSidebarOpen.value = false
  activeId.value = threadId
  latestRunId.value = null
  hydrating.value = true
  try {
    const msgs = await fetchThreadMessages(threadId)

    bubbles.value = history.load(msgs.map(message => ({ ...message, local: false })))
  }
  finally {
    hydrating.value = false
  }
}

function startNewThread() {
  if (sending.value)
    return

  activeId.value = ''
  latestRunId.value = null
  hydrating.value = true
  bubbles.value = []
  nextTick(() => {
    hydrating.value = false
  })
  if (vuetifyDisplays.smAndDown.value)
    isLeftSidebarOpen.value = false
}

async function loadChat() {
  const userId = session.isLoggedIn ? session.userId : null

  hydrating.value = true
  bubbles.value = []

  if (!userId) {
    threads.value = []
    activeId.value = ''
    hydratedUserId.value = null
    hydrating.value = false

    return
  }

  const [payload] = await Promise.all([
    fetchChat(),
    loadModelChoices(),
  ])

  if (!session.isLoggedIn || session.userId !== userId)
    return

  threads.value = payload.threads
  activeId.value = payload.threads[0]?.id ?? ''
  bubbles.value = history.load(payload.messages.map(message => ({ ...message, local: false })))
  hydratedUserId.value = userId
  hydrating.value = false
}

onMounted(() => {
  if (typeof window !== 'undefined') {
    const saved = Number(window.localStorage.getItem(SIDEBAR_WIDTH_KEY))
    if (Number.isFinite(saved) && saved >= MIN_SIDEBAR_WIDTH)
      sidebarWidth.value = clampSidebarWidth(saved)
  }

  loadChat()
})
onBeforeUnmount(stopSidebarResize)
inflight.watchIdentity(() => {
  latestRunId.value = null
  selectedModel.value = ''
  loadChat()
})

function pushPart(part: AgentPart, pendingUiActions: AgentUiAction[]) {
  if (part.meta?.threadId && !activeId.value)
    activeId.value = part.meta.threadId
  if (part.meta?.runId)
    latestRunId.value = part.meta.runId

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
    id: `local-${bubbles.value.length + 1}`,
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
  statusText.value = modelLabel ? `正在使用 ${modelLabel} 分析与调度能力…` : '正在调用页面助理…'
  lastPrompt.value = finalPrompt
  bubbles.value.push({ id: `local-${bubbles.value.length + 1}`, role: 'user', text: displayText, local: true })

  try {
    await adapter.sendMessage({
      pageName: t('agentModule.chat.title'),
      route: '/agent/chat',
      selectedId: null,
      locale: String(locale.value).startsWith('en') ? 'en' : 'zh-CN',
      threadId: activeId.value || null,
      model: modelLabel || null,
      files: attachedFiles,
    }, finalPrompt, part => {
      inflight.writeIfCurrent(ticket, () => pushPart(part, pendingUiActions))
    })
    if (inflight.isLatest(ticket)) {
      state.value = 'idle'
      statusText.value = ''
      fetchChat().then(res => {
        if (inflight.isLatest(ticket))
          threads.value = res.threads
      }).catch(() => undefined)

      const lastAction = pendingUiActions[pendingUiActions.length - 1]
      if (lastAction) {
        uiBridge.triggerUiAction(router, '/agent/chat', lastAction, {
          threadId: activeId.value,
          model: selectedModel.value,
          bubbles: bubbles.value as unknown as Array<Record<string, unknown>>,
        })
      }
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
    isLeftSidebarOpen.value = false

    return
  }

  inflight.invalidate()
  sending.value = false
  state.value = 'cancelled'
  statusText.value = '已取消本次请求。'
}

async function submitSuggestion(message: { id: string }) {
  const bubble = bubbles.value.find(item => item.id === message.id)

  if (!bubble?.card?.draft || !canSuggest.value)
    return
  const approval = await submitAgentSuggestion(bubble.card.draft)

  bubble.submitted = true
  if (latestRunId.value)
    await recordSuggestionStep(latestRunId.value, approval.id)
}
</script>

<template>
  <VLayout
    class="chat-app-layout"
    style="z-index: 0;"
    @keydown.esc="vuetifyDisplays.smAndDown.value && (isLeftSidebarOpen = false)"
  >
    <VNavigationDrawer
      v-model="isLeftSidebarOpen"
      absolute
      touchless
      location="start"
      :width="sidebarWidth"
      class="chat-list-sidebar"
      :temporary="$vuetify.display.smAndDown"
      :permanent="$vuetify.display.mdAndUp"
    >
      <div class="chat-list-header d-flex align-center gap-2">
        <AppTextField
          v-model="query"
          :placeholder="t('chat.threads')"
          density="compact"
          class="flex-grow-1"
        />
        <VBtn
          icon
          color="primary"
          variant="tonal"
          size="small"
          title="新建对话"
          aria-label="新建对话"
          @click="startNewThread"
        >
          <VIcon icon="tabler-plus" />
        </VBtn>
      </div>
      <VDivider />
      <div class="chat-list-caption px-5 py-3 text-caption text-medium-emphasis">
        我的会话
      </div>
      <PerfectScrollbar
        tag="ul"
        class="chat-contacts-list px-3 py-2"
        :options="{ wheelPropagation: false }"
      >
        <li
          v-for="thread in visibleThreads"
          :key="thread.id"
          class="chat-contact cursor-pointer d-flex align-center"
          :class="{ 'chat-contact-active': thread.id === activeId }"
          @click="selectThread(thread.id)"
        >
          <VAvatar
            size="40"
            color="primary"
            variant="tonal"
          >
            <span>{{ thread.title.slice(0, 1) }}</span>
          </VAvatar>
          <div class="flex-grow-1 ms-4 overflow-hidden">
            <p class="text-base text-high-emphasis mb-0">
              {{ thread.title }}
            </p>
            <p class="mb-0 text-truncate text-body-2 text-medium-emphasis">
              {{ thread.updatedAt }}
            </p>
          </div>
        </li>
      </PerfectScrollbar>
      <div
        v-if="vuetifyDisplays.mdAndUp.value"
        class="chat-sidebar-resizer"
        data-testid="chat-sidebar-resizer"
        title="左右拖动调整会话栏与对话区宽度（双击重置）"
        @pointerdown="startSidebarResize"
        @dblclick.stop="resetSidebarWidth"
      />
    </VNavigationDrawer>
    <VMain class="chat-content-container">
      <div class="d-flex flex-column h-100">
        <div class="active-chat-header d-flex align-center text-medium-emphasis bg-surface gap-2">
          <IconBtn
            v-if="$vuetify.display.smAndDown || !isLeftSidebarOpen"
            class="me-1"
            @click="isLeftSidebarOpen = true"
          >
            <VIcon icon="tabler-menu-2" />
          </IconBtn>
          <VAvatar
            size="40"
            color="primary"
            variant="tonal"
          >
            <VIcon icon="tabler-message-chatbot" />
          </VAvatar>
          <div class="flex-grow-1 ms-2 overflow-hidden">
            <div class="text-h6 mb-0 font-weight-regular text-truncate">
              {{ activeThread?.title || t('chat.title') }}
            </div>
            <p class="text-truncate mb-0 text-body-2">
              {{ modelFeedback || t('agentModule.chat.subtitle') }}
            </p>
          </div>
          <VChip
            size="small"
            color="primary"
            variant="tonal"
          >
            受控助手
          </VChip>
        </div>
        <VDivider />
        <VAlert
          v-if="!aiMode.isEnabled"
          type="info"
          variant="tonal"
          class="ma-4 mb-0"
        >
          {{ t('assistant.aiClosed') }}
        </VAlert>
        <ChatThread
          v-model="draft"
          v-model:selected-model="selectedModel"
          v-model:files="pendingFiles"
          :messages="bubbles"
          :assistant-name="t('chat.title')"
          :self-name="session.displayName"
          :placeholder="t('agentModule.chat.placeholder')"
          :send-label="t('chat.send')"
          :loading="sending"
          :state="state"
          :status-text="statusText"
          :ai-enabled="aiMode.isEnabled"
          :disabled-reason="t('assistant.aiClosed')"
          empty-title="有什么我可以帮您的吗？"
          empty-text="就像和同事聊天一样直接说：我可以帮您查销量算利润、把关异常订单、打开并填写各类单据，还能把您上传的 Excel/CSV 表格逐条录入系统。"
          :suggestions="chatSuggestions"
          :model-options="modelOptions"
          :model-loading="modelLoading"
          model-test-id="chat-model-select"
          source-label="数据直接来自系统账目 · 安全可控"
          @send="send"
          @suggestion="sendMessage"
          @retry="retry"
          @cancel="cancel"
          @navigate-citation="cite => cite.href && uiBridge.navigateWithAssistant(router, '/agent/chat', cite.href, cite.label || cite.entityLabel, { threadId: activeId, model: selectedModel, bubbles: bubbles as unknown as Array<Record<string, unknown>> })"
          @trigger-action="act => uiBridge.triggerUiAction(router, '/agent/chat', act, { threadId: activeId, model: selectedModel, bubbles: bubbles as unknown as Array<Record<string, unknown>> })"
        >
          <template #composer-tools>
            <VBtn
              v-if="canManageModels && modelBaseUrl && !modelBaseUrl.startsWith('offline://')"
              icon
              size="x-small"
              variant="text"
              :loading="modelLoading"
              title="刷新远端模型列表"
              aria-label="刷新远端模型列表"
              @click="refreshRemoteModels"
            >
              <VIcon
                icon="tabler-refresh"
                size="16"
              />
            </VBtn>
            <VBtn
              v-if="canManageModels && selectedModel && selectedModel !== defaultModel"
              icon
              size="x-small"
              color="primary"
              variant="tonal"
              :loading="savingDefaultModel"
              title="保存为全局默认模型"
              aria-label="保存为全局默认模型"
              @click="saveAsDefaultModel"
            >
              <VIcon
                icon="tabler-device-floppy"
                size="16"
              />
            </VBtn>
          </template>
          <template #message-after="{ message }">
            <VCard
              v-if="message.card"
              variant="tonal"
              :color="message.card.kind === 'suggestion' ? 'warning' : 'info'"
              class="mt-2"
            >
              <VCardItem>
                <VCardTitle class="text-body-1">
                  {{ message.card.title }}
                </VCardTitle>
              </VCardItem>
              <VCardText>
                <div
                  v-for="line in message.card.lines"
                  :key="line.label"
                  class="d-flex justify-space-between gap-4 text-body-2"
                >
                  <span>{{ line.label }}</span><strong>{{ line.value }}</strong>
                </div>
                <VBtn
                  v-if="message.card.draft"
                  class="mt-3"
                  size="small"
                  :disabled="message.submitted || !canSuggest"
                  @click="submitSuggestion(message)"
                >
                  {{ message.submitted ? t('assistant.submitted') : t('assistant.submit') }}
                </VBtn>
              </VCardText>
            </VCard>
          </template>
        </ChatThread>
      </div>
    </VMain>
  </VLayout>
</template>

<style lang="scss">
@use "@styles/variables/vuetify";
@use "@core/scss/base/mixins";

.chat-app-layout {
  border-radius: vuetify.$card-border-radius;
  @include mixins.elevation(vuetify.$card-elevation);

  .chat-list-header,
  .active-chat-header {
    min-block-size: 76px;
    padding-inline: 1.5rem;
  }
}

.chat-contact {
  min-block-size: 4.5rem;
  border-radius: .375rem;
  padding-block: .75rem;
  padding-inline: .75rem;

  &.chat-contact-active {
    background: rgba(var(--v-theme-primary), .12);
  }

  &:hover {
    background: rgba(var(--v-theme-primary), .06);
  }
}

.chat-thread {
  min-block-size: 0;
  flex: 1 1 auto;
  block-size: auto;
}

.chat-content-container {
  min-inline-size: 0;
}

.chat-sidebar-resizer {
  position: absolute;
  z-index: 10;
  inset-block: 0;
  inset-inline-end: 0;
  inline-size: 6px;
  cursor: col-resize;
  touch-action: none;
  transition: background-color .15s ease;
}

.chat-sidebar-resizer:hover {
  background: rgba(var(--v-theme-primary), .24);
}

.chat-content-container > .d-flex > .v-alert {
  flex: 0 0 auto;
}

@media (max-width: 600px) {
  .chat-app-layout {
    border-radius: 0;
  }

  .chat-list-header,
  .active-chat-header {
    min-block-size: 64px;
    padding-inline: 1rem;
  }

  .active-chat-header .v-chip {
    display: none;
  }
}
</style>
