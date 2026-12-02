const STORE_FRIENDLY_NAMES: Record<string, string> = {
  'amazon-us': 'Amazon 美国主力店',
  'amazon-de': 'Amazon 德国主力店',
  'shopify-main': 'Shopify 品牌独立站',
  'Amazon.com': 'Amazon 美国二店',
  'Amazon.de': 'Amazon 德国二店',
}

const APPROVAL_TARGET_LABELS: Record<string, string> = {
  PurchaseOrder: '采购订单审批',
  AgentSuggestion: '智能助手操作申请',
  Supplier: '供应商资料审批',
  Voucher: '财务凭证审批',
  Sku: '商品资料审批',
  Warehouse: '仓库资料审批',
  ExpenseClaim: '费用报销审批',
  EmployeeLoan: '备用金借款审批',
  TravelRequest: '差旅申请审批',
  HrPayrollRun: '月度薪资发放审批',
  PeriodReopenRequest: '会计期间反结账审批',
  HrLeaveRequest: '员工请假审批',
  LeaveRequest: '员工请假审批',
  VatReturn: '海外增值税申报审批',
}

const EXCEPTION_KIND_LABELS: Record<string, string> = {
  ADDRESS_INVALID: '收货地址待核实',
  TRACKING_MISSING: '缺少物流单号',
  OUT_OF_STOCK: '库存不足待调拨',
  STOCK_SHORTAGE: '指定仓可售库存不足',
  CARRIER_DELAY: '目的国清关或物流延迟',
  HIGH_REFUND_RISK: '高客单退款风控核实',
  CUSTOMS_HOLD: '清关信息待补充',
  PAYMENT_PENDING: '平台款项待确认',
}

const ALERT_KIND_LABELS: Record<string, string> = {
  low_stock: '库存低于安全线',
  below_safety: '库存低于安全线',
  overstock: '库存超安全上限提醒',
  out_of_stock: '已断货待补货',
  near_expiry: '批次临近效期提醒',
}

const NOTIFICATION_KIND_LABELS: Record<string, string> = {
  inventory_alert: '库存预警',
  order_exception: '订单异常',
  approval: '审批待办',
  shipment: '头程物流',
  replenishment: '补货提醒',
  expiry: '预警与效期',
  system: '系统通知',
  review: '审批与复核',
}

const APPROVAL_TYPE_LABELS: Record<string, string> = {
  'default': '通用审批',
  'skucost': '商品成本变更',
  'payroll.publish': '薪资发放审批',
  'period.reopen': '期间反结账审批',
  'expense.pay': '费用报销付款',
  'purchase.approve': '采购订单审批',
  'voucher.post': '会计凭证过账',
  'agent.action': '智能助手操作',
  'approval': '业务审批',
}

const DEPT_FRIENDLY_LABELS: Record<string, string> = {
  'ops': '跨境运营部',
  'operations': '跨境运营部',
  'finance': '财务核算部',
  'supply_chain': '供应链采购部',
  'hr_admin': '人事行政部',
  'product_rnd': '产品研发部',
  'warehouse': '仓储物流部',
  'hq': '总经办',
  'DEPT-HQ': '总经办',
  'DEPT-OPS': '跨境运营部',
  'DEPT-SCM': '供应链采购部',
  'DEPT-FIN': '财务核算部',
  'DEPT-WH': '仓储物流部',
  'DEPT-ADM': '人事行政部',
}

const TOOL_STEP_LABELS: Record<string, string> = {
  write_todos: '梳理办理步骤',
  task: '分派专项助手协同处理',
  task_note: '记录长任务工作进度',
  history_search: '检索历史对话详情',
  history_read: '查看历史完整记录',
  list_uploaded_files: '查看上传附件清单',
  crosserp_upload_read: '读取您上传的表格内容',
  crosserp_query: '查询系统业务数据',
  crosserp_ui: '自动跳转到对应业务页面',
  crosserp_execute: '办理对应业务操作',
  crosserp_lineage: '核查单据与文件来源',
  crosserp_describe: '了解业务操作说明',
  crosserp_dry_run: '核对权限与操作风险',
  ask_clarification: '向您确认操作细节',
}

const UUID_REGEX = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi

const QUERY_TARGET_LABELS: Record<string, string> = {
  overview: '经营总览',
  stores: '店铺列表',
  issues: '对账待处理问题',
  order_exceptions: '异常订单',
  recon: '对账记录',
  profit: '商品销售与利润',
  orders: '销售订单',
  settlements: '平台结算单',
  vouchers: '财务凭证',
  approvals: '待审批事项',
  catalog: '商品、品牌与分类目录',
  inventory: '仓库、库存与预警',
  procurement: '供应商与采购单',
  crm: '客户与联系人档案',
  kb: '企业知识库',
  rules: '业务规则说明',
}

const ACTION_LABELS: Record<string, string> = {
  'Sku.create': '新建商品档案',
  'Sku.update': '修改商品资料',
  'Sku.delete': '删除或下架商品',
  'Brand.create': '新建品牌',
  'Brand.update': '修改品牌名称',
  'Brand.delete': '停用品牌',
  'Category.create': '新建商品分类',
  'Category.update': '修改商品分类',
  'Category.delete': '停用商品分类',
  'Warehouse.create': '新建仓库',
  'Warehouse.update': '更新仓库信息',
  'InventoryAlert.ack': '确认库存预警',
  'Supplier.create': '提交新增供应商申请',
  'Supplier.update': '修改供应商信息',
  'PurchaseOrder.create': '开立采购单草稿',
  'PurchaseOrder.submit': '提交采购单审批',
  'PurchaseOrder.cancel': '提交取消采购单申请',
  'OrderException.resolve': '关闭异常订单',
  'CrmCustomer.create': '新建客户档案',
  'CrmCustomer.update': '修改客户档案',
  'CrmCustomer.delete': '停用客户档案',
}

export function formatStoreDisplayName(rawName: string): string {
  const trimmed = rawName.trim()

  return STORE_FRIENDLY_NAMES[trimmed] ?? trimmed
}

export function formatPlatformLabel(platform: string, marketplace: string): string {
  const plat = platform.toLowerCase() === 'amazon' ? '亚马逊' : (platform.toLowerCase() === 'shopify' ? '独立站' : platform)
  const site = marketplace === 'US' ? '美国站' : (marketplace === 'DE' ? '德国站' : (marketplace === 'GLOBAL' ? '全球站' : marketplace))

  return `${plat} · ${site}`
}

export function formatExceptionKindLabel(kind: string): string {
  return EXCEPTION_KIND_LABELS[kind] ?? '待排查异常订单'
}

export function formatAlertKindLabel(kind: string): string {
  return ALERT_KIND_LABELS[kind] ?? '库存异常提醒'
}

export function formatAlertDetail(kind: string, cur: number, thresh: number): string {
  if (kind === 'overstock')
    return thresh > 0 ? `当前库存 ${cur} 件，超出安全上限 ${thresh} 件，建议控制补货` : '仓库库存积压提醒'

  if (kind === 'near_expiry')
    return cur > 0 ? `批次临近效期（当前库存 ${cur} 件），请优先周转` : '批次临近效期提醒'

  return thresh > 0 ? `当前可用 ${cur} 件，低于安全阈值 ${thresh} 件` : '安全库存或断货预警待确认'
}

export function formatNotificationKind(kind: string): string {
  const cleaned = kind.trim()

  return NOTIFICATION_KIND_LABELS[cleaned] ?? (cleaned ? '业务提醒' : '系统通知')
}

export function formatApprovalType(type: string): string {
  const cleaned = type.trim()

  return APPROVAL_TYPE_LABELS[cleaned] ?? (cleaned || '业务审批')
}

export function formatDeptLabel(code: string): string {
  const cleaned = code.trim()
  if (!cleaned)
    return '未分配部门'

  return DEPT_FRIENDLY_LABELS[cleaned] ?? DEPT_FRIENDLY_LABELS[cleaned.toLowerCase()] ?? cleaned
}

export function formatShortTime(raw: string): string {
  const cleaned = raw.trim()
  if (!cleaned)
    return '—'

  if (/^\d{4}-\d{2}-\d{2}$/.test(cleaned))
    return cleaned

  const dt = new Date(cleaned)
  if (Number.isNaN(dt.getTime()))
    return cleaned.slice(0, 16).replace('T', ' ')

  const pad = (n: number) => String(n).padStart(2, '0')

  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`
}

const ENTITY_UUID_TITLE_REGEX = /^[A-Z_]\w*\s*\([0-9a-f-]{6,}\)$/i

export function formatApprovalTitle(targetType: string, rawTitle?: string): string {
  const cleaned = (rawTitle ?? '').trim()
  if (cleaned && cleaned !== targetType && !UUID_REGEX.test(cleaned) && !ENTITY_UUID_TITLE_REGEX.test(cleaned))
    return cleaned

  return APPROVAL_TARGET_LABELS[targetType] ?? '业务单据审批'
}

export function formatApprovalSummary(summary: string, targetType?: string): string {
  const trimmed = summary.replace(UUID_REGEX, '').trim()
  if (!trimmed || (targetType && trimmed === targetType))
    return `${APPROVAL_TARGET_LABELS[targetType ?? ''] ?? '相关业务'}等待确认后生效`

  if (targetType && trimmed.startsWith(`${targetType}`)) {
    const rest = trimmed.slice(targetType.length).trim()

    return rest || `${APPROVAL_TARGET_LABELS[targetType] ?? '相关业务'}等待确认后生效`
  }

  return trimmed
}

export function formatToolStepTitle(toolName: string): string {
  return TOOL_STEP_LABELS[toolName] ?? '协同处理业务'
}

export function formatToolStepSummary(toolName: string, rawSummary?: string, rawInput?: unknown): string {
  const cleanedSummary = (rawSummary ?? '').trim()
  if (cleanedSummary && !cleanedSummary.startsWith('{') && !cleanedSummary.startsWith('['))
    return cleanedSummary

  const inputObj = typeof rawInput === 'object' && rawInput !== null ? (rawInput as Record<string, unknown>) : null
  if (!inputObj)
    return ''

  if (toolName === 'crosserp_query') {
    const target = String(inputObj.target ?? '')
    const targetLabel = QUERY_TARGET_LABELS[target] ?? '业务数据'
    const kw = String(inputObj.q ?? inputObj.sku ?? inputObj.orderNo ?? '').trim()

    return kw ? `正在查询「${kw}」的${targetLabel}` : `正在查看${targetLabel}`
  }

  if (toolName === 'crosserp_execute') {
    const act = String(inputObj.action ?? '')
    const actLabel = ACTION_LABELS[act] ?? '办理业务操作'
    const itemName = String(inputObj.title ?? inputObj.newTitle ?? inputObj.name ?? inputObj.newName ?? inputObj.internalSku ?? inputObj.orderNo ?? inputObj.q ?? '').trim()

    return itemName ? `${actLabel}：${itemName}` : actLabel
  }

  if (toolName === 'crosserp_upload_read') {
    const fn = String(inputObj.filename ?? '').trim()

    return fn ? `读取附件「${fn}」内容` : '读取附件内容'
  }

  if (toolName === 'write_todos')
    return '已梳理分步办理清单'

  if (toolName === 'task') {
    const desc = String(inputObj.description ?? inputObj.subagent_type ?? '').trim()

    return desc ? desc.slice(0, 40) : '分派后台专员协同核对'
  }

  return ''
}
