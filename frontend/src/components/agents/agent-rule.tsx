'use client'

import Link from 'next/link'
import { LoadError } from '@/components/load-error'
import { Skeleton } from '@/components/ui/skeleton'
import { useRules } from '@/hooks/useRules'
import type { RuleAnswer } from '@/lib/api/rules'
import { routes } from '@/lib/routes'
import { agentRuleText, appliedAnswer } from '@/lib/rules'

const LINK = 'text-link underline-offset-[3px] hover:underline'
const SHORT: Record<RuleAnswer, string> = { ask: 'Asks you first', deny: 'Denies every message', allow: 'Allows every message' }

/** The section "Rule" of an agent's page. After a failed read it shows no older rule: that could read as "through". */
export function AgentRule({ agentId }: { agentId: string }) {
  const { data, isError, retry } = useRules()
  const rule = data && agentRuleText(data.rules, agentId)
  return (
    <section aria-labelledby="rule" className="max-w-[820px]">
      <h2 id="rule" className="mb-2 text-[15px] font-medium">Rule</h2>
      {isError ? <LoadError onRetry={retry}>The rule couldn&apos;t load.</LoadError>
        : !rule ? <Skeleton role="status" aria-label="Loading the rule" className="h-10 max-w-md" />
          : (
            <>
              <p className="text-[13px] text-muted-foreground">{rule.text}</p>
              <Link href={rule.own ? routes.rules : routes.addRule(agentId)} className={`text-[13px] max-md:inline-flex max-md:min-h-11 max-md:items-center ${LINK}`}>{rule.own ? 'Change in Rules' : 'Add a rule'}</Link>
            </>
          )}
    </section>
  )
}

/** What applies to an agent, for its side pane. */
export function AgentRuleValue({ agentId }: { agentId: string }) {
  const { data, isError } = useRules()
  if (isError) return "Couldn't load"
  if (!data) return <Skeleton role="status" aria-label="Loading the rule" className="h-4 w-28" />
  return <Link href={routes.rules} className={LINK}>{SHORT[appliedAnswer(data.rules, agentId)]}</Link>
}
