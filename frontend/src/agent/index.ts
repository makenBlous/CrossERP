import type { AgentAdapter, AgentPageContext, AgentPart } from '@/agent/adapter'
import { HttpAgentAdapter } from '@/agent/http-adapter'
import { MockAgentAdapter } from '@/agent/mock-adapter'
import { isRealModule } from '@/api/http'

export type { AgentAdapter, AgentCard, AgentPageContext, AgentPart } from '@/agent/adapter'
export { HttpAgentAdapter } from '@/agent/http-adapter'
export { MockAgentAdapter } from '@/agent/mock-adapter'

/**
 * 动态代理工厂：每次发送消息时检查 isRealModule('agent')，
 * 分别委派给 HttpAgentAdapter（真实 SSE/JSON 接口）或 MockAgentAdapter（本地演示数据）。
 * 严禁在适配器里计算金额；写操作只调用 submitAgentSuggestion 生成待审批记录。
 */
export function createAgentAdapter(): AgentAdapter {
  const mockAdapter = new MockAgentAdapter()
  const httpAdapter = new HttpAgentAdapter()

  return {
    sendMessage(context: AgentPageContext, message: string, emit: (part: AgentPart) => void): Promise<void> {
      const activeAdapter = isRealModule('agent') ? httpAdapter : mockAdapter

      return activeAdapter.sendMessage(context, message, emit)
    },
  }
}
