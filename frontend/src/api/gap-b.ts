import { normalizeUuidKey } from '@/api/_lookup-resolver'
import { type RealModuleKey, httpRequest, isRealModule } from '@/api/http'
import { formatApprovalTitle } from '@/utils/friendly-labels'
import { assertCan, delay } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { applyGapBAction, getGapBPage } from '@/mocks/services/gap-b'
import { useSessionStore } from '@/stores/session'
import type {
  GapBChainNode,
  GapBColumn,
  GapBDetail,
  GapBKey,
  GapBPageData,
  GapBRow,
} from '@/types/gap-b'
import { minorFromDecimal } from '@/utils/money'

const actionPermissions: Record<string, Parameters<typeof assertCan>[0]> = {
  'create-rfq': 'create',
  'award-rfq': 'update',
  'draft-replenishment': 'create',
  'confirm-transfer': 'update',
  'submit-count': 'update',
  'approve-count': 'approve',
  'upload-import': 'update',
  'preview-import': 'update',
  'confirm-import': 'update',
  'start-sync': 'update',
  'save-settings': 'update',
  'test-target': 'update',
  'save-attachment': 'update',
  'approve-im': 'approve',
  'reject-im': 'approve',
  'tamper-im': 'update',
  'bind-channel': 'update',
  'unbind-channel': 'update',
  'test-channel': 'update',
  'toggle-channel': 'update',
  'create-channel': 'create',
  'search-chain': 'update',
  'win-opportunity': 'create',
}

const GAP_B_TITLES: Record<GapBKey, [string, string]> = {
  S09: ['询价单', '向多家供应商询价并跟踪报价'],
  S10: ['询价比价', '并排比较报价，人工选择供应商后转采购单'],
  S11: ['采购合同', '合同、框架价与有效期'],
  S12: ['合同详情', '条款、价格表、附件与关联采购单'],
  S13: ['供应商评估', '准时率、合格率与价格稳定性'],
  I12: ['批次与效期', '按批次查看数量、生产日期和到期日'],
  I13: ['补货建议', '按安全库存和销量预测生成补货建议'],
  I14: ['调拨详情', '调出、在途、调入确认'],
  I15: ['盘点详情', '录入实盘数、查看差异并提交审批'],
  D05: ['业务链追溯', '从订单追溯到采购、库存、物流和凭证'],
  INT01: ['领星/赛狐导入向导', '选来源、上传、列映射、预览、导入'],
  INT02: ['平台同步', '查看平台同步任务和失败原因'],
  INT03: ['金蝶导出设置', '维护账套、凭证字和科目对照'],
  INT04: ['ERPNext 账套', '配置审批后的可选推送目标'],
  INT05: ['集成日志', '查看导入、同步和导出的结果'],
  W08: ['IM 审批卡片预览', '模拟飞书、企业微信和钉钉审批卡片'],
  SYS19: ['我的渠道绑定', '绑定和解绑个人 IM 身份'],
  SYS20: ['IM 审批设置', '配置通道、审批类型和金额门槛'],
  SYS25: ['通知渠道', '管理飞书、企业微信、钉钉、邮件和 Webhook'],
  SYS26: ['新增渠道', '配置渠道并测试发送'],
}

const GAP_B_COLUMNS: Record<GapBKey, GapBColumn[]> = {
  S09: [
    { key: 'no', title: '询价单号' },
    { key: 'subject', title: '主题' },
    { key: 'supplierCount', title: '供应商数' },
    { key: 'dueAt', title: '截止日期' },
    { key: 'status', title: '状态' },
  ],
  S10: [
    { key: 'supplier', title: '供应商' },
    { key: 'unitPrice', title: '含税单价' },
    { key: 'qty', title: '数量' },
    { key: 'total', title: '报价总额' },
    { key: 'leadTime', title: '交期' },
    { key: 'status', title: '建议' },
  ],
  S11: [
    { key: 'no', title: '合同号' },
    { key: 'supplier', title: '供应商' },
    { key: 'type', title: '类型' },
    { key: 'validTo', title: '有效期至' },
    { key: 'status', title: '状态' },
  ],
  S13: [
    { key: 'supplier', title: '供应商' },
    { key: 'onTime', title: '准时率' },
    { key: 'qualified', title: '合格率' },
    { key: 'priceStability', title: '价格稳定性' },
    { key: 'score', title: '综合评分' },
    { key: 'trend', title: '变化' },
  ],
  I12: [
    { key: 'batchNo', title: '批次' },
    { key: 'sku', title: 'SKU' },
    { key: 'warehouse', title: '仓库' },
    { key: 'qty', title: '数量' },
    { key: 'expiresAt', title: '到期日' },
    { key: 'status', title: '状态' },
  ],
  I13: [
    { key: 'sku', title: 'SKU' },
    { key: 'warehouse', title: '仓库' },
    { key: 'onHand', title: '现有库存' },
    { key: 'safetyStock', title: '安全库存' },
    { key: 'stockoutAt', title: '预计断货' },
    { key: 'suggestedQty', title: '建议补货量' },
    { key: 'status', title: '状态' },
  ],
  I14: [
    { key: 'no', title: '调拨单号' },
    { key: 'from', title: '调出仓' },
    { key: 'to', title: '调入仓' },
    { key: 'sku', title: 'SKU' },
    { key: 'qty', title: '数量' },
    { key: 'status', title: '状态' },
  ],
  I15: [
    { key: 'no', title: '盘点单号' },
    { key: 'warehouse', title: '仓库' },
    { key: 'sku', title: 'SKU' },
    { key: 'bookQty', title: '账面' },
    { key: 'actualQty', title: '实盘' },
    { key: 'variance', title: '差异' },
    { key: 'status', title: '状态' },
  ],
  SYS25: [
    { key: 'channel', title: '渠道' },
    { key: 'capabilities', title: '能力' },
    { key: 'enabled', title: '启用' },
    { key: 'configured', title: '配置' },
    { key: 'lastResult', title: '最近结果' },
  ],
  INT01: [
    { key: 'source', title: '来源' },
    { key: 'fileName', title: '文件' },
    { key: 'rows', title: '行数' },
    { key: 'mapped', title: '列映射' },
    { key: 'status', title: '状态' },
  ],
  INT02: [
    { key: 'platform', title: '平台' },
    { key: 'type', title: '同步内容' },
    { key: 'progress', title: '进度' },
    { key: 'status', title: '状态' },
    { key: 'message', title: '结果' },
  ],
  INT03: [],
  INT04: [],
  INT05: [
    { key: 'operation', title: '操作' },
    { key: 'target', title: '目标' },
    { key: 'rows', title: '行数' },
    { key: 'status', title: '状态' },
    { key: 'at', title: '时间' },
  ],
  W08: [
    { key: 'channel', title: '渠道' },
    { key: 'title', title: '审批事项' },
    { key: 'amount', title: '金额' },
    { key: 'threshold', title: '门槛' },
    { key: 'status', title: '状态' },
  ],
  SYS19: [
    { key: 'channel', title: '渠道' },
    { key: 'account', title: '外部账号' },
    { key: 'boundAt', title: '绑定时间' },
    { key: 'status', title: '状态' },
  ],
  SYS20: [
    { key: 'channel', title: '渠道' },
    { key: 'approvalTypes', title: '可审批类型' },
    { key: 'threshold', title: '网页确认门槛（元）' },
    { key: 'signature', title: '签名配置' },
    { key: 'status', title: '状态' },
  ],
  D05: [],
  S12: [],
  SYS26: [],
}

const MOCK_ONLY_ACTIONS = new Set([
  'save-attachment',
])

const PLUGIN_KEY_BY_LABEL: Record<string, string> = {
  飞书: 'feishu',
  feishu: 'feishu',
  企业微信: 'wecom',
  wecom: 'wecom',
  钉钉: 'dingtalk',
  dingtalk: 'dingtalk',
  邮件: 'email',
  email: 'email',
  Webhook: 'webhook',
  webhook: 'webhook',
}

const CAPABILITY_LABELS: Record<string, string> = {
  send: '消息',
  card: '审批卡片',
  callback: '回调',
  binding: '身份绑定',
}

const DOC_TYPE_ROUTES: Record<string, string> = {
  SalesOrder: '/orders',
  Order: '/orders',
  PurchaseOrder: '/procurement/orders',
  Voucher: '/finance/vouchers',
  JournalEntry: '/finance/vouchers',
  Shipment: '/logistics/shipments',
  StockCount: '/inventory/counts',
  InventoryDoc: '/inventory/transfers',
  Rfq: '/procurement/rfqs',
  PurchaseContract: '/procurement/contracts',
  CrmAccount: '/crm/accounts',
  Account: '/crm/accounts',
}

const DOC_TYPE_LABELS: Record<string, string> = {
  SalesOrder: '销售订单',
  Order: '销售订单',
  PurchaseOrder: '采购单',
  Voucher: '凭证',
  JournalEntry: '凭证',
  Shipment: '物流运单',
  StockCount: '盘点单',
  InventoryDoc: '库存单据',
  Rfq: '询价单',
  PurchaseContract: '采购合同',
  Store: '店铺',
  Warehouse: '仓库',
  CrmAccount: '客户',
  Opportunity: '商机',
}

let lastChainQuery = ''
let lastSelectedRfqId = ''
let lastImportStagingId = ''
let lastImportStagingVersion = 1

const ledgerTargetVersions = new Map<string, number>()
const ledgerTargetSnapshots = new Map<string, Record<string, unknown>>()

const INTEG_IMPORT_PLATFORM_LABELS = new Map<string, string>([
  ['lingxing', '领星'],
  ['sellfox', '赛狐'],
  ['amazon', 'Amazon'],
  ['shopify', 'Shopify'],
])

const INTEG_SYNC_PLATFORM_LABELS = new Map<string, string>([
  ['amazon_sp_api', 'Amazon SP-API'],
  ['shopify', 'Shopify'],
  ['lingxing', '领星 ERP'],
])

const INTEG_SYNC_KIND_LABELS = new Map<string, string>([
  ['orders_settlements', '订单与结算'],
  ['orders', '订单'],
  ['settlements', '结算'],
  ['payouts', '打款'],
])

const INTEG_LOG_CATEGORY_LABELS = new Map<string, string>([
  ['platform_auth', '平台授权'],
  ['import_wizard', '导入向导'],
  ['sync_job', '平台同步'],
  ['ledger_target', '账套目标'],
])

function gapBModuleForKey(key: GapBKey): RealModuleKey | null {
  if (key === 'S09' || key === 'S10' || key === 'S11' || key === 'S12' || key === 'S13')
    return 'proc'

  if (key === 'I12' || key === 'I13' || key === 'I14' || key === 'I15')
    return 'inv'

  if (key === 'D05')
    return 'dash'

  if (key === 'SYS25' || key === 'SYS26')
    return 'notify'

  if (key === 'INT01' || key === 'INT02' || key === 'INT03' || key === 'INT04' || key === 'INT05')
    return 'integ'

  if (key === 'W08' || key === 'SYS19' || key === 'SYS20')
    return 'channels'

  return null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function extractItems(payload: unknown): Record<string, unknown>[] {
  if (Array.isArray(payload))
    return payload.filter(isRecord)

  if (isRecord(payload) && Array.isArray(payload.items))
    return payload.items.filter(isRecord)

  return []
}

function toStr(value: unknown, fallback = ''): string {
  if (value === null || value === undefined)
    return fallback

  return String(value)
}

function toNum(value: unknown, fallback = 0): number {
  if (typeof value === 'number' && Number.isFinite(value))
    return value

  if (typeof value === 'string' && value.trim().length > 0) {
    const parsed = Number(value)
    if (Number.isFinite(parsed))
      return parsed
  }

  return fallback
}

function toMinorAmount(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value))
    return Math.round(value)

  if (isRecord(value) && value.amountMinor !== undefined)
    return toNum(value.amountMinor, 0)

  if (typeof value === 'string' && value.trim().length > 0) {
    try {
      return minorFromDecimal(value.trim())
    }
    catch {
      return 0
    }
  }

  return 0
}

function basePage(key: GapBKey, overrides: Partial<GapBPageData> = {}): GapBPageData {
  const [title, subtitle] = GAP_B_TITLES[key]

  return {
    key,
    title,
    subtitle,
    kind: overrides.detail ? 'detail' : key === 'SYS26' ? 'form' : 'list',
    columns: GAP_B_COLUMNS[key],
    rows: [],
    audit: [],
    ...overrides,
  }
}

async function fetchSupplierMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()

  try {
    const payload = await httpRequest<unknown>('GET', '/api/v1/procurement/suppliers', {
      query: { page: 1, pageSize: 200 },
    })

    for (const item of extractItems(payload)) {
      const id = toStr(item.id)
      const name = toStr(item.name, id)
      if (id)
        map.set(id, name)
    }
  }
  catch {
    // 无供应商列表权限时回退展示供应商 ID，不阻断主页面加载
  }

  return map
}

async function fetchWarehouseMap(): Promise<Map<string, string>> {
  const map = new Map<string, string>()

  try {
    const payload = await httpRequest<unknown>('GET', '/api/v1/inventory/warehouses', {
      query: { page: 1, pageSize: 200 },
    })

    for (const item of extractItems(payload)) {
      const id = toStr(item.id)
      const name = toStr(item.name, id)
      if (id)
        map.set(id, name)
    }
  }
  catch {
    // 无仓库列表权限时回退展示仓库 ID，不阻断主页面加载
  }

  return map
}

function formatRateText(raw: unknown): string {
  if (raw === null || raw === undefined || raw === '')
    return '-'

  if (typeof raw === 'string' && raw.includes('%'))
    return raw

  const num = toNum(raw, Number.NaN)
  if (Number.isNaN(num))
    return toStr(raw, '-')

  const pct = num <= 1 && num >= 0 ? num * 100 : num

  return `${Number(pct.toFixed(1))}%`
}

function mapRfqQuoteRows(
  rfq: Record<string, unknown>,
  supplierMap: Map<string, string>,
): GapBRow[] {
  const rfqId = toStr(rfq.id)
  const rfqNo = toStr(rfq.no, rfqId)
  const version = toNum(rfq.version, 0)
  const awardedSupplierId = toStr(rfq.awardedSupplierId)
  const quotes = Array.isArray(rfq.quotes) ? rfq.quotes.filter(isRecord) : []

  if (quotes.length > 0) {
    return quotes.map((quote, index) => {
      const supplierId = toStr(quote.supplierId)
      const supplierName = toStr(quote.supplierName, supplierMap.get(supplierId) ?? supplierId)
      const quoteLines = Array.isArray(quote.lines) ? quote.lines.filter(isRecord) : []
      const firstLine = quoteLines[0]
      const qty = toNum(quote.qty ?? firstLine?.qty, 1)

      const unitPrice = toMinorAmount(
        quote.unitPriceMinor ?? quote.unitPrice ?? firstLine?.unitPrice,
      )

      const total = toMinorAmount(quote.totalMinor ?? quote.total) || unitPrice * qty
      const rawStatus = toStr(quote.status)
      const isRecommended = Boolean(awardedSupplierId && supplierId === awardedSupplierId) || rawStatus === 'recommended'

      return {
        id: `${rfqId}:${supplierId || index}`,
        rfqId,
        no: rfqNo,
        quoteId: toStr(quote.id ?? quote.quoteId, supplierId),
        supplierId,
        expectedVersion: version,
        supplier: supplierName || `供应商 ${index + 1}`,
        unitPrice,
        qty,
        total,
        currency: toStr(quote.currency ?? firstLine?.currency, 'CNY'),
        leadTime: toStr(quote.leadTime, rfq.dueAt ? `截止 ${toStr(rfq.dueAt)}` : '-'),
        status: isRecommended ? 'recommended' : rawStatus || 'quoted',
      }
    })
  }

  const supplierIds = Array.isArray(rfq.supplierIds) ? rfq.supplierIds.map(item => toStr(item)) : []

  return supplierIds.map(supplierId => {
    const isAwarded = Boolean(awardedSupplierId && supplierId === awardedSupplierId)

    return {
      id: `${rfqId}:${supplierId}`,
      rfqId,
      no: rfqNo,
      quoteId: supplierId,
      supplierId,
      expectedVersion: version,
      supplier: supplierMap.get(supplierId) ?? supplierId,
      unitPrice: 0,
      qty: 1,
      total: 0,
      currency: 'CNY',
      leadTime: rfq.dueAt ? `截止 ${toStr(rfq.dueAt)}` : '-',
      status: isAwarded ? 'recommended' : toStr(rfq.status, 'draft'),
    }
  })
}

async function fetchProcPage(key: 'S09' | 'S10' | 'S11' | 'S12' | 'S13', id?: string): Promise<GapBPageData> {
  if (key === 'S09') {
    const [rfqsPayload, supplierMap] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/procurement/rfqs', { query: { page: 1, pageSize: 100 } }),
      fetchSupplierMap(),
    ])

    const rows: GapBRow[] = extractItems(rfqsPayload).map(item => {
      const supplierIds = Array.isArray(item.supplierIds) ? item.supplierIds.map(s => toStr(s)) : []
      const supplierNames = supplierIds.map(sid => supplierMap.get(sid) ?? sid).filter(Boolean)

      return {
        id: toStr(item.id),
        no: toStr(item.no, toStr(item.id).slice(0, 8)),
        subject: toStr(
          item.subject,
          supplierNames.length > 0 ? `向 ${supplierNames.join('、')} 询价` : `询价单 ${toStr(item.id).slice(0, 8)}`,
        ),
        supplierCount: supplierIds.length,
        dueAt: toStr(item.dueAt),
        status: toStr(item.status, 'draft'),
        version: toNum(item.version, 0),
        delivery: toStr(item.delivery),
      }
    })

    return basePage(key, { rows })
  }

  if (key === 'S10') {
    const [rfqsPayload, supplierMap] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/procurement/rfqs', { query: { page: 1, pageSize: 50 } }),
      fetchSupplierMap(),
    ])

    const rfqItems = extractItems(rfqsPayload)
    const targetId = id || lastSelectedRfqId || toStr(rfqItems[0]?.id)

    if (!targetId) {
      return basePage(key, {
        kind: 'detail',
        detail: {
          id: '',
          title: '暂无询价单',
          status: 'draft',
          summary: '当前没有可比较报价的询价单。',
          fields: [],
          steps: [],
          related: [{ id: 'rfqs', type: '询价单列表', label: '返回询价单列表', to: '/procurement/rfqs' }],
        },
      })
    }

    lastSelectedRfqId = targetId

    const rawDetail = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/procurement/rfqs/${encodeURIComponent(targetId)}`,
    )

    const rows = mapRfqQuoteRows(rawDetail, supplierMap)
    const rfqStatus = toStr(rawDetail.status, 'draft')
    const awardedSupplierId = toStr(rawDetail.awardedSupplierId)
    const awardedPoId = toStr(rawDetail.awardedPoId)
    const supplierIds = Array.isArray(rawDetail.supplierIds) ? rawDetail.supplierIds.map(s => toStr(s)) : []
    const isAwarded = rfqStatus === 'awarded' || Boolean(awardedPoId)

    const detail: GapBDetail = {
      id: toStr(rawDetail.id, targetId),
      title: `${toStr(rawDetail.no, toStr(rawDetail.id, targetId))} 报价比较`,
      status: rfqStatus,
      summary: isAwarded ? '已完成定标并生成采购单草稿。' : '比较供应商报价后，可选择中标供应商并生成采购单草稿。',
      fields: [
        { label: '询价单 ID', value: toStr(rawDetail.id, targetId) },
        { label: '截止日期', value: toStr(rawDetail.dueAt, '-') },
        { label: '发送状态', value: toStr(rawDetail.delivery, '-') },
        { label: '邀请供应商数', value: String(supplierIds.length) },
      ],
      steps: [
        { id: 's1', title: '创建询价', detail: `共 ${supplierIds.length} 家候选供应商`, status: 'done' },
        { id: 's2', title: '录入并比较报价', detail: `当前状态：${rfqStatus}`, status: rfqStatus === 'quoted' || isAwarded ? 'done' : 'open' },
        {
          id: 's3',
          title: '定标转采购单',
          detail: isAwarded ? `已定标（${supplierMap.get(awardedSupplierId) ?? awardedSupplierId}）` : '等待人工定标选择供应商',
          status: isAwarded ? 'done' : 'blocked',
        },
      ],
      related: [
        { id: targetId, type: '询价单', label: '全部询价单', to: '/procurement/rfqs' },
        ...(awardedPoId
          ? [{ id: awardedPoId, type: '采购单草稿', label: `采购单 ${awardedPoId}`, to: `/procurement/orders/${awardedPoId}` }]
          : []),
      ],
    }

    return basePage(key, { kind: 'detail', rows, detail })
  }

  if (key === 'S11') {
    const [contractsPayload, supplierMap] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/procurement/contracts', { query: { page: 1, pageSize: 100 } }),
      fetchSupplierMap(),
    ])

    const rows: GapBRow[] = extractItems(contractsPayload).map(item => {
      const supplierId = toStr(item.supplierId)

      return {
        id: toStr(item.id),
        no: toStr(item.title, toStr(item.id)),
        supplier: supplierMap.get(supplierId) ?? supplierId,
        supplierId,
        type: toStr(item.type, '采购合同'),
        validFrom: toStr(item.validFrom),
        validTo: toStr(item.validTo),
        status: toStr(item.status, 'draft'),
        version: toNum(item.version, 0),
      }
    })

    return basePage(key, { rows })
  }

  if (key === 'S12') {
    const supplierMap = await fetchSupplierMap()
    let targetId = id

    if (!targetId) {
      const listPayload = await httpRequest<unknown>('GET', '/api/v1/procurement/contracts', {
        query: { page: 1, pageSize: 1 },
      })

      targetId = toStr(extractItems(listPayload)[0]?.id)
    }

    if (!targetId) {
      return basePage(key, {
        kind: 'detail',
        detail: {
          id: '',
          title: '暂无采购合同',
          status: 'draft',
          summary: '当前没有可查看的采购合同。',
          fields: [],
          steps: [],
          related: [{ id: 'contracts', type: '采购合同', label: '返回合同列表', to: '/procurement/contracts' }],
        },
      })
    }

    const contract = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/procurement/contracts/${encodeURIComponent(targetId)}`,
    )

    const supplierId = toStr(contract.supplierId)
    const status = toStr(contract.status, 'draft')

    const detail: GapBDetail = {
      id: toStr(contract.id, targetId),
      title: toStr(contract.title, targetId),
      status,
      summary: '采购合同详情，关键条款经人工审批后生效。',
      fields: [
        { label: '供应商', value: supplierMap.get(supplierId) ?? supplierId },
        { label: '有效期', value: `${toStr(contract.validFrom, '-')} 至 ${toStr(contract.validTo, '-')}` },
        { label: '状态', value: status },
        { label: '版本', value: `v${toNum(contract.version, 1)}` },
      ],
      steps: [
        { id: 's1', title: '起草合同', detail: '合同基础信息已保存', status: 'done' },
        {
          id: 's2',
          title: '审批生效',
          detail: status === 'active' || status === 'approved' ? '合同已生效' : '等待提交审批确认',
          status: status === 'active' || status === 'approved' ? 'done' : 'open',
        },
      ],
      related: [
        { id: 'contracts', type: '合同列表', label: '返回合同列表', to: '/procurement/contracts' },
        ...(contract.fileId ? [{ id: toStr(contract.fileId), type: '合同附件', label: `附件 ${toStr(contract.fileId)}` }] : []),
      ],
    }

    return basePage(key, { kind: 'detail', detail })
  }

  const [scoresPayload, supplierMap] = await Promise.all([
    httpRequest<unknown>('GET', '/api/v1/procurement/supplier-scores', { query: { page: 1, pageSize: 100 } }),
    fetchSupplierMap(),
  ])

  const rows: GapBRow[] = extractItems(scoresPayload).map(item => {
    const supplierId = toStr(item.supplierId)
    const factors = isRecord(item.factors) ? item.factors : {}
    const hasScore = item.status === 'scored' && item.score !== undefined && item.score !== null

    return {
      id: toStr(item.id),
      supplierId,
      supplier: supplierMap.get(supplierId) ?? supplierId,
      onTime: formatRateText(factors.onTimeRate ?? factors.onTime),
      qualified: formatRateText(factors.qualifiedRate ?? factors.qualified),
      priceStability: formatRateText(factors.priceStability ?? factors.priceVariance),
      score: hasScore ? Number(toNum(item.score, 0).toFixed(2)) : '数据不足',
      trend: toStr(factors.trend, toStr(item.period, '-')),
      status: toStr(item.status),
    }
  })

  return basePage(key, { rows })
}

function batchExpiryStatus(expiresAt: string | null): string {
  if (!expiresAt)
    return 'ok'

  const target = Date.parse(expiresAt)
  if (Number.isNaN(target))
    return 'ok'

  const diffDays = (target - Date.now()) / 86400_000
  if (diffDays < 0)
    return 'expired'

  if (diffDays <= 30)
    return 'expiring'

  return 'ok'
}

function mapTransferDetail(
  doc: Record<string, unknown>,
  warehouseMap: Map<string, string>,
): GapBDetail {
  const docId = toStr(doc.id)
  const fromId = toStr(doc.sourceWarehouseId)
  const toId = toStr(doc.destinationWarehouseId)
  const fromName = warehouseMap.get(fromId) ?? fromId
  const toName = warehouseMap.get(toId) ?? toId
  const lines = Array.isArray(doc.lines) ? doc.lines.filter(isRecord) : []
  const skuSummary = lines.map(l => `${toStr(l.internalSku)} × ${toNum(l.qty, 0)}`).join('；') || '-'
  const status = toStr(doc.status, 'draft')

  return {
    id: docId,
    title: `调拨单 ${docId.slice(0, 8)}`,
    status,
    summary: '调拨过账会生成调出、在途及调入库存流水。',
    fields: [
      { label: '调出仓', value: fromName || '-' },
      { label: '调入仓', value: toName || '-' },
      { label: 'SKU / 数量', value: skuSummary },
      { label: '版本', value: `v${toNum(doc.version, 1)}` },
    ],
    steps: [
      { id: 's1', title: '创建调拨', detail: '调拨草稿已保存', status: 'done' },
      {
        id: 's2',
        title: '调出在途',
        detail: status === 'in_transit' || status === 'posted' ? '已调出至在途仓' : '等待确认调出',
        status: status === 'in_transit' || status === 'posted' ? 'done' : 'open',
      },
      {
        id: 's3',
        title: '调入确认',
        detail: status === 'posted' ? '已确认调入并入账' : '等待调入确认',
        status: status === 'posted' ? 'done' : status === 'in_transit' ? 'open' : 'blocked',
      },
    ],
    related: [
      { id: 'movements', type: '库存流水', label: '查看库存流水', to: '/inventory/movements' },
      { id: 'transfers', type: '调拨列表', label: '返回调拨列表', to: '/inventory/transfers' },
    ],
  }
}

function mapCountUiStatus(rawStatus: string): string {
  if (rawStatus === 'draft' || rawStatus === 'counting')
    return 'pending'

  if (rawStatus === 'submitted' || rawStatus === 'approved')
    return 'submitted'

  return rawStatus
}

function mapCountDetail(
  count: Record<string, unknown>,
  warehouseMap: Map<string, string>,
): GapBDetail {
  const countId = toStr(count.id)
  const warehouseId = toStr(count.warehouseId)
  const warehouseName = warehouseMap.get(warehouseId) ?? warehouseId
  const rawStatus = toStr(count.status, 'counting')
  const uiStatus = mapCountUiStatus(rawStatus)
  const lines = Array.isArray(count.lines) ? count.lines.filter(isRecord) : []
  const firstLine = lines[0]
  const bookQty = toNum(firstLine?.bookQty, 0)
  const hasActual = firstLine?.countQty !== undefined && firstLine?.countQty !== null
  const actualQty = hasActual ? toNum(firstLine?.countQty, 0) : bookQty
  const variance = hasActual ? actualQty - bookQty : 0

  return {
    id: countId,
    title: `盘点单 ${countId.slice(0, 8)}`,
    status: uiStatus,
    summary: '录入实盘数并提交审批，审批通过后过账更新库存。',
    fields: [
      { label: '仓库', value: warehouseName || '-' },
      { label: 'SKU', value: toStr(firstLine?.internalSku, '-') },
      { label: '账面 / 实盘', value: `${bookQty} / ${hasActual ? actualQty : '待录入'}（差异 ${variance}）` },
      { label: '后端状态', value: `${rawStatus} (v${toNum(count.version, 1)})` },
    ],
    steps: [
      { id: 's1', title: '录入实盘', detail: hasActual ? `实盘 ${actualQty}（共 ${lines.length} 行）` : '等待录入实盘数量', status: hasActual ? 'done' : 'open' },
      {
        id: 's2',
        title: '提交差异审批',
        detail: uiStatus === 'submitted' || uiStatus === 'posted' ? '已提交或已审批' : '审批通过后才允许过账',
        status: uiStatus === 'submitted' || uiStatus === 'posted' ? 'done' : 'open',
      },
      {
        id: 's3',
        title: '过账',
        detail: uiStatus === 'posted' ? `已过账库存差异 ${variance}` : '需审批后过账',
        status: uiStatus === 'posted' ? 'done' : 'blocked',
      },
    ],
    related: [
      { id: 'approvals', type: '审批中心', label: '查看关联审批', to: '/approvals' },
      ...(uiStatus === 'posted' ? [{ id: 'movements', type: '库存流水', label: '查看盘点流水', to: '/inventory/movements' }] : []),
    ],
  }
}

async function fetchInvPage(key: 'I12' | 'I13' | 'I14' | 'I15', id?: string): Promise<GapBPageData> {
  if (key === 'I12') {
    const [payload, balancesPayload, warehouseMap] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/inventory/batches', {
        query: { page: 1, pageSize: 100 },
      }),
      httpRequest<unknown>('GET', '/api/v1/inventory/balances', {
        query: { page: 1, pageSize: 200 },
      }).catch(() => ({ items: [] })),
      fetchWarehouseMap(),
    ])

    const batchStockMap = new Map<string, { warehouseName: string; qty: number }>()
    const skuStockMap = new Map<string, { warehouseName: string; qty: number }>()

    for (const bal of extractItems(balancesPayload)) {
      const sku = toStr(bal.internalSku)
      const batchId = toStr(bal.batchId)
      const whId = toStr(bal.warehouseId)
      const whName = warehouseMap.get(whId) ?? warehouseMap.get(normalizeUuidKey(whId)) ?? ''
      const qty = toNum(bal.balanceQty ?? bal.onHand, 0)

      if (batchId && batchId !== 'unbatched') {
        const prev = batchStockMap.get(batchId)

        batchStockMap.set(batchId, {
          warehouseName: prev?.warehouseName || whName,
          qty: (prev?.qty ?? 0) + qty,
        })
      }
      if (sku) {
        const prevSku = skuStockMap.get(sku)

        skuStockMap.set(sku, {
          warehouseName: prevSku?.warehouseName || whName,
          qty: (prevSku?.qty ?? 0) + qty,
        })
      }
    }

    const rows: GapBRow[] = extractItems(payload).map(item => {
      const batchId = toStr(item.id)
      const sku = toStr(item.internalSku)
      const expiresAt = typeof item.expiresAt === 'string' ? item.expiresAt : null
      const whId = toStr(item.warehouseId)
      const stockInfo = batchStockMap.get(batchId) ?? skuStockMap.get(sku)
      const whName = toStr(item.warehouseName) || (whId ? (warehouseMap.get(whId) ?? warehouseMap.get(normalizeUuidKey(whId)) ?? '') : '') || stockInfo?.warehouseName || '主仓 / 默认仓库'
      const qty = item.qty !== undefined && item.qty !== null ? toNum(item.qty, 0) : (stockInfo?.qty ?? 0)

      return {
        id: batchId,
        batchNo: toStr(item.batchNo),
        sku,
        warehouse: whName,
        qty,
        expiresAt: expiresAt ?? '-',
        status: toStr(item.status, batchExpiryStatus(expiresAt)),
        version: toNum(item.version, 0),
      }
    })

    return basePage(key, { rows })
  }

  const warehouseMap = await fetchWarehouseMap()

  if (key === 'I13') {
    let plan: Record<string, unknown> | null = null

    try {
      plan = await httpRequest<Record<string, unknown>>('GET', '/api/v1/inventory/replenishment/plans/latest')
    }
    catch (error) {
      if (!(error instanceof FlowError && error.status === 404))
        throw error
    }

    if (!plan)
      return basePage(key, { rows: [] })

    const planId = toStr(plan.id)
    const planVersion = toNum(plan.version, 0)
    const lines = Array.isArray(plan.lines) ? plan.lines.filter(isRecord) : []

    const rows: GapBRow[] = lines.map(line => {
      const warehouseId = toStr(line.warehouseId)
      const convertedPoId = line.convertedPurchaseOrderId ? toStr(line.convertedPurchaseOrderId) : ''
      const frozen = Boolean(line.frozen)

      return {
        id: toStr(line.id),
        planId,
        planVersion,
        sku: toStr(line.internalSku),
        warehouseId,
        warehouse: warehouseMap.get(warehouseId) ?? warehouseMap.get(normalizeUuidKey(warehouseId)) ?? '默认仓库',
        onHand: toNum(line.available, 0),
        safetyStock: toNum(line.safetyStock, 0),
        stockoutAt: `${toNum(line.leadTimeDays, 0)} 天交期`,
        suggestedQty: toNum(line.roundedQty ?? line.suggestedQty, 0),
        status: convertedPoId ? 'drafted' : frozen ? 'frozen' : 'open',
        purchaseOrderId: convertedPoId || undefined,
      }
    })

    return basePage(key, { rows })
  }

  if (key === 'I14') {
    if (id) {
      const doc = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/inventory/docs/${encodeURIComponent(id)}`,
      )

      return basePage(key, {
        kind: 'detail',
        detail: mapTransferDetail(doc, warehouseMap),
      })
    }

    const docsPayload = await httpRequest<unknown>('GET', '/api/v1/inventory/docs', {
      query: { page: 1, pageSize: 100, docType: 'transfer', q: 'transfer' },
    })

    const rows: GapBRow[] = extractItems(docsPayload)
      .filter(item => item.kind === 'transfer')
      .map(item => {
        const lines = Array.isArray(item.lines) ? item.lines.filter(isRecord) : []
        const firstLine = lines[0]
        const fromId = toStr(item.sourceWarehouseId)
        const toId = toStr(item.destinationWarehouseId)

        return {
          id: toStr(item.id),
          no: toStr(item.id).slice(0, 8),
          from: warehouseMap.get(fromId) ?? fromId,
          to: warehouseMap.get(toId) ?? toId,
          sku: lines.map(l => toStr(l.internalSku)).filter(Boolean).join(', ') || '-',
          qty: lines.reduce((sum, l) => sum + toNum(l.qty, 0), 0) || toNum(firstLine?.qty, 0),
          status: toStr(item.status, 'draft'),
          version: toNum(item.version, 0),
        }
      })

    return basePage(key, { rows })
  }

  if (id) {
    const count = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/inventory/counts/${encodeURIComponent(id)}`,
    )

    return basePage(key, {
      kind: 'detail',
      detail: mapCountDetail(count, warehouseMap),
    })
  }

  const countsPayload = await httpRequest<unknown>('GET', '/api/v1/inventory/counts', {
    query: { page: 1, pageSize: 100 },
  })

  const rows: GapBRow[] = extractItems(countsPayload).map(item => {
    const warehouseId = toStr(item.warehouseId)
    const lines = Array.isArray(item.lines) ? item.lines.filter(isRecord) : []
    const firstLine = lines[0]
    const bookQty = lines.reduce((sum, l) => sum + toNum(l.bookQty, 0), 0)
    const hasActual = lines.some(l => l.countQty !== undefined && l.countQty !== null)
    const actualQty = hasActual ? lines.reduce((sum, l) => sum + toNum(l.countQty ?? l.bookQty, 0), 0) : bookQty
    const variance = hasActual ? actualQty - bookQty : 0
    const rawStatus = toStr(item.status, 'counting')

    return {
      id: toStr(item.id),
      no: toStr(item.id).slice(0, 8),
      warehouse: warehouseMap.get(warehouseId) ?? warehouseId,
      warehouseId,
      sku: toStr(firstLine?.internalSku, '-'),
      bookQty,
      actualQty: hasActual ? actualQty : '-',
      variance,
      status: mapCountUiStatus(rawStatus),
      rawStatus,
      version: toNum(item.version, 0),
    }
  })

  return basePage(key, { rows })
}

function docRouteForNode(docType: string, docId: string): string | undefined {
  const base = DOC_TYPE_ROUTES[docType]
  if (!base || !docId)
    return undefined

  return `${base}/${encodeURIComponent(docId)}`
}

function buildChainNodes(
  rootType: string,
  rootId: string,
  links: Record<string, unknown>[],
): GapBChainNode[] {
  const visited = new Set<string>()
  const nodes: GapBChainNode[] = []

  const addNode = (docType: string, docId: string, detail: string) => {
    const key = `${docType}:${docId}`
    if (!docType || !docId || visited.has(key))
      return

    visited.add(key)

    const label = DOC_TYPE_LABELS[docType] ?? docType

    nodes.push({
      id: key,
      title: `${label} · ${docId}`,
      detail,
      status: 'connected',
      to: docRouteForNode(docType, docId),
    })
  }

  addNode(rootType, rootId, '当前追溯起点单据')

  for (const link of links) {
    const fromType = toStr(link.fromType ?? (isRecord(link.from) ? link.from.type : ''))
    const fromId = toStr(link.fromId ?? (isRecord(link.from) ? link.from.id : ''))
    const toType = toStr(link.toType ?? (isRecord(link.to) ? link.to.type : ''))
    const toId = toStr(link.toId ?? (isRecord(link.to) ? link.to.id : ''))
    const relation = toStr(link.relation, 'linked')

    addNode(fromType, fromId, `关联关系：${relation} → ${toType} ${toId}`)
    addNode(toType, toId, `来源关系：${fromType} ${fromId} → ${relation}`)
  }

  return nodes
}

async function resolveChainRoot(query: string): Promise<{ docType: string; docId: string } | null> {
  const trimmed = query.trim()
  const splitMatch = /^([A-Z_]+)[:/](.+)$/i.exec(trimmed)
  if (splitMatch)
    return { docType: splitMatch[1], docId: splitMatch[2].trim() }

  const linksPayload = await httpRequest<unknown>('GET', '/api/v1/documents/links', {
    query: { page: 1, pageSize: 50, q: trimmed || undefined },
  })

  const items = extractItems(linksPayload)
  if (items.length === 0)
    return null

  if (trimmed) {
    for (const item of items) {
      const from = isRecord(item.from) ? item.from : {}
      const to = isRecord(item.to) ? item.to : {}

      if (toStr(from.id) === trimmed || toStr(from.id).includes(trimmed))
        return { docType: toStr(from.type), docId: toStr(from.id) }

      if (toStr(to.id) === trimmed || toStr(to.id).includes(trimmed))
        return { docType: toStr(to.type), docId: toStr(to.id) }
    }
  }

  const firstFrom = isRecord(items[0].from) ? items[0].from : {}
  const docType = toStr(firstFrom.type)
  const docId = toStr(firstFrom.id)

  if (!docType || !docId)
    return null

  return { docType, docId }
}

async function fetchDashPage(id?: string): Promise<GapBPageData> {
  const query = id?.trim() || lastChainQuery
  const root = await resolveChainRoot(query)

  if (!root)
    return basePage('D05', { chain: [] })

  const chainPayload = await httpRequest<Record<string, unknown>>(
    'GET',
    `/api/v1/documents/chain/${encodeURIComponent(root.docType)}/${encodeURIComponent(root.docId)}`,
  )

  const entity = isRecord(chainPayload.entity) ? chainPayload.entity : {}
  const links = Array.isArray(chainPayload.links) ? chainPayload.links.filter(isRecord) : []

  const chain = buildChainNodes(
    toStr(entity.type, root.docType),
    toStr(entity.id, root.docId),
    links,
  )

  return basePage('D05', { chain })
}

function formatCapabilities(capabilities: unknown): string {
  if (!Array.isArray(capabilities) || capabilities.length === 0)
    return '消息'

  return capabilities
    .map(cap => CAPABILITY_LABELS[toStr(cap)] ?? toStr(cap))
    .join(' / ')
}

async function fetchNotifyPage(key: 'SYS25' | 'SYS26'): Promise<GapBPageData> {
  const [pluginsPayload, channelsPayload] = await Promise.all([
    httpRequest<unknown>('GET', '/api/v1/notify/channel-plugins', { query: { page: 1, pageSize: 50 } }),
    httpRequest<unknown>('GET', '/api/v1/notify/channels', { query: { page: 1, pageSize: 100 } }),
  ])

  const pluginCapMap = new Map<string, string>()

  for (const plugin of extractItems(pluginsPayload)) {
    const pluginKey = toStr(plugin.key)
    if (pluginKey)
      pluginCapMap.set(pluginKey, formatCapabilities(plugin.capabilities))
  }

  const rows: GapBRow[] = extractItems(channelsPayload).map(item => {
    const plugin = toStr(item.plugin)
    const enabled = Boolean(item.enabled)
    const secretConfigured = item.secretStatus === 'configured'
    const lastDelivery = toStr(item.lastTestDelivery)
    const lastTestedAt = toStr(item.lastTestedAt)

    return {
      id: toStr(item.id),
      version: toNum(item.version, 0),
      plugin,
      channel: toStr(item.name, plugin),
      capabilities: pluginCapMap.get(plugin) ?? '消息',
      enabled,
      configured: secretConfigured || Boolean(item.endpointUrl || item.address || item.appId),
      lastResult: lastDelivery
        ? `${lastDelivery}${lastTestedAt ? ` · ${lastTestedAt.slice(0, 19).replace('T', ' ')}` : ''}`
        : enabled ? '已启用' : '已停用',
    }
  })

  return basePage(key, { rows })
}

async function submitProcAction(
  key: GapBKey,
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'create-rfq') {
    const rawSupplierIds = toStr(payload.supplierIds)
      .split(',')
      .map(s => s.trim())
      .filter(Boolean)

    let supplierIds = rawSupplierIds

    if (supplierIds.length === 0 && payload.supplierId)
      supplierIds = [toStr(payload.supplierId).trim()].filter(Boolean)

    if (supplierIds.length === 0) {
      const requestedCount = Math.max(1, Math.min(20, Math.trunc(toNum(payload.supplierCount, 1)) || 1))

      const suppliersPayload = await httpRequest<unknown>('GET', '/api/v1/procurement/suppliers', {
        query: { page: 1, pageSize: 50 },
      })

      const allSuppliers = extractItems(suppliersPayload)
      const activeSuppliers = allSuppliers.filter(s => s.status === 'active')
      const candidates = activeSuppliers.length > 0 ? activeSuppliers : allSuppliers

      supplierIds = candidates.slice(0, requestedCount).map(s => toStr(s.id)).filter(Boolean)
    }

    if (supplierIds.length === 0)
      throw new FlowError('缺少可用供应商，请先创建供应商后再新建询价单')

    let internalSku = toStr(payload.internalSku).trim()

    if (!internalSku) {
      const skusPayload = await httpRequest<unknown>('GET', '/api/v1/catalog/skus', {
        query: { page: 1, pageSize: 20 },
      })

      const skuItems = extractItems(skusPayload)
      const activeSku = skuItems.find(s => s.active !== false) ?? skuItems[0]

      internalSku = toStr(activeSku?.internalSku).trim()
    }

    if (!internalSku)
      throw new FlowError('缺少可用 SKU，请先创建商品后再新建询价单')

    const qty = Math.max(1, Math.trunc(toNum(payload.qty, 1)) || 1)
    const rawDueAt = toStr(payload.dueAt).trim()

    const dueAt = /^\d{4}-\d{2}-\d{2}$/.test(rawDueAt)
      ? rawDueAt
      : new Date(Date.now() + 7 * 86400_000).toISOString().slice(0, 10)

    const created = await httpRequest<Record<string, unknown>>('POST', '/api/v1/procurement/rfqs', {
      body: {
        supplierIds,
        lines: [{ internalSku, qty }],
        dueAt,
      },
    })

    const createdId = toStr(created.id)
    if (createdId)
      lastSelectedRfqId = createdId

    return `询价单草稿已创建（${createdId || '成功'}），等待人工发送。`
  }

  if (action === 'award-rfq') {
    const rawId = toStr(payload.id).trim()
    let rfqId = toStr(payload.rfqId).trim()
    let supplierId = toStr(payload.supplierId).trim()

    if (!rfqId && rawId.includes(':')) {
      const [partRfqId, partSupplierId] = rawId.split(':')

      rfqId = partRfqId
      if (!supplierId)
        supplierId = partSupplierId
    }

    if (!rfqId)
      rfqId = lastSelectedRfqId

    if (!rfqId) {
      const listPayload = await httpRequest<unknown>('GET', '/api/v1/procurement/rfqs', {
        query: { page: 1, pageSize: 20 },
      })

      rfqId = toStr(extractItems(listPayload)[0]?.id)
    }

    if (!rfqId)
      throw new FlowError('缺少询价单 ID，无法定标')

    if (!supplierId)
      supplierId = rawId

    if (!supplierId)
      throw new FlowError('缺少定标供应商 ID')

    let expectedVersion = payload.expectedVersion !== undefined ? toNum(payload.expectedVersion, -1) : -1

    if (expectedVersion < 0) {
      const rfqDetail = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/procurement/rfqs/${encodeURIComponent(rfqId)}`,
      )

      expectedVersion = toNum(rfqDetail.version, 0)
    }

    const awarded = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/procurement/rfqs/${encodeURIComponent(rfqId)}/award`,
      {
        body: {
          expectedVersion,
          supplierId,
        },
      },
    )

    const poId = toStr(awarded.awardedPoId)

    return poId
      ? `已选定供应商并生成采购单草稿（${poId}）。`
      : '已完成询价单定标并生成采购单草稿。'
  }

  throw new FlowError(`未知操作 (${key}): ${action}`)
}

async function submitInvAction(
  key: GapBKey,
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'draft-replenishment') {
    let planId = toStr(payload.planId).trim()
    let lineId = toStr(payload.lineId ?? payload.id).trim()
    let expectedVersion = payload.expectedVersion !== undefined ? toNum(payload.expectedVersion, -1) : -1

    const plan = planId
      ? await httpRequest<Record<string, unknown>>('GET', `/api/v1/inventory/replenishment/plans/${encodeURIComponent(planId)}`)
      : await httpRequest<Record<string, unknown>>('GET', '/api/v1/inventory/replenishment/plans/latest')

    planId = toStr(plan.id, planId)
    if (expectedVersion < 0)
      expectedVersion = toNum(plan.version, 0)

    const lines = Array.isArray(plan.lines) ? plan.lines.filter(isRecord) : []

    const targetLine = lineId
      ? lines.find(item => toStr(item.id) === lineId)
      : lines.find(item => !item.frozen && !item.convertedPurchaseOrderId && toNum(item.roundedQty ?? item.suggestedQty, 0) > 0)

    if (!targetLine)
      throw new FlowError('没有可起草的补货建议')

    lineId = toStr(targetLine.id)

    let supplierId = toStr(payload.supplierId).trim()

    if (!supplierId) {
      const suppliersPayload = await httpRequest<unknown>('GET', '/api/v1/procurement/suppliers', {
        query: { page: 1, pageSize: 50 },
      })

      const suppliers = extractItems(suppliersPayload)
      const activeCny = suppliers.find(s => s.status === 'active' && s.currency === 'CNY')
      const activeAny = suppliers.find(s => s.status === 'active')

      supplierId = toStr((activeCny ?? activeAny)?.id)
    }

    if (!supplierId)
      throw new FlowError('缺少可用的活跃供应商，无法转为采购单草稿')

    const converted = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/inventory/replenishment/plans/${encodeURIComponent(planId)}/lines/${encodeURIComponent(lineId)}/convert`,
      {
        body: {
          expectedVersion,
          supplierId,
        },
      },
    )

    const poId = toStr(converted.purchaseOrderId)

    return poId
      ? `补货建议已转为采购单草稿（${poId}），等待人工批准。`
      : '补货建议已转为采购单草稿，等待人工批准。'
  }

  if (action === 'confirm-transfer') {
    const docId = toStr(payload.id).trim()
    if (!docId)
      throw new FlowError('缺少调拨单 ID')

    let expectedVersion = payload.expectedVersion !== undefined ? toNum(payload.expectedVersion, -1) : -1

    if (expectedVersion < 0) {
      const doc = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/inventory/docs/${encodeURIComponent(docId)}`,
      )

      expectedVersion = toNum(doc.version, 0)
    }

    const posted = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/inventory/transfers/${encodeURIComponent(docId)}/post`,
      {
        body: { expectedVersion },
      },
    )

    return toStr(posted.status) === 'posted'
      ? '调拨已确认入库并完成过账。'
      : '调拨出库确认成功，当前状态为在途，请再次确认完成调入。'
  }

  if (action === 'submit-count') {
    const countId = toStr(payload.id).trim()
    if (!countId)
      throw new FlowError('缺少盘点单 ID')

    const actualQty = Number(payload.actualQty)
    if (!Number.isInteger(actualQty) || actualQty < 0)
      throw new FlowError('实盘数量必须是非负整数')

    const detail = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/inventory/counts/${encodeURIComponent(countId)}`,
    )

    const lines = Array.isArray(detail.lines) ? detail.lines.filter(isRecord) : []
    if (lines.length === 0)
      throw new FlowError('盘点单缺少明细行')

    const lineInputs = lines.map((line, index) => {
      const entry: Record<string, string | number> = {
        internalSku: toStr(line.internalSku),
        countQty: index === 0 ? actualQty : toNum(line.countQty ?? line.bookQty, 0),
      }

      if (line.batchId)
        entry.batchId = toStr(line.batchId)

      return entry
    })

    const patched = await httpRequest<Record<string, unknown>>(
      'PATCH',
      `/api/v1/inventory/counts/${encodeURIComponent(countId)}/lines`,
      {
        body: {
          expectedVersion: toNum(detail.version, 0),
          lines: lineInputs,
        },
      },
    )

    const submitted = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/inventory/counts/${encodeURIComponent(countId)}/submit`,
      {
        body: {
          expectedVersion: toNum(patched.version, toNum(detail.version, 0) + 1),
        },
      },
    )

    return submitted.approvalId
      ? `盘点差异已提交审批（审批单 ${toStr(submitted.approvalId)}），审批通过前不会改变库存。`
      : '盘点差异已提交并完成审批校验，可执行过账。'
  }

  if (action === 'approve-count') {
    const countId = toStr(payload.id).trim()
    if (!countId)
      throw new FlowError('缺少盘点单 ID')

    const detail = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/inventory/counts/${encodeURIComponent(countId)}`,
    )

    const approvalsPayload = await httpRequest<unknown>('GET', '/api/v1/approvals', {
      query: { page: 1, pageSize: 100 },
    })

    const pendingApproval = extractItems(approvalsPayload).find(item => {
      const status = toStr(item.status)

      return toStr(item.targetType) === 'StockCount'
        && toStr(item.targetId) === countId
        && (status === 'pending' || status === 'awaiting_initiator' || status === 'in_progress')
    })

    if (pendingApproval) {
      const approvalId = toStr(pendingApproval.id)
      const payloadHash = toStr(pendingApproval.payloadHash)

      if (toStr(pendingApproval.status) === 'awaiting_initiator') {
        await httpRequest<Record<string, unknown>>(
          'POST',
          `/api/v1/approvals/${encodeURIComponent(approvalId)}/initiator-confirm`,
          {
            body: {
              comment: '盘点差异确认',
              ...(payloadHash ? { payloadHash } : {}),
            },
          },
        )
      }
      else {
        await httpRequest<Record<string, unknown>>(
          'POST',
          `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
          {
            body: {
              decision: 'approve',
              comment: '盘点差异审批通过',
              ...(payloadHash ? { payloadHash } : {}),
            },
          },
        )
      }

      const refreshed = await httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/inventory/counts/${encodeURIComponent(countId)}`,
      )

      if (toStr(refreshed.status) !== 'approved')
        return '已完成当前节点审批，等待后续审批节点完成后过账。'

      await httpRequest<Record<string, unknown>>(
        'POST',
        `/api/v1/inventory/counts/${encodeURIComponent(countId)}/post`,
        {
          body: { expectedVersion: toNum(refreshed.version, 0) },
        },
      )

      return '盘点差异已批准并完成库存过账。'
    }

    if (toStr(detail.status) === 'approved') {
      await httpRequest<Record<string, unknown>>(
        'POST',
        `/api/v1/inventory/counts/${encodeURIComponent(countId)}/post`,
        {
          body: { expectedVersion: toNum(detail.version, 0) },
        },
      )

      return '盘点单已完成库存过账。'
    }

    throw new FlowError('当前盘点单没有待审批记录，且状态不是已批准，无法过账')
  }

  throw new FlowError(`未知操作 (${key}): ${action}`)
}

async function submitDashAction(
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'win-opportunity') {
    if (!isRealModule('crm')) {
      await delay()
      assertCan('create')

      return applyGapBAction('D05', action, payload)
    }

    const oppsPayload = await httpRequest<unknown>('GET', '/api/v1/crm/opportunities', {
      query: { page: 1, pageSize: 50 },
    })

    const opportunities = extractItems(oppsPayload)
    const requestedId = toStr(payload.id).trim()

    let targetOpp = requestedId
      ? opportunities.find(item => toStr(item.id) === requestedId)
      : undefined

    if (!targetOpp && requestedId) {
      try {
        const fetched = await httpRequest<Record<string, unknown>>(
          'GET',
          `/api/v1/crm/opportunities/${encodeURIComponent(requestedId)}`,
        )

        targetOpp = fetched
      }
      catch (err) {
        if (!(err instanceof FlowError && err.status === 404))
          throw err
      }
    }

    if (!targetOpp && !requestedId) {
      const openOpps = opportunities.filter(item => toStr(item.stage) === 'open' && !item.salesOrderId)

      targetOpp = openOpps.find(item => Boolean(item.storeId) && Boolean(item.internalSku)) ?? openOpps[0]
    }

    if (!targetOpp) {
      throw new FlowError('暂无可赢单的进行中商机（stage=open），请先创建或配置商机后再试', {
        code: 'NOT_FOUND',
        status: 404,
      })
    }

    const oppId = toStr(targetOpp.id).trim()
    if (!oppId)
      throw new FlowError('商机 ID 无效，无法执行赢单')

    const body: Record<string, unknown> = {}

    if (payload.expectedVersion !== undefined)
      body.expectedVersion = toNum(payload.expectedVersion, 0)
    else if (targetOpp.version !== undefined)
      body.expectedVersion = toNum(targetOpp.version, 0)

    const storeId = toStr(payload.storeId).trim()
    if (storeId)
      body.storeId = storeId

    const internalSku = toStr(payload.internalSku).trim()
    if (internalSku)
      body.internalSku = internalSku

    if (payload.qty !== undefined)
      body.qty = Math.max(1, Math.trunc(toNum(payload.qty, 1)) || 1)

    const warehouseId = toStr(payload.warehouseId).trim()
    if (warehouseId)
      body.warehouseId = warehouseId

    const won = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/crm/opportunities/${encodeURIComponent(oppId)}/win`,
      { body },
    )

    const salesOrder = isRecord(won.salesOrder) ? won.salesOrder : {}
    const salesOrderId = toStr(won.salesOrderId || salesOrder.id)
    const orderNo = toStr(salesOrder.orderNo)
    const oppLabel = toStr(won.name || targetOpp.name || oppId)
    const orderLabel = orderNo || salesOrderId

    return orderLabel
      ? `商机「${oppLabel}」已标记赢单，并生成关联销售订单草稿（${orderLabel}）。`
      : `商机「${oppLabel}」已标记赢单，已生成关联销售订单草稿。`
  }

  if (action !== 'search-chain')
    throw new FlowError(`未知操作: ${action}`)

  const query = toStr(payload.query).trim()

  lastChainQuery = query

  const root = await resolveChainRoot(query)
  if (!root)
    return query ? `未找到与「${query}」关联的单据链路。` : '当前暂无可追溯的单据链路。'

  const chainPayload = await httpRequest<Record<string, unknown>>(
    'GET',
    `/api/v1/documents/chain/${encodeURIComponent(root.docType)}/${encodeURIComponent(root.docId)}`,
  )

  const links = Array.isArray(chainPayload.links) ? chainPayload.links : []

  return `已加载 ${root.docType} ${root.docId} 业务链（共 ${links.length} 条关联）。`
}

async function submitNotifyAction(
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'create-channel') {
    const rawChannel = toStr(payload.plugin ?? payload.channel).trim()
    const name = toStr(payload.name ?? payload.channel).trim()

    if (!name)
      throw new FlowError('渠道名称不能为空')

    const plugin = PLUGIN_KEY_BY_LABEL[rawChannel] ?? PLUGIN_KEY_BY_LABEL[name] ?? 'webhook'
    const body: Record<string, string> = { plugin, name }

    if (payload.endpointUrl)
      body.endpointUrl = toStr(payload.endpointUrl).trim()

    if (payload.address)
      body.address = toStr(payload.address).trim()

    if (payload.appId)
      body.appId = toStr(payload.appId).trim()

    if (payload.secret)
      body.secret = toStr(payload.secret).trim()

    await httpRequest<Record<string, unknown>>('POST', '/api/v1/notify/channels', { body })

    return `渠道「${name}」已保存。`
  }

  if (action === 'toggle-channel') {
    const channelId = toStr(payload.id).trim()
    if (!channelId)
      throw new FlowError('缺少通知渠道 ID')

    let expectedVersion = payload.expectedVersion !== undefined ? toNum(payload.expectedVersion, -1) : -1

    if (expectedVersion < 0) {
      const channelsPayload = await httpRequest<unknown>('GET', '/api/v1/notify/channels', {
        query: { page: 1, pageSize: 100 },
      })

      const target = extractItems(channelsPayload).find(item => toStr(item.id) === channelId)
      if (!target)
        throw new FlowError(`找不到通知渠道: ${channelId}`)

      expectedVersion = toNum(target.version, 0)
    }

    const enabled = Boolean(payload.enabled)

    await httpRequest<Record<string, unknown>>(
      'PATCH',
      `/api/v1/notify/channels/${encodeURIComponent(channelId)}`,
      {
        body: {
          expectedVersion,
          enabled,
        },
      },
    )

    return enabled ? '渠道已启用。' : '渠道已停用。'
  }

  if (action === 'test-channel') {
    let channelId = toStr(payload.id).trim()
    let expectedVersion = payload.expectedVersion !== undefined ? toNum(payload.expectedVersion, -1) : -1

    if (!channelId || expectedVersion < 0) {
      const channelsPayload = await httpRequest<unknown>('GET', '/api/v1/notify/channels', {
        query: { page: 1, pageSize: 100 },
      })

      const items = extractItems(channelsPayload)
      const label = toStr(payload.channel).trim()
      const pluginKey = PLUGIN_KEY_BY_LABEL[label] ?? label

      const target = channelId
        ? items.find(item => toStr(item.id) === channelId)
        : items.find(item => toStr(item.name) === label || toStr(item.plugin) === pluginKey)

      if (!target)
        throw new FlowError('请先创建并保存渠道配置后再测试发送')

      channelId = toStr(target.id)
      if (expectedVersion < 0)
        expectedVersion = toNum(target.version, 0)
    }

    await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/notify/channels/${encodeURIComponent(channelId)}/test`,
      {
        body: expectedVersion >= 0 ? { expectedVersion } : {},
      },
    )

    return '测试消息已发送（站内记录已更新）。'
  }

  throw new FlowError(`未知操作: ${action}`)
}

const IM_BUILT_IN_CHANNELS = ['feishu', 'wecom', 'dingtalk'] as const
type ImChannelKey = (typeof IM_BUILT_IN_CHANNELS)[number]

const IM_CHANNEL_LABELS: Record<ImChannelKey, string> = {
  feishu: '飞书',
  wecom: '企业微信',
  dingtalk: '钉钉',
}

const IM_APPROVAL_TYPE_LABELS: Record<string, string> = {
  reimbursement: '报销',
  expense: '报销',
  purchase: '采购',
  purchase_order: '采购',
  payment: '付款',
  skucost: '成本调价',
  stock_count: '盘点差异',
  voucher: '凭证',
}

interface ImCardCacheEntry {
  approvalId: string
  channel: ImChannelKey
  amountMinor: number
  thresholdMinor: number
  contentHash: string
  payloadHash: string
  submitterId: string
  onBehalfOf: string
  status: string
  expectedVersion: number
}

let imSettingsVersion: number | null = null
let imSettingsSnapshot: Record<string, unknown> | null = null
const w08CardCache = new Map<string, ImCardCacheEntry>()
const tamperedImIds = new Set<string>()

function resolveImChannelKey(raw: unknown, fallback: ImChannelKey = 'feishu'): ImChannelKey {
  const text = toStr(raw).trim()
  if (!text)
    return fallback

  const stripped = text.replace(/^(?:binding-|im-)/, '')
  const mapped = PLUGIN_KEY_BY_LABEL[stripped] ?? PLUGIN_KEY_BY_LABEL[stripped.toLowerCase()] ?? stripped.toLowerCase()

  if (mapped === 'feishu' || mapped === 'wecom' || mapped === 'dingtalk')
    return mapped

  return fallback
}

function containsSecretMask(value: string): boolean {
  return value.includes('***') || value.includes('****') || value.includes('•••')
}

function extractApprovalAmountMinor(approval: Record<string, unknown>): number {
  const resolution = isRecord(approval.resolution) ? approval.resolution : {}
  const effect = isRecord(resolution.effect) ? resolution.effect : {}
  const effectPayload = isRecord(effect.payload) ? effect.payload : {}
  const resPayload = isRecord(resolution.payload) ? resolution.payload : {}

  for (const container of [effectPayload, effect, resPayload, resolution, approval]) {
    if (container.amountMinor !== undefined && container.amountMinor !== null)
      return toNum(container.amountMinor, 0)

    if (container.amount !== undefined && container.amount !== null)
      return toMinorAmount(container.amount)
  }

  return 0
}

function buildW08CardEntry(
  approvalId: string,
  approval: Record<string, unknown>,
  preview: Record<string, unknown>,
  defaultChannel: ImChannelKey,
  settingsThresholdStr: string,
  settingsThresholdMinor: number,
): { row: GapBRow; cache: ImCardCacheEntry } {
  const previewChannel = resolveImChannelKey(preview.channel, defaultChannel)
  const card = isRecord(preview.card) ? preview.card : {}
  const currency = toStr(preview.currency ?? card.currency, 'CNY')
  const rawThresholdStr = toStr(settingsThresholdStr || preview.webOnlyThresholdAmount || card.webOnlyThresholdAmount, '50000')
  const thresholdMinor = settingsThresholdMinor > 0 ? settingsThresholdMinor : toMinorAmount(rawThresholdStr)

  const amount = preview.amountMinor !== null && preview.amountMinor !== undefined
    ? toNum(preview.amountMinor, 0)
    : preview.amount !== null && preview.amount !== undefined
      ? toMinorAmount(preview.amount)
      : extractApprovalAmountMinor(approval)

  const webOnly = Boolean(preview.webOnly) || (thresholdMinor > 0 && amount > thresholdMinor)
  const contentHash = toStr(preview.contentHash ?? preview.payloadHash ?? approval.payloadHash)
  const payloadHash = toStr(preview.payloadHash ?? approval.payloadHash ?? contentHash)
  const submitterId = toStr(approval.submitter ?? card.requestedBy)
  const onBehalfOf = toStr(approval.onBehalfOf)
  const expectedVersion = toNum(approval.version ?? preview.version, 0)
  const rawState = toStr(preview.state ?? approval.status, 'pending')
  const isTampered = tamperedImIds.has(approvalId)
  const status = isTampered ? 'tampered' : (webOnly && rawState === 'pending' ? 'web_required' : rawState)

  const thresholdText = webOnly
    ? toStr(card.notice, `超过 ${rawThresholdStr} ${currency}，去网页确认`)
    : '可在 IM 批准'

  const targetType = toStr(approval.targetType, 'Approval')

  const title = formatApprovalTitle(targetType, toStr(card.title || approval.title))

  const cache: ImCardCacheEntry = {
    approvalId,
    channel: previewChannel,
    amountMinor: amount,
    thresholdMinor,
    contentHash,
    payloadHash,
    submitterId,
    onBehalfOf,
    status,
    expectedVersion,
  }

  const row: GapBRow = {
    id: approvalId,
    channel: toStr(card.channelName, IM_CHANNEL_LABELS[previewChannel]),
    channelKey: previewChannel,
    title,
    amount,
    currency,
    threshold: thresholdText,
    thresholdMinor,
    contentHash,
    submitterId,
    status,
    expectedVersion,
  }

  return { row, cache }
}

async function ensureImSettingsSnapshot(): Promise<Record<string, unknown>> {
  if (imSettingsSnapshot !== null && imSettingsVersion !== null)
    return imSettingsSnapshot

  const fresh = await httpRequest<Record<string, unknown>>('GET', '/api/v1/im/approval-settings')

  imSettingsSnapshot = fresh
  imSettingsVersion = toNum(fresh.version, 0)

  return fresh
}

async function fetchChannelsPage(
  key: 'W08' | 'SYS19' | 'SYS20',
  id?: string,
): Promise<GapBPageData> {
  if (key === 'SYS19') {
    const payload = await httpRequest<unknown>('GET', '/api/v1/im/bindings/me')
    const byChannel = new Map<string, Record<string, unknown>>()

    for (const item of extractItems(payload)) {
      const ch = toStr(item.channel).trim().toLowerCase()
      if (ch)
        byChannel.set(ch, item)
    }

    const rows: GapBRow[] = IM_BUILT_IN_CHANNELS.map(ch => {
      const item = byChannel.get(ch)
      const externalUserId = toStr(item?.externalUserId).trim()
      const status: 'bound' | 'unbound' = toStr(item?.status) === 'bound' ? 'bound' : 'unbound'
      const rawBoundAt = toStr(item?.boundAt).trim()
      const boundAt = status === 'bound' && rawBoundAt ? rawBoundAt.slice(0, 19).replace('T', ' ') : '-'

      return {
        id: `binding-${ch}`,
        channel: toStr(item?.channelName, IM_CHANNEL_LABELS[ch]),
        channelKey: ch,
        account: status === 'bound' && externalUserId ? externalUserId : '未绑定',
        boundAt,
        status,
      }
    })

    return basePage('SYS19', { rows })
  }

  if (key === 'SYS20') {
    const settings = await httpRequest<Record<string, unknown>>('GET', '/api/v1/im/approval-settings')

    imSettingsSnapshot = settings
    imSettingsVersion = toNum(settings.version, 0)

    const globalEnabled = Boolean(settings.enabled)
    const enabledChannels = parseStringArray(settings.channels).map(ch => resolveImChannelKey(ch))
    const allowedTypes = parseStringArray(settings.allowedTypes)

    const approvalTypes = allowedTypes.length > 0
      ? allowedTypes.map(t => IM_APPROVAL_TYPE_LABELS[t] ?? t).join(' / ')
      : '全部类型'

    const threshold = toNum(settings.webOnlyThresholdAmount, 50000)
    const maskedSecrets = isRecord(settings.maskedCallbackSecrets) ? settings.maskedCallbackSecrets : {}
    const configuredChannels = parseStringArray(settings.configuredChannels).map(ch => resolveImChannelKey(ch))
    const hasExplicitChannelSecrets = configuredChannels.length > 0 || Object.keys(maskedSecrets).length > 0
    const plugins = Array.isArray(settings.plugins) ? settings.plugins.filter(isRecord) : []

    const channelList: ImChannelKey[] = plugins.length > 0
      ? Array.from(new Set(plugins.map(p => resolveImChannelKey(p.key))))
      : [...IM_BUILT_IN_CHANNELS]

    const rows: GapBRow[] = channelList.map(ch => {
      const plugin = plugins.find(p => resolveImChannelKey(p.key) === ch)
      const channelEnabled = globalEnabled && enabledChannels.includes(ch)

      const secretConfigured = hasExplicitChannelSecrets
        ? configuredChannels.includes(ch) || Boolean(maskedSecrets[ch])
        : Boolean(settings.signatureConfigured)

      const schema = isRecord(plugin?.configSchema) ? plugin.configSchema : {}
      const schemaProps = isRecord(schema.properties) ? schema.properties : {}
      const webhookProp = isRecord(schemaProps.webhookBaseUrl) ? schemaProps.webhookBaseUrl : {}
      const defaultCallback = toStr(webhookProp.default, `/api/v1/im/callbacks/${ch}`)
      const callback = channelEnabled ? defaultCallback : `${defaultCallback}（未启用）`

      return {
        id: `im-${ch}`,
        channel: toStr(plugin?.name, IM_CHANNEL_LABELS[ch]),
        channelKey: ch,
        enabled: channelEnabled,
        approvalTypes,
        threshold,
        callback,
        signature: secretConfigured ? '已配置' : '未配置',
        status: channelEnabled ? 'active' : 'inactive',
        version: imSettingsVersion,
      }
    })

    return basePage('SYS20', { kind: 'form', rows })
  }

  const [approvalsPayload, settings] = await Promise.all([
    httpRequest<unknown>('GET', '/api/v1/approvals', { query: { state: 'pending', page: 1, pageSize: 100 } }),
    httpRequest<Record<string, unknown>>('GET', '/api/v1/im/approval-settings').catch(() => null),
  ])

  if (settings) {
    imSettingsSnapshot = settings
    imSettingsVersion = toNum(settings.version, 0)
  }

  const targetId = id?.trim()

  const pendingApprovals = extractItems(approvalsPayload)
    .filter(item => toStr(item.status) === 'pending')
    .filter(item => !targetId || toStr(item.id) === targetId)

  if (pendingApprovals.length === 0)
    return basePage('W08', { rows: [] })

  const configuredChannels = settings ? parseStringArray(settings.channels) : []

  const defaultChannel: ImChannelKey = configuredChannels.length > 0
    ? resolveImChannelKey(configuredChannels[0])
    : 'feishu'

  const settingsThresholdStr = settings ? toStr(settings.webOnlyThresholdAmount, '').trim() : ''
  const settingsThresholdMinor = settingsThresholdStr ? toMinorAmount(settingsThresholdStr) : 0

  const previews = await Promise.all(
    pendingApprovals.map(item =>
      httpRequest<Record<string, unknown>>(
        'GET',
        `/api/v1/im/approval-cards/${encodeURIComponent(toStr(item.id))}/preview`,
        { query: { channel: defaultChannel } },
      ),
    ),
  )

  const rows: GapBRow[] = pendingApprovals.map((approval, index) => {
    const approvalId = toStr(approval.id)

    const { row, cache } = buildW08CardEntry(
      approvalId,
      approval,
      previews[index] ?? {},
      defaultChannel,
      settingsThresholdStr,
      settingsThresholdMinor,
    )

    w08CardCache.set(approvalId, cache)

    return row
  })

  return basePage('W08', { rows })
}

async function submitChannelsAction(
  key: 'W08' | 'SYS19' | 'SYS20',
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'bind-channel') {
    const channel = resolveImChannelKey(payload.channelKey ?? payload.channel ?? payload.id)
    const externalUserId = toStr(payload.externalUserId ?? payload.account).trim()

    if (!externalUserId)
      throw new FlowError('外部账号不能为空', { code: 'VALIDATION_ERROR', status: 422 })

    const started = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/im/bindings/${encodeURIComponent(channel)}/start`,
      { body: {} },
    )

    const state = toStr(started.state).trim()
    if (!state)
      throw new FlowError('发起绑定未返回有效 OAuth state')

    let callbackPath = `/api/v1/im/bindings/${encodeURIComponent(channel)}/oauth-callback`
    const authorizeUrl = toStr(started.authorizeUrl).trim()

    if (authorizeUrl) {
      try {
        const parsed = new URL(authorizeUrl, 'https://sandbox.im.local')
        const redirectUri = parsed.searchParams.get('redirect_uri')

        if (redirectUri && redirectUri.startsWith('/'))
          callbackPath = redirectUri
      }
      catch {
        // 非标准授权 URL 时回退默认同源回调路径
      }
    }

    try {
      await httpRequest<unknown>('GET', callbackPath, {
        query: { state, externalUserId },
        skipAuthRedirect: true,
      })
    }
    catch (err) {
      // 后端 OAuth 回调完成后返回 302 跳转；无 SPA 回退的服务端下跟随跳转可能返回 404，需复查绑定状态确认
      if (!(err instanceof FlowError && err.status === 404))
        throw err

      const bindingsPayload = await httpRequest<unknown>('GET', '/api/v1/im/bindings/me')

      const boundItem = extractItems(bindingsPayload).find(
        item => toStr(item.channel) === channel && toStr(item.status) === 'bound',
      )

      if (!boundItem)
        throw err
    }

    return `${IM_CHANNEL_LABELS[channel]}身份（${externalUserId}）已绑定。`
  }

  if (action === 'unbind-channel') {
    const channel = resolveImChannelKey(payload.channelKey ?? payload.channel ?? payload.id)

    await httpRequest<Record<string, unknown>>(
      'DELETE',
      `/api/v1/im/bindings/${encodeURIComponent(channel)}`,
      { idempotencyKey: `im-unbind-${channel}-${Date.now()}` },
    )

    return `${IM_CHANNEL_LABELS[channel]}渠道已解绑。`
  }

  if (action === 'save-settings') {
    const unknownPayload = payload as Record<string, unknown>
    const incomingSecrets: Record<string, string> = {}

    const rawCallbackSecrets = parseJsonStringOrNull(unknownPayload.callbackSecrets)
    if (isRecord(rawCallbackSecrets)) {
      for (const [rawCh, rawVal] of Object.entries(rawCallbackSecrets)) {
        const secretVal = toStr(rawVal).trim()
        if (!secretVal)
          continue

        if (containsSecretMask(secretVal)) {
          throw new FlowError('签名密钥不能提交脱敏掩码（*** / •••），请留空保留原值或输入完整新密钥', {
            code: 'VALIDATION_ERROR',
            status: 422,
          })
        }

        incomingSecrets[resolveImChannelKey(rawCh)] = secretVal
      }
    }

    for (const secretField of ['callbackSecret', 'secret', 'signatureSecret']) {
      const candidate = unknownPayload[secretField]
      if (candidate === undefined || candidate === null)
        continue

      const secretVal = toStr(candidate).trim()
      if (!secretVal)
        continue

      if (containsSecretMask(secretVal)) {
        throw new FlowError('签名密钥不能提交脱敏掩码（*** / •••），请留空保留原值或输入完整新密钥', {
          code: 'VALIDATION_ERROR',
          status: 422,
        })
      }

      const targetChannel = resolveImChannelKey(unknownPayload.channelKey ?? unknownPayload.channel ?? 'feishu')

      incomingSecrets[targetChannel] = secretVal
    }

    const snapshot = await ensureImSettingsSnapshot()
    const currentVersion = toNum(snapshot.version, imSettingsVersion ?? 0)

    const expectedVersion = payload.expectedVersion !== undefined
      ? toNum(payload.expectedVersion, currentVersion)
      : (imSettingsVersion ?? currentVersion)

    const rawThreshold = toStr(
      payload.webOnlyThresholdAmount ?? payload.threshold ?? snapshot.webOnlyThresholdAmount ?? '50000',
    ).trim()

    if (!rawThreshold || Number.isNaN(Number(rawThreshold)) || Number(rawThreshold) <= 0) {
      throw new FlowError('IM 审批门槛必须是正数', {
        code: 'VALIDATION_ERROR',
        status: 422,
      })
    }

    const channels = unknownPayload.channels !== undefined
      ? Array.from(new Set(parseStringArray(unknownPayload.channels).map(ch => resolveImChannelKey(ch))))
      : parseStringArray(snapshot.channels).map(ch => resolveImChannelKey(ch))

    const allowedTypes = unknownPayload.allowedTypes !== undefined
      ? parseStringArray(unknownPayload.allowedTypes)
      : unknownPayload.approvalTypes !== undefined
        ? parseStringArray(unknownPayload.approvalTypes)
        : parseStringArray(snapshot.allowedTypes)

    const enabled = payload.enabled !== undefined
      ? Boolean(payload.enabled)
      : Boolean(snapshot.enabled)

    const cardTtlMinutes = payload.cardTtlMinutes !== undefined
      ? Math.min(43200, Math.max(1, Math.trunc(toNum(payload.cardTtlMinutes, 1440)) || 1440))
      : toNum(snapshot.cardTtlMinutes, 1440)

    const currency = toStr(payload.currency ?? snapshot.currency, 'CNY').trim().toUpperCase() || 'CNY'

    const body: Record<string, unknown> = {
      enabled,
      allowedTypes,
      channels,
      cardTtlMinutes,
      currency,
      webOnlyThresholdAmount: rawThreshold,
      expectedVersion,
    }

    if (Object.keys(incomingSecrets).length > 0)
      body.callbackSecrets = incomingSecrets

    const saved = await httpRequest<Record<string, unknown>>(
      'PUT',
      '/api/v1/im/approval-settings',
      { body },
    )

    const nextVersion = toNum(saved.version, expectedVersion + 1)

    imSettingsSnapshot = saved
    imSettingsVersion = nextVersion

    return `IM 审批设置已保存（v${nextVersion}），签名密钥仅加密存储不回显。`
  }

  if (action === 'tamper-im') {
    const approvalId = toStr(payload.id).trim()
    if (!approvalId)
      throw new FlowError('缺少审批单 ID')

    const cached = w08CardCache.get(approvalId)
    const channel = cached?.channel ?? resolveImChannelKey(payload.channelKey ?? payload.channel, 'feishu')

    await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/im/approval-cards/${encodeURIComponent(approvalId)}/preview`,
      { query: { channel } },
    )

    tamperedImIds.add(approvalId)
    if (cached)
      cached.status = 'tampered'

    return '单据内容在提交后发生变化，已自动拦截本次操作以防误审。'
  }

  if (action === 'approve-im' || action === 'reject-im') {
    const isApprove = action === 'approve-im'
    const approvalId = toStr(payload.id).trim()

    if (!approvalId)
      throw new FlowError('缺少审批单 ID')

    if (tamperedImIds.has(approvalId)) {
      throw new FlowError('单据内容在提交后发生变化，已自动拦截本次操作', {
        code: 'PAYLOAD_HASH_MISMATCH',
        status: 409,
      })
    }

    let entry = w08CardCache.get(approvalId)

    if (!entry) {
      const defaultChannel = resolveImChannelKey(payload.channelKey ?? payload.channel, 'feishu')

      const [approval, preview] = await Promise.all([
        httpRequest<Record<string, unknown>>('GET', `/api/v1/approvals/${encodeURIComponent(approvalId)}`),
        httpRequest<Record<string, unknown>>(
          'GET',
          `/api/v1/im/approval-cards/${encodeURIComponent(approvalId)}/preview`,
          { query: { channel: defaultChannel } },
        ),
      ])

      const settingsThresholdStr = imSettingsSnapshot ? toStr(imSettingsSnapshot.webOnlyThresholdAmount, '').trim() : ''
      const settingsThresholdMinor = settingsThresholdStr ? toMinorAmount(settingsThresholdStr) : 0

      entry = buildW08CardEntry(
        approvalId,
        approval,
        preview,
        defaultChannel,
        settingsThresholdStr,
        settingsThresholdMinor,
      ).cache

      w08CardCache.set(approvalId, entry)
    }

    if (entry.status !== 'pending') {
      throw new FlowError(
        isApprove ? '只有待审批且未过期的通知卡片可以批准' : '只有待审批且未过期的通知卡片可以驳回',
        { code: 'CONFLICT_VERSION', status: 409 },
      )
    }

    if (entry.thresholdMinor > 0 && entry.amountMinor > entry.thresholdMinor) {
      throw new FlowError('金额超过 IM 门槛，只能去网页确认', {
        code: 'AMOUNT_LIMIT_EXCEEDED',
        status: 403,
      })
    }

    const session = useSessionStore()
    const currentUserId = session.realUserId ?? session.userId

    if (currentUserId && (entry.submitterId === currentUserId || entry.onBehalfOf === currentUserId)) {
      throw new FlowError(
        isApprove ? 'IM 卡片提交人不能批准自己的事项' : 'IM 卡片提交人不能驳回自己的事项',
        { code: 'FORBIDDEN', status: 403 },
      )
    }

    const incomingHash = toStr(payload.contentHash).trim()
    if (incomingHash && entry.contentHash && incomingHash !== entry.contentHash) {
      tamperedImIds.add(approvalId)
      entry.status = 'tampered'
      throw new FlowError('单据内容在提交后发生变化，已自动拦截本次操作', {
        code: 'PAYLOAD_HASH_MISMATCH',
        status: 409,
      })
    }

    const body: Record<string, unknown> = {
      decision: isApprove ? 'approve' : 'reject',
      comment: toStr(payload.comment, isApprove ? '通过 IM 审批卡片批准' : '通过 IM 审批卡片驳回'),
    }

    if (entry.payloadHash)
      body.payloadHash = entry.payloadHash

    const decided = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
      { body },
    )

    const nextStatus = toStr(decided.status, isApprove ? 'approved' : 'rejected')

    entry.status = nextStatus
    entry.expectedVersion += 1

    const channelLabel = IM_CHANNEL_LABELS[entry.channel]

    return isApprove
      ? `已通过 IM 审批，审计渠道记录为${channelLabel}。`
      : `已驳回 IM 审批卡片，审计渠道记录为${channelLabel}。`
  }

  throw new FlowError(`未知操作 (${key}): ${action}`)
}

function normalizeImportPlatform(raw: unknown): 'lingxing' | 'sellfox' | 'amazon' | 'shopify' {
  const val = toStr(raw).trim().toLowerCase()

  if (val === 'sellfox' || val === 'saihu' || raw === '赛狐')
    return 'sellfox'

  if (val === 'amazon' || val.startsWith('amazon'))
    return 'amazon'

  if (val === 'shopify')
    return 'shopify'

  return 'lingxing'
}

function normalizeImportKind(
  raw: unknown,
  platform: 'lingxing' | 'sellfox' | 'amazon' | 'shopify',
): 'orders' | 'settlement' | 'payout' | 'costs' | 'fees' {
  const val = toStr(raw).trim().toLowerCase()

  if (val === 'orders' || val === 'settlement' || val === 'payout' || val === 'costs' || val === 'fees')
    return val

  if (platform === 'amazon')
    return 'settlement'

  if (platform === 'shopify')
    return 'payout'

  return 'orders'
}

function normalizeSyncPlatform(raw: unknown): 'amazon_sp_api' | 'shopify' | 'lingxing' {
  const val = toStr(raw).trim().toLowerCase()

  if (val === 'shopify')
    return 'shopify'

  if (val === 'lingxing' || raw === '领星' || raw === '领星 ERP')
    return 'lingxing'

  return 'amazon_sp_api'
}

function normalizeSyncKind(raw: unknown): 'orders_settlements' | 'orders' | 'settlements' | 'payouts' {
  const val = toStr(raw).trim().toLowerCase()

  if (val === 'orders' || val === 'settlements' || val === 'payouts' || val === 'orders_settlements')
    return val

  return 'orders_settlements'
}

function resolveLedgerTarget(
  key: GapBKey,
  explicitTarget?: unknown,
): 'kingdee' | 'yonyou' | 'erpnext' {
  const val = toStr(explicitTarget).trim().toLowerCase()

  if (val === 'kingdee' || val === 'yonyou' || val === 'erpnext')
    return val

  return key === 'INT03' ? 'kingdee' : 'erpnext'
}

function parseJsonStringOrNull(raw: unknown): unknown {
  if (typeof raw !== 'string')
    return raw

  const trimmed = raw.trim()
  if (!trimmed)
    return null

  try {
    return JSON.parse(trimmed)
  }
  catch {
    return null
  }
}

function parseStringArray(raw: unknown): string[] {
  if (Array.isArray(raw))
    return raw.map(item => toStr(item).trim()).filter(Boolean)

  if (typeof raw === 'string') {
    const parsed = parseJsonStringOrNull(raw)
    if (Array.isArray(parsed))
      return parsed.map(item => toStr(item).trim()).filter(Boolean)

    return raw.split(',').map(item => item.trim()).filter(Boolean)
  }

  return []
}

function parseStringRows(raw: unknown): Array<Record<string, string>> {
  const source = typeof raw === 'string' ? parseJsonStringOrNull(raw) : raw
  if (!Array.isArray(source))
    return []

  const result: Array<Record<string, string>> = []
  for (const row of source) {
    if (!isRecord(row))
      continue

    const normalized: Record<string, string> = {}

    for (const [col, val] of Object.entries(row))
      normalized[col] = toStr(val)

    result.push(normalized)
  }

  return result
}

function parseColumnMapping(raw: unknown): Record<string, string> | undefined {
  const source = typeof raw === 'string' ? parseJsonStringOrNull(raw) : raw
  if (!isRecord(source))
    return undefined

  const entries = Object.entries(source)
    .map(([targetCol, srcCol]) => [targetCol.trim(), toStr(srcCol).trim()] as const)
    .filter(([targetCol, srcCol]) => targetCol.length > 0 && srcCol.length > 0 && srcCol !== '忽略')

  return entries.length > 0 ? Object.fromEntries(entries) : undefined
}

function extractLogRowCount(detail: Record<string, unknown>): string | number {
  if (isRecord(detail.counts) && detail.counts.landed !== undefined)
    return toNum(detail.counts.landed, 0)

  if (detail.simulatedRecords !== undefined)
    return toNum(detail.simulatedRecords, 0)

  return '-'
}

async function fetchIntegPage(
  key: 'INT01' | 'INT02' | 'INT03' | 'INT04' | 'INT05',
  id?: string,
): Promise<GapBPageData> {
  if (key === 'INT01') {
    const [connectorsPayload, logsPayload] = await Promise.all([
      httpRequest<unknown>('GET', '/api/v1/integrations/connectors', { query: { page: 1, pageSize: 20 } }),
      httpRequest<unknown>('GET', '/api/v1/integrations/logs', { query: { page: 1, pageSize: 20 } }),
    ])

    const connectors = extractItems(connectorsPayload)

    const rows: GapBRow[] = extractItems(logsPayload)
      .filter(item => toStr(item.category) === 'import_wizard')
      .map(item => {
        const detail = isRecord(item.detail) ? item.detail : {}
        const counts = isRecord(detail.counts) ? detail.counts : {}
        const platform = toStr(detail.platform || item.targetKey)
        const landed = toNum(counts.landed, 0)
        const valid = toNum(counts.valid, 0)

        return {
          id: toStr(detail.stagingId || item.id),
          source: INTEG_IMPORT_PLATFORM_LABELS.get(platform) ?? platform,
          fileName: toStr(item.message).replace(/^导入批次已(?:上传|确认):\s*/, '') || toStr(detail.batchId),
          rows: landed,
          mapped: landed > 0 ? `${valid}/${landed}` : '-',
          status: toStr(item.status, 'uploaded'),
          importedAt: toStr(item.createdAt).slice(0, 19).replace('T', ' '),
        }
      })

    return basePage('INT01', {
      kind: 'form',
      rows,
      message: connectors.length > 0
        ? `已就绪 ${connectors.length} 个连接器（含文件导入与映射模板）`
        : undefined,
    })
  }

  if (key === 'INT02') {
    const payload = await httpRequest<unknown>('GET', '/api/v1/integrations/sync-jobs', {
      query: { page: 1, pageSize: 50 },
    })

    const rows: GapBRow[] = extractItems(payload).map(item => {
      const platform = toStr(item.platform)
      const syncKind = toStr(item.syncKind)
      const status = toStr(item.status, 'sandbox_simulated')
      const summary = isRecord(item.summary) ? item.summary : {}
      const simulated = toNum(summary.simulatedRecords, 0)
      const authStatusRaw = toStr(summary.authStatus, 'disconnected')
      const authStatusZh = authStatusRaw === 'connected' ? '已授权' : authStatusRaw === 'sandbox' ? '沙盒模式' : '未配置正式授权'

      return {
        id: toStr(item.id),
        platform: INTEG_SYNC_PLATFORM_LABELS.get(platform) ?? platform,
        rawPlatform: platform,
        type: INTEG_SYNC_KIND_LABELS.get(syncKind) ?? syncKind,
        progress: status === 'sandbox_simulated' || status === 'succeeded' ? '100%' : '0%',
        status,
        startedAt: toStr(item.createdAt).slice(0, 19).replace('T', ' '),
        message: summary.mode === 'sandbox_stub'
          ? `沙盒模拟 ${simulated} 条（授权状态：${authStatusZh}，暂未调用公网）`
          : '同步完成',
      }
    })

    return basePage('INT02', { rows })
  }

  if (key === 'INT03' || key === 'INT04') {
    const target = resolveLedgerTarget(key, id)

    const targetPayload = await httpRequest<Record<string, unknown>>(
      'GET',
      `/api/v1/integrations/ledger-targets/${encodeURIComponent(target)}`,
    )

    const version = toNum(targetPayload.version, 0)
    const config = isRecord(targetPayload.config) ? targetPayload.config : {}

    ledgerTargetVersions.set(target, version)
    ledgerTargetSnapshots.set(target, targetPayload)

    const row: GapBRow = {
      id: toStr(targetPayload.id, target),
      target: toStr(targetPayload.target, target),
      displayName: toStr(targetPayload.displayName, target),
      mode: toStr(targetPayload.mode),
      enabled: Boolean(targetPayload.enabled),
      hasSecret: Boolean(targetPayload.hasSecret),
      maskedSecret: typeof targetPayload.maskedSecret === 'string' ? targetPayload.maskedSecret : null,
      lastTestAt: typeof targetPayload.lastTestAt === 'string' ? targetPayload.lastTestAt : null,
      lastTestOk: targetPayload.lastTestOk ?? null,
      version,
      approvalGated: Boolean(targetPayload.approvalGated),
      exportTargetId: toStr(targetPayload.exportTargetId),
      ...config,
    }

    return basePage(key, {
      kind: 'form',
      rows: [row],
    })
  }

  const logsPayload = await httpRequest<unknown>('GET', '/api/v1/integrations/logs', {
    query: { page: 1, pageSize: 50 },
  })

  const rows: GapBRow[] = extractItems(logsPayload).map(item => {
    const category = toStr(item.category)
    const categoryLabel = INTEG_LOG_CATEGORY_LABELS.get(category) ?? category
    const detail = isRecord(item.detail) ? item.detail : {}
    const msg = toStr(item.message)

    return {
      id: toStr(item.id),
      category,
      operation: msg ? `${categoryLabel} · ${msg}` : categoryLabel,
      target: toStr(item.targetKey),
      rows: extractLogRowCount(detail),
      status: toStr(item.status),
      level: toStr(item.level, 'info'),
      at: toStr(item.createdAt).slice(0, 19).replace('T', ' '),
    }
  })

  return basePage('INT05', { rows })
}

async function ensureLedgerTargetSnapshot(
  target: 'kingdee' | 'yonyou' | 'erpnext',
): Promise<Record<string, unknown>> {
  const cached = ledgerTargetSnapshots.get(target)
  if (cached)
    return cached

  const fresh = await httpRequest<Record<string, unknown>>(
    'GET',
    `/api/v1/integrations/ledger-targets/${encodeURIComponent(target)}`,
  )

  ledgerTargetVersions.set(target, toNum(fresh.version, 0))
  ledgerTargetSnapshots.set(target, fresh)

  return fresh
}

async function submitIntegAction(
  key: 'INT01' | 'INT02' | 'INT03' | 'INT04' | 'INT05',
  action: string,
  payload: Record<string, string | number | boolean>,
): Promise<string> {
  if (action === 'upload-import') {
    const platform = normalizeImportPlatform(payload.platform ?? payload.source)
    const kind = normalizeImportKind(payload.kind, platform)
    const rawSource = toStr(payload.sourceType).trim().toLowerCase()
    const source = rawSource === 'api' || rawSource === 'sync' ? rawSource : 'file'
    const fileName = toStr(payload.fileName).trim() || `${platform}_${kind}.csv`
    const reason = toStr(payload.reason).trim()
    const storeId = toStr(payload.storeId).trim()
    const unknownPayload = payload as Record<string, unknown>
    const rawFile = unknownPayload.file

    const rawContent = typeof unknownPayload.csvContent === 'string'
      ? unknownPayload.csvContent
      : typeof unknownPayload.content === 'string'
        ? unknownPayload.content
        : ''

    let created: Record<string, unknown>

    if ((typeof Blob !== 'undefined' && rawFile instanceof Blob) || rawContent.length > 0) {
      const formData = new FormData()

      const fileBlob = typeof Blob !== 'undefined' && rawFile instanceof Blob
        ? rawFile
        : new Blob([rawContent], { type: 'text/csv;charset=utf-8' })

      formData.append('file', fileBlob, fileName)

      const meta: Record<string, string> = { platform, kind, source }

      if (storeId)
        meta.storeId = storeId

      if (reason)
        meta.reason = reason

      formData.append('meta', JSON.stringify(meta))

      created = await httpRequest<Record<string, unknown>>(
        'POST',
        '/api/v1/integrations/imports',
        { formData },
      )
    }
    else {
      const body: Record<string, unknown> = {
        platform,
        kind,
        source,
        fileName,
        headers: parseStringArray(unknownPayload.headers),
        rows: parseStringRows(unknownPayload.rows),
      }

      if (storeId)
        body.storeId = storeId

      if (reason)
        body.reason = reason

      created = await httpRequest<Record<string, unknown>>(
        'POST',
        '/api/v1/integrations/imports',
        { body },
      )
    }

    const stagingId = toStr(created.stagingId || created.id)
    if (stagingId) {
      lastImportStagingId = stagingId
      lastImportStagingVersion = 1
    }

    const counts = isRecord(created.counts) ? created.counts : {}
    const landed = toNum(counts.landed, 0)

    return `导入批次已上传（${stagingId || '已创建'}，共 ${landed} 行），请核对列映射后预览。`
  }

  if (action === 'preview-import') {
    const stagingId = toStr(payload.stagingId || payload.id).trim() || lastImportStagingId
    if (!stagingId)
      throw new FlowError('请先上传导入文件后再生成预览')

    const body: Record<string, unknown> = {}
    const columnMapping = parseColumnMapping((payload as Record<string, unknown>).columnMapping)

    if (columnMapping)
      body.columnMapping = columnMapping

    if (payload.maxSampleRows !== undefined)
      body.maxSampleRows = Math.min(100, Math.max(1, Math.trunc(toNum(payload.maxSampleRows, 10)) || 10))

    const reason = toStr(payload.reason).trim()
    if (reason)
      body.reason = reason

    const previewed = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/integrations/imports/${encodeURIComponent(stagingId)}/preview`,
      { body },
    )

    lastImportStagingId = toStr(previewed.stagingId || stagingId)
    lastImportStagingVersion = toNum(previewed.version, lastImportStagingVersion)

    const counts = isRecord(previewed.counts) ? previewed.counts : {}
    const landed = toNum(counts.landed, 0)
    const valid = toNum(counts.valid, 0)

    return `预览已生成（有效 ${valid}/${landed} 行），请人工确认后导入。`
  }

  if (action === 'confirm-import') {
    const stagingId = toStr(payload.stagingId || payload.id).trim() || lastImportStagingId
    if (!stagingId)
      throw new FlowError('缺少导入批次 ID，请先上传并预览导入文件')

    const body: Record<string, unknown> = {}

    if (payload.expectedVersion !== undefined)
      body.expectedVersion = toNum(payload.expectedVersion, lastImportStagingVersion)
    else if (lastImportStagingVersion >= 0)
      body.expectedVersion = lastImportStagingVersion

    const comment = toStr(payload.comment).trim()
    if (comment)
      body.comment = comment

    const reason = toStr(payload.reason).trim()
    if (reason)
      body.reason = reason

    const confirmed = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/integrations/imports/${encodeURIComponent(stagingId)}/confirm`,
      { body },
    )

    lastImportStagingId = toStr(confirmed.stagingId || stagingId)
    lastImportStagingVersion = toNum(confirmed.stagingVersion, lastImportStagingVersion + 1)

    return `导入已确认并生效（批次 ${lastImportStagingId}），结果已写入集成日志。`
  }

  if (action === 'start-sync') {
    const platform = normalizeSyncPlatform(payload.platform)
    const syncKind = normalizeSyncKind(payload.syncKind)

    const body: Record<string, unknown> = {
      platform,
      syncKind,
    }

    if (payload.windowDays !== undefined)
      body.windowDays = Math.min(90, Math.max(1, Math.trunc(toNum(payload.windowDays, 7)) || 7))

    const storeId = toStr(payload.storeId).trim()
    if (storeId)
      body.storeId = storeId

    const reason = toStr(payload.reason).trim()
    if (reason)
      body.reason = reason

    const created = await httpRequest<Record<string, unknown>>(
      'POST',
      '/api/v1/integrations/sync-jobs',
      { body },
    )

    const summary = isRecord(created.summary) ? created.summary : {}
    const simulated = toNum(summary.simulatedRecords, 0)

    return `沙盒同步任务已创建（${toStr(created.id)}，模拟 ${simulated} 条，未发起公网请求）。`
  }

  if (action === 'save-settings') {
    const target = resolveLedgerTarget(key, payload.target ?? payload.id)
    const snapshot = await ensureLedgerTargetSnapshot(target)
    const currentVersion = toNum(snapshot.version, ledgerTargetVersions.get(target) ?? 0)

    const expectedVersion = payload.expectedVersion !== undefined
      ? toNum(payload.expectedVersion, currentVersion)
      : (ledgerTargetVersions.get(target) ?? currentVersion)

    const rawSecret = payload.secret !== undefined
      ? toStr(payload.secret)
      : payload.apiSecret !== undefined
        ? toStr(payload.apiSecret)
        : ''

    if (rawSecret.includes('***')) {
      throw new FlowError('密钥字段不能提交脱敏占位符（***），如需更新请输入完整密钥', {
        code: 'VALIDATION_ERROR',
        status: 422,
      })
    }

    const rawMode = toStr(payload.mode).trim()
    const defaultMode = toStr(snapshot.mode, target === 'erpnext' ? 'api_sandbox' : 'xlsx_template')

    const mode = rawMode === 'xlsx_template' || rawMode === 'api_sandbox' || rawMode === 'webhook_disabled'
      ? rawMode
      : defaultMode

    const enabled = payload.enabled !== undefined
      ? Boolean(payload.enabled)
      : Boolean(snapshot.enabled ?? target === 'kingdee')

    const existingConfig = isRecord(snapshot.config) ? snapshot.config : {}
    const nextConfig: Record<string, unknown> = { ...existingConfig }
    const explicitConfig = parseJsonStringOrNull((payload as Record<string, unknown>).config)

    if (isRecord(explicitConfig)) {
      for (const [cfgKey, cfgVal] of Object.entries(explicitConfig)) {
        if (typeof cfgVal === 'string' && cfgVal.includes('***'))
          continue

        nextConfig[cfgKey] = cfgVal
      }
    }

    const configFieldKeys = [
      'endpoint',
      'ledgerAccount',
      'voucherType',
      'exportFormat',
      'accountMapping',
      'erpnextSite',
      'pushMode',
      'bookCode',
      'voucherWord',
    ]

    for (const cfgKey of configFieldKeys) {
      if (payload[cfgKey] !== undefined)
        nextConfig[cfgKey] = payload[cfgKey]
    }

    const body: Record<string, unknown> = {
      mode,
      enabled,
      config: nextConfig,
      expectedVersion,
    }

    if (rawSecret.trim().length > 0)
      body.secret = rawSecret.trim()

    const saved = await httpRequest<Record<string, unknown>>(
      'PUT',
      `/api/v1/integrations/ledger-targets/${encodeURIComponent(target)}`,
      { body },
    )

    const nextVersion = toNum(saved.version, expectedVersion + 1)

    ledgerTargetVersions.set(target, nextVersion)
    ledgerTargetSnapshots.set(target, saved)

    return `账套目标（${toStr(saved.displayName, target)}）设置已保存，密钥仅加密存储不回显（v${nextVersion}）。`
  }

  if (action === 'test-target') {
    const target = resolveLedgerTarget(key, payload.target ?? payload.id)
    const snapshot = await ensureLedgerTargetSnapshot(target)
    const currentVersion = toNum(snapshot.version, ledgerTargetVersions.get(target) ?? 0)

    const expectedVersion = payload.expectedVersion !== undefined
      ? toNum(payload.expectedVersion, currentVersion)
      : (ledgerTargetVersions.get(target) ?? currentVersion)

    const body: Record<string, unknown> = { expectedVersion }

    const comment = toStr(payload.comment).trim()
    if (comment)
      body.comment = comment

    const reason = toStr(payload.reason).trim()
    if (reason)
      body.reason = reason

    const tested = await httpRequest<Record<string, unknown>>(
      'POST',
      `/api/v1/integrations/ledger-targets/${encodeURIComponent(target)}/test`,
      { body },
    )

    const nextVersion = toNum(tested.version, currentVersion)

    ledgerTargetVersions.set(target, nextVersion)

    const ok = Boolean(tested.ok)
    const detailMsg = toStr(tested.message)

    return ok
      ? `账套连通性测试通过：${detailMsg || '配置校验成功'}`
      : `账套连通性测试未通过：${detailMsg || '请检查配置与启用状态'}`
  }

  throw new FlowError(`未知操作 (${key}): ${action}`)
}

// 真实接口: P2 12 键、P4 集成 5 键与 P5 IM 渠道 3 键按模块开关接入 /api/v1/{procurement|inventory|documents|notify|integrations|im}/*。
export async function fetchGapBPage(key: GapBKey, id?: string): Promise<GapBPageData> {
  const moduleKey = gapBModuleForKey(key)

  if (moduleKey && isRealModule(moduleKey)) {
    if (moduleKey === 'proc')
      return fetchProcPage(key as 'S09' | 'S10' | 'S11' | 'S12' | 'S13', id)

    if (moduleKey === 'inv')
      return fetchInvPage(key as 'I12' | 'I13' | 'I14' | 'I15', id)

    if (moduleKey === 'dash')
      return fetchDashPage(id)

    if (moduleKey === 'notify')
      return fetchNotifyPage(key as 'SYS25' | 'SYS26')

    if (moduleKey === 'integ')
      return fetchIntegPage(key as 'INT01' | 'INT02' | 'INT03' | 'INT04' | 'INT05', id)

    if (moduleKey === 'channels')
      return fetchChannelsPage(key as 'W08' | 'SYS19' | 'SYS20', id)
  }

  await delay()

  return getGapBPage(key, id)
}

// 真实接口: P2、P4 集成与 P5 IM 写操作路由到后端 /api/v1 并携带乐观锁与幂等头；未到期动作保留 mock 审计。
export async function submitGapBAction(
  key: GapBKey,
  action: string,
  payload: Record<string, string | number | boolean> = {},
): Promise<string> {
  const moduleKey = gapBModuleForKey(key)

  if (moduleKey && isRealModule(moduleKey) && !MOCK_ONLY_ACTIONS.has(action)) {
    if (moduleKey === 'proc')
      return submitProcAction(key, action, payload)

    if (moduleKey === 'inv')
      return submitInvAction(key, action, payload)

    if (moduleKey === 'dash')
      return submitDashAction(action, payload)

    if (moduleKey === 'notify')
      return submitNotifyAction(action, payload)

    if (moduleKey === 'integ')
      return submitIntegAction(key as 'INT01' | 'INT02' | 'INT03' | 'INT04' | 'INT05', action, payload)

    if (moduleKey === 'channels')
      return submitChannelsAction(key as 'W08' | 'SYS19' | 'SYS20', action, payload)
  }

  await delay()

  const permission = actionPermissions[action]

  if (permission)
    assertCan(permission)

  return applyGapBAction(key, action, payload)
}
