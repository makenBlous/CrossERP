import { type RealModuleKey, httpRequest, isRealModule } from '@/api/http'
import { assertCan, delay } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import { applyGapBAction, getGapBPage } from '@/mocks/services/gap-b'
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
  INT01: [],
  INT02: [],
  INT03: [],
  INT04: [],
  INT05: [],
  W08: [],
  SYS19: [],
  SYS20: [],
  D05: [],
  S12: [],
  SYS26: [],
}

const MOCK_ONLY_ACTIONS = new Set([
  'upload-import',
  'preview-import',
  'confirm-import',
  'start-sync',
  'save-settings',
  'save-attachment',
  'approve-im',
  'reject-im',
  'tamper-im',
  'bind-channel',
  'unbind-channel',
  'win-opportunity',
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

function gapBModuleForKey(key: GapBKey): RealModuleKey | null {
  if (key === 'S09' || key === 'S10' || key === 'S11' || key === 'S12' || key === 'S13')
    return 'proc'

  if (key === 'I12' || key === 'I13' || key === 'I14' || key === 'I15')
    return 'inv'

  if (key === 'D05')
    return 'dash'

  if (key === 'SYS25' || key === 'SYS26')
    return 'notify'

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
    const payload = await httpRequest<unknown>('GET', '/api/v1/inventory/batches', {
      query: { page: 1, pageSize: 100 },
    })

    const rows: GapBRow[] = extractItems(payload).map(item => {
      const expiresAt = typeof item.expiresAt === 'string' ? item.expiresAt : null

      return {
        id: toStr(item.id),
        batchNo: toStr(item.batchNo),
        sku: toStr(item.internalSku),
        warehouse: toStr(item.warehouseName ?? item.warehouseId, '-'),
        qty: item.qty !== undefined && item.qty !== null ? toNum(item.qty, 0) : '-',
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
        warehouse: warehouseMap.get(warehouseId) ?? warehouseId,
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

// 真实接口: P2 12 键按模块开关接入 /api/v1/{procurement|inventory|documents|notify}/*，8 个 P4/P5 键保持 mock。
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
  }

  await delay()

  return getGapBPage(key, id)
}

// 真实接口: P2 写操作路由到后端 /api/v1 并携带乐观锁与幂等头；未到期 P4/P5 动作保留 mock 审计。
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
  }

  await delay()

  const permission = actionPermissions[action]

  if (permission)
    assertCan(permission)

  return applyGapBAction(key, action, payload)
}
