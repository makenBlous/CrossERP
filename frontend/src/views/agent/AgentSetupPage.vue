<script setup lang="ts">
import type { AgentModelConfig, AgentModelConfigTestResult } from '@/api/foundation'
import {
  fetchAgentModelConfig,
  fetchRemoteAgentModels,
  saveAgentModelConfig,
  testAgentModelConfig,
} from '@/api/foundation'

const BAILIAN_TOKEN_PLAN_BASE_URL = 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1'
const BAILIAN_STANDARD_BASE_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
const DEFAULT_OFFLINE_BASE_URL = 'offline://deterministic'
const DEFAULT_OFFLINE_MODEL = 'deterministic-worker-v1'

const RECOMMENDED_ONLINE_MODELS = [
  'auto',
  'qwen3.7-max',
  'qwen3.7-plus',
  'qwen3.8-flash',
  'deepseek-v4-pro',
  'glm-5.3',
]

const loading = ref(true)
const saving = ref(false)
const testing = ref(false)
const fetchingModels = ref(false)
const showApiKey = ref(false)
const config = ref<AgentModelConfig | null>(null)
const lastTestResult = ref<AgentModelConfigTestResult | null>(null)

const baseUrl = ref('')
const apiKey = ref('')
const model = ref('')
const remoteModels = ref<string[]>([])
const modelListSource = ref<'remote' | 'recommended'>('recommended')
const temperatureText = ref('')
const maxTokensText = ref('')

const feedbackMessage = ref('')
const feedbackType = ref<'success' | 'error' | 'info'>('info')

const apiKeyPlaceholder = computed(() => {
  if (config.value?.hasApiKey)
    return `已加密保存（${config.value.maskedApiKey ?? '****'}），留空则沿用原密钥`

  return '请填入专属 API Key，例如阿里云百炼 Token Plan 的 sk-sp-...'
})

const modelOptions = computed(() => {
  const trimmedUrl = baseUrl.value.trim()

  const baseList = trimmedUrl.startsWith('offline://')
    ? [DEFAULT_OFFLINE_MODEL]
    : (remoteModels.value.length > 0 ? remoteModels.value : RECOMMENDED_ONLINE_MODELS)

  const currentModel = model.value.trim()
  if (currentModel && !baseList.includes(currentModel))
    return [currentModel, ...baseList]

  return baseList
})

const modelHintText = computed(() => {
  if (baseUrl.value.trim().startsWith('offline://'))
    return '当前为本地离线模式，仅使用系统内置确定性模式。'

  if (modelListSource.value === 'remote' && remoteModels.value.length > 0)
    return `已从远端拉取 ${remoteModels.value.length} 个可用模型，可直接下拉选择或输入其它模型名。`

  return '下拉选择推荐模型，或输入服务地址与密钥后点击「获取远端模型」拉取最新可用列表。'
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
    throw new Error('生成温度必须在 0 到 2 之间')

  return value
}

function parseMaxTokensInput(): number | null {
  const raw = maxTokensText.value.trim()
  if (!raw)
    return null

  const value = Number(raw)
  if (!Number.isInteger(value) || value < 1 || value > 2000000)
    throw new Error('最大回复长度必须为 1 到 2000000 之间的整数')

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

async function loadRemoteModels(showNotice: boolean) {
  const cleanedUrl = baseUrl.value.trim()
  if (!cleanedUrl) {
    if (showNotice) {
      feedbackType.value = 'error'
      feedbackMessage.value = '请先填写服务地址，再获取远端模型列表'
    }

    return
  }

  if (cleanedUrl.startsWith('offline://')) {
    remoteModels.value = [DEFAULT_OFFLINE_MODEL]
    modelListSource.value = 'remote'
    if (showNotice) {
      feedbackType.value = 'info'
      feedbackMessage.value = '本地离线模式无需从远端拉取模型'
    }

    return
  }

  fetchingModels.value = true
  try {
    const result = await fetchRemoteAgentModels({
      baseUrl: cleanedUrl,
      apiKey: apiKey.value.trim() || undefined,
    })

    if (result.ok && result.models.length > 0) {
      remoteModels.value = result.models
      modelListSource.value = 'remote'
      if (!model.value.trim() || model.value.trim() === DEFAULT_OFFLINE_MODEL)
        model.value = result.models[0]!

      if (showNotice) {
        feedbackType.value = 'success'
        feedbackMessage.value = result.message || `已获取 ${result.models.length} 个远端可用模型`
      }
    }
    else if (showNotice) {
      feedbackType.value = result.ok ? 'info' : 'error'
      feedbackMessage.value = result.message || '远端暂未返回可选模型，可直接在下方手动输入模型名称'
    }
  }
  catch (err) {
    if (showNotice) {
      feedbackType.value = 'error'
      feedbackMessage.value = err instanceof Error ? err.message : String(err)
    }
  }
  finally {
    fetchingModels.value = false
  }
}

async function loadConfig() {
  loading.value = true
  feedbackMessage.value = ''
  try {
    const loaded = await fetchAgentModelConfig()

    syncFormFromConfig(loaded)
    if (loaded.hasApiKey && !loaded.baseUrl.startsWith('offline://'))
      await loadRemoteModels(false)
  }
  catch (err) {
    feedbackType.value = 'error'
    feedbackMessage.value = err instanceof Error ? err.message : String(err)
  }
  finally {
    loading.value = false
  }
}

function applyPreset(nextUrl: string, defaultModel: string, notice: string) {
  baseUrl.value = nextUrl
  if (!model.value.trim() || model.value.trim() === DEFAULT_OFFLINE_MODEL || nextUrl.startsWith('offline://'))
    model.value = defaultModel

  if (nextUrl.startsWith('offline://'))
    apiKey.value = ''

  remoteModels.value = []
  modelListSource.value = 'recommended'
  feedbackType.value = 'info'
  feedbackMessage.value = notice
}

function handleApiKeyBlur() {
  const cleanedUrl = baseUrl.value.trim()
  if (!cleanedUrl || cleanedUrl.startsWith('offline://'))
    return

  if (apiKey.value.trim().length > 0 || config.value?.hasApiKey)
    loadRemoteModels(false)
}

async function persistForm(): Promise<AgentModelConfig> {
  const cleanedUrl = baseUrl.value.trim()
  const cleanedModel = model.value.trim()
  if (!cleanedUrl)
    throw new Error('请填写服务地址')
  if (!cleanedModel)
    throw new Error('请选择或填写对话模型')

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
    feedbackMessage.value = `模型接入设置已加密保存（版本 v${saved.revision}）`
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

    const result = await testAgentModelConfig({
      reason: '页面手动测试连接',
      baseUrl: baseUrl.value.trim(),
      model: model.value.trim(),
    })

    lastTestResult.value = result
    if (config.value) {
      config.value = {
        ...config.value,
        lastTestAt: result.lastTestAt,
        lastTestOk: result.ok,
      }
    }

    feedbackType.value = result.ok ? 'success' : 'error'
    feedbackMessage.value = result.message || (result.ok ? '模型连接测试成功' : '模型连接测试失败')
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
          模型接入设置
        </h4>
        <p class="text-body-1 text-medium-emphasis mb-0">
          配置用于智能问答和业务辅助的大模型服务地址、密钥与对话模型
        </p>
      </div>
      <div class="d-flex align-center gap-2">
        <VBtn
          color="primary"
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
      所有智能体助手均受当前登录人的角色与数据范围约束，财务入账、审批和权限修改仍需人工确认。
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
        md="7"
      >
        <VCard :loading="loading || saving || testing">
          <VCardItem>
            <VCardTitle>接入参数配置</VCardTitle>
            <template #append>
              <VChip
                v-if="config"
                size="small"
                color="primary"
                variant="tonal"
              >
                配置版本 v{{ config.revision }}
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
                {{ config?.hasApiKey ? `密钥已保存 (${config.maskedApiKey})` : '尚未配置密钥' }}
              </VChip>
              <VChip
                v-if="config?.lastTestOk !== null && config?.lastTestOk !== undefined"
                :color="config.lastTestOk ? 'success' : 'error'"
                size="small"
                variant="tonal"
              >
                {{ config.lastTestOk ? '最近连接测试通过' : '最近连接测试失败' }}
              </VChip>
            </div>

            <div class="d-flex flex-wrap gap-2 mb-5">
              <VBtn
                size="small"
                color="primary"
                variant="tonal"
                prepend-icon="tabler-sparkles"
                @click="applyPreset(BAILIAN_TOKEN_PLAN_BASE_URL, 'auto', '已填入阿里云百炼 Token Plan（北京）服务地址，请填写专属 API Key 后拉取或选择模型。')"
              >
                阿里云百炼 Token Plan（北京）
              </VBtn>
              <VBtn
                size="small"
                color="secondary"
                variant="tonal"
                @click="applyPreset(BAILIAN_STANDARD_BASE_URL, 'qwen-plus', '已填入阿里云百炼标准兼容地址。')"
              >
                阿里云百炼（标准按量）
              </VBtn>
              <VBtn
                size="small"
                color="secondary"
                variant="text"
                @click="applyPreset(DEFAULT_OFFLINE_BASE_URL, DEFAULT_OFFLINE_MODEL, '已切回本地离线默认值，点击保存即可生效。')"
              >
                本地离线模式
              </VBtn>
            </div>

            <VRow>
              <VCol cols="12">
                <AppTextField
                  v-model="baseUrl"
                  label="服务地址 (Base URL)"
                  placeholder="https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
                />
              </VCol>

              <VCol cols="12">
                <AppTextField
                  v-model="apiKey"
                  :type="showApiKey ? 'text' : 'password'"
                  label="接口密钥 (API Key)"
                  :placeholder="apiKeyPlaceholder"
                  :append-inner-icon="showApiKey ? 'tabler-eye-off' : 'tabler-eye'"
                  @click:append-inner="showApiKey = !showApiKey"
                  @blur="handleApiKeyBlur"
                />
              </VCol>

              <VCol cols="12">
                <div class="d-flex flex-wrap align-end gap-2">
                  <AppCombobox
                    v-model="model"
                    :items="modelOptions"
                    :loading="fetchingModels"
                    label="对话模型 (Model)"
                    placeholder="请选择远端模型，或直接输入模型名称"
                    class="flex-grow-1"
                  />
                  <VBtn
                    color="primary"
                    variant="tonal"
                    :loading="fetchingModels"
                    :disabled="loading || saving || testing"
                    prepend-icon="tabler-refresh"
                    @click="loadRemoteModels(true)"
                  >
                    获取远端模型
                  </VBtn>
                </div>
                <div class="text-caption text-medium-emphasis mt-1">
                  {{ modelHintText }}
                </div>
              </VCol>

              <VCol
                cols="12"
                sm="6"
              >
                <AppTextField
                  v-model="temperatureText"
                  label="生成温度（可选，0–2）"
                  placeholder="默认留空"
                />
              </VCol>

              <VCol
                cols="12"
                sm="6"
              >
                <AppTextField
                  v-model="maxTokensText"
                  label="最大回复长度（可选）"
                  placeholder="默认留空"
                />
              </VCol>
            </VRow>

            <div class="d-flex flex-wrap gap-3 mt-6">
              <VBtn
                color="primary"
                :loading="saving"
                :disabled="loading || testing"
                prepend-icon="tabler-device-floppy"
                @click="handleSave"
              >
                保存设置
              </VBtn>
              <VBtn
                color="success"
                variant="tonal"
                :loading="testing"
                :disabled="loading || saving"
                prepend-icon="tabler-activity-heartbeat"
                @click="handleSaveAndTest"
              >
                保存并测试连接
              </VBtn>
              <VBtn
                variant="text"
                :disabled="loading || saving || testing"
                @click="loadConfig"
              >
                重置
              </VBtn>
            </div>
          </VCardText>
        </VCard>
      </VCol>

      <VCol
        cols="12"
        md="5"
      >
        <VCard class="mb-6">
          <VCardItem>
            <VCardTitle>配置指引（三步完成接入）</VCardTitle>
          </VCardItem>
          <VCardText>
            <VList density="compact">
              <VListItem
                prepend-icon="tabler-world"
                title="1. 选择或填写服务地址"
                subtitle="百炼 Token Plan（北京）默认地址可通过上方快捷按钮一键填入。"
              />
              <VListItem
                prepend-icon="tabler-key"
                title="2. 填入专属接口密钥"
                subtitle="填写订阅套餐对应的 API Key（如 sk-sp- 开头）；保存后服务端加密存储，不再回显明文。"
              />
              <VListItem
                prepend-icon="tabler-list-search"
                title="3. 下拉选择模型并测试连接"
                subtitle="填好密钥后会自动尝试拉取远端模型列表，也可手动输入模型名，再点击「保存并测试连接」。"
              />
            </VList>
          </VCardText>
        </VCard>

        <VCard>
          <VCardItem>
            <VCardTitle>安全与核算说明</VCardTitle>
          </VCardItem>
          <VCardText>
            <VList density="compact">
              <VListItem
                prepend-icon="tabler-calculator"
                title="金额由系统确定性核算"
                subtitle="对话查询利润、对账异常与规则时直接读取系统核算结果，不会交由模型估猜。"
              />
              <VListItem
                prepend-icon="tabler-shield-check"
                title="严格继承账号权限"
                subtitle="模型只能查看当前登录账号权限范围内的订单、库存、财务和报表数据。"
              />
            </VList>
            <div
              v-if="config?.lastTestAt || lastTestResult"
              class="text-caption text-medium-emphasis mt-3"
            >
              最近测试时间：{{ lastTestResult?.lastTestAt ?? config?.lastTestAt ?? '暂无' }}
            </div>
          </VCardText>
        </VCard>
      </VCol>
    </VRow>
  </div>
</template>
