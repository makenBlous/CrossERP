<script setup lang="ts">
import { fetchInboxNotifications, markInboxNotificationRead } from '@/api/gap-e'
import ListPage from '@/components/biz/ListPage.vue'
import type { InboxNotification } from '@/types/gap-e'
import { formatNotificationKind, formatShortTime } from '@/utils/friendly-labels'

const props = defineProps<{
  loadNotifications?: typeof fetchInboxNotifications
  markRead?: typeof markInboxNotificationRead
}>()

const router = useRouter()
const rows = ref<InboxNotification[]>([])
const error = ref('')
const message = ref('')

const markingAll = ref(false)

async function load() {
  try {
    rows.value = await (props.loadNotifications ?? fetchInboxNotifications)()
  }
  catch (e) {
    error.value = e instanceof Error ? e.message : '消息加载失败'
  }
}

async function markAllRead() {
  const unread = rows.value.filter(item => !item.isRead)
  if (unread.length === 0) {
    message.value = '当前没有未读消息。'

    return
  }
  markingAll.value = true
  try {
    for (const item of unread) {
      await (props.markRead ?? markInboxNotificationRead)(item.id)
      item.isRead = true
    }
    message.value = `已将 ${unread.length} 条消息全部标为已读。`
  }
  catch (e) {
    error.value = e instanceof Error ? e.message : '批量标记已读失败'
  }
  finally {
    markingAll.value = false
  }
}

async function openNotification(item: InboxNotification) {
  try {
    if (!item.isRead) {
      const updated = await (props.markRead ?? markInboxNotificationRead)(item.id)

      item.isRead = updated.isRead
      message.value = '消息已读，操作已写入审计。'
    }
    if (item.href)
      await router.push(item.href)
  }
  catch (e) {
    error.value = e instanceof Error ? e.message : '消息操作失败'
  }
}

onMounted(load)
</script>

<template>
  <div>
    <VAlert
      v-if="message"
      type="success"
      variant="tonal"
      class="mb-4"
    >
      {{ message }}
    </VAlert>
    <VAlert
      v-if="error"
      type="error"
      variant="tonal"
      class="mb-4"
    >
      {{ error }}
    </VAlert>
    <ListPage
      storage-key="notifications-inbox"
      title="消息中心"
      subtitle="汇总待审批、库存预警、异常订单与系统通知。"
      :items="rows"
      :columns="[{ key: 'title', title: '消息' }, { key: 'detail', title: '详情' }, { key: 'type', title: '类型' }, { key: 'at', title: '时间' }, { key: 'isRead', title: '状态' }]"
      :filters="[{ key: 'type', label: '类型', items: [{ title: '预警与效期', value: 'expiry' }, { title: '审批与复核', value: 'review' }, { title: '系统通知', value: 'system' }] }]"
      @open="openNotification"
    >
      <template #actions>
        <VBtn
          variant="tonal"
          color="primary"
          prepend-icon="tabler-checks"
          :loading="markingAll"
          :disabled="rows.every(item => item.isRead)"
          @click="markAllRead"
        >
          全部标为已读
        </VBtn>
      </template>
      <template #item.title="{ item }">
        <span :class="{ 'font-weight-bold': !item.isRead }">{{ item.title }}</span>
      </template>
      <template #item.type="{ item }">
        <VChip
          size="small"
          variant="tonal"
          color="secondary"
        >
          {{ formatNotificationKind(item.type) }}
        </VChip>
      </template>
      <template #item.at="{ item }">
        <span>{{ formatShortTime(item.at) }}</span>
      </template>
      <template #item.isRead="{ item }">
        <VChip
          size="small"
          :color="item.isRead ? 'default' : 'primary'"
          variant="tonal"
        >
          {{ item.isRead ? '已读' : '未读' }}
        </VChip>
      </template>
    </ListPage>
  </div>
</template>
