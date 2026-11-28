import { submitAgentSuggestion as submitBoundAgentSuggestion } from '@/api/agent-module'
import { httpRequest, isRealModule } from '@/api/http'
import { assertPermission, database, delay, getRealPermissionSnapshot } from '@/api/mock-client'
import { FlowError } from '@/mocks/services/errors'
import type { CurrencyCode } from '@/types/domain'
import type { ApprovalEntity, PurchaseOrder, SalesOrder, SalesReturn, Shipment } from '@/types/entities'

const MAX_PAGES = 50
const DEFAULT_PAGE_SIZE = 200
const VALID_CURRENCIES: readonly CurrencyCode[] = ['USD', 'CNY', 'EUR', 'GBP', 'JPY']

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function canAttemptAuxRead(permissionKey: string): boolean {
  const snapshot = getRealPermissionSnapshot()
  if (snapshot === null)
    return true

  return snapshot.has(permissionKey)
}

function safeText(raw: unknown, fallback = ''): string {
  if (typeof raw === 'string')
    return raw.trim()

  if (typeof raw === 'number' && Number.isFinite(raw))
    return String(raw)

  return fallback
}

function safeNumber(raw: unknown, fallback = 0): number {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return raw

  if (typeof raw === 'string' && raw.trim().length > 0) {
    const parsed = Number(raw.trim())
    if (Number.isFinite(parsed))
      return parsed
  }

  return fallback
}

function normalizeCurrency(raw: unknown, fallback: CurrencyCode = 'CNY'): CurrencyCode {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase()
    if (VALID_CURRENCIES.includes(upper as CurrencyCode))
      return upper as CurrencyCode
  }

  return fallback
}

function moneyMinor(raw: unknown): number {
  if (typeof raw === 'number' && Number.isFinite(raw))
    return Math.trunc(raw)

  if (isRecord(raw) && typeof raw.amountMinor === 'number' && Number.isFinite(raw.amountMinor))
    return Math.trunc(raw.amountMinor)

  return 0
}

function extractItems(payload: unknown): unknown[] {
  if (Array.isArray(payload))
    return payload

  if (isRecord(payload)) {
    if (Array.isArray(payload.items))
      return payload.items
    if (Array.isArray(payload.data))
      return payload.data
  }

  return []
}

async function fetchAllPages(
  path: string,
  query: Record<string, string | number | boolean | undefined | null> = {},
): Promise<unknown[]> {
  const collected: unknown[] = []

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const payload = await httpRequest<unknown>('GET', path, {
      query: { ...query, page, pageSize: DEFAULT_PAGE_SIZE },
    })

    const items = extractItems(payload)

    collected.push(...items)

    if (Array.isArray(payload))
      break

    const total = isRecord(payload) && typeof payload.total === 'number' ? payload.total : items.length
    if (collected.length >= total || items.length < DEFAULT_PAGE_SIZE)
      break
  }

  return collected
}

function mapPoStatus(rawStatus: unknown): string {
  const status = safeText(rawStatus, 'draft')
  if (status === 'pending')
    return 'submitted'

  if (status === 'partially_received')
    return 'partial'

  return status
}

function mapPurchaseOrderEntity(raw: Record<string, unknown>, fallbackId = ''): PurchaseOrder {
  const id = safeText(raw.id, fallbackId)
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const firstExpected = rawLines.length > 0 ? safeText(rawLines[0].expectedAt).slice(0, 10) : ''

  return {
    id,
    no: safeText(raw.no, id ? `PO-${id.slice(0, 8)}` : ''),
    supplierId: safeText(raw.supplierId),
    status: mapPoStatus(raw.status),
    currency: normalizeCurrency(raw.currency),
    expectedAt: firstExpected || safeText(raw.updatedAt).slice(0, 10),
    createdBy: safeText(raw.createdBy),
    createdAt: safeText(raw.createdAt ?? raw.updatedAt).slice(0, 10),
  }
}

function mapShipmentEntity(raw: Record<string, unknown>, fallbackId = ''): Shipment {
  const id = safeText(raw.id, fallbackId)

  return {
    id,
    no: safeText(raw.no, id ? `FM-${id.slice(0, 8)}` : ''),
    carrierId: safeText(raw.carrierId),
    warehouseFrom: safeText(raw.originWarehouseId ?? raw.warehouseFrom),
    warehouseTo: safeText(raw.destinationWarehouseId ?? raw.warehouseTo),
    status: safeText(raw.status),
    departedAt: typeof raw.departedAt === 'string' ? raw.departedAt : null,
    arrivedAt: typeof raw.arrivedAt === 'string' ? raw.arrivedAt : null,
  }
}

function mapSalesOrderEntity(raw: Record<string, unknown>, fallbackId = ''): SalesOrder {
  const id = safeText(raw.id, fallbackId)
  const refundObj = isRecord(raw.refund) ? raw.refund : null
  const rawLines = Array.isArray(raw.lines) ? raw.lines.filter(isRecord) : []
  const firstUnitPrice = rawLines.length > 0 && isRecord(rawLines[0].unitPrice) ? rawLines[0].unitPrice : null
  const currency = normalizeCurrency(refundObj?.currency ?? firstUnitPrice?.currency ?? raw.currency, 'USD')
  const fulfillmentRaw = safeText(raw.fulfillment, 'FBM')

  const fulfillment: SalesOrder['fulfillment'] = fulfillmentRaw === 'FBA' || fulfillmentRaw === 'Merchant'
    ? fulfillmentRaw
    : 'FBM'

  return {
    id,
    storeId: safeText(raw.storeId),
    orderNo: safeText(raw.orderNo, id),
    orderedAt: safeText(raw.orderedAt),
    buyerRef: safeText(raw.buyerName ?? raw.buyerRef),
    status: safeText(raw.status),
    currency,
    fulfillment,
    warehouseId: safeText(raw.warehouseId),
    carrierName: safeText(raw.carrierName),
    trackingNo: safeText(raw.trackingNo),
    shippedAt: typeof raw.shippedAt === 'string' ? raw.shippedAt : null,
    refund: moneyMinor(raw.refund),
  }
}

function mapSalesReturnEntity(raw: Record<string, unknown>, fallbackId = ''): SalesReturn {
  const id = safeText(raw.returnId ?? raw.id, fallbackId)

  return {
    id,
    storeId: safeText(raw.storeId),
    orderId: safeText(raw.orderId),
    amount: moneyMinor(raw.amount),
    currency: normalizeCurrency(raw.currency, 'USD'),
    postedAt: safeText(raw.disposedAt ?? raw.createdAt ?? raw.updatedAt),
    status: safeText(raw.status),
  }
}

function isPurchaseOrderTargetType(rawTargetType: unknown): boolean {
  const value = safeText(rawTargetType).toLowerCase()

  return value === 'purchaseorder' || value === 'purchase_order'
}

async function decidePurchaseOrderApproval(id: string, decision: 'approve' | 'reject'): Promise<PurchaseOrder> {
  const approvals = (await fetchAllPages('/api/v1/approvals')).filter(isRecord)

  const pendingStates = new Set(['pending', 'awaiting_initiator'])

  const matched = approvals.find(
    item => safeText(item.targetId) === id
      && isPurchaseOrderTargetType(item.targetType)
      && pendingStates.has(safeText(item.status)),
  ) ?? approvals.find(
    item => safeText(item.targetId) === id && pendingStates.has(safeText(item.status)),
  )

  if (!matched)
    throw new FlowError(`未找到采购单 ${id} 的待审批记录`, { code: 'NOT_FOUND', status: 404 })

  const approvalId = safeText(matched.id)
  const approvalStatus = safeText(matched.status)
  const payloadHash = safeText(matched.payloadHash)

  if (approvalStatus === 'awaiting_initiator') {
    if (decision === 'approve') {
      const confirmBody: Record<string, unknown> = { comment: '' }
      if (payloadHash)
        confirmBody.payloadHash = payloadHash

      await httpRequest<unknown>(
        'POST',
        `/api/v1/approvals/${encodeURIComponent(approvalId)}/initiator-confirm`,
        { body: confirmBody },
      )
    }
    else {
      await httpRequest<unknown>(
        'POST',
        `/api/v1/approvals/${encodeURIComponent(approvalId)}/withdraw`,
        { body: {} },
      )
    }
  }
  else {
    const decideBody: Record<string, unknown> = {
      decision,
      comment: '',
    }

    if (payloadHash)
      decideBody.payloadHash = payloadHash

    await httpRequest<unknown>(
      'POST',
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
      { body: decideBody },
    )
  }

  const latestPo = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(id)}`)

  return mapPurchaseOrderEntity(isRecord(latestPo) ? latestPo : {}, id)
}

// 真实接口: POST /api/v1/procurement/orders/{id}/submit
export async function submitPurchaseOrder(id: string): Promise<PurchaseOrder> {
  if (isRealModule('proc')) {
    const current = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(id)}`)
    const currentObj = isRecord(current) ? current : {}
    const expectedVersion = safeNumber(currentObj.version, 0)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/procurement/orders/${encodeURIComponent(id)}/submit`,
      {
        body: { expectedVersion },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapPurchaseOrderEntity({ ...currentObj, ...result, id }, id)
  }

  await delay()

  const actor = assertPermission('purchase_order:submit')

  return database().submitPurchase(id, actor)
}

// 真实接口(契约 #3-#4): GET /api/v1/approvals -> POST /api/v1/approvals/{approvalId}/initiator-confirm | /decide
export async function approvePurchaseOrder(id: string): Promise<PurchaseOrder> {
  if (isRealModule('proc'))
    return decidePurchaseOrderApproval(id, 'approve')

  await delay()

  const actor = assertPermission('purchase_order:approve')

  return database().approvePurchase(id, actor)
}

// 真实接口(契约 #3-#4): GET /api/v1/approvals -> POST /api/v1/approvals/{approvalId}/withdraw | /decide
export async function rejectPurchaseOrder(id: string): Promise<PurchaseOrder> {
  if (isRealModule('proc'))
    return decidePurchaseOrderApproval(id, 'reject')

  await delay()

  const actor = assertPermission('purchase_order:approve')

  return database().rejectPurchase(id, actor)
}

// 真实接口: POST /api/v1/procurement/receipts
export async function receivePurchaseOrder(id: string, warehouseId: string): Promise<{ purchaseOrder: PurchaseOrder; receiptId: string }> {
  if (isRealModule('proc')) {
    const currentRaw = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(id)}`)
    const currentPo = isRecord(currentRaw) ? currentRaw : {}
    const expectedVersion = safeNumber(currentPo.version, 0)
    const rawLines = Array.isArray(currentPo.lines) ? currentPo.lines.filter(isRecord) : []

    const orderedBySku = new Map<string, number>()
    for (const line of rawLines) {
      const sku = safeText(line.internalSku)
      const qty = safeNumber(line.qty, 0)
      if (sku && qty > 0)
        orderedBySku.set(sku, (orderedBySku.get(sku) ?? 0) + qty)
    }

    const receivedBySku = new Map<string, number>()
    if (canAttemptAuxRead('purchase_receipt:read')) {
      try {
        const existingReceipts = await fetchAllPages('/api/v1/procurement/receipts', { q: id })
        for (const receipt of existingReceipts) {
          if (!isRecord(receipt) || safeText(receipt.poId) !== id || safeText(receipt.status) !== 'confirmed')
            continue

          const rLines = Array.isArray(receipt.lines) ? receipt.lines.filter(isRecord) : []
          for (const rLine of rLines) {
            const sku = safeText(rLine.internalSku)
            const qty = safeNumber(rLine.qty, 0)
            if (sku && qty > 0)
              receivedBySku.set(sku, (receivedBySku.get(sku) ?? 0) + qty)
          }
        }
      }
      catch {
        // 无收货列表读权限时直接按 PO 全量提交，由后端校验余量
      }
    }

    const receiptLines: Array<{ internalSku: string; qty: number }> = []
    for (const [sku, orderedQty] of orderedBySku.entries()) {
      const remaining = orderedQty - (receivedBySku.get(sku) ?? 0)
      if (remaining > 0)
        receiptLines.push({ internalSku: sku, qty: remaining })
    }

    if (receiptLines.length === 0)
      throw new FlowError('采购单已全部收货')

    const createdRaw = await httpRequest<unknown>('POST', '/api/v1/procurement/receipts', {
      body: {
        poId: id,
        warehouseId,
        purchaseOrderExpectedVersion: expectedVersion,
        occurredAt: new Date().toISOString(),
        lines: receiptLines,
      },
    })

    const created = isRecord(createdRaw) ? createdRaw : {}
    const latestPoRaw = await httpRequest<unknown>('GET', `/api/v1/procurement/orders/${encodeURIComponent(id)}`)

    return {
      purchaseOrder: mapPurchaseOrderEntity(isRecord(latestPoRaw) ? latestPoRaw : currentPo, id),
      receiptId: safeText(created.id),
    }
  }

  await delay()

  const actor = assertPermission('purchase_receipt:submit')

  return database().receivePurchase(id, warehouseId, actor)
}

// 真实接口: POST /api/v1/logistics/shipments/{id}/depart
export async function departShipment(id: string): Promise<Shipment> {
  if (isRealModule('logi')) {
    const currentRaw = await httpRequest<unknown>('GET', `/api/v1/logistics/shipments/${encodeURIComponent(id)}`)
    const current = isRecord(currentRaw) ? currentRaw : {}
    const expectedVersion = safeNumber(current.version, 0)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/logistics/shipments/${encodeURIComponent(id)}/depart`,
      {
        body: {
          expectedVersion,
          occurredAt: new Date().toISOString(),
        },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapShipmentEntity({ ...current, ...result, id }, id)
  }

  await delay()

  const actor = assertPermission('shipment:write')

  return database().departFirstMile(id, actor)
}

// 真实接口: POST /api/v1/logistics/shipments/{id}/arrive
export async function arriveShipment(id: string): Promise<Shipment> {
  if (isRealModule('logi')) {
    const currentRaw = await httpRequest<unknown>('GET', `/api/v1/logistics/shipments/${encodeURIComponent(id)}`)
    const current = isRecord(currentRaw) ? currentRaw : {}
    const expectedVersion = safeNumber(current.version, 0)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/logistics/shipments/${encodeURIComponent(id)}/arrive`,
      {
        body: {
          expectedVersion,
          occurredAt: new Date().toISOString(),
        },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapShipmentEntity({ ...current, ...result, id }, id)
  }

  await delay()

  const actor = assertPermission('shipment:write')

  return database().arriveFirstMile(id, actor)
}

// 真实接口: POST /api/v1/sales/orders/{id}/ship
export async function shipSalesOrder(id: string): Promise<SalesOrder> {
  if (isRealModule('sales')) {
    const currentRaw = await httpRequest<unknown>('GET', `/api/v1/sales/orders/${encodeURIComponent(id)}`)
    const current = isRecord(currentRaw) ? currentRaw : {}
    const expectedVersion = safeNumber(current.version, 0)

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/sales/orders/${encodeURIComponent(id)}/ship`,
      {
        body: {
          expectedVersion,
          occurredAt: new Date().toISOString(),
        },
      },
    )

    const result = isRecord(payload) ? payload : {}

    return mapSalesOrderEntity({ ...current, ...result, id }, id)
  }

  await delay()

  const actor = assertPermission('delivery_note:submit')

  return database().shipOrder(id, actor)
}

// 真实接口: POST /api/v1/sales/orders/ship
export async function shipSalesOrders(ids: string[]): Promise<string[]> {
  if (isRealModule('sales')) {
    if (ids.length === 0)
      return []

    const failed: string[] = []
    const orderItems: Array<{ id: string; expectedVersion: number }> = []

    await Promise.all(
      ids.map(async id => {
        try {
          const detailRaw = await httpRequest<unknown>('GET', `/api/v1/sales/orders/${encodeURIComponent(id)}`)
          const detail = isRecord(detailRaw) ? detailRaw : {}

          orderItems.push({
            id,
            expectedVersion: safeNumber(detail.version, 0),
          })
        }
        catch (error) {
          failed.push(error instanceof Error ? error.message : id)
        }
      }),
    )

    if (orderItems.length === 0)
      return failed

    try {
      await httpRequest<unknown>('POST', '/api/v1/sales/orders/ship', {
        body: {
          orders: orderItems,
          occurredAt: new Date().toISOString(),
        },
      })
    }
    catch (error) {
      failed.push(error instanceof Error ? error.message : '批量发货失败')
    }

    return failed
  }

  await delay()

  const actor = assertPermission('delivery_note:submit')
  const failed: string[] = []

  for (const id of ids) {
    try {
      database().shipOrder(id, actor)
    }
    catch (error) {
      failed.push(error instanceof Error ? error.message : id)
    }
  }

  return failed
}

// 真实接口: POST /api/v1/sales/returns/{id}/dispose
export async function disposeSalesReturn(id: string, disposition: 'restock' | 'scrap'): Promise<SalesReturn> {
  if (isRealModule('sales')) {
    const returns = (await fetchAllPages('/api/v1/sales/returns')).filter(isRecord)
    const matched = returns.find(item => safeText(item.id) === id)
    if (!matched)
      throw new FlowError(`找不到销售退货: ${id}`, { code: 'NOT_FOUND', status: 404 })

    const expectedVersion = safeNumber(matched.version, 1)
    let warehouseId = safeText(matched.warehouseId)

    if (disposition === 'restock' && !warehouseId) {
      const orderId = safeText(matched.orderId)
      if (orderId) {
        try {
          const orderRaw = await httpRequest<unknown>('GET', `/api/v1/sales/orders/${encodeURIComponent(orderId)}`)
          if (isRecord(orderRaw))
            warehouseId = safeText(orderRaw.warehouseId)
        }
        catch {
          // 忽略订单查询错误，由后端校验仓库字段
        }
      }
    }

    const body: Record<string, unknown> = {
      expectedVersion,
      disposition,
      occurredAt: new Date().toISOString(),
    }

    if (disposition === 'restock' && warehouseId)
      body.warehouseId = warehouseId

    const payload = await httpRequest<unknown>(
      'POST',
      `/api/v1/sales/returns/${encodeURIComponent(id)}/dispose`,
      { body },
    )

    const result = isRecord(payload) ? payload : {}

    return mapSalesReturnEntity({ ...matched, ...result, id }, id)
  }

  await delay()

  const actor = assertPermission(disposition === 'restock' ? 'purchase_receipt:submit' : 'delivery_note:write')

  return database().disposeReturn(id, disposition, actor)
}

// 真实接口: POST /api/v1/sales/orders/{id}/returns (+ dispose)
export async function registerSalesReturn(orderId: string, disposition: 'restock' | 'scrap'): Promise<SalesReturn> {
  if (isRealModule('sales')) {
    const orderRaw = await httpRequest<unknown>('GET', `/api/v1/sales/orders/${encodeURIComponent(orderId)}`)
    const order = isRecord(orderRaw) ? orderRaw : {}
    const expectedVersion = safeNumber(order.version, 0)
    const orderWarehouseId = safeText(order.warehouseId)
    const rawLines = Array.isArray(order.lines) ? order.lines.filter(isRecord) : []

    const qtyBySku = new Map<string, number>()
    for (const line of rawLines) {
      const sku = safeText(line.internalSku)
      const qty = safeNumber(line.qty, 0)
      if (sku && qty > 0)
        qtyBySku.set(sku, (qtyBySku.get(sku) ?? 0) + qty)
    }

    const lines = [...qtyBySku.entries()].map(([internalSku, qty]) => ({ internalSku, qty }))
    if (lines.length === 0)
      throw new FlowError('销售订单缺少可退货明细行')

    const createdRaw = await httpRequest<unknown>(
      'POST',
      `/api/v1/sales/orders/${encodeURIComponent(orderId)}/returns`,
      {
        body: {
          expectedVersion,
          lines,
        },
      },
    )

    const created = isRecord(createdRaw) ? createdRaw : {}
    const returnId = safeText(created.returnId ?? created.id)
    const returnVersion = safeNumber(created.returnVersion ?? created.version, 1)

    if (!returnId)
      return mapSalesReturnEntity(created)

    const disposeBody: Record<string, unknown> = {
      expectedVersion: returnVersion,
      disposition,
      occurredAt: new Date().toISOString(),
    }

    if (disposition === 'restock' && orderWarehouseId)
      disposeBody.warehouseId = orderWarehouseId

    const disposedRaw = await httpRequest<unknown>(
      'POST',
      `/api/v1/sales/returns/${encodeURIComponent(returnId)}/dispose`,
      { body: disposeBody },
    )

    const disposed = isRecord(disposedRaw) ? disposedRaw : {}

    return mapSalesReturnEntity({ ...created, ...disposed, returnId }, returnId)
  }

  await delay()

  const actor = assertPermission(disposition === 'restock' ? 'purchase_receipt:submit' : 'delivery_note:write')

  return database().registerReturn(orderId, disposition, actor)
}

export interface SuggestionDraft {
  title: string
  summary: string
  amount: string
  currency: CurrencyCode
  storeId: string | null
  targetType: string
  targetId: string
}

// 真实接口(契约 #10): 统一复用 agent-module.ts -> POST /api/v1/agent/suggestions，禁止再发 POST /api/v1/approvals。
export async function submitAgentSuggestion(input: SuggestionDraft): Promise<ApprovalEntity> {
  return submitBoundAgentSuggestion(input)
}
