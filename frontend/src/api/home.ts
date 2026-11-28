import { fetchMyApprovals } from '@/api/approvals'
import { fetchMyDashboard, fetchMyTodos } from '@/api/dashboard'
import { isRealModule } from '@/api/http'
import { canPermission, currentActor } from '@/api/mock-client'
import { fetchScopedContext, fetchScopedExpenses, fetchScopedOrders } from '@/api/scoped-reads'
import type { ScopedContext } from '@/api/scoped-reads'
import type { ScopedExpense, ScopedOrder } from '@/mocks/services/scoped-reads'
import { useSessionStore } from '@/stores/session'
import type { ApprovalItem, DashboardPayload, TodoRow } from '@/types/domain'

export interface HomeApproval {
  id: string
  title: string
  summary: string
  submittedAt: string
  to: string
}

export interface HomePayload {
  actor: ReturnType<typeof currentActor>
  dashboard?: DashboardPayload
  tasks: TodoRow[]
  approvals: HomeApproval[]
  orders: ScopedOrder[]
  expenses: ScopedExpense[]
  scope?: ScopedContext
}

async function safely<T>(loader: () => Promise<T>, fallback: T): Promise<T> {
  try {
    return await loader()
  }
  catch {
    return fallback
  }
}

function toHomeApproval(item: ApprovalItem): HomeApproval {
  return {
    id: item.id,
    title: item.title,
    summary: item.summary,
    submittedAt: item.submittedAt,
    to: `/approvals/${item.id}`,
  }
}

function resolveRealActor(): ReturnType<typeof currentActor> {
  const session = useSessionStore()
  const userId = session.realUserId && session.realUserId.length > 0 ? session.realUserId : session.userId
  const name = session.realDisplayName.length > 0 ? session.realDisplayName : session.displayName
  const role = session.realRoles[0] ?? session.role

  return {
    userId,
    id: userId,
    name,
    role,
    at: new Date().toISOString(),
  }
}

function resolveRealScopeContext(actorId: string): ScopedContext | undefined {
  const session = useSessionStore()
  if (!Array.isArray(session.dataScopes) || session.dataScopes.length === 0)
    return undefined

  const pickScopes = (entities: readonly string[]) => session.dataScopes
    .filter(item => entities.includes(item.entity))
    .flatMap(item => item.scopes)

  const storeIds = session.dataScopes
    .flatMap(item => {
      const ids = item.filters?.storeIds

      return Array.isArray(ids) ? ids.map(String) : []
    })

  return {
    userId: actorId,
    dataScopes: {
      orders: pickScopes(['SalesOrder', 'Order']),
      expenses: pickScopes(['ExpenseClaim', 'Expense']),
      employees: pickScopes(['EmployeeRecord', 'Employee']),
    },
    shopsForSubject: [...new Set(storeIds)],
  }
}

/**
 * 首页只编排已有的权限 API。每个板块独立失败时会被隐藏，避免一个无权限接口阻塞整页。
 * 这里不读取员工档案等敏感接口，敏感字段由服务层裁剪后才允许进入页面。
 */
export async function fetchHome(): Promise<HomePayload> {
  const realHomeMode = isRealModule('auth') || isRealModule('dash')
  const actor = realHomeMode ? resolveRealActor() : currentActor()
  const reportReadable = canPermission('report:read')
  const approvalReadable = canPermission('approval:read')
  const orderReadable = canPermission('sales_order:read') && (!realHomeMode || isRealModule('sales'))
  const expenseReadable = canPermission('expense_claim:read') && (!realHomeMode || isRealModule('exp'))

  const [dashboard, tasks, approvals, orders, expenses, scope] = await Promise.all([
    reportReadable ? safely(() => fetchMyDashboard(), undefined) : Promise.resolve(undefined),
    safely(() => fetchMyTodos(), []),
    approvalReadable ? safely(() => fetchMyApprovals(), []) : Promise.resolve([]),
    orderReadable ? safely(() => fetchScopedOrders(), []) : Promise.resolve([]),
    expenseReadable ? safely(() => fetchScopedExpenses(), []) : Promise.resolve([]),
    realHomeMode
      ? Promise.resolve(resolveRealScopeContext(actor.userId))
      : safely(() => fetchScopedContext(), undefined),
  ])

  return {
    actor,
    dashboard,
    tasks,
    approvals: approvals.filter(item => item.status === 'pending').map(toHomeApproval),
    orders,
    expenses,
    scope,
  }
}
