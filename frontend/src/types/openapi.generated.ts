// 此文件由 scripts/export_openapi_ts.py 自动生成，请勿手工修改。

export interface Error {
  code: ErrorCode
  message: string
  details?: Record<string, unknown>
  requestId?: string
}

export type ErrorCode =
  | 'AUTH_REQUIRED'
  | 'SESSION_EXPIRED'
  | 'CSRF_INVALID'
  | 'PERMISSION_DENIED'
  | 'DATA_SCOPE_DENIED'
  | 'FIELD_FORBIDDEN'
  | 'NOT_FOUND'
  | 'VALIDATION_FAILED'
  | 'CONFLICT_VERSION'
  | 'IDEMPOTENCY_REPLAY_MISMATCH'
  | 'ILLEGAL_TRANSITION'
  | 'SOD_VIOLATION'
  | 'SELF_APPROVAL_FORBIDDEN'
  | 'PAYLOAD_HASH_MISMATCH'
  | 'AMOUNT_LIMIT_EXCEEDED'
  | 'PERIOD_CLOSED'
  | 'LEDGER_UNBALANCED'
  | 'PLACEHOLDER_ACCOUNT_CODE'
  | 'UNVERIFIED_RULE_VERSION'
  | 'AI_MODE_OFF'
  | 'AI_AUTONOMY_CAPPED'
  | 'AI_INITIATOR_MISMATCH'
  | 'RATE_LIMITED'
  | 'MODULE_DISABLED'
  | 'UPSTREAM_UNAVAILABLE'
  | 'DELEGATION_INVALID'
  | 'DELEGATION_SCOPE_EXCEEDED'
  | 'PERMISSIONS_CHANGED'
  | 'SCENARIO_READ_ONLY'
  | 'INTERNAL'

export interface Money {
  amountMinor: number
  currency: CurrencyCode
}

export type CurrencyCode =
  | 'CNY'
  | 'USD'
  | 'EUR'
  | 'GBP'
  | 'JPY'

export interface PageMeta {
  page: number
  pageSize: number
  total: number
}

export interface Page {
  items: Record<string, unknown>[]
  page: number
  pageSize: number
  total: number
}

type OpenApiSchemaRecord = Record<string, unknown>

export type { OpenApiSchemaRecord as Record }

export type P2DecimalString = string

export interface ReportCreateInput {
  name: string
  sourceEntity: 'SalesOrder' | 'InventoryPosition' | 'StockMovement' | 'PurchaseOrder' | 'Shipment' | 'Supplier' | 'PurchaseReceipt'
  columns: ({
    field: string
    aggregate?: 'none' | 'sum' | 'count'
  })[]
  filters?: ({
    field: string
    op: 'eq' | 'in' | 'gte' | 'lte'
    value: string
  })[]
  groupBy?: string
}

export interface SalesOrderShipInput {
  expectedVersion: number
  occurredAt: string
}

export interface SalesOrderBatchShipInput {
  orders: ({
    id: string
    expectedVersion: number
  })[]
  occurredAt: string
}

export interface SalesReturnCreateInput {
  expectedVersion: number
  lines: ({
    internalSku: string
    qty: number
  })[]
}

export interface SalesReturnDisposeInput {
  expectedVersion: number
  disposition: 'restock' | 'scrap' | 'vendor'
  occurredAt: string
  warehouseId?: string
}

export interface WarehouseCreateInput {
  name: string
  kind: 'domestic' | 'overseas' | 'FBA'
  country: string
  owner?: string
}

export interface WarehouseUpdateInput {
  expectedVersion: number
  name?: string
  kind?: 'domestic' | 'overseas' | 'FBA'
  country?: string
  owner?: string
}

export interface WarehouseStatusInput {
  ids: string[]
  status: 'active' | 'inactive'
  versions: ({
    id: string
    expectedVersion: number
  })[]
}

export interface InventoryDocCreateInput {
  kind: 'in' | 'out' | 'transfer'
  warehouseId?: string
  sourceWarehouseId?: string
  destinationWarehouseId?: string
  lines: ({
    internalSku: string
    qty: number
    batchId?: string
    amount: Money
  } | {
    internalSku: string
    qty: number
    batchId: string
  })[]
}

export interface InventoryDocReverseInput {
  expectedVersion: number
  reason: string
}

export interface ReplenishmentPlanCreateInput {
  horizonDays: number
  warehouseIds: string[]
}

export interface ReplenishmentPlanSetLineInput {
  expectedVersion: number
  frozen: boolean
}

export interface ReplenishmentPlanConvertInput {
  expectedVersion: number
  supplierId: string
}

export interface DemandFactorCreateInput {
  scope: string
  multiplier: P2DecimalString
  validFrom: string
  validTo: string
}

export interface SupplierCreateInput {
  name: string
  currency: CurrencyCode
  taxId?: string
  bankAccount?: string
  aliases?: string[]
}

export interface SupplierUpdateInput {
  expectedVersion: number
  name?: string
  currency?: CurrencyCode
  taxId?: string
  bankAccount?: string
  aliases?: string[]
}

export interface SupplierStatusInput {
  ids: string[]
  status: 'active' | 'blocked'
  versions: ({
    id: string
    expectedVersion: number
  })[]
}

export interface RfqCreateInput {
  supplierIds: string[]
  lines: ({
    internalSku: string
    qty: number
  })[]
  dueAt: string
}

export interface RfqQuoteInput {
  expectedVersion: number
  supplierId: string
  lines: ({
    internalSku: string
    unitPrice: P2DecimalString
    currency: CurrencyCode
  })[]
}

export interface RfqAwardInput {
  expectedVersion: number
  supplierId: string
}

export interface RfqSendInput {
  expectedVersion: number
}

export interface PurchaseContractCreateInput {
  supplierId: string
  title: string
  validFrom: string
  validTo: string
  fileId?: string
}

export interface PurchaseOrderCreateInput {
  supplierId: string
  currency: CurrencyCode
  rate?: P2DecimalString
  warehouseId?: string
  lines: ({
    internalSku: string
    qty: number
    unitPrice: P2DecimalString
    expectedAt: string
  })[]
}

export interface PurchaseReceiptCreateInput {
  poId: string
  warehouseId: string
  purchaseOrderExpectedVersion: number
  occurredAt: string
  lines: ({
    internalSku: string
    qty: number
  })[]
}

export interface PurchaseReturnCreateInput {
  poId: string
  warehouseId: string
  purchaseOrderExpectedVersion: number
  lines: ({
    internalSku: string
    qty: number
  })[]
}

export interface SupplierStatementCreateInput {
  supplierId: string
  period: string
}

export interface SupplierStatementDisputeInput {
  expectedVersion: number
  reason: string
}

export interface ShipmentCreateInput {
  carrierId: string
  originWarehouseId: string
  destinationWarehouseId: string
  eta?: string
  lines: ({
    internalSku: string
    qty: number
    batchId?: string
  })[]
}

export interface ShipmentChargesInput {
  expectedVersion: number
  charges: ({
    chargeType: 'freight' | 'duty' | 'customs' | 'port' | 'storage' | 'accessory'
    amount: Money
    rate?: P2DecimalString
  })[]
}

export interface ShipmentDepartInput {
  expectedVersion: number
  occurredAt: string
}

export interface ShipmentArriveInput {
  expectedVersion: number
  occurredAt: string
}

export interface CarrierCreateInput {
  name: string
}

export interface CarrierUpdateInput {
  expectedVersion: number
  name: string
}

export interface CarrierStatusInput {
  ids: string[]
  status: 'active' | 'inactive'
  versions: ({
    id: string
    expectedVersion: number
  })[]
}

export interface RateCardCreateInput {
  carrierId: string
  chargeBasis: 'chargeable_weight' | 'actual_weight' | 'volume' | 'qty'
  currency: CurrencyCode
  zone: string
  bands: ({
    minInclusive: number
    maxExclusive?: number
    unitPrice: P2DecimalString
  })[]
}

export interface RateCardUpdateInput {
  expectedVersion: number
  chargeBasis?: 'chargeable_weight' | 'actual_weight' | 'volume' | 'qty'
  currency?: CurrencyCode
  zone?: string
  bands?: ({
    minInclusive: number
    maxExclusive?: number
    unitPrice: P2DecimalString
  })[]
}

export interface SubscriptionUpdateInput {
  listVersion: number
  items: ({
    eventType: string
    channel: 'in_app'
  })[]
}

export interface NotifyRuleUpdateInput {
  expectedVersion: number
  enabled: boolean
  eventType: string
  minSeverity?: 'info' | 'warning'
}

export interface NotifyChannelCreateInput {
  plugin: 'feishu' | 'wecom' | 'dingtalk' | 'email' | 'webhook'
  name: string
  endpointUrl?: string
  address?: string
  appId?: string
  secret?: string
}

export interface NotifyChannelUpdateInput {
  expectedVersion: number
  name?: string
  enabled?: boolean
  secret?: string
}

export interface StockCountCreateInput {
  warehouseId: string
}

export interface StockCountSetLinesInput {
  expectedVersion: number
  lines: ({
    internalSku: string
    batchId?: string
    countQty: number
  })[]
}

export interface DashboardHome {
  todoCount: number
  alertCount: number
  shipmentInTransitCount: number
  inventoryValue?: Money
}

export interface DashboardSummary {
  period: string
  orderCount: number
  shippedQty: number
  purchaseOpenQty: number
  onHandQty: number
  inventoryValue?: Money
}

export interface DashboardPeriods {
  items: ({
    period: string
    status: 'open' | 'closed'
  })[]
}

export interface DashboardTodoPage {
  items: ({
    kind: 'approval' | 'order_exception' | 'inventory_alert'
    id: string
    dueAt?: string
  })[]
  page: number
  pageSize: number
  total: number
}

export interface DashboardCalendarPage {
  items: ({
    kind: 'period_close' | 'contract_end' | 'shipment_eta'
    at: string
    refId: string
  })[]
  page: number
  pageSize: number
  total: number
}

export interface ReportDetail {
  id: string
  version: number
  name: string
  sourceEntity: string
  columns: string[]
  updatedAt?: string
}

export interface InventoryDocDetail {
  id: string
  version: number
  kind: 'in' | 'out' | 'transfer'
  status: 'draft' | 'in_transit' | 'posted' | 'reversed'
  warehouseId?: string
  sourceWarehouseId?: string
  destinationWarehouseId?: string
  lines: ({
    internalSku: string
    qty: number
    batchId?: string
    amount?: Money
  })[]
  updatedAt?: string
}

export interface SupplierDetail {
  id: string
  version: number
  name: string
  currency: CurrencyCode
  status: 'draft' | 'active' | 'blocked'
  taxId?: string
  bankAccount?: string
  aliases?: string[]
  updatedAt?: string
}

export interface RfqDetail {
  id: string
  version: number
  status: 'draft' | 'sent' | 'quoted' | 'awarded'
  delivery: 'not_sent' | 'not_applicable'
  dueAt?: string
  supplierIds?: string[]
  updatedAt?: string
}

export interface PurchaseContractDetail {
  id: string
  version: number
  supplierId: string
  title: string
  status: 'draft' | 'active' | 'expired'
  validFrom: string
  validTo: string
  fileId?: string
  updatedAt?: string
}

export interface PurchaseOrderDetail {
  id: string
  version: number
  supplierId: string
  currency: CurrencyCode
  rate?: P2DecimalString
  status: 'draft' | 'pending' | 'approved' | 'rejected' | 'partially_received' | 'received' | 'closed' | 'cancelled'
  total?: Money
  baseTotal?: Money
  lines: ({
    internalSku: string
    qty: number
    unitPrice: P2DecimalString
    expectedAt?: string
    lineAmount: Money
    baseLineAmount?: Money
  })[]
  updatedAt?: string
}

export interface ShipmentDetail {
  id: string
  version: number
  status: 'planned' | 'in_transit' | 'arrived' | 'closed'
  carrierId?: string
  originWarehouseId: string
  destinationWarehouseId: string
  eta?: string
  lines: ({
    internalSku: string
    qty: number
    batchId?: string
  })[]
  charges?: ({
    chargeType: string
    amount: Money
  })[]
  updatedAt?: string
}

export interface NotificationMessage {
  messageId: string
  kind: 'inventory_alert' | 'order_exception' | 'approval' | 'shipment' | 'rfq_recorded' | 'channel_test' | 'replenishment'
  status: 'unread' | 'read'
  createdAt: string
  refEntity?: string
  refId?: string
}

export interface NotificationPage {
  items: NotificationMessage[]
  page: number
  pageSize: number
  total: number
}

export interface OnHandRow {
  warehouseId: string
  internalSku: string
  onHand: number
  reserved: number
  available: number
}

export interface OnHandPage {
  items: OnHandRow[]
  page: number
  pageSize: number
  total: number
}

export interface BalanceRow {
  warehouseId: string
  warehouseKind?: 'domestic' | 'overseas' | 'FBA' | 'transit'
  internalSku: string
  batchId: string
  balanceQty: number
  balanceValue?: Money
  movingAverageUnitCost?: P2DecimalString
}

export interface BalancePage {
  items: BalanceRow[]
  page: number
  pageSize: number
  total: number
}

export interface StockMovementPage {
  items: StockLedgerEntry[]
  page: number
  pageSize: number
  total: number
}

export interface StockCountLine {
  internalSku: string
  batchId?: string
  bookQty: number
  countQty?: number
}

export interface StockCountDetail {
  id: string
  version: number
  warehouseId: string
  status: 'draft' | 'counting' | 'submitted' | 'approved' | 'posted'
  lines: StockCountLine[]
  updatedAt?: string
}

export interface StockCountPage {
  items: StockCountDetail[]
  page: number
  pageSize: number
  total: number
}

export interface ActionInput {
  comment?: string
  reason?: string
  expectedVersion?: number
}

export interface ReconIssueResolveInput {
  resolution: 'explained' | 'ignored'
  reason: string
  expectedVersion: number
}

export interface ReconIssueDraftVoucherInput {
  expectedVersion: number
  reason?: string
}

export interface ActionResult {
  id: string
  status: string
  version?: number
  approvalId?: string | null
  auditLogId?: string
  jobId?: string | null
}

export interface FileRef {
  fileId: string
  name?: string
  size?: number
  sha256: string
  contentType?: string
}

export interface Job {
  id: string
  kind: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  progress?: number
  error?: string | null
  resultRef?: string | null
  createdBy?: string
  createdAt?: string
}

export interface LoginInput {
  username: string
  password: string
}

export interface Me {
  userId: string
  displayName?: string
  roles: string[]
  permissions: string[]
  dataScopes?: DataScope[]
  fieldPolicies?: OpenApiSchemaRecord[]
  aiMode: 'normal' | 'degraded' | 'off'
  locale?: string
  timezone?: string
  baseCurrency?: CurrencyCode
  csrfToken?: string
}

export interface DataScope {
  type: 'all' | 'store' | 'department' | 'self' | 'owner' | 'warehouse' | 'amount'
  values?: string[]
  amountLimit?: Money
  source?: string
}

export interface PermissionPoint {
  key: string
  labelZh?: string
  module?: string
  kind: 'menu' | 'action' | 'field'
  sensitive?: boolean
  dataScopeRuleTypes?: string[]
}

export interface Role {
  id: string
  nameZh: string
  parentIds?: string[]
  legacyRole?: string | null
  template?: boolean
  active?: boolean
  permissions?: ({
    permissionKey?: string
    effect?: 'allow' | 'deny'
  })[]
}

export interface EffectivePermission {
  permissionKey: string
  allowed: boolean
  sources?: ({
    kind?: 'role' | 'inherit' | 'override' | 'temp_grant' | 'deny'
    ref?: string
  })[]
}

export interface Sku {
  id?: string
  internalSku: string
  title: string
  titleEn?: string
  brandId?: string
  categoryId?: string
  active?: boolean
  version?: number
}

export interface SalesOrderLine {
  id?: string
  internalSku: string
  title?: string
  qty: number
  unitPrice?: Money
}

export interface SalesOrder {
  id: string
  storeId: string
  orderNo: string
  orderedAt?: string
  status: string
  fulfillment?: 'FBA' | 'FBM' | 'Merchant'
  warehouseId?: string
  trackingNo?: string
  shippedAt?: string | null
  refund?: Money
  customerId?: string | null
  opportunityId?: string | null
  shipmentId?: string | null
  lines?: SalesOrderLine[]
}

export interface VoucherLine {
  accountKey: string
  accountCode?: string
  debit: Money
  credit: Money
  memo?: string
}

export interface Voucher {
  id: string
  no?: string
  period: string
  status: 'draft' | 'pending' | 'approved' | 'posted' | 'rejected'
  docstatus?: 0 | 1 | 2
  origin?: 'human' | 'agent' | 'system'
  sourceType?: string
  sourceId?: string
  payloadHash?: string
  lines: VoucherLine[]
  reversesVoucherId?: string | null
  reversedByVoucherId?: string | null
  createdBy?: string
  onBehalfOf?: string | null
}

export interface Approval {
  id: string
  type: string
  targetType: string
  targetId: string
  title?: string
  status: 'draft' | 'pending' | 'approved' | 'rejected' | 'exported' | 'withdrawn'
  amount?: Money
  submitter?: string
  onBehalfOf?: string | null
  origin?: 'human' | 'agent'
  payloadHash: string
  step?: number
  requireWebAbove?: Money
  evidence?: OpenApiSchemaRecord[]
}

export interface ApprovalDecision {
  decision: 'approve' | 'reject'
  comment?: string
  payloadHash: string
}

export interface AuditLog {
  id: string
  seq: number
  at: string
  actorType: 'human' | 'agent' | 'system'
  actorId?: string
  agentId?: string | null
  onBehalfOf?: string | null
  action: string
  refType?: string
  refId?: string
  diff?: OpenApiSchemaRecord
  reason?: string
  evidence?: OpenApiSchemaRecord[]
  approvalId?: string | null
  channel?: 'web' | 'feishu' | 'wecom' | 'dingtalk' | 'mcp' | 'system'
  ip?: string
  requestId?: string
  ai?: {
    model?: string
    promptVersion?: string
    agentRunId?: string
    llmCallId?: string
    toolCallIds?: string[]
    confidence?: 'high' | 'medium' | 'low'
    autonomyLevel?: 'L0' | 'L1' | 'L2' | 'L3'
  }
  prevHash?: string
  hash: string
}

export interface AgentRunCreate {
  threadId?: string
  question: string
  initiator: {
    userId: string
    role: string
  }
  pageContext?: OpenApiSchemaRecord
}

export interface ChatMessageCreate {
  content: string
  initiator: {
    userId: string
    role: string
  }
  stream?: boolean
}

export interface AgentSuggestion {
  id: string
  agentRunId?: string
  kind: string
  module?: string
  autonomyLevel: 'L1' | 'L2' | 'L3'
  confidence?: 'high' | 'medium' | 'low'
  status: 'proposed' | 'submitted' | 'approved' | 'rejected' | 'executed' | 'undone' | 'expired' | 'dismissed'
  payload?: OpenApiSchemaRecord
  evidence?: ({
    table?: string
    rowId?: string
    field?: string
    value?: unknown
  })[]
  onBehalfOf: string
  approvalId?: string | null
  undoDeadline?: string | null
}

export interface ReplenishmentPlanLine {
  id: string
  internalSku: string
  warehouseId?: string
  available?: number
  safetyStock?: number
  leadTimeDays?: number
  suggestedQty: number
  roundedQty?: number
  frozen?: boolean
  convertedPurchaseOrderId?: string | null
}

export interface ReplenishmentPlan {
  id: string
  version: number
  status?: string
  createdAt?: string
  createdBy?: string
  inputHash?: string
  lines?: ReplenishmentPlanLine[]
}

export interface StockLedgerEntry {
  id: string
  postedAt?: string
  warehouseId?: string
  internalSku: string
  batchId?: string | null
  qtyDelta: number
  valueDelta?: Money
  balanceQty: number
  balanceValue?: Money
  movingAverageUnitCost?: string
  refType?: string
  refId?: string
}

export interface LandedCostVoucher {
  id: string
  shipmentId?: string
  status: string
  basis?: 'chargeable_weight' | 'qty' | 'value'
  totalCost?: Money
  tailDifference?: Money
  lines?: ({
    batchId?: string
    internalSku?: string
    allocated?: Money
  })[]
}

export interface PeriodReopenRequest {
  period?: string
  reason: string
  impact: string
}

export interface ExpenseClaim {
  id: string
  employeeId?: string
  status: string
  total: Money
  lines?: OpenApiSchemaRecord[]
  attachments?: FileRef[]
  origin?: 'human' | 'agent'
}

export interface ImCallback {
  channel?: string
  raw?: OpenApiSchemaRecord
}

export interface AgentToolInput {
  name: string
  kind: 'erp' | 'web' | 'mcp' | 'http'
  sideEffect: 'none' | 'propose' | 'execute_l3'
  enabled?: boolean
  allowedRoles?: string[]
  rateLimitPerMinute?: number
  maxAutonomyLevel?: 'L0' | 'L1' | 'L2' | 'L3'
  configRef?: string
}

export type EffectivePermissionList = EffectivePermission[]

export interface SourceRef {
  kind: 'raw_record' | 'file' | 'entity' | 'kb_page' | 'web'
  ref: string
  rowNo?: number | null
  sha256?: string | null
  visible?: boolean
}

export interface EntityTypeDef {
  type: string
  nameZh?: string
  module?: string
  kind: 'entity' | 'twin' | 'record' | 'config' | 'meta' | 'view'
  properties?: ({
    name?: string
    type?: string
    sensitive?: boolean
  })[]
  relations?: ({
    name?: string
    target?: string
  })[]
  stateMachine?: OpenApiSchemaRecord
  actions?: ActionTypeDef[]
}

export interface ActionTypeDef {
  actionId: string
  kind: 'query' | 'command'
  permission: string
  aiMaxAutonomy: 'L0' | 'L1' | 'L2' | 'L3'
  riskTier?: 'none' | 'low' | 'medium' | 'high' | 'critical'
  humanOnly?: boolean
  emits?: string[]
  paramsSchema?: OpenApiSchemaRecord
  projections?: string[]
}

export interface DryRunResult {
  allowed: boolean
  effectiveAutonomy?: 'L0' | 'L1' | 'L2' | 'L3'
  wouldCreateApproval?: boolean
  denials?: ({
    code?: ErrorCode
    message?: string
  })[]
  preview?: OpenApiSchemaRecord
}

export interface ModelConfig {
  baseUrl: string
  model: string
  hasApiKey: boolean
  temperature?: number | null
  maxTokens?: number | null
  revision: number
  lastTestAt?: string | null
  lastTestOk?: boolean | null
}

export interface ModelConfigUpdate {
  baseUrl: string
  model: string
  apiKey?: string
  temperature?: number | null
  maxTokens?: number | null
  expectedRevision?: number
}

export interface ApprovalResolution {
  mode: 'approver' | 'no_approver_auto' | 'initiator_confirm'
  approvers?: string[]
  note?: string
}

export interface Delegation {
  delegationId: string
  userId: string
  sessionId: string
  threadId?: string
  runId?: string | null
  scopes: string[]
  maxAutonomy?: string
  permissionsEpoch?: number
  expiresAt: string
  status: 'active' | 'revoked' | 'expired'
  revokeReason?: 'logout' | 'switch_account' | 'permission_changed' | 'disabled' | 'ai_off' | 'session_expired' | null
}

export interface IngestBatch {
  id: string
  source?: 'file' | 'api' | 'sync'
  kind: string
  status: 'uploaded' | 'landed' | 'cleansed' | 'projected' | 'failed' | 'superseded'
  fileSha256?: string
  mappingRuleVersion?: string
  counts?: {
    landed?: number
    valid?: number
    duplicate?: number
    quarantined?: number
    projected?: number
  }
  supersedes?: string | null
  createdBy?: string
  onBehalfOf?: string | null
  createdAt?: string
}

export interface CleansingIssue {
  id: string
  batchId: string
  rowNo?: number
  kind: 'invalid' | 'duplicate' | 'unmapped' | 'conflict'
  field?: string
  message?: string
  suggestion?: OpenApiSchemaRecord
  status: 'open' | 'resolved' | 'ignored'
}

export interface EntityVersion {
  entityType: string
  entityId: string
  version: number
  at: string
  actorType: 'human' | 'agent' | 'system' | 'ingest'
  actorId?: string
  onBehalfOf?: string | null
  delegationId?: string | null
  actionId?: string | null
  batchId?: string | null
  diff?: OpenApiSchemaRecord
  auditLogId?: string
}

export interface Lineage {
  entity: {
    type?: string
    id?: string
  }
  nodes: ({
    id?: string
    kind?: 'file' | 'raw_record' | 'mapping_rule' | 'entity_version' | 'entity' | 'voucher' | 'export'
    label?: string
    visible?: boolean
  })[]
  edges: ({
    from?: string
    to?: string
    via?: string
  })[]
}

export interface TwinDrift {
  id: string
  entityType: string
  entityId: string
  field: string
  systemValue?: unknown
  externalValue?: unknown
  externalSource?: string
  detectedAt?: string
  status: 'open' | 'resolving' | 'closed' | 'accepted'
  correctionRef?: string | null
}

export interface TwinSnapshot {
  id: string
  asOf: string
  kind: 'daily' | 'period_close' | 'event' | 'manual'
  scope?: string[]
  hash?: string
}

export interface TwinScenarioCreate {
  name: string
  baseSnapshotId?: string | null
  assumptions?: OpenApiSchemaRecord
}

export interface TwinSimulateInput {
  actions: ({
    actionId: string
    params?: OpenApiSchemaRecord
  })[]
}

export interface TwinScenario {
  id: string
  name?: string
  baseSnapshotId?: string | null
  status: 'draft' | 'simulated' | 'promoted' | 'archived'
  assumptions?: OpenApiSchemaRecord
  simulatedActions?: OpenApiSchemaRecord[]
  results?: OpenApiSchemaRecord
  owner?: string
}

export interface TwinPromoteInput {
  actionIndexes: number[]
  comment?: string
}

export type SourceRefList = SourceRef[]

export type Page_SalesOrder = PageMeta & {
  items: SalesOrder[]
}

export type Page_Sku = PageMeta & {
  items: Sku[]
}

export interface ExportPackage {
  exportId: string
  target: string
  fileName?: string | null
  sha256: string
  approvalId: string
  createdAt: string
}

export type Page_ExportPackage = PageMeta & {
  items: ExportPackage[]
}

export type Page_Voucher = PageMeta & {
  items: Voucher[]
}

export type Page_Approval = PageMeta & {
  items: Approval[]
}

export type Page_AuditLog = PageMeta & {
  items: AuditLog[]
}

export type Page_StockLedgerEntry = PageMeta & {
  items: StockLedgerEntry[]
}

export type Page_ReplenishmentPlan = PageMeta & {
  items: ReplenishmentPlan[]
}

export type Page_LandedCostVoucher = PageMeta & {
  items: LandedCostVoucher[]
}

export type Page_AgentSuggestion = PageMeta & {
  items: AgentSuggestion[]
}

export type Page_PermissionPoint = PageMeta & {
  items: PermissionPoint[]
}

export type Page_Role = PageMeta & {
  items: Role[]
}

export type Page_ExpenseClaim = PageMeta & {
  items: ExpenseClaim[]
}

export type Page_EntityTypeDef = PageMeta & {
  items: EntityTypeDef[]
}

export type Page_ActionTypeDef = PageMeta & {
  items: ActionTypeDef[]
}

export type Page_Delegation = PageMeta & {
  items: Delegation[]
}

export type Page_IngestBatch = PageMeta & {
  items: IngestBatch[]
}

export type Page_CleansingIssue = PageMeta & {
  items: CleansingIssue[]
}

export type Page_EntityVersion = PageMeta & {
  items: EntityVersion[]
}

export type Page_TwinDrift = PageMeta & {
  items: TwinDrift[]
}

export type Page_TwinSnapshot = PageMeta & {
  items: TwinSnapshot[]
}

export interface OpenApiOperationMap {
  apiHealth: {
    method: 'GET'
    path: '/api/v1/health'
    pathParams: never
    query: never
    requestBody: never
    response: void
  }
  postAuthLogin: {
    method: 'POST'
    path: '/api/v1/auth/login'
    pathParams: never
    query: never
    requestBody: LoginInput
    response: Me
  }
  postAuthLogout: {
    method: 'POST'
    path: '/api/v1/auth/logout'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAuthMe: {
    method: 'GET'
    path: '/api/v1/auth/me'
    pathParams: never
    query: never
    requestBody: never
    response: Me
  }
  postAuthForgotPassword: {
    method: 'POST'
    path: '/api/v1/auth/forgot-password'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAuthResetPassword: {
    method: 'POST'
    path: '/api/v1/auth/reset-password'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAccountProfile: {
    method: 'GET'
    path: '/api/v1/account/profile'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  patchAccountProfile: {
    method: 'PATCH'
    path: '/api/v1/account/profile'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAccountPassword: {
    method: 'POST'
    path: '/api/v1/account/password'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAccountTokens: {
    method: 'GET'
    path: '/api/v1/account/tokens'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAccountTokens: {
    method: 'POST'
    path: '/api/v1/account/tokens'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAccountTokensByIdRevoke: {
    method: 'POST'
    path: '/api/v1/account/tokens/{id}/revoke'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAccountSessions: {
    method: 'GET'
    path: '/api/v1/account/sessions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  deleteAccountSessionsById: {
    method: 'DELETE'
    path: '/api/v1/account/sessions/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: ActionResult
  }
  getMeDataScope: {
    method: 'GET'
    path: '/api/v1/me/data-scope'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postFiles: {
    method: 'POST'
    path: '/api/v1/files'
    pathParams: never
    query: never
    requestBody: FormData
    response: FileRef
  }
  getFilesById: {
    method: 'GET'
    path: '/api/v1/files/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: string
  }
  getJobsById: {
    method: 'GET'
    path: '/api/v1/jobs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: Job
  }
  getStores: {
    method: 'GET'
    path: '/api/v1/stores'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAdminStores: {
    method: 'POST'
    path: '/api/v1/admin/stores'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchAdminStoresById: {
    method: 'PATCH'
    path: '/api/v1/admin/stores/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getDocumentsLinks: {
    method: 'GET'
    path: '/api/v1/documents/links'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getDocumentsChainByDocTypeById: {
    method: 'GET'
    path: '/api/v1/documents/chain/{docType}/{id}'
    pathParams: {
      docType: string
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAdminUsers: {
    method: 'GET'
    path: '/api/v1/admin/users'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAdminUsers: {
    method: 'POST'
    path: '/api/v1/admin/users'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminUsersById: {
    method: 'GET'
    path: '/api/v1/admin/users/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchAdminUsersById: {
    method: 'PATCH'
    path: '/api/v1/admin/users/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  putAdminUsersByIdRoles: {
    method: 'PUT'
    path: '/api/v1/admin/users/{id}/roles'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  putAdminUsersByIdOverrides: {
    method: 'PUT'
    path: '/api/v1/admin/users/{id}/overrides'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAdminUsersByIdResetPassword: {
    method: 'POST'
    path: '/api/v1/admin/users/{id}/reset-password'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminUsersByIdEffectivePermissions: {
    method: 'GET'
    path: '/api/v1/admin/users/{id}/effective-permissions'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: EffectivePermissionList
  }
  getAdminRoles: {
    method: 'GET'
    path: '/api/v1/admin/roles'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_Role
  }
  postAdminRoles: {
    method: 'POST'
    path: '/api/v1/admin/roles'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminRolesById: {
    method: 'GET'
    path: '/api/v1/admin/roles/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: Role
  }
  patchAdminRolesById: {
    method: 'PATCH'
    path: '/api/v1/admin/roles/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  putAdminRolesByIdPermissions: {
    method: 'PUT'
    path: '/api/v1/admin/roles/{id}/permissions'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAdminRolesByIdCopy: {
    method: 'POST'
    path: '/api/v1/admin/roles/{id}/copy'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminPermissions: {
    method: 'GET'
    path: '/api/v1/admin/permissions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_PermissionPoint
  }
  getAdminPermissionMatrix: {
    method: 'GET'
    path: '/api/v1/admin/permission-matrix'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAdminPermissionMatrix: {
    method: 'PUT'
    path: '/api/v1/admin/permission-matrix'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminFieldPolicies: {
    method: 'GET'
    path: '/api/v1/admin/field-policies'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putAdminFieldPoliciesById: {
    method: 'PUT'
    path: '/api/v1/admin/field-policies/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminDataScopes: {
    method: 'GET'
    path: '/api/v1/admin/data-scopes'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAdminDataScopesById: {
    method: 'PUT'
    path: '/api/v1/admin/data-scopes/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminTempGrants: {
    method: 'GET'
    path: '/api/v1/admin/temp-grants'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAdminTempGrants: {
    method: 'POST'
    path: '/api/v1/admin/temp-grants'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAdminTempGrantsByIdRevoke: {
    method: 'POST'
    path: '/api/v1/admin/temp-grants/{id}/revoke'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAdminAccessReviews: {
    method: 'GET'
    path: '/api/v1/admin/access-reviews'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAdminAccessReviews: {
    method: 'POST'
    path: '/api/v1/admin/access-reviews'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAdminAccessReviewsByIdConfirm: {
    method: 'POST'
    path: '/api/v1/admin/access-reviews/{id}/confirm'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAdminSodRules: {
    method: 'GET'
    path: '/api/v1/admin/sod-rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putAdminSodRulesById: {
    method: 'PUT'
    path: '/api/v1/admin/sod-rules/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminModules: {
    method: 'GET'
    path: '/api/v1/admin/modules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  patchAdminModulesById: {
    method: 'PATCH'
    path: '/api/v1/admin/modules/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminDictionaries: {
    method: 'GET'
    path: '/api/v1/admin/dictionaries'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putAdminDictionariesByKey: {
    method: 'PUT'
    path: '/api/v1/admin/dictionaries/{key}'
    pathParams: {
      key: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdminSettings: {
    method: 'GET'
    path: '/api/v1/admin/settings'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAdminSettings: {
    method: 'PUT'
    path: '/api/v1/admin/settings'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAuditLogs: {
    method: 'GET'
    path: '/api/v1/audit/logs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_AuditLog
  }
  getAuditLogsById: {
    method: 'GET'
    path: '/api/v1/audit/logs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: AuditLog
  }
  getAuditChain: {
    method: 'GET'
    path: '/api/v1/audit/chain'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postAuditVerify: {
    method: 'POST'
    path: '/api/v1/audit/verify'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postAuditExports: {
    method: 'POST'
    path: '/api/v1/audit/exports'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAuditExportsByIdDownload: {
    method: 'GET'
    path: '/api/v1/audit/exports/{id}/download'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: string
  }
  getAuditSecurityEvents: {
    method: 'GET'
    path: '/api/v1/audit/security-events'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAuditAgentTraceBySuggestionId: {
    method: 'GET'
    path: '/api/v1/audit/agent-trace/{suggestionId}'
    pathParams: {
      suggestionId: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAuditAlerts: {
    method: 'GET'
    path: '/api/v1/audit/alerts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAuditAlertsByIdResolve: {
    method: 'POST'
    path: '/api/v1/audit/alerts/{id}/resolve'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAuditRetention: {
    method: 'GET'
    path: '/api/v1/audit/retention'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAuditRetention: {
    method: 'PUT'
    path: '/api/v1/audit/retention'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAuditRetentionArchive: {
    method: 'POST'
    path: '/api/v1/audit/retention/archive'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAuditRetentionArchiveRuns: {
    method: 'GET'
    path: '/api/v1/audit/retention/archive-runs'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getDashboardHome: {
    method: 'GET'
    path: '/api/v1/dashboard/home'
    pathParams: never
    query: never
    requestBody: never
    response: DashboardHome
  }
  getDashboardSummary: {
    method: 'GET'
    path: '/api/v1/dashboard/summary'
    pathParams: never
    query: {
      period: string
    }
    requestBody: never
    response: DashboardSummary
  }
  getDashboardPeriods: {
    method: 'GET'
    path: '/api/v1/dashboard/periods'
    pathParams: never
    query: never
    requestBody: never
    response: DashboardPeriods
  }
  getDashboardTodos: {
    method: 'GET'
    path: '/api/v1/dashboard/todos'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: DashboardTodoPage
  }
  getDashboardCalendar: {
    method: 'GET'
    path: '/api/v1/dashboard/calendar'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: DashboardCalendarPage
  }
  getReports: {
    method: 'GET'
    path: '/api/v1/reports'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postReports: {
    method: 'POST'
    path: '/api/v1/reports'
    pathParams: never
    query: never
    requestBody: ReportCreateInput
    response: ActionResult
  }
  getReportsById: {
    method: 'GET'
    path: '/api/v1/reports/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: ReportDetail
  }
  postReportsByIdRun: {
    method: 'POST'
    path: '/api/v1/reports/{id}/run'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getReportsRunsByRunIdExport: {
    method: 'GET'
    path: '/api/v1/reports/runs/{runId}/export'
    pathParams: {
      runId: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: string
  }
  getCatalogSkus: {
    method: 'GET'
    path: '/api/v1/catalog/skus'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_Sku
  }
  postCatalogSkus: {
    method: 'POST'
    path: '/api/v1/catalog/skus'
    pathParams: never
    query: never
    requestBody: Sku
    response: ActionResult
  }
  getCatalogSkusById: {
    method: 'GET'
    path: '/api/v1/catalog/skus/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: Sku
  }
  patchCatalogSkusById: {
    method: 'PATCH'
    path: '/api/v1/catalog/skus/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: Sku
    response: ActionResult
  }
  postCatalogSkusStatus: {
    method: 'POST'
    path: '/api/v1/catalog/skus/status'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogCosts: {
    method: 'GET'
    path: '/api/v1/catalog/costs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogCosts: {
    method: 'POST'
    path: '/api/v1/catalog/costs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogListings: {
    method: 'GET'
    path: '/api/v1/catalog/listings'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogListings: {
    method: 'POST'
    path: '/api/v1/catalog/listings'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogListingsById: {
    method: 'GET'
    path: '/api/v1/catalog/listings/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchCatalogListingsById: {
    method: 'PATCH'
    path: '/api/v1/catalog/listings/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCatalogListingsStatus: {
    method: 'POST'
    path: '/api/v1/catalog/listings/status'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogCategories: {
    method: 'GET'
    path: '/api/v1/catalog/categories'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogCategories: {
    method: 'POST'
    path: '/api/v1/catalog/categories'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchCatalogCategoriesById: {
    method: 'PATCH'
    path: '/api/v1/catalog/categories/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCatalogCategoriesStatus: {
    method: 'POST'
    path: '/api/v1/catalog/categories/status'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogBrands: {
    method: 'GET'
    path: '/api/v1/catalog/brands'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogBrands: {
    method: 'POST'
    path: '/api/v1/catalog/brands'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchCatalogBrandsById: {
    method: 'PATCH'
    path: '/api/v1/catalog/brands/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCatalogBrandsStatus: {
    method: 'POST'
    path: '/api/v1/catalog/brands/status'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogMappings: {
    method: 'GET'
    path: '/api/v1/catalog/mappings'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogMappings: {
    method: 'POST'
    path: '/api/v1/catalog/mappings'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCatalogMappingsConfirm: {
    method: 'POST'
    path: '/api/v1/catalog/mappings/confirm'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getCatalogBundles: {
    method: 'GET'
    path: '/api/v1/catalog/bundles'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCatalogBundles: {
    method: 'POST'
    path: '/api/v1/catalog/bundles'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchCatalogBundlesById: {
    method: 'PATCH'
    path: '/api/v1/catalog/bundles/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCatalogBundlesDeactivate: {
    method: 'POST'
    path: '/api/v1/catalog/bundles/deactivate'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCatalogLookups: {
    method: 'GET'
    path: '/api/v1/catalog/lookups'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getSalesOrders: {
    method: 'GET'
    path: '/api/v1/sales/orders'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_SalesOrder
  }
  getSalesOrdersById: {
    method: 'GET'
    path: '/api/v1/sales/orders/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: SalesOrder
  }
  postSalesOrdersByIdShip: {
    method: 'POST'
    path: '/api/v1/sales/orders/{id}/ship'
    pathParams: {
      id: string
    }
    query: never
    requestBody: SalesOrderShipInput
    response: ActionResult
  }
  postSalesOrdersShip: {
    method: 'POST'
    path: '/api/v1/sales/orders/ship'
    pathParams: never
    query: never
    requestBody: SalesOrderBatchShipInput
    response: ActionResult
  }
  getSalesReturns: {
    method: 'GET'
    path: '/api/v1/sales/returns'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postSalesOrdersByIdReturns: {
    method: 'POST'
    path: '/api/v1/sales/orders/{id}/returns'
    pathParams: {
      id: string
    }
    query: never
    requestBody: SalesReturnCreateInput
    response: ActionResult
  }
  postSalesReturnsByIdDispose: {
    method: 'POST'
    path: '/api/v1/sales/returns/{id}/dispose'
    pathParams: {
      id: string
    }
    query: never
    requestBody: SalesReturnDisposeInput
    response: ActionResult
  }
  getSalesExceptions: {
    method: 'GET'
    path: '/api/v1/sales/exceptions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postSalesExceptionsByIdTag: {
    method: 'POST'
    path: '/api/v1/sales/exceptions/{id}/tag'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getSalesChannels: {
    method: 'GET'
    path: '/api/v1/sales/channels'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getSalesFulfillment: {
    method: 'GET'
    path: '/api/v1/sales/fulfillment'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getInventoryWarehouses: {
    method: 'GET'
    path: '/api/v1/inventory/warehouses'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postInventoryWarehouses: {
    method: 'POST'
    path: '/api/v1/inventory/warehouses'
    pathParams: never
    query: never
    requestBody: WarehouseCreateInput
    response: ActionResult
  }
  patchInventoryWarehousesById: {
    method: 'PATCH'
    path: '/api/v1/inventory/warehouses/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: WarehouseUpdateInput
    response: ActionResult
  }
  postInventoryWarehousesStatus: {
    method: 'POST'
    path: '/api/v1/inventory/warehouses/status'
    pathParams: never
    query: never
    requestBody: WarehouseStatusInput
    response: ActionResult
  }
  getInventoryOnHand: {
    method: 'GET'
    path: '/api/v1/inventory/on-hand'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: OnHandPage
  }
  getInventoryBalances: {
    method: 'GET'
    path: '/api/v1/inventory/balances'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: BalancePage
  }
  getInventoryMovements: {
    method: 'GET'
    path: '/api/v1/inventory/movements'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: StockMovementPage
  }
  getInventoryStockLedger: {
    method: 'GET'
    path: '/api/v1/inventory/stock-ledger'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_StockLedgerEntry
  }
  getInventoryDocs: {
    method: 'GET'
    path: '/api/v1/inventory/docs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postInventoryDocs: {
    method: 'POST'
    path: '/api/v1/inventory/docs'
    pathParams: never
    query: never
    requestBody: InventoryDocCreateInput
    response: ActionResult
  }
  getInventoryDocsById: {
    method: 'GET'
    path: '/api/v1/inventory/docs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: InventoryDocDetail
  }
  postInventoryDocsByIdPost: {
    method: 'POST'
    path: '/api/v1/inventory/docs/{id}/post'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postInventoryTransfersByIdPost: {
    method: 'POST'
    path: '/api/v1/inventory/transfers/{id}/post'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getInventoryCounts: {
    method: 'GET'
    path: '/api/v1/inventory/counts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: StockCountPage
  }
  postInventoryCounts: {
    method: 'POST'
    path: '/api/v1/inventory/counts'
    pathParams: never
    query: never
    requestBody: StockCountCreateInput
    response: ActionResult
  }
  getInventoryCountsById: {
    method: 'GET'
    path: '/api/v1/inventory/counts/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: StockCountDetail
  }
  patchInventoryCountsByIdLines: {
    method: 'PATCH'
    path: '/api/v1/inventory/counts/{id}/lines'
    pathParams: {
      id: string
    }
    query: never
    requestBody: StockCountSetLinesInput
    response: ActionResult
  }
  postInventoryCountsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/inventory/counts/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postInventoryCountsByIdPost: {
    method: 'POST'
    path: '/api/v1/inventory/counts/{id}/post'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getInventoryBatches: {
    method: 'GET'
    path: '/api/v1/inventory/batches'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getInventoryAlerts: {
    method: 'GET'
    path: '/api/v1/inventory/alerts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postInventoryAlertsByIdAck: {
    method: 'POST'
    path: '/api/v1/inventory/alerts/{id}/ack'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getInventoryReplenishmentPlans: {
    method: 'GET'
    path: '/api/v1/inventory/replenishment/plans'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_ReplenishmentPlan
  }
  postInventoryReplenishmentPlans: {
    method: 'POST'
    path: '/api/v1/inventory/replenishment/plans'
    pathParams: never
    query: never
    requestBody: ReplenishmentPlanCreateInput
    response: ReplenishmentPlan
  }
  getInventoryReplenishmentPlansLatest: {
    method: 'GET'
    path: '/api/v1/inventory/replenishment/plans/latest'
    pathParams: never
    query: never
    requestBody: never
    response: ReplenishmentPlan
  }
  getInventoryReplenishmentPlansById: {
    method: 'GET'
    path: '/api/v1/inventory/replenishment/plans/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: ReplenishmentPlan
  }
  patchInventoryReplenishmentPlansByIdLinesByLineId: {
    method: 'PATCH'
    path: '/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}'
    pathParams: {
      id: string
      lineId: string
    }
    query: never
    requestBody: ReplenishmentPlanSetLineInput
    response: ActionResult
  }
  postInventoryReplenishmentPlansByIdLinesByLineIdConvert: {
    method: 'POST'
    path: '/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}/convert'
    pathParams: {
      id: string
      lineId: string
    }
    query: never
    requestBody: ReplenishmentPlanConvertInput
    response: ActionResult
  }
  getInventoryReplenishmentDemandFactors: {
    method: 'GET'
    path: '/api/v1/inventory/replenishment/demand-factors'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postInventoryReplenishmentDemandFactors: {
    method: 'POST'
    path: '/api/v1/inventory/replenishment/demand-factors'
    pathParams: never
    query: never
    requestBody: DemandFactorCreateInput
    response: ActionResult
  }
  postInventoryReplenishmentDemandFactorsByIdApprove: {
    method: 'POST'
    path: '/api/v1/inventory/replenishment/demand-factors/{id}/approve'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getProcurementLookups: {
    method: 'GET'
    path: '/api/v1/procurement/lookups'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getProcurementSuppliers: {
    method: 'GET'
    path: '/api/v1/procurement/suppliers'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementSuppliers: {
    method: 'POST'
    path: '/api/v1/procurement/suppliers'
    pathParams: never
    query: never
    requestBody: SupplierCreateInput
    response: ActionResult
  }
  getProcurementSuppliersById: {
    method: 'GET'
    path: '/api/v1/procurement/suppliers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: SupplierDetail
  }
  patchProcurementSuppliersById: {
    method: 'PATCH'
    path: '/api/v1/procurement/suppliers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: SupplierUpdateInput
    response: ActionResult
  }
  postProcurementSuppliersStatus: {
    method: 'POST'
    path: '/api/v1/procurement/suppliers/status'
    pathParams: never
    query: never
    requestBody: SupplierStatusInput
    response: ActionResult
  }
  getProcurementRfqs: {
    method: 'GET'
    path: '/api/v1/procurement/rfqs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementRfqs: {
    method: 'POST'
    path: '/api/v1/procurement/rfqs'
    pathParams: never
    query: never
    requestBody: RfqCreateInput
    response: ActionResult
  }
  getProcurementRfqsById: {
    method: 'GET'
    path: '/api/v1/procurement/rfqs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: RfqDetail
  }
  postProcurementRfqsByIdQuotes: {
    method: 'POST'
    path: '/api/v1/procurement/rfqs/{id}/quotes'
    pathParams: {
      id: string
    }
    query: never
    requestBody: RfqQuoteInput
    response: ActionResult
  }
  postProcurementRfqsByIdAward: {
    method: 'POST'
    path: '/api/v1/procurement/rfqs/{id}/award'
    pathParams: {
      id: string
    }
    query: never
    requestBody: RfqAwardInput
    response: ActionResult
  }
  getProcurementContracts: {
    method: 'GET'
    path: '/api/v1/procurement/contracts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementContracts: {
    method: 'POST'
    path: '/api/v1/procurement/contracts'
    pathParams: never
    query: never
    requestBody: PurchaseContractCreateInput
    response: ActionResult
  }
  getProcurementContractsById: {
    method: 'GET'
    path: '/api/v1/procurement/contracts/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: PurchaseContractDetail
  }
  postProcurementContractsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/procurement/contracts/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getProcurementSupplierScores: {
    method: 'GET'
    path: '/api/v1/procurement/supplier-scores'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementSupplierScoresRecalculate: {
    method: 'POST'
    path: '/api/v1/procurement/supplier-scores/recalculate'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getProcurementOrders: {
    method: 'GET'
    path: '/api/v1/procurement/orders'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementOrders: {
    method: 'POST'
    path: '/api/v1/procurement/orders'
    pathParams: never
    query: never
    requestBody: PurchaseOrderCreateInput
    response: ActionResult
  }
  getProcurementOrdersById: {
    method: 'GET'
    path: '/api/v1/procurement/orders/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: PurchaseOrderDetail
  }
  postProcurementOrdersByIdSubmit: {
    method: 'POST'
    path: '/api/v1/procurement/orders/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postProcurementOrdersByIdCancel: {
    method: 'POST'
    path: '/api/v1/procurement/orders/{id}/cancel'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getProcurementReceipts: {
    method: 'GET'
    path: '/api/v1/procurement/receipts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementReceipts: {
    method: 'POST'
    path: '/api/v1/procurement/receipts'
    pathParams: never
    query: never
    requestBody: PurchaseReceiptCreateInput
    response: ActionResult
  }
  getProcurementReturns: {
    method: 'GET'
    path: '/api/v1/procurement/returns'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementReturns: {
    method: 'POST'
    path: '/api/v1/procurement/returns'
    pathParams: never
    query: never
    requestBody: PurchaseReturnCreateInput
    response: ActionResult
  }
  postProcurementReturnsByIdConfirm: {
    method: 'POST'
    path: '/api/v1/procurement/returns/{id}/confirm'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getProcurementStatements: {
    method: 'GET'
    path: '/api/v1/procurement/statements'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postProcurementStatements: {
    method: 'POST'
    path: '/api/v1/procurement/statements'
    pathParams: never
    query: never
    requestBody: SupplierStatementCreateInput
    response: ActionResult
  }
  postProcurementStatementsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/procurement/statements/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getLogisticsShipments: {
    method: 'GET'
    path: '/api/v1/logistics/shipments'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postLogisticsShipments: {
    method: 'POST'
    path: '/api/v1/logistics/shipments'
    pathParams: never
    query: never
    requestBody: ShipmentCreateInput
    response: ActionResult
  }
  getLogisticsShipmentsById: {
    method: 'GET'
    path: '/api/v1/logistics/shipments/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: ShipmentDetail
  }
  postLogisticsShipmentsByIdCharges: {
    method: 'POST'
    path: '/api/v1/logistics/shipments/{id}/charges'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ShipmentChargesInput
    response: ActionResult
  }
  postLogisticsShipmentsByIdDepart: {
    method: 'POST'
    path: '/api/v1/logistics/shipments/{id}/depart'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ShipmentDepartInput
    response: ActionResult
  }
  postLogisticsShipmentsByIdArrive: {
    method: 'POST'
    path: '/api/v1/logistics/shipments/{id}/arrive'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ShipmentArriveInput
    response: ActionResult
  }
  getLogisticsCarriers: {
    method: 'GET'
    path: '/api/v1/logistics/carriers'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postLogisticsCarriers: {
    method: 'POST'
    path: '/api/v1/logistics/carriers'
    pathParams: never
    query: never
    requestBody: CarrierCreateInput
    response: ActionResult
  }
  patchLogisticsCarriersById: {
    method: 'PATCH'
    path: '/api/v1/logistics/carriers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: CarrierUpdateInput
    response: ActionResult
  }
  postLogisticsCarriersStatus: {
    method: 'POST'
    path: '/api/v1/logistics/carriers/status'
    pathParams: never
    query: never
    requestBody: CarrierStatusInput
    response: ActionResult
  }
  getLogisticsRateCards: {
    method: 'GET'
    path: '/api/v1/logistics/rate-cards'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postLogisticsRateCards: {
    method: 'POST'
    path: '/api/v1/logistics/rate-cards'
    pathParams: never
    query: never
    requestBody: RateCardCreateInput
    response: ActionResult
  }
  patchLogisticsRateCardsById: {
    method: 'PATCH'
    path: '/api/v1/logistics/rate-cards/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: RateCardUpdateInput
    response: ActionResult
  }
  getLogisticsTracking: {
    method: 'GET'
    path: '/api/v1/logistics/tracking'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postLogisticsTrackingByIdClassify: {
    method: 'POST'
    path: '/api/v1/logistics/tracking/{id}/classify'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getLogisticsFeeChecks: {
    method: 'GET'
    path: '/api/v1/logistics/fee-checks'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postLogisticsFeeChecksByIdSubmit: {
    method: 'POST'
    path: '/api/v1/logistics/fee-checks/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getFinanceImports: {
    method: 'GET'
    path: '/api/v1/finance/imports'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceImports: {
    method: 'POST'
    path: '/api/v1/finance/imports'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  getFinanceImportsById: {
    method: 'GET'
    path: '/api/v1/finance/imports/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getFinanceRowsByTableById: {
    method: 'GET'
    path: '/api/v1/finance/rows/{table}/{id}'
    pathParams: {
      table: string
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getFinanceSettlements: {
    method: 'GET'
    path: '/api/v1/finance/settlements'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceSettlementsById: {
    method: 'GET'
    path: '/api/v1/finance/settlements/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getFinanceSettlementsByIdSplit: {
    method: 'GET'
    path: '/api/v1/finance/settlements/{id}/split'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceSettlementsByIdSplitDraftVoucher: {
    method: 'POST'
    path: '/api/v1/finance/settlements/{id}/split/draft-voucher'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getFinanceReconRuns: {
    method: 'GET'
    path: '/api/v1/finance/recon-runs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceReconRuns: {
    method: 'POST'
    path: '/api/v1/finance/recon-runs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getFinanceReconRunsById: {
    method: 'GET'
    path: '/api/v1/finance/recon-runs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getFinanceIssues: {
    method: 'GET'
    path: '/api/v1/finance/issues'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceIssuesById: {
    method: 'GET'
    path: '/api/v1/finance/issues/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postFinanceIssuesByIdResolve: {
    method: 'POST'
    path: '/api/v1/finance/issues/{id}/resolve'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ReconIssueResolveInput
    response: ActionResult
  }
  postFinanceIssuesByIdTag: {
    method: 'POST'
    path: '/api/v1/finance/issues/{id}/tag'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postFinanceIssuesByIdDraftVoucher: {
    method: 'POST'
    path: '/api/v1/finance/issues/{id}/draft-voucher'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ReconIssueDraftVoucherInput
    response: ActionResult
  }
  getFinanceProfit: {
    method: 'GET'
    path: '/api/v1/finance/profit'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
      storeId?: string
      period?: string
      sku?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceProfitSkuByInternalSku: {
    method: 'GET'
    path: '/api/v1/finance/profit/sku/{internalSku}'
    pathParams: {
      internalSku: string
    }
    query: {
      storeId?: string
      period?: string
    }
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getFinanceAccounts: {
    method: 'GET'
    path: '/api/v1/finance/accounts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceFxRates: {
    method: 'GET'
    path: '/api/v1/finance/fx-rates'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceFxRates: {
    method: 'POST'
    path: '/api/v1/finance/fx-rates'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getFinanceFeeMap: {
    method: 'GET'
    path: '/api/v1/finance/fee-map'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceFeeMapByIdConfirm: {
    method: 'POST'
    path: '/api/v1/finance/fee-map/{id}/confirm'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getFinanceColumnMaps: {
    method: 'GET'
    path: '/api/v1/finance/column-maps'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceColumnMapsById: {
    method: 'GET'
    path: '/api/v1/finance/column-maps/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putFinanceColumnMapsById: {
    method: 'PUT'
    path: '/api/v1/finance/column-maps/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getFinanceAr: {
    method: 'GET'
    path: '/api/v1/finance/ar'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceArAging: {
    method: 'GET'
    path: '/api/v1/finance/ar/aging'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceAp: {
    method: 'GET'
    path: '/api/v1/finance/ap'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceApAging: {
    method: 'GET'
    path: '/api/v1/finance/ap/aging'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceClearing: {
    method: 'GET'
    path: '/api/v1/finance/clearing'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceClearingSubmit: {
    method: 'POST'
    path: '/api/v1/finance/clearing/submit'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getFinanceCash: {
    method: 'GET'
    path: '/api/v1/finance/cash'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getFinanceExports: {
    method: 'GET'
    path: '/api/v1/finance/exports'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_ExportPackage
  }
  getFinanceVouchers: {
    method: 'GET'
    path: '/api/v1/finance/vouchers'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_Voucher
  }
  getFinanceVouchersById: {
    method: 'GET'
    path: '/api/v1/finance/vouchers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: Voucher
  }
  patchFinanceVouchersById: {
    method: 'PATCH'
    path: '/api/v1/finance/vouchers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postFinanceVouchersByIdSubmit: {
    method: 'POST'
    path: '/api/v1/finance/vouchers/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postFinanceVouchersFromProfit: {
    method: 'POST'
    path: '/api/v1/finance/vouchers/from-profit'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postFinanceVouchersFromOrder: {
    method: 'POST'
    path: '/api/v1/finance/vouchers/from-order'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getFinanceVoucherRules: {
    method: 'GET'
    path: '/api/v1/finance/voucher-rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postFinanceVouchersByIdExports: {
    method: 'POST'
    path: '/api/v1/finance/vouchers/{id}/exports'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postFinanceVouchersByIdReverse: {
    method: 'POST'
    path: '/api/v1/finance/vouchers/{id}/reverse'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: Voucher
  }
  getAccountingReversalsCandidates: {
    method: 'GET'
    path: '/api/v1/accounting/reversals/candidates'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAccountingGl: {
    method: 'GET'
    path: '/api/v1/accounting/gl'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAccountingTrialBalance: {
    method: 'GET'
    path: '/api/v1/accounting/trial-balance'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAccountingStatementsByKind: {
    method: 'GET'
    path: '/api/v1/accounting/statements/{kind}'
    pathParams: {
      kind: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAccountingPeriods: {
    method: 'GET'
    path: '/api/v1/accounting/periods'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postAccountingPeriodsByPeriodClose: {
    method: 'POST'
    path: '/api/v1/accounting/periods/{period}/close'
    pathParams: {
      period: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAccountingPeriodReopenRequests: {
    method: 'GET'
    path: '/api/v1/accounting/period-reopen-requests'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAccountingPeriodsByPeriodReopenRequests: {
    method: 'POST'
    path: '/api/v1/accounting/periods/{period}/reopen-requests'
    pathParams: {
      period: string
    }
    query: never
    requestBody: PeriodReopenRequest
    response: ActionResult
  }
  getAccountingCogsRuns: {
    method: 'GET'
    path: '/api/v1/accounting/cogs-runs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAccountingCogsRuns: {
    method: 'POST'
    path: '/api/v1/accounting/cogs-runs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAccountingFxRevaluations: {
    method: 'GET'
    path: '/api/v1/accounting/fx-revaluations'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAccountingFxRevaluationsByIdDraft: {
    method: 'POST'
    path: '/api/v1/accounting/fx-revaluations/{id}/draft'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAccountingLandedCostVouchers: {
    method: 'GET'
    path: '/api/v1/accounting/landed-cost-vouchers'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_LandedCostVoucher
  }
  postAccountingLandedCostVouchers: {
    method: 'POST'
    path: '/api/v1/accounting/landed-cost-vouchers'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAccountingLandedCostVouchersById: {
    method: 'GET'
    path: '/api/v1/accounting/landed-cost-vouchers/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: LandedCostVoucher
  }
  postAccountingLandedCostVouchersByIdSubmit: {
    method: 'POST'
    path: '/api/v1/accounting/landed-cost-vouchers/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAccountingGrni: {
    method: 'GET'
    path: '/api/v1/accounting/grni'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAccountingInventoryReconciliation: {
    method: 'GET'
    path: '/api/v1/accounting/inventory-reconciliation'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAccountingOpening: {
    method: 'GET'
    path: '/api/v1/accounting/opening'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postAccountingOpeningImports: {
    method: 'POST'
    path: '/api/v1/accounting/opening/imports'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  postAccountingOpeningTrial: {
    method: 'POST'
    path: '/api/v1/accounting/opening/trial'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postAccountingOpeningActivate: {
    method: 'POST'
    path: '/api/v1/accounting/opening/activate'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getTaxVatReturns: {
    method: 'GET'
    path: '/api/v1/tax/vat-returns'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postTaxVatReturnsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/tax/vat-returns/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getTaxExportRebates: {
    method: 'GET'
    path: '/api/v1/tax/export-rebates'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postTaxExportRebatesByIdDocuments: {
    method: 'POST'
    path: '/api/v1/tax/export-rebates/{id}/documents'
    pathParams: {
      id: string
    }
    query: never
    requestBody: FormData
    response: ActionResult
  }
  postTaxExportRebatesByIdValidate: {
    method: 'POST'
    path: '/api/v1/tax/export-rebates/{id}/validate'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getExpenseClaims: {
    method: 'GET'
    path: '/api/v1/expense/claims'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_ExpenseClaim
  }
  postExpenseClaims: {
    method: 'POST'
    path: '/api/v1/expense/claims'
    pathParams: never
    query: never
    requestBody: ExpenseClaim
    response: ActionResult
  }
  getExpenseClaimsById: {
    method: 'GET'
    path: '/api/v1/expense/claims/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: ExpenseClaim
  }
  patchExpenseClaimsById: {
    method: 'PATCH'
    path: '/api/v1/expense/claims/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postExpenseClaimsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/expense/claims/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postExpenseClaimsByIdPay: {
    method: 'POST'
    path: '/api/v1/expense/claims/{id}/pay'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getExpenseLoans: {
    method: 'GET'
    path: '/api/v1/expense/loans'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postExpenseLoans: {
    method: 'POST'
    path: '/api/v1/expense/loans'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getExpenseLoansById: {
    method: 'GET'
    path: '/api/v1/expense/loans/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postExpenseLoansByIdRepay: {
    method: 'POST'
    path: '/api/v1/expense/loans/{id}/repay'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postExpenseLoansByIdOffset: {
    method: 'POST'
    path: '/api/v1/expense/loans/{id}/offset'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getExpenseTrips: {
    method: 'GET'
    path: '/api/v1/expense/trips'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postExpenseTrips: {
    method: 'POST'
    path: '/api/v1/expense/trips'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postExpenseTripsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/expense/trips/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postExpenseTripsByIdMatchSuggestion: {
    method: 'POST'
    path: '/api/v1/expense/trips/{id}/match-suggestion'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postExpenseTripsByIdMatch: {
    method: 'POST'
    path: '/api/v1/expense/trips/{id}/match'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getExpensePolicies: {
    method: 'GET'
    path: '/api/v1/expense/policies'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postExpensePolicies: {
    method: 'POST'
    path: '/api/v1/expense/policies'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchExpensePoliciesById: {
    method: 'PATCH'
    path: '/api/v1/expense/policies/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getBudgetBudgets: {
    method: 'GET'
    path: '/api/v1/budget/budgets'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getBudgetBudgetsById: {
    method: 'GET'
    path: '/api/v1/budget/budgets/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchBudgetBudgetsById: {
    method: 'PATCH'
    path: '/api/v1/budget/budgets/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postBudgetBudgetsByIdAdjustments: {
    method: 'POST'
    path: '/api/v1/budget/budgets/{id}/adjustments'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAdsCampaigns: {
    method: 'GET'
    path: '/api/v1/ads/campaigns'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAdsImports: {
    method: 'GET'
    path: '/api/v1/ads/imports'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAdsImports: {
    method: 'POST'
    path: '/api/v1/ads/imports'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  getAdsPerformance: {
    method: 'GET'
    path: '/api/v1/ads/performance'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAdsAllocations: {
    method: 'GET'
    path: '/api/v1/ads/allocations'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putAdsCampaignsByIdAllocation: {
    method: 'PUT'
    path: '/api/v1/ads/campaigns/{id}/allocation'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmDashboard: {
    method: 'GET'
    path: '/api/v1/crm/dashboard'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getCrmAccounts: {
    method: 'GET'
    path: '/api/v1/crm/accounts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCrmAccounts: {
    method: 'POST'
    path: '/api/v1/crm/accounts'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmAccountsById: {
    method: 'GET'
    path: '/api/v1/crm/accounts/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getCrmLeads: {
    method: 'GET'
    path: '/api/v1/crm/leads'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCrmLeads: {
    method: 'POST'
    path: '/api/v1/crm/leads'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmLeadsById: {
    method: 'GET'
    path: '/api/v1/crm/leads/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchCrmLeadsByIdStage: {
    method: 'PATCH'
    path: '/api/v1/crm/leads/{id}/stage'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCrmLeadsByIdConvert: {
    method: 'POST'
    path: '/api/v1/crm/leads/{id}/convert'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmOpportunities: {
    method: 'GET'
    path: '/api/v1/crm/opportunities'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getCrmOpportunitiesById: {
    method: 'GET'
    path: '/api/v1/crm/opportunities/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postCrmOpportunitiesByIdWin: {
    method: 'POST'
    path: '/api/v1/crm/opportunities/{id}/win'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getCrmContacts: {
    method: 'GET'
    path: '/api/v1/crm/contacts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getCrmContactsById: {
    method: 'GET'
    path: '/api/v1/crm/contacts/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getCrmActivities: {
    method: 'GET'
    path: '/api/v1/crm/activities'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCrmActivities: {
    method: 'POST'
    path: '/api/v1/crm/activities'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmTickets: {
    method: 'GET'
    path: '/api/v1/crm/tickets'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postCrmTickets: {
    method: 'POST'
    path: '/api/v1/crm/tickets'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmTicketsById: {
    method: 'GET'
    path: '/api/v1/crm/tickets/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchCrmTicketsByIdStatus: {
    method: 'PATCH'
    path: '/api/v1/crm/tickets/{id}/status'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCrmTicketsByIdReplies: {
    method: 'POST'
    path: '/api/v1/crm/tickets/{id}/replies'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getCrmReviews: {
    method: 'GET'
    path: '/api/v1/crm/reviews'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getApprovals: {
    method: 'GET'
    path: '/api/v1/approvals'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_Approval
  }
  getApprovalsById: {
    method: 'GET'
    path: '/api/v1/approvals/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: Approval
  }
  postApprovalsByIdDecide: {
    method: 'POST'
    path: '/api/v1/approvals/{id}/decide'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ApprovalDecision
    response: ActionResult
  }
  postApprovalsByIdWithdraw: {
    method: 'POST'
    path: '/api/v1/approvals/{id}/withdraw'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postApprovalsByIdInitiatorConfirm: {
    method: 'POST'
    path: '/api/v1/approvals/{id}/initiator-confirm'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getWorkflowRulesResolve: {
    method: 'GET'
    path: '/api/v1/workflow/rules/resolve'
    pathParams: never
    query: never
    requestBody: never
    response: ApprovalResolution
  }
  getApprovalsTypes: {
    method: 'GET'
    path: '/api/v1/approvals/types'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getWorkflowRules: {
    method: 'GET'
    path: '/api/v1/workflow/rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putWorkflowRulesById: {
    method: 'PUT'
    path: '/api/v1/workflow/rules/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getNotifyMessages: {
    method: 'GET'
    path: '/api/v1/notify/messages'
    pathParams: never
    query: never
    requestBody: never
    response: NotificationPage
  }
  postNotifyMessagesByIdRead: {
    method: 'POST'
    path: '/api/v1/notify/messages/{id}/read'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postNotifyMessagesReadAll: {
    method: 'POST'
    path: '/api/v1/notify/messages/read-all'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getNotifySubscriptions: {
    method: 'GET'
    path: '/api/v1/notify/subscriptions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putNotifySubscriptions: {
    method: 'PUT'
    path: '/api/v1/notify/subscriptions'
    pathParams: never
    query: never
    requestBody: SubscriptionUpdateInput
    response: ActionResult
  }
  getNotifyRules: {
    method: 'GET'
    path: '/api/v1/notify/rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  patchNotifyRulesById: {
    method: 'PATCH'
    path: '/api/v1/notify/rules/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: NotifyRuleUpdateInput
    response: ActionResult
  }
  getNotifyChannelPlugins: {
    method: 'GET'
    path: '/api/v1/notify/channel-plugins'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getNotifyChannels: {
    method: 'GET'
    path: '/api/v1/notify/channels'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postNotifyChannels: {
    method: 'POST'
    path: '/api/v1/notify/channels'
    pathParams: never
    query: never
    requestBody: NotifyChannelCreateInput
    response: ActionResult
  }
  patchNotifyChannelsById: {
    method: 'PATCH'
    path: '/api/v1/notify/channels/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: NotifyChannelUpdateInput
    response: ActionResult
  }
  postNotifyChannelsByIdTest: {
    method: 'POST'
    path: '/api/v1/notify/channels/{id}/test'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getImBindingsMe: {
    method: 'GET'
    path: '/api/v1/im/bindings/me'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postImBindingsByChannelStart: {
    method: 'POST'
    path: '/api/v1/im/bindings/{channel}/start'
    pathParams: {
      channel: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getImBindingsByChannelOauthCallback: {
    method: 'GET'
    path: '/api/v1/im/bindings/{channel}/oauth-callback'
    pathParams: {
      channel: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: unknown
  }
  deleteImBindingsByChannel: {
    method: 'DELETE'
    path: '/api/v1/im/bindings/{channel}'
    pathParams: {
      channel: string
    }
    query: never
    requestBody: never
    response: ActionResult
  }
  getImApprovalSettings: {
    method: 'GET'
    path: '/api/v1/im/approval-settings'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putImApprovalSettings: {
    method: 'PUT'
    path: '/api/v1/im/approval-settings'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getImApprovalCardsByApprovalIdPreview: {
    method: 'GET'
    path: '/api/v1/im/approval-cards/{approvalId}/preview'
    pathParams: {
      approvalId: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postImCallbacksByChannel: {
    method: 'POST'
    path: '/api/v1/im/callbacks/{channel}'
    pathParams: {
      channel: string
    }
    query: never
    requestBody: ImCallback
    response: ActionResult
  }
  getHrDepartments: {
    method: 'GET'
    path: '/api/v1/hr/departments'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrDepartments: {
    method: 'POST'
    path: '/api/v1/hr/departments'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getHrEmployees: {
    method: 'GET'
    path: '/api/v1/hr/employees'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrEmployees: {
    method: 'POST'
    path: '/api/v1/hr/employees'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getHrEmployeesById: {
    method: 'GET'
    path: '/api/v1/hr/employees/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchHrEmployeesById: {
    method: 'PATCH'
    path: '/api/v1/hr/employees/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postHrEmployeesByIdStatus: {
    method: 'POST'
    path: '/api/v1/hr/employees/{id}/status'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getHrAttendance: {
    method: 'GET'
    path: '/api/v1/hr/attendance'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrAttendanceImports: {
    method: 'POST'
    path: '/api/v1/hr/attendance/imports'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  getHrLeaveRequests: {
    method: 'GET'
    path: '/api/v1/hr/leave-requests'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrLeaveRequests: {
    method: 'POST'
    path: '/api/v1/hr/leave-requests'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getHrPayrollRuns: {
    method: 'GET'
    path: '/api/v1/hr/payroll-runs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrPayrollRunsCalculate: {
    method: 'POST'
    path: '/api/v1/hr/payroll-runs/calculate'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getHrPayrollRunsById: {
    method: 'GET'
    path: '/api/v1/hr/payroll-runs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postHrPayrollRunsByIdReview: {
    method: 'POST'
    path: '/api/v1/hr/payroll-runs/{id}/review'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postHrPayrollRunsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/hr/payroll-runs/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postHrPayrollRunsByIdPublishPayslips: {
    method: 'POST'
    path: '/api/v1/hr/payroll-runs/{id}/publish-payslips'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getHrPayrollRules: {
    method: 'GET'
    path: '/api/v1/hr/payroll-rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrPayrollRules: {
    method: 'POST'
    path: '/api/v1/hr/payroll-rules'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postHrPayrollRulesByIdVerify: {
    method: 'POST'
    path: '/api/v1/hr/payroll-rules/{id}/verify'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getHrTaxDeductions: {
    method: 'GET'
    path: '/api/v1/hr/tax-deductions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postHrTaxDeductions: {
    method: 'POST'
    path: '/api/v1/hr/tax-deductions'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getHrPayslipsMine: {
    method: 'GET'
    path: '/api/v1/hr/payslips/mine'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getOfficeContracts: {
    method: 'GET'
    path: '/api/v1/office/contracts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postOfficeContracts: {
    method: 'POST'
    path: '/api/v1/office/contracts'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchOfficeContractsById: {
    method: 'PATCH'
    path: '/api/v1/office/contracts/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getOfficeAssets: {
    method: 'GET'
    path: '/api/v1/office/assets'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postOfficeAssets: {
    method: 'POST'
    path: '/api/v1/office/assets'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getOfficeAssetsById: {
    method: 'GET'
    path: '/api/v1/office/assets/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postOfficeAssetsByIdCheckout: {
    method: 'POST'
    path: '/api/v1/office/assets/{id}/checkout'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postOfficeAssetsByIdReturn: {
    method: 'POST'
    path: '/api/v1/office/assets/{id}/return'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postOfficeAssetsDepreciationRuns: {
    method: 'POST'
    path: '/api/v1/office/assets/depreciation-runs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getOfficeAnnouncements: {
    method: 'GET'
    path: '/api/v1/office/announcements'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postOfficeAnnouncements: {
    method: 'POST'
    path: '/api/v1/office/announcements'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postOfficeAnnouncementsByIdPublish: {
    method: 'POST'
    path: '/api/v1/office/announcements/{id}/publish'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getOfficeSupplies: {
    method: 'GET'
    path: '/api/v1/office/supplies'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postOfficeSupplyRequests: {
    method: 'POST'
    path: '/api/v1/office/supply-requests'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbSpaces: {
    method: 'GET'
    path: '/api/v1/kb/spaces'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getKbSpacesById: {
    method: 'GET'
    path: '/api/v1/kb/spaces/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putKbSpacesByIdAcl: {
    method: 'PUT'
    path: '/api/v1/kb/spaces/{id}/acl'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  putKbSpacesByIdMembers: {
    method: 'PUT'
    path: '/api/v1/kb/spaces/{id}/members'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postKbSpacesByIdFolders: {
    method: 'POST'
    path: '/api/v1/kb/spaces/{id}/folders'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  patchKbFoldersById: {
    method: 'PATCH'
    path: '/api/v1/kb/folders/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbDocs: {
    method: 'GET'
    path: '/api/v1/kb/docs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbDocs: {
    method: 'POST'
    path: '/api/v1/kb/docs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbDocsById: {
    method: 'GET'
    path: '/api/v1/kb/docs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getKbDocsByIdVersions: {
    method: 'GET'
    path: '/api/v1/kb/docs/{id}/versions'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbDocsByIdVersions: {
    method: 'POST'
    path: '/api/v1/kb/docs/{id}/versions'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postKbDocsByIdSubmit: {
    method: 'POST'
    path: '/api/v1/kb/docs/{id}/submit'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postKbDocsByIdArchive: {
    method: 'POST'
    path: '/api/v1/kb/docs/{id}/archive'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postKbDocsByIdAttachments: {
    method: 'POST'
    path: '/api/v1/kb/docs/{id}/attachments'
    pathParams: {
      id: string
    }
    query: never
    requestBody: FormData
    response: ActionResult
  }
  getKbReviews: {
    method: 'GET'
    path: '/api/v1/kb/reviews'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbReviewsByIdDecide: {
    method: 'POST'
    path: '/api/v1/kb/reviews/{id}/decide'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbSearch: {
    method: 'GET'
    path: '/api/v1/kb/search'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getKbQa: {
    method: 'GET'
    path: '/api/v1/kb/qa'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbQaSuggest: {
    method: 'POST'
    path: '/api/v1/kb/qa/suggest'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbExpiring: {
    method: 'GET'
    path: '/api/v1/kb/expiring'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbIndexRebuild: {
    method: 'POST'
    path: '/api/v1/kb/index/rebuild'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getKbPersonalByEmployeeId: {
    method: 'GET'
    path: '/api/v1/kb/personal/{employeeId}'
    pathParams: {
      employeeId: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postKbPersonalByEmployeeIdFiles: {
    method: 'POST'
    path: '/api/v1/kb/personal/{employeeId}/files'
    pathParams: {
      employeeId: string
    }
    query: never
    requestBody: FormData
    response: ActionResult
  }
  postKbPersonalByEmployeeIdFilesByIdDownload: {
    method: 'POST'
    path: '/api/v1/kb/personal/{employeeId}/files/{id}/download'
    pathParams: {
      employeeId: string
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getOnboardingMe: {
    method: 'GET'
    path: '/api/v1/onboarding/me'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putOnboardingChecklistsById: {
    method: 'PUT'
    path: '/api/v1/onboarding/checklists/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postOnboardingAsk: {
    method: 'POST'
    path: '/api/v1/onboarding/ask'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getIntegrationsConnectors: {
    method: 'GET'
    path: '/api/v1/integrations/connectors'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getIntegrationsPlatformAuths: {
    method: 'GET'
    path: '/api/v1/integrations/platform-auths'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postIntegrationsPlatformAuthsByPlatformConnect: {
    method: 'POST'
    path: '/api/v1/integrations/platform-auths/{platform}/connect'
    pathParams: {
      platform: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  deleteIntegrationsPlatformAuthsByPlatform: {
    method: 'DELETE'
    path: '/api/v1/integrations/platform-auths/{platform}'
    pathParams: {
      platform: string
    }
    query: never
    requestBody: never
    response: ActionResult
  }
  postIntegrationsImports: {
    method: 'POST'
    path: '/api/v1/integrations/imports'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  postIntegrationsImportsByIdPreview: {
    method: 'POST'
    path: '/api/v1/integrations/imports/{id}/preview'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postIntegrationsImportsByIdConfirm: {
    method: 'POST'
    path: '/api/v1/integrations/imports/{id}/confirm'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getIntegrationsSyncJobs: {
    method: 'GET'
    path: '/api/v1/integrations/sync-jobs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postIntegrationsSyncJobs: {
    method: 'POST'
    path: '/api/v1/integrations/sync-jobs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getIntegrationsLedgerTargetsByTarget: {
    method: 'GET'
    path: '/api/v1/integrations/ledger-targets/{target}'
    pathParams: {
      target: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putIntegrationsLedgerTargetsByTarget: {
    method: 'PUT'
    path: '/api/v1/integrations/ledger-targets/{target}'
    pathParams: {
      target: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postIntegrationsLedgerTargetsByTargetTest: {
    method: 'POST'
    path: '/api/v1/integrations/ledger-targets/{target}/test'
    pathParams: {
      target: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getIntegrationsLogs: {
    method: 'GET'
    path: '/api/v1/integrations/logs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAgentMode: {
    method: 'GET'
    path: '/api/v1/agent/mode'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAgentMode: {
    method: 'PUT'
    path: '/api/v1/agent/mode'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentDefinitions: {
    method: 'GET'
    path: '/api/v1/agent/definitions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentDefinitions: {
    method: 'POST'
    path: '/api/v1/agent/definitions'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentDefinitionsById: {
    method: 'GET'
    path: '/api/v1/agent/definitions/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchAgentDefinitionsById: {
    method: 'PATCH'
    path: '/api/v1/agent/definitions/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  putAgentDefinitionsByIdTools: {
    method: 'PUT'
    path: '/api/v1/agent/definitions/{id}/tools'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentThreads: {
    method: 'GET'
    path: '/api/v1/agent/threads'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentThreads: {
    method: 'POST'
    path: '/api/v1/agent/threads'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentThreadsByIdMessages: {
    method: 'GET'
    path: '/api/v1/agent/threads/{id}/messages'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postAgentThreadsByIdMessages: {
    method: 'POST'
    path: '/api/v1/agent/threads/{id}/messages'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ChatMessageCreate
    response: OpenApiSchemaRecord
  }
  getAgentRuns: {
    method: 'GET'
    path: '/api/v1/agent/runs'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentRuns: {
    method: 'POST'
    path: '/api/v1/agent/runs'
    pathParams: never
    query: never
    requestBody: AgentRunCreate
    response: ActionResult
  }
  getAgentRunsById: {
    method: 'GET'
    path: '/api/v1/agent/runs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAgentRunsByIdSteps: {
    method: 'GET'
    path: '/api/v1/agent/runs/{id}/steps'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentRunsByIdSuggestionStep: {
    method: 'POST'
    path: '/api/v1/agent/runs/{id}/suggestion-step'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAgentRunsByIdCancel: {
    method: 'POST'
    path: '/api/v1/agent/runs/{id}/cancel'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAgentDailySummary: {
    method: 'GET'
    path: '/api/v1/agent/daily-summary'
    pathParams: never
    query: {
      day?: string
    }
    requestBody: never
    response: Page
  }
  getAgentSuggestions: {
    method: 'GET'
    path: '/api/v1/agent/suggestions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_AgentSuggestion
  }
  postAgentSuggestions: {
    method: 'POST'
    path: '/api/v1/agent/suggestions'
    pathParams: never
    query: never
    requestBody: AgentSuggestion
    response: ActionResult
  }
  postAgentSuggestionsByIdUndo: {
    method: 'POST'
    path: '/api/v1/agent/suggestions/{id}/undo'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postAgentSuggestionsByIdDismiss: {
    method: 'POST'
    path: '/api/v1/agent/suggestions/{id}/dismiss'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAgentTasks: {
    method: 'GET'
    path: '/api/v1/agent/tasks'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentTasks: {
    method: 'POST'
    path: '/api/v1/agent/tasks'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentTasksById: {
    method: 'GET'
    path: '/api/v1/agent/tasks/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchAgentTasksById: {
    method: 'PATCH'
    path: '/api/v1/agent/tasks/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentPrompts: {
    method: 'GET'
    path: '/api/v1/agent/prompts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentPrompts: {
    method: 'POST'
    path: '/api/v1/agent/prompts'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentEvals: {
    method: 'GET'
    path: '/api/v1/agent/evals'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentEvals: {
    method: 'POST'
    path: '/api/v1/agent/evals'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentEvalsByIdCases: {
    method: 'GET'
    path: '/api/v1/agent/evals/{id}/cases'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAgentUsageCalls: {
    method: 'GET'
    path: '/api/v1/agent/usage/calls'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getAgentUsageCallsById: {
    method: 'GET'
    path: '/api/v1/agent/usage/calls/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAgentUsageSummary: {
    method: 'GET'
    path: '/api/v1/agent/usage/summary'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAgentBudgets: {
    method: 'PUT'
    path: '/api/v1/agent/budgets'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentTools: {
    method: 'GET'
    path: '/api/v1/agent/tools'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentTools: {
    method: 'POST'
    path: '/api/v1/agent/tools'
    pathParams: never
    query: never
    requestBody: AgentToolInput
    response: ActionResult
  }
  getAgentToolsById: {
    method: 'GET'
    path: '/api/v1/agent/tools/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  patchAgentToolsById: {
    method: 'PATCH'
    path: '/api/v1/agent/tools/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: AgentToolInput
    response: ActionResult
  }
  postAgentToolsByIdTest: {
    method: 'POST'
    path: '/api/v1/agent/tools/{id}/test'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAgentMcpServers: {
    method: 'GET'
    path: '/api/v1/agent/mcp-servers'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentMcpServers: {
    method: 'POST'
    path: '/api/v1/agent/mcp-servers'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postAgentMcpServersByIdImport: {
    method: 'POST'
    path: '/api/v1/agent/mcp-servers/{id}/import'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAgentAutonomyPolicies: {
    method: 'GET'
    path: '/api/v1/agent/autonomy-policies'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  patchAgentAutonomyPoliciesById: {
    method: 'PATCH'
    path: '/api/v1/agent/autonomy-policies/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentInbox: {
    method: 'GET'
    path: '/api/v1/agent/inbox'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentInbox: {
    method: 'POST'
    path: '/api/v1/agent/inbox'
    pathParams: never
    query: never
    requestBody: FormData
    response: ActionResult
  }
  getAgentAlerts: {
    method: 'GET'
    path: '/api/v1/agent/alerts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postAgentAlertsByIdAck: {
    method: 'POST'
    path: '/api/v1/agent/alerts/{id}/ack'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getAgentTrust: {
    method: 'GET'
    path: '/api/v1/agent/trust'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getAgentScopeNarrowing: {
    method: 'GET'
    path: '/api/v1/agent/scope-narrowing'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  putAgentScopeNarrowing: {
    method: 'PUT'
    path: '/api/v1/agent/scope-narrowing'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getAgentModelConfig: {
    method: 'GET'
    path: '/api/v1/agent/model-config'
    pathParams: never
    query: never
    requestBody: never
    response: ModelConfig
  }
  putAgentModelConfig: {
    method: 'PUT'
    path: '/api/v1/agent/model-config'
    pathParams: never
    query: never
    requestBody: ModelConfigUpdate
    response: ModelConfig
  }
  postAgentModelConfigTest: {
    method: 'POST'
    path: '/api/v1/agent/model-config/test'
    pathParams: never
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getOntologyEntityTypes: {
    method: 'GET'
    path: '/api/v1/ontology/entity-types'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_EntityTypeDef
  }
  getOntologyEntityTypesByType: {
    method: 'GET'
    path: '/api/v1/ontology/entity-types/{type}'
    pathParams: {
      type: string
    }
    query: never
    requestBody: never
    response: EntityTypeDef
  }
  getOntologyActions: {
    method: 'GET'
    path: '/api/v1/ontology/actions'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_ActionTypeDef
  }
  postOntologyActionsByActionIdDryRun: {
    method: 'POST'
    path: '/api/v1/ontology/actions/{actionId}/dry-run'
    pathParams: {
      actionId: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: DryRunResult
  }
  getOntologyEventTypes: {
    method: 'GET'
    path: '/api/v1/ontology/event-types'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getEntitiesByTypeByIdVersions: {
    method: 'GET'
    path: '/api/v1/entities/{type}/{id}/versions'
    pathParams: {
      type: string
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_EntityVersion
  }
  getEntitiesByTypeByIdVersionsByVersion: {
    method: 'GET'
    path: '/api/v1/entities/{type}/{id}/versions/{version}'
    pathParams: {
      type: string
      id: string
      version: string
    }
    query: never
    requestBody: never
    response: EntityVersion
  }
  getEntitiesByTypeByIdLineage: {
    method: 'GET'
    path: '/api/v1/entities/{type}/{id}/lineage'
    pathParams: {
      type: string
      id: string
    }
    query: never
    requestBody: never
    response: Lineage
  }
  getIngestBatches: {
    method: 'GET'
    path: '/api/v1/ingest/batches'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_IngestBatch
  }
  getIngestBatchesById: {
    method: 'GET'
    path: '/api/v1/ingest/batches/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: IngestBatch
  }
  getIngestBatchesByIdRawRecords: {
    method: 'GET'
    path: '/api/v1/ingest/batches/{id}/raw-records'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  getIngestBatchesByIdIssues: {
    method: 'GET'
    path: '/api/v1/ingest/batches/{id}/issues'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_CleansingIssue
  }
  postIngestBatchesByIdIssuesByIssueIdResolve: {
    method: 'POST'
    path: '/api/v1/ingest/batches/{id}/issues/{issueId}/resolve'
    pathParams: {
      id: string
      issueId: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postIngestBatchesByIdProject: {
    method: 'POST'
    path: '/api/v1/ingest/batches/{id}/project'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postIngestBatchesByIdSupersede: {
    method: 'POST'
    path: '/api/v1/ingest/batches/{id}/supersede'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getIngestMappingRules: {
    method: 'GET'
    path: '/api/v1/ingest/mapping-rules'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  putIngestMappingRulesById: {
    method: 'PUT'
    path: '/api/v1/ingest/mapping-rules/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getIngestDedupCandidates: {
    method: 'GET'
    path: '/api/v1/ingest/dedup-candidates'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postIngestDedupCandidatesByIdMerge: {
    method: 'POST'
    path: '/api/v1/ingest/dedup-candidates/{id}/merge'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getTwinOverview: {
    method: 'GET'
    path: '/api/v1/twin/overview'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getTwinStateByTypeById: {
    method: 'GET'
    path: '/api/v1/twin/state/{type}/{id}'
    pathParams: {
      type: string
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getTwinSyncStatus: {
    method: 'GET'
    path: '/api/v1/twin/sync-status'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getTwinDrifts: {
    method: 'GET'
    path: '/api/v1/twin/drifts'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_TwinDrift
  }
  postTwinDriftsByIdResolve: {
    method: 'POST'
    path: '/api/v1/twin/drifts/{id}/resolve'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  getTwinSnapshots: {
    method: 'GET'
    path: '/api/v1/twin/snapshots'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_TwinSnapshot
  }
  postTwinSnapshots: {
    method: 'POST'
    path: '/api/v1/twin/snapshots'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: TwinSnapshot
  }
  postTwinScenarios: {
    method: 'POST'
    path: '/api/v1/twin/scenarios'
    pathParams: never
    query: never
    requestBody: TwinScenarioCreate
    response: TwinScenario
  }
  getTwinScenariosById: {
    method: 'GET'
    path: '/api/v1/twin/scenarios/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: TwinScenario
  }
  postTwinScenariosByIdSimulate: {
    method: 'POST'
    path: '/api/v1/twin/scenarios/{id}/simulate'
    pathParams: {
      id: string
    }
    query: never
    requestBody: TwinSimulateInput
    response: TwinScenario
  }
  getTwinScenariosByIdDiff: {
    method: 'GET'
    path: '/api/v1/twin/scenarios/{id}/diff'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postTwinScenariosByIdPromote: {
    method: 'POST'
    path: '/api/v1/twin/scenarios/{id}/promote'
    pathParams: {
      id: string
    }
    query: never
    requestBody: TwinPromoteInput
    response: ActionResult
  }
  getAgentDelegations: {
    method: 'GET'
    path: '/api/v1/agent/delegations'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page_Delegation
  }
  getKbDocsByIdSources: {
    method: 'GET'
    path: '/api/v1/kb/docs/{id}/sources'
    pathParams: {
      id: string
    }
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: SourceRefList
  }
  postKbCompileRuns: {
    method: 'POST'
    path: '/api/v1/kb/compile-runs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbCompileRunsById: {
    method: 'GET'
    path: '/api/v1/kb/compile-runs/{id}'
    pathParams: {
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getKbLintFindings: {
    method: 'GET'
    path: '/api/v1/kb/lint-findings'
    pathParams: never
    query: {
      page?: number
      pageSize?: number
      q?: string
      sort?: string
    }
    requestBody: never
    response: Page
  }
  postKbLintRuns: {
    method: 'POST'
    path: '/api/v1/kb/lint-runs'
    pathParams: never
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  getKbEntityPagesByTypeById: {
    method: 'GET'
    path: '/api/v1/kb/entity-pages/{type}/{id}'
    pathParams: {
      type: string
      id: string
    }
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  getKbGraph: {
    method: 'GET'
    path: '/api/v1/kb/graph'
    pathParams: never
    query: never
    requestBody: never
    response: OpenApiSchemaRecord
  }
  postKbLintFindingsByIdDismiss: {
    method: 'POST'
    path: '/api/v1/kb/lint-findings/{id}/dismiss'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postTwinDriftsByIdAccept: {
    method: 'POST'
    path: '/api/v1/twin/drifts/{id}/accept'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postTwinScenariosByIdArchive: {
    method: 'POST'
    path: '/api/v1/twin/scenarios/{id}/archive'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postSalesExceptionsByIdResolve: {
    method: 'POST'
    path: '/api/v1/sales/exceptions/{id}/resolve'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postInventoryDocsByIdReverse: {
    method: 'POST'
    path: '/api/v1/inventory/docs/{id}/reverse'
    pathParams: {
      id: string
    }
    query: never
    requestBody: InventoryDocReverseInput
    response: ActionResult
  }
  postProcurementRfqsByIdSend: {
    method: 'POST'
    path: '/api/v1/procurement/rfqs/{id}/send'
    pathParams: {
      id: string
    }
    query: never
    requestBody: RfqSendInput
    response: ActionResult
  }
  postProcurementStatementsByIdDispute: {
    method: 'POST'
    path: '/api/v1/procurement/statements/{id}/dispute'
    pathParams: {
      id: string
    }
    query: never
    requestBody: SupplierStatementDisputeInput
    response: ActionResult
  }
  postTaxExportRebatesByIdFile: {
    method: 'POST'
    path: '/api/v1/tax/export-rebates/{id}/file'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postExpenseLoansByIdPay: {
    method: 'POST'
    path: '/api/v1/expense/loans/{id}/pay'
    pathParams: {
      id: string
    }
    query: never
    requestBody: ActionInput
    response: ActionResult
  }
  postCrmAccountsByIdDeactivate: {
    method: 'POST'
    path: '/api/v1/crm/accounts/{id}/deactivate'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postCrmOpportunitiesByIdLose: {
    method: 'POST'
    path: '/api/v1/crm/opportunities/{id}/lose'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postHrDepartmentsByIdDeactivate: {
    method: 'POST'
    path: '/api/v1/hr/departments/{id}/deactivate'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postOfficeAssetsByIdDispose: {
    method: 'POST'
    path: '/api/v1/office/assets/{id}/dispose'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postIngestBatchesByIdIssuesByIssueIdEscalate: {
    method: 'POST'
    path: '/api/v1/ingest/batches/{id}/issues/{issueId}/escalate'
    pathParams: {
      id: string
      issueId: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
  postTwinDriftsByIdEscalate: {
    method: 'POST'
    path: '/api/v1/twin/drifts/{id}/escalate'
    pathParams: {
      id: string
    }
    query: never
    requestBody: OpenApiSchemaRecord
    response: ActionResult
  }
}
