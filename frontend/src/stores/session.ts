import { defineStore } from 'pinia'
import {
  abortAllPendingRequests,
  httpRequest,
  isRealModule,
  registerUnauthorizedHandler,
  setCsrfTokenCache,
} from '@/api/http'
import { roleTemplates } from '@/config/permissions'
import { FlowError } from '@/mocks/services/errors'
import { usePermissionStore } from '@/stores/permissions'
import type { Role } from '@/types/domain'

const AUTH_KEY = 'crosserp-auth'
const ROLE_KEY = 'crosserp-role'
const NAME_KEY = 'crosserp-name'

const legacyRoles: Role[] = ['admin', 'operator', 'finance', 'viewer', 'auditor']
const roles: Role[] = [...legacyRoles, ...roleTemplates.map(item => item.id as Role)]

export interface MeDataScope {
  entity: string
  scopes: string[]
  filters: Record<string, unknown>
}

export interface MePayload {
  userId: string
  displayName: string
  roles: string[]
  permissions: string[]
  dataScopes: MeDataScope[]
  fieldPolicies: unknown[]
  aiMode: string
  locale: string
  timezone: string
  baseCurrency: string
  csrfToken?: string | null
}

/**
 * 每个演示角色对应一个独立的演示用户身份。
 * 审批的「提交人 ≠ 审批人」规则按这个身份判断，所以切换角色就等于换了一个人。
 */
export const demoIdentities: Record<Role, { id: string; name: string }> = {
  admin: { id: 'demo-admin', name: '演示管理员' },
  operator: { id: 'demo-operator', name: '演示运营' },
  finance: { id: 'demo-finance', name: '演示财务' },
  viewer: { id: 'demo-viewer', name: '演示只读' },
  auditor: { id: 'demo-auditor', name: '演示审计' },
  owner_manager: { id: 'demo-owner-manager', name: '演示老板/总经理' },
  operations_manager: { id: 'demo-operations-manager', name: '演示运营主管' },
  store_operator: { id: 'demo-store-operator', name: '演示店铺运营' },
  advertising: { id: 'demo-advertising', name: '演示广告投放' },
  product_developer: { id: 'demo-product-developer', name: '演示产品开发/选品' },
  purchaser: { id: 'demo-purchaser', name: '演示采购' },
  warehouse_logistics: { id: 'demo-warehouse-logistics', name: '演示仓储/物流' },
  customer_service: { id: 'demo-customer-service', name: '演示客服/售后' },
  accountant: { id: 'demo-accountant', name: '演示会计' },
  finance_manager: { id: 'demo-finance-manager', name: '演示财务主管' },
  cashier: { id: 'demo-cashier', name: '演示出纳' },
  hr_admin: { id: 'demo-hr-admin', name: '演示人事行政' },
  employee: { id: 'demo-employee', name: '演示普通员工' },
  department_manager: { id: 'demo-ops-manager', name: '演示运营主管' },
  auditor_template: { id: 'demo-auditor-template', name: '演示审计' },
  external_viewer: { id: 'demo-external-viewer', name: '演示只读/外部顾问' },
}

function readStorage(key: string) {
  if (typeof sessionStorage === 'undefined')
    return null

  return sessionStorage.getItem(key)
}

function writeStorage(key: string, value: string) {
  if (typeof sessionStorage === 'undefined')
    return

  sessionStorage.setItem(key, value)
}

function removeStorage(key: string) {
  if (typeof sessionStorage === 'undefined')
    return

  sessionStorage.removeItem(key)
}

function readRole(): Role {
  const stored = readStorage(ROLE_KEY)

  if (stored && roles.includes(stored as Role))
    return stored as Role

  return 'admin'
}

function readBaseUrl() {
  const baseUrl = import.meta.env?.BASE_URL

  return typeof baseUrl === 'string' && baseUrl.length > 0 ? baseUrl : '/'
}

/** 登录页地址。跟随 Vite base，子路径部署时不能写死根路径。 */
export function loginPageHref() {
  const base = readBaseUrl()

  return `${base.endsWith('/') ? base : `${base}/`}login`
}

function replaceWithLoginPage() {
  if (typeof window === 'undefined')
    return

  window.location.replace(loginPageHref())
}

let unauthorizedHandlerRegistered = false

function attachUnauthorizedHandler(onUnauthorized: () => void) {
  if (unauthorizedHandlerRegistered)
    return

  unauthorizedHandlerRegistered = true
  registerUnauthorizedHandler(onUnauthorized)
}

export const useSessionStore = defineStore('session', {
  state: () => ({
    isLoggedIn: isRealModule('auth') ? false : readStorage(AUTH_KEY) === '1',
    role: readRole(),

    // 登录框里输入的账号名，只用于展示；审批和审计使用角色对应的演示身份。
    loginName: isRealModule('auth') ? '' : (readStorage(NAME_KEY) || ''),
    realUserId: null as string | null,
    realDisplayName: '',
    realRoles: [] as Role[],
    dataScopes: [] as MeDataScope[],
    hydrated: false,
  }),
  getters: {
    userId: state => (state.realUserId && state.realUserId.length > 0 ? state.realUserId : demoIdentities[state.role].id),
    displayName: state => (state.realDisplayName.length > 0 ? state.realDisplayName : demoIdentities[state.role].name),
  },
  actions: {
    applyMePayload(me: MePayload) {
      attachUnauthorizedHandler(() => {
        this.clearRealSessionState()
        replaceWithLoginPage()
      })

      const validRoles = Array.isArray(me.roles)
        ? me.roles.filter((item): item is Role => roles.includes(item as Role))
        : []

      this.isLoggedIn = true
      this.realUserId = me.userId
      this.realDisplayName = me.displayName
      this.loginName = me.displayName
      this.realRoles = validRoles
      if (validRoles.length > 0)
        this.role = validRoles[0]
      this.dataScopes = Array.isArray(me.dataScopes) ? me.dataScopes : []
      this.hydrated = true

      setCsrfTokenCache(me.csrfToken ?? null)
      usePermissionStore().setServerPermissions(Array.isArray(me.permissions) ? me.permissions : [])
    },
    clearRealSessionState() {
      this.isLoggedIn = false
      this.realUserId = null
      this.realDisplayName = ''
      this.loginName = ''
      this.realRoles = []
      this.dataScopes = []
      this.hydrated = true

      removeStorage(AUTH_KEY)
      removeStorage(NAME_KEY)
      setCsrfTokenCache(null)
      usePermissionStore().resetRealSession()
    },
    async loginWithCredentials(username: string, password: string): Promise<void> {
      if (!isRealModule('auth')) {
        this.login(username)

        return
      }

      attachUnauthorizedHandler(() => {
        this.clearRealSessionState()
        replaceWithLoginPage()
      })
      abortAllPendingRequests()

      const me = await httpRequest<MePayload>('POST', '/api/v1/auth/login', {
        body: {
          username: username.trim(),
          password,
        },
        skipAuthRedirect: true,
      })

      this.applyMePayload(me)
    },
    async hydrateMe(): Promise<boolean> {
      if (!isRealModule('auth')) {
        this.hydrated = true

        return this.isLoggedIn
      }

      attachUnauthorizedHandler(() => {
        this.clearRealSessionState()
        replaceWithLoginPage()
      })

      try {
        const me = await httpRequest<MePayload>('GET', '/api/v1/auth/me', {
          skipAuthRedirect: true,
        })

        this.applyMePayload(me)

        return true
      }
      catch (error: unknown) {
        if (error instanceof FlowError && error.status === 401) {
          this.clearRealSessionState()

          return false
        }

        throw error
      }
    },
    login(name: string) {
      this.isLoggedIn = true
      this.loginName = name.trim()
      this.hydrated = true
      writeStorage(AUTH_KEY, '1')
      writeStorage(NAME_KEY, this.loginName)
      writeStorage(ROLE_KEY, this.role)
    },
    setRole(role: Role) {
      abortAllPendingRequests()

      if (isRealModule('auth')) {
        usePermissionStore().resetRealSession()
        this.role = role

        return
      }

      this.role = role
      writeStorage(ROLE_KEY, role)
    },
    async logout(): Promise<void> {
      abortAllPendingRequests()

      if (isRealModule('auth') && this.isLoggedIn) {
        try {
          await httpRequest('POST', '/api/v1/auth/logout', { skipAuthRedirect: true })
        }
        catch {
          // 会话已过期或网络异常时忽略登出接口错误，确保本地状态被彻底清理。
        }
      }

      this.clearRealSessionState()
      replaceWithLoginPage()
    },
  },
})

/** 注册全局 401 未授权处理器，供路由守卫在首次请求前挂载。 */
export function ensureUnauthorizedHandler() {
  attachUnauthorizedHandler(() => {
    const store = useSessionStore()

    store.clearRealSessionState()
    replaceWithLoginPage()
  })
}

export const sessionRoles = roles
