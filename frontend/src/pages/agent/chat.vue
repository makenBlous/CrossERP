<script setup lang="ts">
import { useDisplay } from 'vuetify'
import { PerfectScrollbar } from 'vue3-perfect-scrollbar'
import { createAgentAdapter } from '@/agent/index'
import type { AgentCard, AgentPart } from '@/agent/adapter'
import { fetchChat, fetchThreadMessages } from '@/api/agent'
import { recordSuggestionStep, submitAgentSuggestion } from '@/api/agent-module'
import { fetchAgentModelConfig, fetchRemoteAgentModels, saveAgentModelConfig } from '@/api/foundation'
import ChatThread from '@/components/chat/ChatThread.vue'
import type { ChatState, ChatSuggestion } from '@/components/chat/types'
import { useChatHistory } from '@/components/chat/useChatHistory'
import { useChatInflight } from '@/components/chat/useChatInflight'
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
const session = useSessionStore()
const aiMode = useAiModeStore()
const vuetifyDisplays = useDisplay()
const { isLeftSidebarOpen } = useResponsiveLeftSidebar(vuetifyDisplays.smAndDown)
const threads = ref<ChatThreadModel[]>([])
const bubbles = ref<Bubble[]>([])
const draft = ref('')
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
const modelLoading = ref(false)
const savingDefaultModel = ref(false)
const modelFeedback = ref('')
const adapter = createAgentAdapter()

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
      id: 'overview-recon',
      label: '全店对账与经营概览',
      prompt: '请概览当前各店铺的对账运行汇总与开放异常分布，并标出最需关注的项目。',
      icon: 'tabler-chart-dots-3',
    },
    {
      id: 'profit-overview',
      label: '查看利润快照',
      prompt: '请读取当前已存储的 SKU 利润快照，说明各 SKU 利润与成本缺失情况，不要重新计算金额。',
      icon: 'tabler-chart-line',
    },
    {
      id: 'inventory-procurement',
      label: '查询库存与采购单',
      prompt: '请查询当前仓库库存结存与采购订单状态，列出主要记录与出处。',
      icon: 'tabler-package',
    },
  ]

  if (canSuggest.value) {
    items.push({
      id: 'approval-draft',
      label: '起草待审批建议',
      prompt: '请结合当前开放的异常数据，调用受控执行工具提交一条待审批建议，不要直接修改账务或订单。',
      icon: 'tabler-bulb',
    })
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

onMounted(loadChat)
inflight.watchIdentity(() => {
  latestRunId.value = null
  selectedModel.value = ''
  loadChat()
})

function pushPart(part: AgentPart) {
  if (part.meta?.threadId && !activeId.value)
    activeId.value = part.meta.threadId
  if (part.meta?.runId)
    latestRunId.value = part.meta.runId

  const textVal = part.text ?? ''
  if (!textVal && !part.card)
    return

  const last = bubbles.value[bubbles.value.length - 1]

  if (part.kind === 'text' && last?.local && last.role === 'assistant' && !last.card) {
    last.text += textVal

    return
  }

  bubbles.value.push({ id: `local-${bubbles.value.length + 1}`, role: 'assistant', text: textVal, card: part.card, local: true })
}

async function sendMessage(text: string) {
  if (!aiMode.isEnabled || !text || sending.value)
    return

  const ticket = inflight.begin()
  const modelLabel = selectedModel.value.trim()

  draft.value = ''
  sending.value = true
  state.value = 'loading'
  statusText.value = modelLabel ? `正在使用 ${modelLabel} 分析与读取数据…` : '正在读取只读数据…'
  lastPrompt.value = text
  bubbles.value.push({ id: `local-${bubbles.value.length + 1}`, role: 'user', text, local: true })

  try {
    await adapter.sendMessage({
      pageName: t('agentModule.chat.title'),
      route: '/agent/chat',
      selectedId: null,
      locale: String(locale.value).startsWith('en') ? 'en' : 'zh-CN',
      threadId: activeId.value || null,
      model: modelLabel || null,
    }, text, part => {
      inflight.writeIfCurrent(ticket, () => pushPart(part))
    })
    if (inflight.isLatest(ticket)) {
      state.value = 'idle'
      statusText.value = ''
      fetchChat().then(res => {
        if (inflight.isLatest(ticket))
          threads.value = res.threads
      }).catch(() => undefined)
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
      width="370"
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
          <div
            v-if="modelOptions.length > 0"
            class="d-flex align-center gap-1"
          >
            <VSelect
              v-model="selectedModel"
              :items="modelOptions"
              :loading="modelLoading"
              :disabled="sending"
              density="compact"
              variant="outlined"
              hide-details
              label="切换模型"
              data-testid="chat-model-select"
              style="min-inline-size: 185px; max-inline-size: 240px;"
            />
            <VBtn
              v-if="canManageModels && modelBaseUrl && !modelBaseUrl.startsWith('offline://')"
              icon
              size="small"
              variant="text"
              :loading="modelLoading"
              title="刷新远端模型列表"
              aria-label="刷新远端模型列表"
              @click="refreshRemoteModels"
            >
              <VIcon icon="tabler-refresh" />
            </VBtn>
            <VBtn
              v-if="canManageModels && selectedModel && selectedModel !== defaultModel"
              icon
              size="small"
              color="primary"
              variant="tonal"
              :loading="savingDefaultModel"
              title="保存为全局默认模型"
              aria-label="保存为全局默认模型"
              @click="saveAsDefaultModel"
            >
              <VIcon icon="tabler-device-floppy" />
            </VBtn>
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
          empty-title="欢迎来到智能体对话"
          empty-text="从一个问题开始。助手只读取 CrossERP 已存储的快照，写操作会进入人工审批。"
          :suggestions="chatSuggestions"
          source-label="只读数据 · CrossERP 已存储记录"
          @send="send"
          @suggestion="sendMessage"
          @retry="retry"
          @cancel="cancel"
        >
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
