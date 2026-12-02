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
}

const EXCEPTION_KIND_LABELS: Record<string, string> = {
  ADDRESS_INVALID: '收货地址待核实',
  TRACKING_MISSING: '缺少物流单号',
  OUT_OF_STOCK: '库存不足待调拨',
  CUSTOMS_HOLD: '清关信息待补充',
  PAYMENT_PENDING: '平台款项待确认',
}

const ALERT_KIND_LABELS: Record<string, string> = {
  low_stock: '库存低于安全线',
  out_of_stock: '已断货待补货',
  near_expiry: '临近效期提醒',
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

export function formatApprovalTitle(targetType: string, rawTitle?: string): string {
  const cleaned = (rawTitle ?? '').trim()
  if (cleaned && cleaned !== targetType && !UUID_REGEX.test(cleaned))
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
