'use client'

import { useEffect, useId, useRef, useState, type FocusEvent, type ReactNode, type RefObject } from 'react'
import Link from 'next/link'
import { Bot, ChevronDown, Plus, ShieldAlert, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { ActionWindow, Question } from '@/components/action-window'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { useAgentNames, type NamedAgent } from '@/components/clients/client-details'
import { ColumnHeader } from '@/components/data-table'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { lockKeys, openWithKeys } from '@/components/ui/native-select'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { useDirectory } from '@/hooks/useDirectory'
import { useRuleChange, useRules } from '@/hooks/useRules'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import { useUrlState } from '@/hooks/useUrlState'
import type { RuleAnswer, RuleView } from '@/lib/api/rules'
import type { UsageRule } from '@/lib/api/session'
import { routes } from '@/lib/routes'
import { afterDeleteText, appliedAnswer, neverApplied, nowText, ruleLines, type RuleChange, type RuleLine } from '@/lib/rules'
import { RULE_ANSWER } from '@/lib/status'
import { cn } from '@/lib/utils'
import { AddRuleDialog, AnswerOptions } from './add-rule-dialog'

/** `add`: the window "Add permission" is open, for this agent or none yet. */
interface PageState { add: string | null }
const parse = (params: URLSearchParams): PageState => ({ add: params.get('add') })
const serialize = ({ add }: PageState) => (add === null ? '' : new URLSearchParams({ add }).toString())

const LINK = 'text-link underline-offset-[3px] hover:underline'
const WAIT = 'aria-disabled:cursor-not-allowed'

// Columns go by the table's width; one without room is below the name. On a
// phone a rule has two lines: name and delete, then answer and switch.
const FIGURES = { cell: 'hidden w-[20%] @min-[832px]:table-cell', note: '@min-[832px]:hidden' }
const STATE = { text: 'hidden @min-[704px]:inline', note: '@min-[704px]:hidden' }
const ANSWER_COLUMN = 'w-[152px] @min-[832px]:w-[20%]'
const ON_COLUMN = 'w-[92px] @min-[704px]:w-[236px] @min-[832px]:w-[22%]'
const DELETE_COLUMN = 'w-14 @min-[832px]:w-[6%]'
const ROW = cn(
  'group text-muted-foreground transition-colors hover:bg-accent [&>td]:h-12 [&>td]:px-3 max-md:[&>td]:px-2 [&:not(:last-child)>td]:border-b',
  '@max-[479px]:flex @max-[479px]:flex-wrap @max-[479px]:items-center @max-[479px]:py-1 @max-[479px]:[&:not(:last-child)]:border-b @max-[479px]:[&:not(:last-child)>td]:border-b-0 @max-[479px]:[&>td]:h-auto @max-[479px]:[&>td]:min-h-12',
)
const PHONE_CELL = '@max-[479px]:flex @max-[479px]:items-center'
const CELL = {
  name: cn(PHONE_CELL, '@max-[479px]:order-1 @max-[479px]:min-w-0 @max-[479px]:max-w-none @max-[479px]:flex-[1_1_calc(100%-60px)]'),
  answer: cn(PHONE_CELL, '@max-[479px]:order-3 @max-[479px]:flex-1'),
  on: cn(PHONE_CELL, '@max-[479px]:order-4 @max-[479px]:justify-end'),
  delete: cn(PHONE_CELL, 'text-right @max-[479px]:order-2 @max-[479px]:w-[60px] @max-[479px]:justify-end'),
}

/** The names of the agents in the rules. The rules are read again and again, the agents are not: so before one reads as deleted, the agents are read once more. */
function useRuleAgents(rules: RuleView[] | undefined) {
  const { directory, agentsLoading, agentsError, refreshAgents } = useDirectory()
  const nameOf = useAgentNames()
  const [asked, setAsked] = useState<string[]>([])
  const missing = (rules ?? []).flatMap(({ agent_id: id }) => (id !== null && nameOf(id)?.gone && !asked.includes(id) ? id : [])).join('\n')
  useEffect(() => {
    if (missing) void refreshAgents().then(() => setAsked(ids => [...ids, ...missing.split('\n')]))
  }, [missing, refreshAgents])
  return {
    /** null while it is not known. */
    named: (id: string) => (missing.split('\n').includes(id) ? null : nameOf(id)),
    /** Those without a rule; null while they load. */
    free: agentsLoading ? null : directory
      .filter(({ id }) => !rules?.some(rule => rule.agent_id === id))
      .sort((a, b) => a.name.localeCompare(b.name, 'en')),
    none: !agentsLoading && !directory.length,
    failed: Boolean(agentsError),
    retry: () => { void refreshAgents() },
  }
}

/** When the control with the focus goes away or is switched off, the focus goes to the title, not to nowhere. */
function useKeptFocus(title: RefObject<HTMLElement | null>) {
  const last = useRef<Element | null>(null)
  const lost = (element: Element) => !element.isConnected || element.matches(':disabled')
  useEffect(() => {
    if (!last.current || !lost(last.current)) return
    last.current = null
    if (!document.activeElement || document.activeElement === document.body || lost(document.activeElement)) title.current?.focus()
  })
  return {
    // A window is no part of the page, though its events come here.
    onFocus: ({ currentTarget, target }: FocusEvent) => { if (currentTarget.contains(target)) last.current = target },
    // An element that goes away can lose the focus first.
    onBlur: ({ target }: FocusEvent) => queueMicrotask(() => { if (last.current === target && !lost(target)) last.current = null }),
  }
}

function figuresText({ asked, waiting, refused, denied }: UsageRule): string {
  return Object.entries({ asked, waiting, rejected: refused, denied }).filter(([, count]) => count).map(([what, count]) => `${count} ${what}`).join(', ')
}

/** Locked while a change runs, with the focus kept, or switched off (`disabled`) by the note above the table. */
interface Lock { busy: boolean; disabled: boolean; 'aria-describedby'?: string }

function AnswerSelect({ label, answer, off = false, lock: { busy, ...rest }, onChange }: { label: string; answer: RuleAnswer; off?: boolean; lock: Lock; onChange: (answer: RuleAnswer) => void }) {
  return (
    <span className={cn('relative inline-flex h-8 items-center gap-1.5 rounded-[7px] align-middle outline-offset-2 outline-ring has-[:focus-visible]:outline-2 max-md:h-11', rest.disabled && 'opacity-50')}>
      <span aria-hidden="true" className="contents">
        <StatusIndicator view={RULE_ANSWER[answer]} className={cn('gap-[7px] text-[13px]', off && 'text-muted-foreground')} />
        <ChevronDown className="size-[13px] text-muted-foreground" />
      </span>
      <select
        {...rest}
        aria-label={label}
        value={answer}
        aria-disabled={busy || undefined}
        onKeyDown={busy ? lockKeys : openWithKeys}
        onMouseDown={event => { if (busy) event.preventDefault() }}
        onChange={event => { if (!busy) onChange(event.target.value as RuleAnswer) }}
        className={cn('absolute inset-0 size-full cursor-pointer bg-popover opacity-0 disabled:cursor-not-allowed max-md:text-base', WAIT)}
      >
        <AnswerOptions />
      </select>
    </span>
  )
}

interface RowProps {
  line: RuleLine
  /** null while it is not known. */
  agent: NamedAgent | null
  /** The agent in a sentence. */
  who: string
  applies: RuleAnswer
  /** What the rules did; nothing yet, or null, which leaves the column out. */
  figures: UsageRule[] | undefined | null
  lock: Lock
  onChange: (change: RuleChange) => void
  onDelete: (rule: RuleView, button: HTMLElement) => void
}

function RuleRow({ line: { kind, agentId, rule }, agent, who, applies, figures, lock, onChange, onDelete }: RowProps) {
  const answer = rule?.answer ?? 'allow'
  const editable = kind === 'agent' || kind === 'rest'
  const on = rule?.enabled ?? true
  const { busy, ...locked } = lock
  const state = kind === 'never' ? 'Never applies' : !on ? 'Off' : null
  const stateText = state && `${state}, so ${RULE_ANSWER[applies].label} applies`
  const did = figures?.find(({ rule_id: id }) => id === rule?.rule_id)
  const text = did ? figuresText(did) : ''
  // What an "Allow" let through is not counted.
  const figure = text && rule
    ? <Link href={routes.sessionsWith({ rule: rule.rule_id, updated: '30d' })} aria-label={`${who}, ${text}. Open the sessions`} className={LINK}>{text}</Link>
    : figures && answer !== 'allow' ? 'None' : null
  return (
    <tr className={ROW}>
      <td className={cn('max-w-0', CELL.name)}>
        <div className="flex min-w-0 flex-1 items-center gap-[11px] py-1.5">
          {agentId === null
            ? <span className="inline-flex size-[26px] shrink-0 items-center justify-center rounded-[7px] bg-secondary/70"><Bot aria-hidden="true" className="size-[15px]" /></span>
            : <AgentAvatar agentId={agentId} icon={agent?.icon} />}
          <div className="min-w-0 flex-1">
            {agent ? <span title={agent.name} className="block truncate text-foreground">{agent.name}</span> : <Skeleton role="status" aria-label="Loading the name" className="h-4 w-28" />}
            {agent?.gone ? <span className="block truncate font-mono text-xs">{agentId}</span> : null}
            {stateText ? <span className={cn('block text-xs', STATE.note)}>{stateText}</span> : null}
            {figure ? <span className={cn('block text-xs', FIGURES.note)}>{figure === 'None' ? 'None in the last 30 days' : <>{figure} in the last 30 days</>}</span> : null}
          </div>
        </div>
      </td>
      <td className={CELL.answer}>
        {editable ? (
          <AnswerSelect
            label={`Answer for ${who}`}
            answer={answer}
            off={!on}
            lock={lock}
            onChange={next => onChange(kind === 'agent' && rule ? { kind: 'set', rule, answer: next, enabled: rule.enabled } : { kind: 'rest', answer: next })}
          />
        ) : <StatusIndicator view={RULE_ANSWER[answer]} className="gap-[7px] align-middle text-[13px] text-muted-foreground" />}
      </td>
      {figures !== null ? <td className={cn('truncate text-[13px]', FIGURES.cell)}>{figure}</td> : null}
      <td className={CELL.on}>
        {kind === 'rest' ? 'Always on' : (
          <span className="inline-flex items-center gap-[9px] align-middle max-md:min-h-11">
            {kind === 'agent' && rule ? (
              <Switch
                {...locked}
                checked={on}
                aria-label={`Permission for ${who}`}
                aria-disabled={busy || undefined}
                onCheckedChange={enabled => { if (!busy) onChange({ kind: 'set', rule, answer, enabled }) }}
                className={cn('max-md:after:-inset-x-1.5 max-md:after:-inset-y-[13px]', WAIT)}
              />
            ) : null}
            {stateText ? <span className={cn('text-[13px]', STATE.text)}>{stateText}</span> : null}
          </span>
        )}
      </td>
      <td className={CELL.delete}>
        {rule && (kind === 'agent' || kind === 'spare') ? (
          // Around the button, which has a look of its own while it is locked.
          <span className="inline-flex opacity-65 transition-opacity group-hover:opacity-100 group-has-[:focus-visible]:opacity-100 max-md:opacity-100 [@media(hover:none)]:opacity-100">
            <Button
              {...locked}
              variant="ghost"
              size="iconSm"
              title="Delete"
              aria-label={`Delete the permission for ${who}`}
              aria-disabled={busy || undefined}
              onClick={event => { if (!busy) onDelete(rule, event.currentTarget) }}
              className="max-md:size-11 [&_svg]:size-4"
            >
              <Trash2 aria-hidden="true" />
            </Button>
          </span>
        ) : null}
      </td>
    </tr>
  )
}

/** A line about a list or a part of it that is not there. */
function Trouble({ children, onRetry }: { children: ReactNode; onRetry: () => void }) {
  return <div className="[&>p]:py-0"><LoadError onRetry={onRetry}>{children}</LoadError></div>
}

const OUT_OF_DATE = 'These permissions may be out of date.'
const rulesText = (count: number) => `${count} ${count === 1 ? 'permission' : 'permissions'}`

/** What Hybro does with a message to each agent. */
export function RulesPage() {
  const noteId = useId()
  const title = useRef<HTMLHeadingElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const { change, busy, problem: failed, reset } = useRuleChange()
  const { data, isError, retry } = useRules({ pollMs: 15_000, paused: busy })
  const list = data?.rules
  const agents = useRuleAgents(list)
  const usage = useSessionUsage()
  const [{ add }, setAddress] = useUrlState(parse, serialize)
  // The question keeps the rules it was asked about; the page reads on behind it.
  const [asking, setAsking] = useState<{ shown: RuleView[]; rule: RuleView | null; from: HTMLElement } | null>(null)
  const keptFocus = useKeptFocus(title)

  const agentOf = (id: string | null) => (id === null ? { name: 'Every other agent', gone: false } : agents.named(id))
  const who = (id: string | null) => {
    if (id === null) return 'every other agent'
    const agent = agents.named(id)
    return agent?.gone ? `the deleted agent ${id}` : agent?.name ?? id
  }

  const never = list ? neverApplied(list) : []
  const lock: Lock = { busy, disabled: never.length > 0, 'aria-describedby': never.length ? noteId : undefined }
  const stale = Boolean(list) && isError
  // What came of a change is known, or said, only when the list was read again.
  const problem = stale ? null : failed

  const taken = add !== null && list?.some(rule => rule.agent_id === add)
  const noneFree = !agents.failed && !agents.none && agents.free?.length === 0
  const noWindow = add !== null && Boolean(list) && (taken || never.length > 0 || noneFree)
  const sayNoneFree = noWindow && !taken && !never.length
  useEffect(() => {
    if (!noWindow) return
    if (sayNoneFree) toast('Every agent has its own permission already.', { id: 'no-agent-left' })
    setAddress({ add: null })
  }, [noWindow, sayNoneFree, setAddress])
  const openAdd = () => {
    if (busy) return
    reset()
    setAddress({ add: '' })
  }

  const run = (shown: RuleView[], wanted: RuleChange, done: (rules: RuleView[]) => string) => change({ shown, change: wanted, done }, () => setAsking(null))
  /** To the title when this element is gone or locked. */
  const focusOn = (element: HTMLElement | null) => {
    element?.focus()
    if (document.activeElement !== element) title.current?.focus()
  }
  const answerNow = (agentId: string | null) => (after: RuleView[]) => nowText(appliedAnswer(after, agentId), who(agentId))
  const save = (shown: RuleView[], wanted: RuleChange, agentId: string | null) => {
    const staysOff = wanted.kind === 'set' && !wanted.rule.enabled && !wanted.enabled
    run(shown, wanted, staysOff ? () => 'Permission saved. It is off, so nothing changes.' : answerNow(agentId))
  }
  const confirm = () => {
    if (!asking) return
    const { shown, rule } = asking
    if (rule) run(shown, { kind: 'delete', rule }, () => 'Permission deleted.')
    else run(shown, { kind: 'remove' }, () => `${rulesText(neverApplied(shown).length)} deleted.`)
  }

  // By name; the lines of one agent stay together, and every other agent is last.
  const lines = list && ruleLines(list)
    .map(line => ({ line, name: line.agentId === null ? null : agents.named(line.agentId)?.name ?? line.agentId }))
    .sort((a, b) => {
      if (a.name === null || b.name === null) return Number(a.name === null) - Number(b.name === null)
      return a.name.localeCompare(b.name, 'en') || (a.line.agentId ?? '').localeCompare(b.line.agentId ?? '')
    })
    .map(({ line }) => line)
  const noFigures = usage.isError && !usage.data
  const figures = noFigures ? null : usage.data?.rules
  const rule = asking?.rule
  const removed = asking && !rule ? neverApplied(asking.shown) : []

  return (
    <div {...keptFocus} className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader
        title="Permissions"
        titleRef={title}
        description="What Hybro does when a client sends a message to an agent."
        action={list ? (
          <Button ref={addButton} size="console" disabled={lock.disabled} aria-describedby={lock['aria-describedby']} aria-disabled={busy || undefined} onClick={openAdd}>
            <Plus aria-hidden="true" />Add permission
          </Button>
        ) : null}
      />
      {never.length && list ? (
        <div className="flex max-w-[880px] items-center gap-3 rounded-[10px] bg-status-warning-soft py-2.5 pr-2.5 pl-4 text-[13.5px] text-status-warning max-md:flex-wrap">
          <ShieldAlert aria-hidden="true" className="size-[17px] shrink-0" />
          <p id={noteId} className="min-w-0 flex-1 max-md:basis-3/4">
            {never.length === 1 ? '1 permission never applies. Delete it' : `${never.length} permissions never apply. Delete them`} to change your permissions. What Hybro answers stays the same.
          </p>
          <Button variant="secondary" size="console" aria-disabled={busy || undefined} onClick={event => {
            if (busy) return
            reset()
            setAsking({ shown: list, rule: null, from: event.currentTarget })
          }}>{`Delete ${rulesText(never.length)}`}</Button>
        </div>
      ) : null}
      {problem && add === null ? <p role="alert" className="text-[13.5px] text-status-error">{problem}</p> : null}
      {stale ? <Trouble onRetry={retry}>{OUT_OF_DATE}</Trouble> : null}
      {isError && !list ? <LoadError onRetry={retry}>Permissions couldn&apos;t load.</LoadError> : (
        <div className="flex flex-col gap-3">
          <div className="@container -mx-3 max-md:-mx-2">
            <table aria-label="Permissions" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px] @max-[479px]:block">
              <thead className="@max-[479px]:sr-only">
                <tr>
                  <ColumnHeader>When a message goes to</ColumnHeader>
                  <ColumnHeader className={ANSWER_COLUMN}>Hybro should</ColumnHeader>
                  {figures !== null ? <ColumnHeader className={FIGURES.cell}>Last 30 days</ColumnHeader> : null}
                  <ColumnHeader className={ON_COLUMN}>On</ColumnHeader>
                  <ColumnHeader className={DELETE_COLUMN}><span className="sr-only">Delete</span></ColumnHeader>
                </tr>
              </thead>
              <tbody className="@max-[479px]:block">
                {!lines ? Array.from({ length: 3 }, (_, index) => (
                  <tr key={index}><td colSpan={5} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
                )) : lines.map(line => (
                  <RuleRow
                    // Every other agent keeps its line when its first rule is stored.
                    key={line.kind === 'rest' ? 'rest' : line.rule?.rule_id}
                    line={line}
                    agent={agentOf(line.agentId)}
                    who={who(line.agentId)}
                    applies={appliedAnswer(list, line.agentId)}
                    figures={figures}
                    lock={lock}
                    onChange={wanted => save(list, wanted, line.agentId)}
                    onDelete={(target, from) => { reset(); setAsking({ shown: list, rule: target, from }) }}
                  />
                ))}
              </tbody>
            </table>
          </div>
          {agents.failed && list?.some(({ agent_id: id }) => id !== null) ? <Trouble onRetry={agents.retry}>Agents couldn&apos;t load.</Trouble> : null}
          {noFigures ? <Trouble onRetry={() => { void usage.refetch() }}>The figures couldn&apos;t load.</Trouble> : null}
          <p className="mt-3 text-[13px] text-muted-foreground">A change applies to new messages only. Messages that already wait for you stay as they are.</p>
        </div>
      )}

      {add !== null && list && !noWindow ? (
        <AddRuleDialog
          agents={agents.free}
          failed={agents.failed}
          onRetry={agents.retry}
          agentId={add}
          onAgent={agentId => setAddress({ add: agentId })}
          busy={busy}
          problem={problem ?? (stale ? OUT_OF_DATE : null)}
          onAdd={(agentId, answer) => run(list, { kind: 'add', agentId, answer }, answerNow(agentId))}
          onClose={() => { reset(); setAddress({ add: null }) }}
          returnFocus={() => focusOn(addButton.current)}
        />
      ) : null}
      {asking ? (
        <ActionWindow
          question
          title={rule ? `Delete the permission for ${who(rule.agent_id)}?` : `Delete ${rulesText(removed.length)}?`}
          busy={busy}
          onClose={() => setAsking(null)}
          returnFocus={() => focusOn(asking.from)}
        >
          <Question
            text={rule ? afterDeleteText(asking.shown, rule, who(rule.agent_id)) : 'What Hybro answers stays the same.'}
            action="Delete"
            destructive
            busy={busy}
            problem={null}
            onConfirm={confirm}
            onCancel={() => setAsking(null)}
          >
            {rule ? null : (
              <ul className="flex flex-col gap-1 text-foreground/90 wrap-anywhere">
                {removed.map(({ rule_id: ruleId, agent_id: id, answer }) => {
                  const agent = agentOf(id)
                  return <li key={ruleId}>{`${agent?.name ?? id}${agent?.gone ? ` ${id}` : ''}: ${RULE_ANSWER[answer].label}`}</li>
                })}
              </ul>
            )}
          </Question>
        </ActionWindow>
      ) : null}
    </div>
  )
}
