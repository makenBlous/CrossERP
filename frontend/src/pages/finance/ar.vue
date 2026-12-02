<script setup lang="ts">
import { fetchAr, fetchArAging } from '@/api/finance'
import { isUuidLike } from '@/api/_lookup-resolver'
import KpiCard from '@/components/KpiCard.vue'
import MoneyText from '@/components/biz/MoneyText.vue'
import { statusLabel } from '@/config/status'
import FinanceTablePage, { type FinanceRow } from '@/views/finance/FinanceTablePage.vue'

const rows = ref<Awaited<ReturnType<typeof fetchAr>>>([])
const aging = ref<Awaited<ReturnType<typeof fetchArAging>>>([])

onMounted(async () => {
  const result = await Promise.all([fetchAr(), fetchArAging()])

  rows.value = result[0]
  aging.value = result[1]
})

const agingLabels: Record<string, string> = { '0-30': '0-30 天', '31-60': '31-60 天', '61-90': '61-90 天', '90+': '90+ 天' }

const columns = [{ key: 'id', title: '应收编号' }, { key: 'storeName', title: '店铺' }, { key: 'amountDisplay', title: '金额', align: 'end' as const }, { key: 'currency', title: '币种' }, { key: 'bucket', title: '账龄' }, { key: 'status', title: '状态' }, { key: 'dueAt', title: '到期日' }]
</script>

<template>
  <FinanceTablePage
    storage-key="finance-ar"
    title="应收账款"
    subtitle="平台未打款金额与账龄。"
    :rows="rows as unknown as FinanceRow[]"
    :columns="columns"
    :filters="[
      { key: 'storeName', label: '店铺', items: [...new Set(rows.map(row => row.storeName))].map(name => ({ title: name, value: name })) },
      { key: 'status', label: '状态', items: [...new Set(rows.map(row => row.status))].map(s => ({ title: statusLabel('ar_item', s, 'zh-CN'), value: s })) },
    ]"
    date-key="dueAt"
  >
    <template #widgets>
      <VRow class="mb-6">
        <VCol
          v-for="bucket in aging"
          :key="bucket.key"
          cols="12"
          sm="6"
          lg="3"
        >
          <KpiCard
            :title="agingLabels[bucket.key]"
            :value="String(bucket.count)"
            icon="tabler-calendar-stats"
            color="primary"
          /><div
            v-for="amount in bucket.amounts"
            :key="amount.currency"
            class="text-caption mt-1"
          >
            <MoneyText
              :amount="amount.amount"
              :currency="amount.currency"
              minor
            />
          </div>
        </VCol>
      </VRow>
    </template>
    <template #item.id="{ item }">
      {{ isUuidLike(item.id) ? `AR-${String(item.id).replace(/-/g, '').slice(0, 8).toUpperCase()}` : item.id }}
    </template>
    <template #item.amountDisplay="{ item }">
      <MoneyText
        :amount="Number(item.amount)"
        :currency="item.currency as any"
        minor
      />
    </template>
  </FinanceTablePage>
</template>
