<script lang="ts" setup>
import type { Notification } from '@layouts/types'
import { fetchInboxNotifications, markInboxNotificationRead } from '@/api/gap-e'
import { formatNotificationKind, formatShortTime } from '@/utils/friendly-labels'

const router = useRouter()
const isRealApi = import.meta.env.VITE_API_MODE === 'real'

const notifications = ref<Notification[]>([])
const realIdMap = new Map<number, string>()
const hrefMap = new Map<number, string>()

async function loadRealNotifications() {
  try {
    const items = await fetchInboxNotifications()

    realIdMap.clear()
    hrefMap.clear()
    notifications.value = items.slice(0, 15).map((item, idx) => {
      const numericId = idx + 1

      realIdMap.set(numericId, item.id)
      if (item.href)
        hrefMap.set(numericId, item.href)

      const kindStr = String(item.type)

      return {
        id: numericId,
        icon: kindStr === 'approval' ? 'tabler-checkbox' : (kindStr === 'alert' ? 'tabler-alert-triangle' : 'tabler-bell'),
        color: kindStr === 'alert' ? 'warning' : 'primary',
        title: item.title,
        subtitle: item.detail || formatNotificationKind(item.type),
        time: formatShortTime(item.at),
        isSeen: item.isRead,
      }
    })
  }
  catch {
    notifications.value = []
  }
}

onMounted(() => {
  if (isRealApi) {
    loadRealNotifications()

    return
  }

  notifications.value = [
    {
      id: 1,
      icon: 'tabler-checkbox',
      color: 'primary',
      title: '待审批采购订单提醒',
      subtitle: '有 2 笔采购单等待审批确认',
      time: '今天',
      isSeen: false,
    },
    {
      id: 2,
      icon: 'tabler-alert-triangle',
      color: 'warning',
      title: '安全库存预警',
      subtitle: '美西仓 3 款重点商品库存低于安全线',
      time: '1 小时前',
      isSeen: true,
    },
  ]
})

const removeNotification = (notificationId: number) => {
  notifications.value = notifications.value.filter(item => item.id !== notificationId)
}

const markRead = async (notificationIds: number[]) => {
  for (const id of notificationIds) {
    const target = notifications.value.find(item => item.id === id)
    if (target && !target.isSeen) {
      target.isSeen = true

      const realId = realIdMap.get(id)
      if (isRealApi && realId) {
        try {
          await markInboxNotificationRead(realId)
        }
        catch {
          // 忽略单条失败
        }
      }
    }
  }
}

const markUnRead = (notificationIds: number[]) => {
  notifications.value.forEach(item => {
    if (notificationIds.includes(item.id))
      item.isSeen = false
  })
}

const handleNotificationClick = async (notification: Notification) => {
  if (!notification.isSeen)
    await markRead([notification.id])

  const href = hrefMap.get(notification.id)
  if (href)
    await router.push(href)
  else
    await router.push('/notifications')
}

const viewAll = () => {
  router.push('/notifications')
}
</script>

<template>
  <Notifications
    :notifications="notifications"
    @remove="removeNotification"
    @read="markRead"
    @unread="markUnRead"
    @click:notification="handleNotificationClick"
    @view-all="viewAll"
  />
</template>
