import Link from 'next/link'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { StatusIndicator } from '@/components/status-indicator'
import { AGENT_STATUS, agentStatusKey } from '@/lib/agent-list-state'
import { memberName, type GroupRow } from '@/lib/group-rows'
import { routes } from '@/lib/routes'

/** The agents of a group. One that was removed has its id and no link. */
export function GroupMembers({ members }: { members: GroupRow['members'] }) {
  if (!members.length) return <p className="text-[13.5px] text-muted-foreground">No agents. Edit the group to add some.</p>
  return (
    <ul className="divide-y">
      {members.map(member => (
        <li key={member.id} className="group relative flex min-h-[46px] items-center gap-[11px] py-2 text-[13.5px]">
          <AgentAvatar agentId={member.id} icon={member.row?.agent.icon_url} />
          <div className="min-w-0 flex-1">
            {member.row
              // The link covers the whole row.
              ? <Link href={routes.agent(member.id)} className="block truncate underline-offset-[3px] group-hover:underline after:absolute after:inset-0">{memberName(member)}</Link>
              : <span className="block truncate text-muted-foreground">{memberName(member)}</span>}
            <span className="block truncate text-[13px] text-muted-foreground">{member.row ? member.row.agent.description : member.id}</span>
          </div>
          {member.row ? <StatusIndicator view={AGENT_STATUS[agentStatusKey(member.row.agent)]} className="shrink-0 gap-[7px] text-[13px]" /> : null}
        </li>
      ))}
    </ul>
  )
}
