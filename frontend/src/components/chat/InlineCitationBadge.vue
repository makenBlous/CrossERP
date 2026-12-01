<script setup lang="ts">
import type { AgentCitation } from '@/agent/adapter'

const props = defineProps<{
  citation: AgentCitation
  displayIndex?: number
}>()

const emit = defineEmits<{
  navigate: [citation: AgentCitation]
}>()

const badgeLabel = computed(() => String(props.displayIndex ?? props.citation.index))
const titleText = computed(() => props.citation.label || `${props.citation.table} #${props.citation.id.slice(0, 8)}`)
const entityTag = computed(() => props.citation.entityLabel || props.citation.table)
const detailText = computed(() => props.citation.summary || `${props.citation.field}: ${props.citation.value}`)
const canJump = computed(() => Boolean(props.citation.href && props.citation.href.startsWith('/')))

function onJump() {
  if (canJump.value)
    emit('navigate', props.citation)
}
</script>

<template>
  <VMenu
    open-on-hover
    :open-delay="60"
    :close-delay="180"
    location="top"
    :max-width="340"
  >
    <template #activator="{ props: menuProps }">
      <button
        type="button"
        v-bind="menuProps"
        class="inline-cite-badge"
        :class="{ 'inline-cite-badge--clickable': canJump }"
        :aria-label="`数据源引用 ${badgeLabel}: ${titleText}`"
        data-testid="inline-citation-badge"
        @click.stop="onJump"
      >
        {{ badgeLabel }}
      </button>
    </template>

    <VCard
      class="inline-cite-popover"
      elevation="8"
      border
      data-testid="inline-citation-popover"
    >
      <VCardText class="pa-3">
        <div class="d-flex align-center justify-space-between gap-2 mb-1">
          <VChip
            size="x-small"
            color="primary"
            variant="tonal"
          >
            {{ entityTag }}
          </VChip>
          <span class="text-caption text-medium-emphasis">来源 #{{ badgeLabel }}</span>
        </div>
        <div class="text-subtitle-2 font-weight-semibold text-high-emphasis mb-1">
          {{ titleText }}
        </div>
        <div class="text-body-2 text-medium-emphasis mb-2">
          {{ detailText }}
        </div>
        <div class="d-flex align-center justify-space-between gap-2 pt-1 border-t">
          <span class="text-caption text-disabled text-truncate">
            {{ citation.table }} · {{ citation.field }}
          </span>
          <VBtn
            v-if="canJump"
            size="x-small"
            color="primary"
            variant="tonal"
            data-testid="inline-citation-jump"
            @click.stop="onJump"
          >
            点击跳转详情 →
          </VBtn>
        </div>
      </VCardText>
    </VCard>
  </VMenu>
</template>

<style scoped>
.inline-cite-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-inline-size: 1.15rem;
  block-size: 1.15rem;
  padding-inline: .3rem;
  border: 1px solid rgba(var(--v-theme-primary), .28);
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), .12);
  color: rgb(var(--v-theme-primary));
  font-size: .6875rem;
  font-weight: 700;
  line-height: 1;
  margin-inline: .15rem;
  vertical-align: super;
  transition: background-color .15s ease, transform .15s ease;
}

.inline-cite-badge--clickable {
  cursor: pointer;
}

.inline-cite-badge:hover {
  background: rgba(var(--v-theme-primary), .22);
  transform: translateY(-1px);
}

.inline-cite-popover {
  min-inline-size: 260px;
}
</style>
