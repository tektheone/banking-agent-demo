import { useId, useState } from 'react'
import type { AgentCall } from '../api'

const AGENT_LABELS: Record<string, string> = {
  accounts: 'Accounts agent',
  transactions: 'Transactions agent',
  service: 'Service agent',
}

export function agentLabel(agent: string): string {
  return AGENT_LABELS[agent] ?? agent
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

function formatArguments(args: Record<string, unknown>): string {
  return Object.keys(args).length === 0 ? '(no arguments)' : JSON.stringify(args)
}

/** Collapsible list of which agents and tools the coordinator used to produce one answer. */
export function AgentPanel({ agents }: { agents: AgentCall[] }) {
  const [open, setOpen] = useState(false)
  const panelId = useId()
  const toolCount = agents.reduce((total, a) => total + a.tools.length, 0)

  return (
    <div className="agent-panel">
      <button
        type="button"
        className="agent-toggle"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((v) => !v)}
      >
        <span aria-hidden="true">{open ? '▾' : '▸'}</span> {plural(agents.length, 'agent')} ·{' '}
        {plural(toolCount, 'tool call')}
      </button>
      {open ? (
        <ul id={panelId} className="agent-list">
          {agents.map((call, index) => (
            <li key={`${call.agent}-${index}`}>
              <div className="agent-head">
                <strong>{agentLabel(call.agent)}</strong>
                <span className={call.ok ? 'badge ok' : 'badge fail'}>{call.ok ? 'ok' : 'failed'}</span>
              </div>
              <p className="agent-request">“{call.request}”</p>
              {call.tools.length === 0 ? (
                <p className="muted">No tools called.</p>
              ) : (
                <ul className="tool-list">
                  {call.tools.map((tool, toolIndex) => (
                    <li key={`${tool.tool}-${toolIndex}`}>
                      <code>{tool.tool}</code> <code className="args">{formatArguments(tool.arguments)}</code>{' '}
                      <span className={tool.ok ? 'badge ok' : 'badge fail'}>{tool.ok ? 'ok' : 'failed'}</span>
                    </li>
                  ))}
                </ul>
              )}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}
