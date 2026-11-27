import { defineStore } from 'pinia'
import { isRealModule } from '@/api/http'
import { setRealPermissionSnapshot } from '@/api/mock-client'
import type { EffectivePermission, PermissionSubject, TemporaryGrant, UserPermissionOverride } from '@/types/foundation'
import { computeEffectivePermissions, narrowAiPermissions } from '@/utils/permission-engine'

const OVERRIDE_KEY = 'crosserp-permission-overrides'

function readOverrides<T>(key: string): T[] {
  if (typeof sessionStorage === 'undefined')
    return []
  try {
    return JSON.parse(sessionStorage.getItem(key) ?? '[]') as T[]
  }
  catch {
    return []
  }
}

export const usePermissionStore = defineStore('permissions', {
  state: () => ({
    overrides: readOverrides<UserPermissionOverride>(OVERRIDE_KEY),
    temporaryGrants: [] as TemporaryGrant[],
    aiNarrowing: {} as Record<string, string[]>,
    realPermissions: null as string[] | null,
  }),
  getters: {
    effective: state => (subject: PermissionSubject): EffectivePermission[] => {
      const base = computeEffectivePermissions({
        ...subject,
        overrides: state.overrides,
        temporaryGrants: state.temporaryGrants,
      })

      if (state.realPermissions === null) {
        if (isRealModule('auth')) {
          return base.map(item => ({
            ...item,
            allowed: false,
            sources: [],
            deniedBy: ['服务端权限未就绪'],
          }))
        }

        return base
      }

      const allowedSet = new Set(state.realPermissions)

      const mapped = base.map(item => ({
        ...item,
        allowed: allowedSet.has(item.permissionKey),
        sources: allowedSet.has(item.permissionKey) ? ['服务端真实权限'] : [],
        deniedBy: allowedSet.has(item.permissionKey) ? [] : ['服务端未授予'],
      }))

      const existingKeys = new Set(mapped.map(item => item.permissionKey))
      for (const permissionKey of allowedSet) {
        if (!existingKeys.has(permissionKey)) {
          mapped.push({
            permissionKey,
            allowed: true,
            sources: ['服务端真实权限'],
            deniedBy: [],
            dataScopes: [],
          })
        }
      }

      return mapped
    },
  },
  actions: {
    setServerPermissions(keys: string[] | null) {
      this.realPermissions = keys === null ? null : [...keys]
      setRealPermissionSnapshot(this.realPermissions)
    },
    resetRealSession() {
      this.realPermissions = null
      this.temporaryGrants = []
      this.aiNarrowing = {}
      setRealPermissionSnapshot(null)
    },
    saveOverride(override: UserPermissionOverride) {
      this.overrides = [...this.overrides.filter(item => item.id !== override.id), override]
      if (typeof sessionStorage !== 'undefined')
        sessionStorage.setItem(OVERRIDE_KEY, JSON.stringify(this.overrides))
    },
    clearExpired(now = Date.now()) {
      this.temporaryGrants = this.temporaryGrants.filter(item => !item.expiresAt || Date.parse(item.expiresAt) > now)
    },
    aiEffective(subject: PermissionSubject, agentId?: string) {
      return narrowAiPermissions(this.effective(subject), agentId ? this.aiNarrowing[agentId] : undefined)
    },
  },
})
