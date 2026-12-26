'use client'

import Link from 'next/link'
import { useCachedAgentCatalog } from '@/hooks/room/useAgentCatalog'
import type { AgentDisplayProps } from '@/lib/selectors/conversation-types'
import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { AgentSourceBadge } from '@/components/agent-source-badge'
import { StatusIndicator } from '@/components/status-indicator'
import { cn } from '@/lib/utils'
import { routes } from '@/lib/routes'
import { isSystemAgent } from '@/lib/system-agents'
import type { ReactNode } from 'react'
import type { Agent } from '@/lib/types/agent'

interface AgentCardProps {
  messageId?: string
  agentName: string
  agentId?: string
  taskDescription: string
  display: AgentDisplayProps
  selected?: boolean
  interactive?: boolean
  onOpen?: (messageId: string) => void
  rightAction?: ReactNode
  agentSource?: 'cloud' | 'local' | 'hub'
  /** Single-line strip row: tighter padding, no task row, no card shimmer. */
  compact?: boolean
  /** Appended to status label in compact mode (e.g. artifact count). */
  statusSuffix?: string
  lifecycleStatus?: 'running' | 'awaiting_input' | 'completed' | 'failed' | 'canceled'
  /** The Agent's own reason for a failed call. */
  failureDetail?: string
}

function useAgentFromCatalog(agentId: string | undefined, agentName: string): Agent | undefined {
  const agents = useCachedAgentCatalog()
  if (agentId) return agents?.find(a => a.agent_id === agentId)

  const matchingAgents = agents?.filter(a => a.name === agentName)
  return matchingAgents?.length === 1 ? matchingAgents[0] : undefined
}

function AgentAvatar({
  avatarId,
  iconUrl,
  isRunning,
  compact,
}: {
  avatarId: string
  iconUrl?: string
  isRunning?: boolean
  compact?: boolean
}) {
  return (
    <div className={cn('shrink-0 relative', compact ? 'w-6 h-6' : 'w-8 h-8', isRunning && 'conversation-avatar-working')}>
      <div
        className="w-full h-full overflow-hidden rounded-[var(--chat-input-radius)] bg-secondary"
      >
        {iconUrl ? (
          <img
            src={iconUrl}
            alt=""
            className="w-full h-full object-cover"
            onError={(e) => {
              (e.currentTarget as HTMLImageElement).style.display = 'none'
              const fallback = (e.currentTarget as HTMLImageElement).nextElementSibling as HTMLImageElement | null
              if (fallback) fallback.style.display = 'block'
            }}
          />
        ) : null}
        <img
          src={getAgentAvatarUri(avatarId)}
          alt=""
          className="w-full h-full"
          style={{ display: iconUrl ? 'none' : 'block' }}
        />
      </div>
    </div>
  )
}

export function AgentCard({
  messageId,
  agentName,
  agentId,
  taskDescription,
  display,
  selected = false,
  interactive = true,
  onOpen,
  rightAction,
  agentSource,
  compact = false,
  statusSuffix,
  lifecycleStatus,
  failureDetail,
}: AgentCardProps) {
  const catalogAgent = useAgentFromCatalog(agentId, agentName)
  const avatarId = agentId ?? catalogAgent?.agent_id ?? agentName
  // Hybro's own parts are no agents with a page.
  const profileAgentId = isSystemAgent(avatarId) ? undefined : agentId ?? catalogAgent?.agent_id
  const iconUrl = catalogAgent?.icon_url || undefined

  const isRunning = display.tone === 'running'
  const canOpen = interactive && !!messageId && !!onOpen
  const className = cn(
    'conversation-agent-card relative border overflow-hidden',
    selected ? 'bg-secondary' : 'bg-card',
    compact && 'conversation-agent-card-compact shrink-0',
    canOpen && 'w-full text-left cursor-pointer transition-colors',
    canOpen && !selected && 'hover:bg-accent',
    !compact && isRunning && 'conversation-card-shimmer',
  )
  const content = (
    <div className={cn('relative z-[1]', canOpen && 'pointer-events-none')}>
      <div className={cn('flex items-center gap-2.5', compact && 'gap-2')}>
        {profileAgentId ? (
          <Link
            href={routes.agent(profileAgentId)}
            aria-label={`View ${agentName} profile`}
            className="pointer-events-auto block shrink-0 rounded-[var(--chat-input-radius)]"
          >
            <AgentAvatar avatarId={avatarId} iconUrl={iconUrl} isRunning={isRunning} compact={compact} />
          </Link>
        ) : (
          <AgentAvatar avatarId={avatarId} iconUrl={iconUrl} isRunning={isRunning} compact={compact} />
        )}
        {profileAgentId ? (
          <Link
            href={routes.agent(profileAgentId)}
            className="pointer-events-auto text-[13px] font-medium hover:underline"
            style={{ color: 'var(--conversation-text-primary)' }}
          >
            {agentName}
          </Link>
        ) : (
          <span
            className="text-[13px] font-medium"
            style={{ color: 'var(--conversation-text-primary)' }}
          >
            {agentName}
          </span>
        )}
        {agentSource != null && (
          <AgentSourceBadge
            source={agentSource}
            className="h-3.5 w-3.5"
          />
        )}
        <span
          className="conversation-agent-status ml-auto font-medium"
          role="status"
          aria-label={display.ariaLabel}
        >
          <StatusIndicator view={compact && statusSuffix ? { ...display, label: `${display.label} · ${statusSuffix}` } : display} />
        </span>
        {rightAction && (
          <span className="conversation-agent-card-action pointer-events-auto">
            {rightAction}
          </span>
        )}
      </div>
      {failureDetail && (
        <p
          className={cn('conversation-agent-failure-detail truncate text-[12px]', compact ? 'pl-8' : 'pl-[42px]')}
          style={{ color: 'var(--conversation-danger)' }}
          title={failureDetail}
        >
          {failureDetail}
        </p>
      )}
      {!compact && taskDescription && (
        <div className="conversation-agent-task-row flex items-start gap-1.5 pl-[42px]">
          <span className="text-sm leading-none mt-px shrink-0" style={{ color: 'var(--conversation-text-muted)' }}>&#x2514;</span>
          <span className="conversation-agent-task-text text-[13px] font-medium truncate" style={{ color: 'var(--conversation-text-primary)' }}>
            {taskDescription}
          </span>
        </div>
      )}
    </div>
  )

  return (
    <div
      data-call-id={messageId?.split(':').at(-1)}
      data-status={lifecycleStatus}
      data-selected={selected ? 'true' : undefined}
      className={className}
    >
      {canOpen && (
        <button
          type="button"
          aria-label={`${selected ? 'Close' : 'Open'} ${agentName} response`}
          className="absolute inset-0 z-0 w-full cursor-pointer rounded-[inherit] focus-visible:-outline-offset-2"
          onClick={() => onOpen?.(messageId!)}
        />
      )}
      {content}
    </div>
  )
}
