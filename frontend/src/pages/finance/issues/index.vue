<script setup lang="ts">
import { fetchIssues } from '@/api/finance'
import ListPage from '@/components/biz/ListPage.vue'
import MoneyText from '@/components/biz/MoneyText.vue'
import type { IssueRow } from '@/types/domain'

const { t } = useI18n({ useScope: 'global' })
const router = useRouter()
const rows = ref<IssueRow[]>([])

onMounted(async () => {
  rows.value = await fetchIssues()
})

const columns = computed(() => [
  { key: 'code', title: t('issues.code') },
  { key: 'severity', title: t('issues.severity') },
  { key: 'storeName', title: t('common.store') },
  { key: 'refNo', title: t('issues.refNo') },
  { key: 'amount', title: t('common.amount'), align: 'end' as const },
  { key: 'status', title: t('common.status') },
  { key: 'summary', title: t('issues.summary') },
])

function severityLabel(value: IssueRow['severity']) {
  if (value === 'high')
    return t('issues.high')
  if (value === 'medium')
    return t('issues.medium')

  return t('issues.low')
}

function severityColor(value: IssueRow['severity']) {
  if (value === 'high')
    return 'error'
  if (value === 'medium')
    return 'warning'

  return 'info'
}

const issueCodeZh: Record<string, string> = {
  NOT_IN_ERP: '结算有而订单表缺失',
  NOT_IN_SETTLEMENT: '订单超期未结算',
  QTY_MISMATCH: '数量不一致',
  AMOUNT_MISMATCH: '订单与结算金额不一致',
  SKU_UNMAPPED: '平台商品未映射',
  COST_MISSING: '缺少商品采购成本',
  FX_MISSING: '缺少当期折算汇率',
  CURRENCY_MISMATCH: '单据币种不一致',
  DUPLICATE_ROW: '文件内重复记录',
  REFUND_WITHOUT_ORDER: '有退款无原订单',
  UNKNOWN_FEE_TYPE: '未识别费用或交易类型',
  SETTLEMENT_UNBALANCED: '结算单自身收支不平',
  PARSE_ERROR: '行内容解析异常',
  FEE_OVERCHARGE: '物流或平台费偏高',
  SETTLEMENT_DELAYED: '延后至下期结算',
  CHARGEBACK: '买家拒付争议',
  PARTIAL_REFUND: '订单部分退款提示',
  DUPLICATE_SETTLEMENT: '跨结算单重复收款',
  MISSING_COLUMN: '缺失必填表头列',
  UNKNOWN_COLUMN: '未映射扩展列',
  UNKNOWN_STORE: '未匹配店铺',
  UNKNOWN_SKU: '未匹配内部货号',
  UNKNOWN_CURRENCY: '未知币种',
  INVALID_AMOUNT: '金额格式异常',
  INVALID_DATE: '日期格式异常',
  UNMATCHED_ORDER: '未找到对应订单',
  UNMATCHED_SHIPMENT: '未找到对应物流单',
  ORDER_NOT_FOUND: '未找到对应订单',
  REFUND_EXCEEDS_SALE: '退款超过原订单金额',
  FX_RATE_MISSING: '缺少当期折算汇率',
  MISSING_SKU_COST: '缺少商品成本价',
  NEGATIVE_INVENTORY: '库存扣减为负',
}

const filters = computed(() => [
  {
    key: 'code',
    label: t('issues.code'),
    items: [...new Set(rows.value.map(item => String(item.code)))].map(code => ({
      title: issueCodeZh[code] ?? code,
      value: code,
    })),
  },
  {
    key: 'severity',
    label: t('issues.severity'),
    items: [
      { title: t('issues.high'), value: 'high' },
      { title: t('issues.medium'), value: 'medium' },
      { title: t('issues.low'), value: 'low' },
    ],
  },
])
</script>

<template>
  <ListPage
    storage-key="finance-issues"
    :title="t('issues.title')"
    :subtitle="t('issues.subtitle')"
    :items="rows"
    :columns="columns"
    :filters="filters"
    @open="item => router.push(`/finance/issues/${item.id}`)"
  >
    <template #widgets>
      <VRow class="mb-6">
        <VCol
          cols="12"
          sm="4"
        >
          <KpiCard
            title="异常总数"
            :value="String(rows.length)"
            icon="tabler-alert-triangle"
          />
        </VCol>
        <VCol
          cols="12"
          sm="4"
        >
          <KpiCard
            title="待处理"
            :value="String(rows.filter(item => item.status === 'open').length)"
            icon="tabler-clock"
            color="warning"
          />
        </VCol>
        <VCol
          cols="12"
          sm="4"
        >
          <KpiCard
            title="高严重度"
            :value="String(rows.filter(item => item.severity === 'high').length)"
            icon="tabler-flame"
            color="error"
          />
        </VCol>
      </VRow>
    </template>
    <template #item.code="{ item }">
      {{ issueCodeZh[String(item.code)] ?? item.code }}
    </template>
    <template #item.severity="{ item }">
      <VChip
        size="small"
        :color="severityColor(item.severity)"
      >
        {{ severityLabel(item.severity) }}
      </VChip>
    </template>
    <template #item.amount="{ item }">
      <MoneyText
        :amount="item.amount"
        minor
        :currency="item.currency"
      />
    </template>
    <template #item.status="{ item }">
      <StatusChip
        domain="issue"
        :value="item.status"
      />
    </template>
  </ListPage>
</template>
