"use client"

import { useMemo } from "react"
import type { UseCaseTemplate } from "@/lib/use-case-templates"
import type { Agent } from "@/lib/types/agent"
import { getAgentAvatarUri } from "@/lib/agent-avatar"
import { cn } from "@/lib/utils"

interface UseCaseCardProps {
  template: UseCaseTemplate
  catalog: Agent[]
  onClick: () => void
  disabled?: boolean
  /** Shown on the card, which is then disabled. */
  unavailableReason?: string
}

export function UseCaseCard({ template, catalog, onClick, disabled: busy, unavailableReason }: UseCaseCardProps) {
  const disabled = busy || unavailableReason !== undefined
  const { icon: Icon, title, description, agents, tag } = template

  const resolvedAvatars = useMemo(() => {
    const idMap = new Map(catalog.map((a) => [a.agent_id, a]))
    const nameMap = new Map(catalog.map((a) => [a.name.toLowerCase(), a]))
    return agents.map((ta) => {
      const found = idMap.get(ta.agentId) ?? nameMap.get(ta.agentName.toLowerCase())
      const iconUrl = found?.icon_url || getAgentAvatarUri(found?.agent_id ?? ta.agentId)
      return { ...ta, iconUrl }
    })
  }, [agents, catalog])

  return (
    <button
      type="button"
      onClick={disabled ? undefined : onClick}
      disabled={disabled}
      className={cn(
        // Clip, not hidden: a hidden overflow lets the aspect ratio make the card shorter than its text.
        "relative overflow-clip rounded-[18px] p-6 text-left cursor-pointer",
        "aspect-[5/3] flex flex-col",
        "border bg-card transition-colors hover:bg-accent",
        "disabled:opacity-50 disabled:cursor-not-allowed disabled:pointer-events-none",
      )}
    >
      {/* "New" corner tag */}
      {tag === "new" && (
        <span className="absolute -top-px -right-px z-10 rounded-bl-[10px] rounded-tr-[17px] border-b border-l bg-secondary px-2.5 py-1 text-[9px] font-bold uppercase tracking-wider text-secondary-foreground">
          New
        </span>
      )}

      {/* Top: Icon + Title */}
      <div className="flex items-center gap-3">
        <div className="flex h-[38px] w-[38px] shrink-0 items-center justify-center rounded-[11px] bg-secondary">
          <Icon className="h-[19px] w-[19px]" />
        </div>
        <span className="text-[15px] font-bold leading-tight text-foreground">
          {title}
        </span>
      </div>

      {/* Spacer */}
      <div className="flex-1" />

      {/* Middle: Description */}
      <p className="line-clamp-2 text-[13px] leading-relaxed text-muted-foreground">
        {unavailableReason ?? description}
      </p>

      {/* Spacer */}
      <div className="flex-1" />

      {/* Bottom: Agent avatars */}
      <div className="flex items-center gap-2.5">
        <div className="flex">
          {resolvedAvatars.map((agent, i) => (
            <div
              key={agent.agentId}
              className={cn(
                "flex h-8 w-8 items-center justify-center rounded-full border-[2.5px] border-card",
                i > 0 && "-ml-2",
              )}
            >
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                src={agent.iconUrl}
                alt={agent.agentName}
                className="h-full w-full rounded-full object-cover"
              />
            </div>
          ))}
        </div>
        <span className="text-[11px] text-muted-foreground">
          {agents.length} {agents.length === 1 ? "agent" : "agents"}
        </span>
      </div>
    </button>
  )
}
