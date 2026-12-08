import type { AgentTaskReceiptPhase, Execution } from '../types/automation'

export const agentTaskLabels: Record<AgentTaskReceiptPhase, string> = {
  unverified: 'Agent 结果未核实',
  queued: 'Agent 任务待领取',
  claimed: 'Agent 已领任务',
  completed: 'Agent 已报完成',
  failed: 'Agent 已报失败',
}

export function agentTaskPhase(execution: Execution): AgentTaskReceiptPhase | undefined {
  if (execution.action?.type !== 'agent.run' || execution.triggerType === 'simulation') return undefined
  const phase = execution.agentTaskReceipt?.phase
  if (phase && phase !== 'unverified' && Object.hasOwn(agentTaskLabels, phase)) return phase
  // A legacy Core didn't project a phase. Its successful action only created a task.
  return execution.status === 'succeeded' || execution.status === 'success' ? 'unverified' : undefined
}
