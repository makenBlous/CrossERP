import type { Router } from 'vue-router'
import type { AgentUiAction } from '@/agent/adapter'
import { usePageContext } from '@/composables/usePageContext'

export interface CopilotHandoffPayload {
  threadId: string
  model: string
  bubbles: Array<Record<string, unknown>>
  nonce: number
}

export interface FormPrefillPayload {
  formTarget: string
  fields: Record<string, unknown>
  nonce: number
}

const drawerOpen = ref(false)
const handoffPayload = ref<CopilotHandoffPayload | null>(null)
const pendingFormPrefill = ref<FormPrefillPayload | null>(null)
const refreshSignal = ref(0)
const lastNavBanner = ref('')

function isSafeInternalHref(href: string): boolean {
  return href.startsWith('/') && !href.startsWith('//') && !href.includes('..')
}

export function useAgentUiBridge() {
  const pageContext = usePageContext()

  function triggerUiAction(
    router: Router,
    currentPath: string,
    action: AgentUiAction,
    handoff?: { threadId: string; model: string; bubbles: Array<Record<string, unknown>> },
  ) {
    if (!action.href || !isSafeInternalHref(action.href))
      return

    if (action.selectedId)
      pageContext.setSelected(action.selectedId)

    if (action.type === 'open_form' && action.formTarget) {
      pendingFormPrefill.value = {
        formTarget: action.formTarget,
        fields: action.fields ?? {},
        nonce: Date.now(),
      }
    }

    refreshSignal.value += 1
    if (action.title)
      lastNavBanner.value = action.title

    const targetPath = action.href.split('?')[0] ?? '/'
    if (currentPath === '/agent/chat' && targetPath !== '/agent/chat' && handoff) {
      handoffPayload.value = {
        threadId: handoff.threadId,
        model: handoff.model,
        bubbles: handoff.bubbles.map(item => ({ ...item })),
        nonce: Date.now(),
      }
      drawerOpen.value = true
    }

    router.push(action.href)
  }

  function navigateWithAssistant(
    router: Router,
    currentPath: string,
    href: string,
    title?: string,
    handoff?: { threadId: string; model: string; bubbles: Array<Record<string, unknown>> },
  ) {
    triggerUiAction(router, currentPath, {
      type: 'navigate',
      href,
      title,
    }, handoff)
  }

  function clearPendingPrefill() {
    pendingFormPrefill.value = null
  }

  function consumeHandoff(): CopilotHandoffPayload | null {
    const val = handoffPayload.value

    handoffPayload.value = null

    return val
  }

  function bumpRefresh() {
    refreshSignal.value += 1
  }

  return {
    drawerOpen,
    handoffPayload,
    pendingFormPrefill,
    refreshSignal,
    lastNavBanner,
    bumpRefresh,
    triggerUiAction,
    navigateWithAssistant,
    clearPendingPrefill,
    consumeHandoff,
  }
}
