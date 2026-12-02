<script setup lang="ts">
import { fetchAdminUsers } from '@/api/admin'
import ListPage from '@/components/biz/ListPage.vue'
import StatusChip from '@/components/biz/StatusChip.vue'

const router = useRouter()

const roleLabels: Record<string, string> = {
  admin: '系统管理员',
  operator: '运营专员',
  finance: '财务专员',
  viewer: '只读访客',
  auditor: '审计员',
  user: '普通员工',
}

const rows = ref<Array<{ id: string
  [key: string]: unknown }>>([])

onMounted(async () => {
  rows.value = await fetchAdminUsers()
})

const columns = [{ key: 'name', title: '用户' }, { key: 'email', title: '邮箱' }, { key: 'role', title: '角色' }, { key: 'stores', title: '店铺范围' }, { key: 'status', title: '状态' }]
</script>

<template>
  <ListPage
    storage-key="admin-users"
    title="用户"
    subtitle="管理登录账号与店铺范围。"
    :items="rows"
    :columns="columns"
    @open="router.push(`/admin/users/${$event.id}`)"
  >
    <template #item.role="{ item }">
      <VChip
        size="small"
        color="primary"
        variant="tonal"
      >
        {{ roleLabels[String(item.role)] ?? item.role }}
      </VChip>
    </template>
    <template #item.status="{ item }">
      <StatusChip
        domain="generic"
        :value="String(item.status)"
      />
    </template>
  </ListPage>
</template>
