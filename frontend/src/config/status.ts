export type StatusDomain =
  | 'sales_order'
  | 'purchase_order'
  | 'receipt'
  | 'shipment'
  | 'stock_doc'
  | 'approval'
  | 'issue'
  | 'voucher'
  | 'stock_alert'
  | 'supplier'
  | 'crm'
  | 'generic'
  | 'return'
  | 'mapping'
  | 'purchase_return'
  | 'statement'
  | 'freight'
  | 'import_batch'
  | 'settlement'
  | 'recon_run'
  | 'fee_map'
  | 'column_map'
  | 'export_artifact'
  | 'clearing'
  | 'ad_campaign'
  | 'ad_import'
  | 'allocation'
  | 'workflow'
  | 'ar_item'
  | 'ap_item'

export interface StatusDef {
  value: string
  zh: string
  en: string
  color: string
}

const row = (value: string, zh: string, en: string, color: string): StatusDef => ({ value, zh, en, color })

export const statusDictionary: Record<StatusDomain, StatusDef[]> = {
  sales_order: [
    row('paid', '待发货', 'Paid', 'info'),
    row('pending', '待支付/待确认', 'Pending', 'warning'),
    row('shipped', '已发货', 'Shipped', 'success'),
    row('partially_refunded', '部分退款', 'Partially refunded', 'warning'),
    row('partial_refund', '部分退款', 'Partial refund', 'warning'),
    row('refunded', '已退款', 'Refunded', 'error'),
    row('cancelled', '已取消', 'Cancelled', 'secondary'),
  ],
  purchase_order: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('submitted', '待审批', 'Submitted', 'warning'),
    row('pending_approval', '待审批', 'Pending approval', 'warning'),
    row('approved', '已批准', 'Approved', 'info'),
    row('partially_received', '部分收货', 'Partially received', 'primary'),
    row('partial', '部分收货', 'Partial', 'primary'),
    row('received', '已收货', 'Received', 'success'),
    row('closed', '已完结', 'Closed', 'success'),
    row('rejected', '已驳回', 'Rejected', 'error'),
    row('cancelled', '已作废', 'Cancelled', 'secondary'),
  ],
  receipt: [
    row('confirmed', '已入库确认', 'Confirmed', 'success'),
    row('posted', '已入账', 'Posted', 'success'),
    row('draft', '草稿', 'Draft', 'secondary'),
  ],
  shipment: [
    row('planned', '计划中', 'Planned', 'secondary'),
    row('in_transit', '在途', 'In transit', 'info'),
    row('arrived', '已到港签收', 'Arrived', 'success'),
    row('closed', '已闭环归档', 'Closed', 'success'),
  ],
  stock_doc: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('confirmed', '已确认', 'Confirmed', 'info'),
    row('counting', '盘点中', 'Counting', 'warning'),
    row('approved', '已批准', 'Approved', 'info'),
    row('posted', '已过账', 'Posted', 'success'),
  ],
  approval: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('submitted', '待审批', 'Submitted', 'warning'),
    row('pending', '待审批', 'Pending', 'warning'),
    row('manager_approved', '主管已批', 'Manager approved', 'info'),
    row('finance_approved', '财务已批', 'Finance approved', 'primary'),
    row('awaiting_initiator', '待发起人确认', 'Awaiting initiator', 'warning'),
    row('approved', '已通过', 'Approved', 'success'),
    row('posted', '已入账', 'Posted', 'success'),
    row('repaid', '已还清', 'Repaid', 'success'),
    row('initiator_confirmed', '已确认生效', 'Confirmed', 'success'),
    row('auto_effective', '自动生效', 'Auto effective', 'success'),
    row('rejected', '已驳回', 'Rejected', 'error'),
    row('tampered', '内容变更已拦截', 'Tampered', 'warning'),
    row('web_required', '需网页确认', 'Web required', 'warning'),
  ],
  issue: [
    row('open', '待处理', 'Open', 'warning'),
    row('resolved', '已解决', 'Resolved', 'success'),
    row('escalated', '已升级', 'Escalated', 'error'),
    row('explained', '已说明', 'Explained', 'info'),
    row('ignored', '已忽略', 'Ignored', 'secondary'),
  ],
  voucher: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('pending', '待审批', 'Pending', 'warning'),
    row('pending_approval', '待审批', 'Pending approval', 'warning'),
    row('approved', '已批准', 'Approved', 'info'),
    row('posted', '已过账', 'Posted', 'success'),
    row('reversed', '已红冲', 'Reversed', 'warning'),
    row('rejected', '已驳回', 'Rejected', 'error'),
  ],
  stock_alert: [
    row('ok', '正常', 'OK', 'success'),
    row('normal', '正常', 'Normal', 'success'),
    row('expiring', '临近效期', 'Expiring', 'warning'),
    row('low', '偏低', 'Low', 'warning'),
    row('low_stock', '低于安全库存', 'Low stock', 'warning'),
    row('below_safety', '低于安全库存', 'Below safety', 'warning'),
    row('overstock', '高于安全上限', 'Overstock', 'info'),
    row('out_of_stock', '已断货', 'Out of stock', 'error'),
    row('near_expiry', '临近效期', 'Near expiry', 'warning'),
    row('stockout', '断货', 'Stockout', 'error'),
    row('open', '待处置', 'Open', 'warning'),
    row('acked', '已确认', 'Acked', 'info'),
    row('resolved', '已处置', 'Resolved', 'success'),
    row('acknowledged', '已确认', 'Acknowledged', 'info'),
  ],
  supplier: [
    row('active', '合作中', 'Active', 'success'),
    row('paused', '暂停合作', 'Paused', 'warning'),
    row('blocked', '已暂停合作', 'Blocked', 'error'),
    row('disabled', '已停用', 'Disabled', 'secondary'),
  ],
  crm: [
    row('active', '合作中', 'Active', 'success'),
    row('inactive', '已停用', 'Inactive', 'secondary'),
    row('new', '新线索', 'New', 'info'),
    row('qualified', '已确认需求', 'Qualified', 'primary'),
    row('proposal', '已报价', 'Proposal', 'info'),
    row('negotiating', '谈判中', 'Negotiating', 'warning'),
    row('won', '已赢单', 'Won', 'success'),
    row('lost', '已输单', 'Lost', 'secondary'),
    row('in_progress', '处理中', 'In progress', 'info'),
    row('open', '待处理', 'Open', 'warning'),
    row('resolved', '已解决', 'Resolved', 'success'),
    row('closed', '已关闭', 'Closed', 'secondary'),
    row('follow_up', '跟进中', 'Follow up', 'warning'),
    row('converted', '已成交转化', 'Converted', 'primary'),
  ],
  generic: [
    row('active', '启用', 'Active', 'success'),
    row('open', '进行中', 'Open', 'info'),
    row('paused', '暂停', 'Paused', 'warning'),
    row('inactive', '停用', 'Inactive', 'secondary'),
    row('disabled', '停用', 'Disabled', 'secondary'),
    row('resolved', '已解决', 'Resolved', 'success'),
    row('closed', '已关闭', 'Closed', 'secondary'),
    row('draft', '草稿', 'Draft', 'secondary'),
    row('published', '已发布', 'Published', 'success'),
    row('approved', '已批准', 'Approved', 'success'),
    row('pending', '待处理', 'Pending', 'warning'),
    row('in_use', '使用中', 'In use', 'info'),
    row('available', '可领用', 'Available', 'success'),
    row('present', '正常出勤', 'Present', 'success'),
    row('late', '迟到', 'Late', 'warning'),
    row('normal', '正常', 'Normal', 'success'),
    row('done', '已完成', 'Done', 'success'),
    row('difference', '存在差异', 'Difference', 'warning'),
    row('closing', '结账核对中', 'Closing', 'warning'),
    row('allow', '允许', 'Allow', 'success'),
    row('deny', '拒绝', 'Deny', 'error'),
    row('sandbox_simulated', '沙盒模拟完成', 'Sandbox simulated', 'info'),
    row('quoted', '已报价', 'Quoted', 'info'),
    row('awarded', '已定标', 'Awarded', 'success'),
    row('sent', '已发出', 'Sent', 'primary'),
    row('expired', '已过期', 'Expired', 'secondary'),
    row('disputed', '有争议', 'Disputed', 'error'),
    row('drafted', '已起草', 'Drafted', 'info'),
    row('frozen', '已冻结', 'Frozen', 'secondary'),
    row('partially_confirmed', '部分确认', 'Partially confirmed', 'info'),
    row('superseded', '已被新版本替代', 'Superseded', 'secondary'),
    row('calculated', '已试算', 'Calculated', 'info'),
    row('converted', '已转采购单', 'Converted', 'success'),
    row('confirmed', '已确认', 'Confirmed', 'success'),
    row('proposed', 'AI 建议', 'Proposed', 'info'),
    row('tampered', '内容已变更拦截', 'Tampered', 'warning'),
  ],
  return: [
    row('received', '已收货待检', 'Received', 'info'),
    row('disposed', '已处置完结', 'Disposed', 'success'),
    row('posted', '待处理', 'Posted', 'info'),
    row('restocked', '已重新入库', 'Restocked', 'success'),
    row('restock', '退回入库', 'Restock', 'success'),
    row('scrap', '报废处理', 'Scrap', 'warning'),
    row('scrapped', '已报废处理', 'Scrapped', 'warning'),
    row('vendor', '退回供应商', 'Vendor', 'info'),
  ],
  mapping: [
    row('confirmed', '已确认', 'Confirmed', 'success'),
    row('suggested', '待确认', 'Suggested', 'warning'),
  ],
  purchase_return: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('confirmed', '已确认', 'Confirmed', 'success'),
    row('completed', '已完成', 'Completed', 'success'),
  ],
  statement: [
    row('draft', '草稿', 'Draft', 'secondary'),
    row('confirmed', '已对账', 'Confirmed', 'info'),
    row('submitted', '已提交', 'Submitted', 'info'),
    row('disputed', '对账争议', 'Disputed', 'error'),
    row('settled', '已结清', 'Settled', 'success'),
  ],
  freight: [
    row('open', '待核对', 'Open', 'warning'),
    row('matched', '金额一致', 'Matched', 'success'),
    row('disputed', '有差异争议', 'Disputed', 'error'),
    row('variance', '有差异', 'Variance', 'warning'),
    row('submitted', '已送审', 'Submitted', 'info'),
  ],
  import_batch: [row('done', '完成', 'Done', 'success'), row('success', '成功', 'Success', 'success'), row('failed', '失败', 'Failed', 'error'), row('processing', '解析中', 'Processing', 'info')],
  settlement: [row('imported', '已导入', 'Imported', 'info'), row('matched', '已匹配', 'Matched', 'success'), row('unbalanced', '不平衡', 'Unbalanced', 'error')],
  recon_run: [row('done', '已完成', 'Done', 'success'), row('running', '进行中', 'Running', 'info')],
  fee_map: [row('confirmed', '已确认', 'Confirmed', 'success'), row('unmapped', '未识别', 'Unmapped', 'warning')],
  column_map: [row('confirmed', '已确认', 'Confirmed', 'success'), row('draft', '草稿', 'Draft', 'secondary')],
  export_artifact: [row('available', '可下载', 'Available', 'success')],
  clearing: [row('pending', '待核销', 'Pending', 'warning'), row('pending_review', '待复核', 'Pending review', 'warning'), row('candidate', '候选', 'Candidate', 'info'), row('cleared', '已核销', 'Cleared', 'success'), row('posted', '已过账', 'Posted', 'success'), row('draft', '草稿', 'Draft', 'secondary')],
  ad_campaign: [row('active', '投放中', 'Active', 'success'), row('paused', '已暂停', 'Paused', 'warning'), row('archived', '已归档', 'Archived', 'secondary')],
  ad_import: [row('success', '成功', 'Success', 'success'), row('failed', '失败', 'Failed', 'error')],
  allocation: [row('draft', '草稿', 'Draft', 'secondary'), row('active', '已启用', 'Active', 'success')],
  workflow: [row('active', '启用', 'Active', 'success'), row('draft', '草稿', 'Draft', 'secondary')],
  ar_item: [row('open', '未结清', 'Open', 'warning'), row('partial', '部分核销', 'Partial', 'info'), row('partially_cleared', '部分核销', 'Partially cleared', 'info'), row('cleared', '已核销', 'Cleared', 'success')],
  ap_item: [row('open', '未结清', 'Open', 'warning'), row('paid', '已支付', 'Paid', 'success'), row('confirmed', '待付款', 'Confirmed', 'info')],
}

const fallback: StatusDef = { value: '', zh: '', en: '', color: 'secondary' }

export function findStatus(domain: StatusDomain, value: string): StatusDef {
  return statusDictionary[domain].find(item => item.value === value) ?? { ...fallback, value, zh: value, en: value }
}

export function statusLabel(domain: StatusDomain, value: string, locale: 'zh-CN' | 'en'): string {
  const found = findStatus(domain, value)

  return locale === 'en' ? found.en : found.zh
}
