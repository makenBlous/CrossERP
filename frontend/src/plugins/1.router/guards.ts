import type { Router } from 'vue-router'
import { isRealModule } from '@/api/http'
import { canRoleOpen, findPageByPath } from '@/config/pages'
import { useMockDbStore } from '@/stores/mockdb'
import { ensureUnauthorizedHandler, useSessionStore } from '@/stores/session'
import type { Role } from '@/types/domain'

export function setupGuards(router: Router) {
  let subscribed = false

  router.beforeEach(async to => {
    const session = useSessionStore()
    const realAuth = isRealModule('auth')

    if (realAuth) {
      ensureUnauthorizedHandler()
      if (!session.hydrated) {
        try {
          await session.hydrateMe()
        }
        catch {
          // 非 401 异常不伪装登录态，保持未登录状态交由后续路由判断处理。
        }
      }
    }

    if (!subscribed) {
      subscribed = true
      session.$subscribe((_mutation, state) => {
        const current = findPageByPath(router.currentRoute.value.path)
        if (!current || current.public)
          return

        if (realAuth) {
          if (!state.isLoggedIn)
            return

          const allowed = state.realRoles.length > 0
            ? state.realRoles.some(r => canRoleOpen(r as Role, current))
            : canRoleOpen(state.role as Role, current)

          if (!allowed)
            router.push('/not-authorized')

          return
        }

        if (!canRoleOpen(state.role as Role, current))
          router.push('/not-authorized')
      })
    }

    const page = findPageByPath(to.path)
    const isPublic = Boolean(to.meta.public || page?.public)

    if (isPublic) {
      if ((to.meta.unauthenticatedOnly || page?.unauthenticatedOnly) && session.isLoggedIn)
        return '/dashboard'

      return
    }

    if (!session.isLoggedIn) {
      return {
        path: '/login',
        query: to.fullPath === '/' || to.fullPath === '/dashboard' ? {} : { redirect: to.fullPath },
      }
    }

    if (page?.authenticated)
      return

    if (realAuth) {
      if (page && page.roles.length > 0) {
        const allowed = session.realRoles.length > 0
          ? session.realRoles.some(r => canRoleOpen(r, page))
          : canRoleOpen(session.role, page)

        if (!allowed)
          return '/not-authorized'
      }

      return
    }

    const override = useMockDbStore().db.roleOverrides?.find(item => item.role === session.role)

    if (page && (override?.hiddenGroups.includes(page.group ?? '') || override?.hiddenPageIds.includes(page.id)))
      return '/not-authorized'
    if (page && !canRoleOpen(session.role, page))
      return '/not-authorized'
  })
}
