<script setup lang="ts">
const props = withDefaults(defineProps<{
  placeholder: string
  sendLabel: string
  loading?: boolean
  disabled?: boolean
  disabledHint?: string
  modelOptions?: string[]
  modelLoading?: boolean
  modelTestId?: string
}>(), {
  loading: false,
  disabled: false,
  disabledHint: '',
  modelOptions: () => [],
  modelLoading: false,
  modelTestId: 'composer-model-select',
})

const emit = defineEmits<{
  send: []
  cancel: []
}>()

const model = defineModel<string>({ required: true })
const selectedModel = defineModel<string>('selectedModel', { default: '' })
const files = defineModel<File[]>('files', { default: () => [] })

const modelSelectItems = computed(() => props.modelOptions.map(item => ({
  title: item === 'auto' ? '自动优选模型' : item,
  value: item,
})))

const inputMinHeight = ref(40)
const inputResizing = ref(false)

let moveResizeHandler: ((event: PointerEvent) => void) | null = null
let stopResizeHandler: (() => void) | null = null

function stopInputResize() {
  if (moveResizeHandler) {
    window.removeEventListener('pointermove', moveResizeHandler)
    moveResizeHandler = null
  }
  if (stopResizeHandler) {
    window.removeEventListener('pointerup', stopResizeHandler)
    window.removeEventListener('pointercancel', stopResizeHandler)
    stopResizeHandler = null
  }
  inputResizing.value = false
}

function startInputResize(event: PointerEvent) {
  if (event.button !== 0)
    return

  event.preventDefault()
  stopInputResize()

  const startY = event.clientY
  const startHeight = inputMinHeight.value

  inputResizing.value = true

  moveResizeHandler = (moveEvent: PointerEvent) => {
    const nextHeight = startHeight + (startY - moveEvent.clientY)

    inputMinHeight.value = Math.min(280, Math.max(40, Math.round(nextHeight)))
  }

  stopResizeHandler = () => {
    stopInputResize()
  }

  window.addEventListener('pointermove', moveResizeHandler)
  window.addEventListener('pointerup', stopResizeHandler)
  window.addEventListener('pointercancel', stopResizeHandler)
}

onBeforeUnmount(stopInputResize)

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    event.preventDefault()
    emit('cancel')

    return
  }

  if (event.key === 'Enter' && !event.shiftKey) {
    if (event.isComposing || event.keyCode === 229)
      return

    event.preventDefault()
    if (props.loading || props.disabled || (!model.value.trim() && files.value.length === 0))
      return

    emit('send')
  }
}

function onFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const picked = [...input.files ?? []]
  if (picked.length === 0)
    return

  const existing = [...files.value]
  for (const file of picked) {
    if (!existing.some(item => item.name === file.name && item.size === file.size))
      existing.push(file)
  }
  files.value = existing
  input.value = ''
}

function removeFile(index: number) {
  files.value = files.value.filter((_, idx) => idx !== index)
}

const SAMPLE_PROMPT = '我把刚整理好的新品表格传上来了，麻烦帮我逐个建档录入系统，弄好后告诉我一声'

const QUICK_CLERK_CHIPS = [
  {
    label: '看看今天急事',
    prompt: '帮我看看今天有哪些急事、待审批或库存预警需要优先处理？',
  },
  {
    label: '查保温杯赚多少钱',
    prompt: '帮我查一下哪款保温杯卖得最好、净利润是多少，并带我去详情看看。',
  },
  {
    label: '帮工厂下补货单',
    prompt: '帮我给星耀不锈钢厂开一张采购草稿，采购 100 件 500ml 黑色保温杯。',
  },
]

function loadSampleCsv() {
  if (props.disabled || props.loading)
    return

  const csvContent = [
    '内部货号,商品名称,英文名称,品牌,分类,采购单价,币种',
    'INT-KIDS-CUP,极地儿童保温吸管杯 350ml,AeroSip Kids Straw Tumbler,AeroSip,保温杯壶,18.50,CNY',
    'INT-CAMP-LITE,便携折叠露营灯,UrbanTrail Folding Camp Lantern,UrbanTrail,户外装备,36.00,CNY',
    'INT-WASH-BAG,旅行防泼水洗漱收纳包,UrbanTrail Travel Wash Bag,UrbanTrail,收纳箱包,24.80,CNY',
  ].join('\n')

  const sampleFile = new File([csvContent], 'new_products_sample.csv', { type: 'text/csv;charset=utf-8' })
  const nextFiles = files.value.filter(item => item.name !== sampleFile.name)

  nextFiles.push(sampleFile)
  files.value = nextFiles

  if (!model.value.trim())
    model.value = SAMPLE_PROMPT
}

function applyQuickPrompt(promptText: string) {
  if (props.disabled || props.loading)
    return

  model.value = promptText
}
</script>

<template>
  <VForm
    class="chat-log-message-form"
    @submit.prevent="emit('send')"
  >
    <div
      class="chat-composer-shell"
      :class="{ 'chat-composer-shell--resizing': inputResizing }"
      :style="{ '--chat-input-min-h': `${inputMinHeight}px` }"
    >
      <div
        class="chat-composer-resizer"
        data-testid="composer-resize-handle"
        title="上下拖动调整输入框高度（双击恢复默认）"
        @pointerdown="startInputResize"
        @dblclick.stop="inputMinHeight = 40"
      >
        <span class="chat-composer-resizer__bar" />
      </div>
      <div class="chat-quick-bar">
        <VBtn
          size="x-small"
          variant="tonal"
          color="primary"
          rounded="pill"
          prepend-icon="tabler-file-spreadsheet"
          :disabled="disabled || loading"
          data-testid="load-sample-csv-btn"
          @click="loadSampleCsv"
        >
          一键装入示例新品表格试试
        </VBtn>
        <VBtn
          v-for="chip in QUICK_CLERK_CHIPS"
          :key="chip.label"
          size="x-small"
          variant="text"
          color="secondary"
          rounded="pill"
          :disabled="disabled || loading"
          @click="applyQuickPrompt(chip.prompt)"
        >
          {{ chip.label }}
        </VBtn>
      </div>
      <div
        v-if="files.length"
        class="chat-message-attachments"
      >
        <span
          v-for="(file, idx) in files"
          :key="`${file.name}-${file.size}-${idx}`"
          class="chat-message-attachment"
        >
          <VIcon
            icon="tabler-paperclip"
            size="14"
          />
          <span class="text-truncate">{{ file.name }}</span>
          <button
            type="button"
            class="chat-message-attachment__remove"
            :aria-label="`移除附件 ${file.name}`"
            @click="removeFile(idx)"
          >
            <VIcon
              icon="tabler-x"
              size="12"
            />
          </button>
        </span>
      </div>
      <VTextarea
        v-model="model"
        variant="plain"
        hide-details
        density="comfortable"
        class="chat-message-input"
        :placeholder="disabled ? disabledHint : placeholder"
        :disabled="disabled"
        rows="1"
        max-rows="7"
        auto-grow
        @keydown="onKeydown"
      />
      <div class="chat-message-actions">
        <label
          class="chat-message-icon"
          :class="{ 'chat-message-icon--disabled': disabled }"
          title="添加附件"
        >
          <VIcon
            icon="tabler-plus"
            size="21"
          />
          <input
            type="file"
            multiple
            accept=".csv,.tsv,.txt,.md,.json,.xlsx,.xls,.pdf,.docx"
            data-testid="chat-file-input"
            hidden
            :disabled="disabled"
            @change="onFiles"
          >
        </label>
        <div
          v-if="modelOptions.length > 0"
          class="chat-composer-model-wrap"
        >
          <VSelect
            v-model="selectedModel"
            :items="modelSelectItems"
            :loading="modelLoading"
            :disabled="disabled || loading"
            :data-testid="modelTestId"
            :menu-props="{ zIndex: 3200, location: 'top start', maxHeight: 280 }"
            density="compact"
            variant="solo-filled"
            flat
            hide-details
            rounded="pill"
            prepend-inner-icon="tabler-sparkles"
            aria-label="选择对话模型"
            class="chat-composer-model-select"
          />
          <slot name="composer-tools" />
        </div>
        <span class="chat-message-hint">Enter 发送 · Shift+Enter 换行</span>
        <IconBtn
          :disabled="disabled"
          aria-label="语音输入"
          class="chat-message-mic"
        >
          <VIcon
            icon="tabler-microphone"
            size="20"
          />
        </IconBtn>
        <VBtn
          class="chat-send-button"
          color="primary"
          :loading="loading"
          :disabled="disabled || (!model.trim() && files.length === 0)"
          type="submit"
        >
          <VIcon icon="tabler-arrow-up" />
          <span class="chat-send-label">{{ sendLabel }}</span>
        </VBtn>
        <VBtn
          v-if="loading"
          variant="text"
          size="small"
          @click="emit('cancel')"
        >
          取消
        </VBtn>
      </div>
    </div>
  </VForm>
</template>

<style lang="scss">
.chat-log-message-form {
  flex: 0 0 auto;
  margin: .75rem 1.25rem 1.25rem;
}

.chat-composer-shell {
  border: 1px solid rgba(var(--v-theme-on-surface), .12);
  border-radius: 1.25rem;
  background: rgb(var(--v-theme-surface));
  box-shadow: 0 8px 24px rgba(43, 46, 60, .08);
  padding: .15rem .55rem .45rem;
}

.chat-composer-shell--resizing {
  user-select: none;
}

.chat-quick-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .35rem;
  padding: .1rem .35rem .35rem;
}

.chat-composer-resizer {
  display: flex;
  align-items: center;
  justify-content: center;
  block-size: 10px;
  cursor: ns-resize;
  touch-action: none;
}

.chat-composer-resizer__bar {
  inline-size: 36px;
  block-size: 3px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), .16);
  transition: background-color .15s ease, inline-size .15s ease;
}

.chat-composer-resizer:hover .chat-composer-resizer__bar {
  inline-size: 52px;
  background: rgba(var(--v-theme-primary), .65);
}

.chat-message-input {
  .v-field__input {
    min-block-size: var(--chat-input-min-h, 2.5rem);
    max-block-size: min(320px, 45vh);
    overflow-y: auto;
    padding: .35rem .55rem .3rem;
    font-size: 0.9375rem !important;
    line-height: 1.45rem !important;
  }

  .v-field__append-inner {
    align-items: center;
    padding-block-start: 0;
  }

  .v-field__outline { display: none; }
}

.chat-message-actions {
  display: flex;
  align-items: center;
  min-block-size: 2.25rem;
  gap: .3rem;
}

.chat-composer-model-wrap {
  display: inline-flex;
  align-items: center;
  min-inline-size: 0;
  max-inline-size: 100%;
  gap: .15rem;
}

.chat-composer-model-select {
  min-inline-size: 120px;
  max-inline-size: 215px;

  :deep(.v-field) {
    min-block-size: 30px;
    border: 1px solid rgba(var(--v-theme-on-surface), .12);
    background: rgba(var(--v-theme-on-surface), .04);
    font-size: .78rem;
  }

  :deep(.v-field__input) {
    min-block-size: 30px;
    padding-block: 0;
    padding-inline: 2px;
    font-size: .78rem;
  }

  :deep(.v-field__prepend-inner) {
    padding-block: 0;
    color: rgb(var(--v-theme-primary));
  }

  :deep(.v-select__selection-text) {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.chat-message-icon {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  justify-content: center;
  inline-size: 2rem;
  block-size: 2rem;
  border-radius: 50%;
  cursor: pointer;
}

.chat-message-icon:hover {
  background: rgba(var(--v-theme-primary), 0.1);
}

.chat-message-icon--disabled {
  cursor: default;
  opacity: 0.45;
}

.chat-message-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  margin-block-end: 0.5rem;
}

.chat-message-hint {
  flex: 0 1 auto;
  overflow: hidden;
  margin-inline-start: .25rem;
  color: rgba(var(--v-theme-on-surface), .48);
  font-size: .72rem;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-message-mic {
  flex-shrink: 0;
  margin-inline-start: auto;
}

.chat-send-button {
  flex-shrink: 0;
  min-inline-size: 2.35rem;
  block-size: 2.35rem;
  border-radius: 999px;
  padding-inline: .7rem;
}

.chat-send-label {
  margin-inline-start: .25rem;
  font-size: .78rem;
}

.chat-message-attachment {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  max-inline-size: 100%;
  border-radius: 0.45rem;
  background: rgba(var(--v-theme-primary), 0.08);
  padding: 0.25rem 0.45rem;
  font-size: 0.72rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-message-attachment__remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  opacity: 0.72;
  padding: 0;
}

.chat-message-attachment__remove:hover {
  opacity: 1;
}

@media (max-width: 600px) {
  .chat-log-message-form {
    margin: .55rem .65rem .75rem;
  }

  .chat-message-hint,
  .chat-send-label {
    display: none;
  }

  .chat-send-button {
    inline-size: 2.35rem;
    padding: 0;
  }
}
</style>
