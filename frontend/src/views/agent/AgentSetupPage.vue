<script setup lang="ts">
import type { AgentModelConfig, AgentModelConfigTestResult } from '@/api/foundation'
import { fetchAgentModelConfig, saveAgentModelConfig, testAgentModelConfig } from '@/api/foundation'
import { isRealModule } from '@/api/http'

const BAILIAN_TOKEN_PLAN_BASE_URL = 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1'
const DEFAULT_OFFLINE_BASE_URL = 'offline://deterministic'
const DEFAULT_OFFLINE_MODEL = 'deterministic-worker-v1'

const { t } = useI18n({ useScope: 'global' })

const loading = ref(true)
const saving = ref(false)
const testing = ref(false)
const showApiKey = ref(false)
const config = ref<AgentModelConfig | null>(null)
const lastTestResult = ref<AgentModelConfigTestResult | null>(null)

const baseUrl = ref('')
const model = ref('')
const apiKey = ref('')
const temperatureText = ref('')
const maxTokensText = ref('')

const feedbackMessage = ref('')
const feedbackType = ref<'success' | 'error' | 'info'>('info')

const realApiEnabled = computed(() => isRealModule('agent'))

const apiKeyPlaceholder = computed(() => {
  if (config.value?.hasApiKey)
    return `已配置（${config.value.maskedApiKey ?? '****'}），留空保存则保留原密钥`

  return '请填入专属 API Key，例如阿里云百炼 Token Plan 的 sk-sp-...'
})

const hasUnsavedChanges = computed(() => {
  if (!config.value)
    return true

  const parsedTemp = parseTemperatureInput()
  const parsedTokens = parseMaxTokensInput()

  return (
    baseUrl.value.trim() !== config.value.baseUrl
    || model.value.trim() !== config.value.model
    || apiKey.value.trim().length > 0
    || parsedTemp !== config.value.temperature
    || parsedTokens !== config.value.maxTokens
  )
})

function parseTemperatureInput(): number | null {
  const raw = temperatureText.value.trim()
  if (!raw)
    return null

  const value = Number(raw)
  if (!Number.isFinite(value) || value < 0 || value > 2)
    throw new Error('Temperature 必须在 0 到 2 之间')

  return value
}

function parseMaxTokensInput(): number | null {
  const raw = maxTokensText.value.trim()
  if (!raw)
    return null

  const value = Number(raw)
  if (!Number.isInteger(value) || value < 1 || value > 2000000)
    throw new Error('Max Tokens 必须为 1 到 2000000 之间的整数')

  return value
}

function syncFormFromConfig(data: AgentModelConfig) {
  config.value = data
  baseUrl.value = data.baseUrl
  model.value = data.model
  apiKey.value = ''
  temperatureText.value = data.temperature === null ? '' : String(data.temperature)
  maxTokensText.value = data.maxTokens === null ? '' : String(data.maxTokens)
}

async function loadConfig() {
  loading.value = true
  feedbackMessage.value = ''
  try {
    const loaded = await fetchAgentModelConfig()

    syncFormFromConfig(loaded)
  }
  catch (err) {
    feedbackType.value = 'error'
    feedbackMessage.value = err instanceof Error ? err.message : String(err)
  }
  finally {
    loading.value = false
  }
}

function applyBailianPreset() {
  baseUrl.value = BAILIAN_TOKEN_PLAN_BASE_URL
  if (!model.value.trim() || model.value.trim() === DEFAULT_OFFLINE_MODEL)
    model.value = 'qwen-plus'

  feedbackType.value = 'info'
  feedbackMessage.value = '已填入阿里云百炼 Token Plan（北京）地址，请核对模型名并输入 sk-sp-... 专属密钥后点击保存或测试。'
}

function applyOfflinePreset() {
  baseUrl.value = DEFAULT_OFFLINE_BASE_URL
  model.value = DEFAULT_OFFLINE_MODEL
  apiKey.value = ''
  feedbackType.value = 'info'
  feedbackMessage.value = '已填充离线确定性模式默认值，点击保存即可切回本地确定性适配器。'
}

async function persistForm(): Promise<AgentModelConfig> {
  const cleanedUrl = baseUrl.value.trim()
  const cleanedModel = model.value.trim()
  if (!cleanedUrl)
    throw new Error('请填写模型 Base URL')
  if (!cleanedModel)
    throw new Error('请填写模型名称（Model）')

  const saved = await saveAgentModelConfig({
    baseUrl: cleanedUrl,
    model: cleanedModel,
    apiKey: apiKey.value.trim() || undefined,
    temperature: parseTemperatureInput(),
    maxTokens: parseMaxTokensInput(),
    expectedRevision: config.value?.revision,
  })

  syncFormFromConfig(saved)

  return saved
}

async function handleSave() {
  saving.value = true
  feedbackMessage.value = ''
  try {
    const saved = await persistForm()

    feedbackType.value = 'success'
    feedbackMessage.value = `模型配置已加密保存（版本 v${saved.revision}）`
  }
  catch (err) {
    feedbackType.value = 'error'
    feedbackMessage.value = err instanceof Error ? err.message : String(err)
  }
  finally {
    saving.value = false
  }
}

async function handleSaveAndTest() {
  testing.value = true
  feedbackMessage.value = ''
  try {
    let dirty = false
    try {
      dirty = hasUnsavedChanges.value
    }
    catch (validationErr) {
      feedbackType.value = 'error'
      feedbackMessage.value = validationErr instanceof Error ? validationErr.message : String(validationErr)

      return
    }

    if (dirty)
      await persistForm()

    const result = await testAgentModelConfig({ reason: '页面手动连通性测试' })

    lastTestResult.value = result
    if (config.value) {
      config.value = {
        ...config.value,
        lastTestAt: result.lastTestAt,
        lastTestOk: result.ok,
      }
    }

    feedbackType.value = result.ok ? 'success' : 'error'
    feedbackMessage.value = result.message || (result.ok ? '模型连通性测试成功' : '模型连通性测试失败')
  }
  catch (err) {
    feedbackType.value = 'error'
    feedbackMessage.value = err instanceof Error ? err.message : String(err)
  }
  finally {
    testing.value = false
  }
}

onMounted(loadConfig)
</script>

<template>
  <div>
    <div class="d-flex flex-wrap align-center justify-space-between gap-4 mb-6">
      <div>
        <h4 class="text-h4">
          {{ t('agentModule.deerflow.title') }}
        </h4>
        <p class="text-body-1 text-medium-emphasis mb-0">
          配置 OpenAI 兼容大模型（支持阿里云百炼 Token Plan）与 DeerFlow 独立 Worker 接入参数
        </p>
      </div>
      <div class="d-flex align-center gap-2">
        <VChip
          :color="realApiEnabled ? 'success' : 'warning'"
          variant="tonal"
        >
          <VIcon
            start
            icon="tabler-plug-connected"
          />
          {{ realApiEnabled ? '真实接口模式 (REAL)' : '演示 Mock 模式' }}
        </VChip>
        <VBtn
          color="secondary"
          variant="tonal"
          prepend-icon="tabler-message-chatbot"
          to="/agent/chat"
        >
          前往智能体对话
        </VBtn>
      </div>
    </div>

    <VAlert
      type="info"
      variant="tonal"
      class="mb-6"
    >
      {{ t('agentModule.writeBoundary') }}
    </VAlert>

    <VAlert
      v-if="feedbackMessage"
      :type="feedbackType"
      variant="tonal"
      closable
      class="mb-6"
      @click:close="feedbackMessage = ''"
    >
      {{ feedbackMessage }}
    </VAlert>

    <VRow>
      <VCol
        cols="12"
        md="6"
      >
        <VCard :loading="loading || saving || testing">
          <VCardItem>
            <VCardTitle>大模型接入配置（OpenAI 兼容）</VCardTitle>
            <template #append>
              <VChip
                v-if="config"
                size="small"
                color="primary"
                variant="tonal"
              >
                v{{ config.revision }}
              </VChip>
            </template>
          </VCardItem>

          <VCardText>
            <div class="d-flex flex-wrap align-center gap-2 mb-4">
              <VChip
                :color="config?.hasApiKey ? 'success' : 'secondary'"
                size="small"
                variant="tonal"
              >
                {{ config?.hasApiKey ? `密钥已加密 (${config.maskedApiKey})` : '未配置密钥' }}
              </VChip>
              <VChip
                v-if="config?.lastTestOk !== null && config?.lastTestOk !== undefined"
                :color="config.lastTestOk ? 'success' : 'error'"
                size="small"
                variant="tonal"
              >
                {{ config.lastTestOk ? '最近连通测试通过' : '最近连通测试失败' }}
              </VChip>
            </div>

            <div class="d-flex flex-wrap gap-2 mb-5">
              <VBtn
                size="small"
                color="primary"
                variant="tonal"
                prepend-icon="tabler-sparkles"
                @click="applyBailianPreset"
              >
                填入阿里云百炼 Token Plan（北京）
              </VBtn>
              <VBtn
                size="small"
                color="secondary"
                variant="text"
                @click="applyOfflinePreset"
              >
                切回离线确定性模式
              </VBtn>
            </div>

            <VRow>
              <VCol cols="12">
                <AppTextField
                  v-model="baseUrl"
                  label="Base URL（接口地址）"
                  placeholder="https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
                />
              </VCol>

              <VCol cols="12">
                <AppTextField
                  v-model="model"
                  label="Model（模型名称）"
                  placeholder="例如 qwen-plus / qwen-max / deepseek-v3"
                />
              </VCol>

              <VCol cols="12">
                <AppTextField
                  v-model="apiKey"
                  :type="showApiKey ? 'text' : 'password'"
                  label="API Key（服务端 AES-256-GCM 加密，绝不回显）"
                  :placeholder="apiKeyPlaceholder"
                  :append-inner-icon="showApiKey ? 'tabler-eye-off' : 'tabler-eye'"
                  @click:append-inner="showApiKey = !showApiKey"
                />
              </VCol>

              <VCol
                cols="12"
                sm="6"
              >
                <AppTextField
                  v-model="temperatureText"
                  label="Temperature（可选，0–2）"
                  placeholder="默认留空"
                />
              </VCol>

              <VCol
                cols="12"
                sm="6"
              >
                <AppTextField
                  v-model="maxTokensText"
                  label="Max Tokens（可选）"
                  placeholder="默认留空"
                />
              </VCol>
            </VRow>

            <div class="d-flex flex-wrap gap-3 mt-5">
              <VBtn
                color="primary"
                :loading="saving"
                :disabled="loading || testing"
                prepend-icon="tabler-device-floppy"
                @click="handleSave"
              >
                保存配置
              </VBtn>
              <VBtn
                color="success"
                variant="tonal"
                :loading="testing"
                :disabled="loading || saving"
                prepend-icon="tabler-activity-heartbeat"
                @click="handleSaveAndTest"
              >
                保存并测试连通性
              </VBtn>
              <VBtn
                variant="text"
                :disabled="loading || saving || testing"
                @click="loadConfig"
              >
                刷新
              </VBtn>
            </div>
          </VCardText>
        </VCard>
      </VCol>

      <VCol
        cols="12"
        md="6"
      >
        <VCard class="mb-6">
          <VCardItem>
            <VCardTitle>阿里云百炼 Token Plan 接入说明</VCardTitle>
          </VCardItem>
          <VCardText>
            <VList density="compact">
              <VListItem
                prepend-icon="tabler-world"
                title="1. 专属 Base URL（OpenAI 兼容模式）"
                subtitle="中国大陆（北京）：https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
              />
              <VListItem
                prepend-icon="tabler-key"
                title="2. 使用 Token Plan 专属 API Key"
                subtitle="需在百炼「我的订阅 / Token Plan」生成专属 Key（通常为 sk-sp- 开头），不可混用普通按量 Key。"
              />
              <VListItem
                prepend-icon="tabler-tools"
                title="3. 已启用的内置确定性查库工具"
                subtitle="对话时将携带 crosserp_query / crosserp_describe / crosserp_dry_run / crosserp_lineage，严禁 AI 编造或计算金额。"
              />
            </VList>
          </VCardText>
        </VCard>

        <VCard>
          <VCardItem>
            <VCardTitle>{{ t('agentModule.deerflow.setup') }}</VCardTitle>
          </VCardItem>
          <VCardText>
            <VList density="compact">
              <VListItem
                title="/mcp/tools"
                subtitle="CrossERP 只读工具清单（受当前登录人角色、店铺范围与 AI 总开关约束）"
              />
              <VListItem
                title="/api/v1/agent/threads/{id}/messages"
                subtitle="实时 SSE 流式对话入口（连接页面配置的大模型与工具调用闭环）"
              />
            </VList>
            <div
              v-if="config?.lastTestAt || lastTestResult"
              class="text-caption text-medium-emphasis mt-3"
            >
              最近探测时间：{{ lastTestResult?.lastTestAt ?? config?.lastTestAt ?? '暂无' }}
            </div>
          </VCardText>
        </VCard>
      </VCol>
    </VRow>
  </div>
</template>
