/**
 * 静态原型的数据出口。
 * 页面只调用 src/api 下的函数。以后把函数体换成请求 /api/v1，返回类型保持不变。
 */
import { toRaw } from 'vue'
import { FlowError } from '@/mocks/services/errors'
import { useMockDbStore } from '@/stores/mockdb'
import { usePermissionStore } from '@/stores/permissions'
import { useSessionStore } from '@/stores/session'
import type { Actor } from '@/types/entities'
import { type AppAction, can } from '@/utils/permission'
import { effectivePermission, roleSubject } from '@/utils/permission-engine'

interface PermissionStoreSnapshotLike {
  realPermissions?: readonly string[] | null
}

let realPermissionSnapshot: ReadonlySet<string> | null = null

/** 绑定或清空真实模式下的有效权限快照；传 null 时回退到演示角色引擎。 */
export function setRealPermissionSnapshot(permissions: readonly string[] | null): void {
  realPermissionSnapshot = permissions === null ? null : new Set(permissions)
}

/** 读取当前已绑定的真实权限快照。 */
export function getRealPermissionSnapshot(): ReadonlySet<string> | null {
  return realPermissionSnapshot
}

function resolveRealPermissionSet(): ReadonlySet<string> | null {
  if (realPermissionSnapshot !== null)
    return realPermissionSnapshot

  const permissionStore = usePermissionStore() as unknown as PermissionStoreSnapshotLike
  if (Array.isArray(permissionStore.realPermissions))
    return new Set(permissionStore.realPermissions)

  return null
}

export function delay(ms = 160) {
  return new Promise<void>(resolve => {
    setTimeout(resolve, ms)
  })
}

export function readMock<T>(data: T): Promise<T> {
  return delay().then(() => cloneMock(data))
}

// 服务层可能返回包含 Pinia 响应式代理的对象，structuredClone 无法复制代理，回退为 JSON 深拷贝（mock 数据本身按 JSON 持久化）。
function cloneMock<T>(data: T): T {
  try {
    return structuredClone(toRaw(data))
  }
  catch {
    return data === undefined ? data : JSON.parse(JSON.stringify(toRaw(data))) as T
  }
}

export function currentActor(): Actor & { id: string } {
  const session = useSessionStore()

  return {
    userId: session.userId,
    id: session.userId,
    name: session.displayName,
    role: session.role,
    at: new Date().toISOString(),
  }
}

export function assertCan(action: AppAction) {
  const actor = currentActor()

  if (!can(actor.role, action))
    throw new FlowError('当前角色不能执行这个操作')

  return actor
}

/** 服务层统一权限入口：显式拒绝优先，不能依赖页面上的视觉隐藏。 */
export function assertPermission(permissionKey: string) {
  const realPermissions = resolveRealPermissionSet()
  if (realPermissions !== null) {
    if (!realPermissions.has(permissionKey))
      throw new FlowError(`当前用户没有权限：${permissionKey}`, { code: 'PERMISSION_DENIED', status: 403 })

    return currentActor()
  }

  const session = useSessionStore()
  const result = effectivePermission(roleSubject(session.role, session.userId), permissionKey)
  if (!result.allowed)
    throw new FlowError(`当前用户没有权限：${permissionKey}`)

  return currentActor()
}

export function canPermission(permissionKey: string) {
  const realPermissions = resolveRealPermissionSet()
  if (realPermissions !== null)
    return realPermissions.has(permissionKey)

  const session = useSessionStore()

  return effectivePermission(roleSubject(session.role, session.userId), permissionKey).allowed
}

export function database() {
  return useMockDbStore()
}
