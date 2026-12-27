// What the owner's check rules mean, and how the console changes them. The
// backend keeps an ordered list and decides from it at the moment a message is
// sent; the console shows no order. `rule-changes.json` in the test fixtures
// holds both sides together.
import { ApiError } from './api-client'
import {
  createRule, deleteRule, listRules, reorderRules, ruleErrorMessage, RULES_CHANGED, UNFINISHED, updateRule, type RuleAnswer, type RuleView,
} from './api/rules'

/** The rule that decides for this agent, as the backend's `evaluate`; null asks about every other agent. */
export function appliedRule(rules: RuleView[], agentId: string | null): RuleView | null {
  return rules.find(rule => rule.enabled && (rule.agent_id === null || rule.agent_id === agentId)) ?? null
}

/** What Hybro does with a message to this agent now. */
export function appliedAnswer(rules: RuleView[], agentId: string | null): RuleAnswer {
  return appliedRule(rules, agentId)?.answer ?? 'allow'
}

/**
 * `agent`: the rule of one agent. `rest`: every other agent; its rule is null
 * while nothing is stored for it. `spare`: off, and for any agent or beside
 * another rule for the same one. `never`: on, but one above it always decides.
 */
export interface RuleLine {
  kind: 'agent' | 'rest' | 'spare' | 'never'
  agentId: string | null
  rule: RuleView | null
}

/** One line for every stored rule, those of one agent together, and last the one for every other agent. */
export function ruleLines(rules: RuleView[]): RuleLine[] {
  const linesOf = (agentId: string | null): RuleLine[] => {
    const own = rules.filter(rule => rule.agent_id === agentId)
    const applied = appliedRule(rules, agentId)
    const main = agentId === null ? 'rest' : 'agent'
    const lines = own.map((rule): RuleLine => ({
      kind: rule === applied ? main : rule.enabled ? 'never' : agentId === null || own.some(other => other.enabled) ? 'spare' : 'agent',
      agentId,
      rule,
    }))
    // The line that decides comes first, or last for every other agent.
    const first = lines.filter(line => line.kind === main)
    const others = lines.filter(line => line.kind !== main)
    if (agentId !== null) return [...first, ...others]
    return [...others, first[0] ?? { kind: 'rest', agentId, rule: null }]
  }
  const agentIds = new Set(rules.flatMap(rule => rule.agent_id ?? []))
  return [...agentIds, null].flatMap(linesOf)
}

/** The rules that are on and decide for nobody. While there is one, nothing else can change. */
export function neverApplied(rules: RuleView[]): RuleView[] {
  return rules.filter(rule => rule.enabled && appliedRule(rules, rule.agent_id) !== rule)
}

export type RuleChange =
  | { kind: 'add'; agentId: string; answer: RuleAnswer }
  /** The rule of one agent as it should be: another answer, on or off. */
  | { kind: 'set'; rule: RuleView; answer: RuleAnswer; enabled: boolean }
  /** The answer for every other agent. */
  | { kind: 'rest'; answer: RuleAnswer }
  | { kind: 'delete'; rule: RuleView }
  /** Deletes the rules that never apply. */
  | { kind: 'remove' }

/** The rules stored after a change; null when they could not be read. `problem` is null when what was asked for applies, and is there when nobody knows. */
export interface RuleOutcome {
  rules: RuleView[] | null
  problem: string | null
}

export const DELETE_FIRST = 'A permission never applies. Delete it before you change your permissions.'

const key = ({ rule_id, agent_id, answer, enabled }: RuleView) => JSON.stringify([rule_id, agent_id, answer, enabled])
const same = (a: RuleView[], b: RuleView[]) => a.length === b.length && a.every((rule, index) => key(rule) === key(b[index]))

/** A rule that is already gone is as good as deleted. */
async function removeRule({ rule_id: id }: RuleView): Promise<void> {
  try {
    await deleteRule(id)
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 404)) throw error
  }
}

/** Saves the whole rule. One that is on must stand above the rule for any agent, or it would never apply. */
async function saveRule(rules: RuleView[], { rule_id: id, agent_id }: RuleView, answer: RuleAnswer, enabled: boolean): Promise<void> {
  const rest = appliedRule(rules, null)
  if (enabled && rest && rules.indexOf(rest) < rules.findIndex(rule => rule.rule_id === id)) {
    await reorderRules([...rules.filter(rule => rule !== rest), rest].map(rule => rule.rule_id))
  }
  await updateRule(id, { agent_id, answer, enabled })
}

/** Sends the requests of a change to `rules`, and gives back whether what was asked for applies in a later list. */
function plan(rules: RuleView[], change: RuleChange): { send: () => Promise<void>; applies: (after: RuleView[]) => boolean } {
  // The rule a request made; its id stays unknown when the answer was lost.
  let made: RuleView | undefined
  const decides = (after: RuleView[], agentId: string | null, answer: RuleAnswer, id?: string) => {
    const rule = appliedRule(after, agentId)
    return rule !== null && rule.agent_id === agentId && rule.answer === answer && (id === undefined || rule.rule_id === id)
  }
  const gone = (after: RuleView[], removed: RuleView[]) => !after.some(rule => removed.some(({ rule_id: id }) => id === rule.rule_id))
  switch (change.kind) {
    case 'add': return {
      // Off first: a rule that is on could start below the one for any agent.
      // Stopped halfway, it changes nothing, and its switch does the rest.
      send: async () => {
        made = await createRule({ agent_id: change.agentId, answer: change.answer, enabled: false })
        await saveRule([...rules, made], made, change.answer, true)
      },
      applies: after => decides(after, change.agentId, change.answer, made?.rule_id),
    }
    case 'set': return {
      send: () => saveRule(rules, change.rule, change.answer, change.enabled),
      applies: after => change.enabled
        ? decides(after, change.rule.agent_id, change.answer, change.rule.rule_id)
        : after.some(rule => key(rule) === key({ ...change.rule, answer: change.answer, enabled: false })),
    }
    case 'rest': {
      const rest = appliedRule(rules, null)
      const fields = { agent_id: null, answer: change.answer, enabled: true }
      return {
        send: async () => { made = rest ? await updateRule(rest.rule_id, fields) : await createRule(fields) },
        applies: after => decides(after, null, change.answer, rest?.rule_id ?? made?.rule_id),
      }
    }
    case 'delete': return { send: () => removeRule(change.rule), applies: after => gone(after, [change.rule]) }
    case 'remove': {
      const never = neverApplied(rules)
      return {
        // From the bottom.
        send: async () => { for (const rule of [...never].reverse()) await removeRule(rule) },
        applies: after => gone(after, never),
      }
    }
  }
}

/**
 * Makes one change to the rules the owner decided on, `shown`. It starts with a
 * fresh read, because the page could be behind another tab, and ends with one:
 * the outcome comes from what is stored then, never from the requests. Both go
 * straight to the backend: a cache could answer with the list that is on screen.
 */
export async function changeRules(shown: RuleView[], change: RuleChange): Promise<RuleOutcome> {
  const read = async () => (await listRules()).rules
  let applies: ((after: RuleView[]) => boolean) | undefined
  let failed: string | null = null
  try {
    const rules = await read()
    if (change.kind !== 'remove' && neverApplied(rules).length) return { rules, problem: DELETE_FIRST }
    if (!same(rules, shown)) return { rules, problem: RULES_CHANGED }
    const todo = plan(rules, change)
    applies = todo.applies
    await todo.send()
  } catch (error) {
    failed = ruleErrorMessage(error)
  }
  try {
    const rules = await read()
    return { rules, problem: applies?.(rules) ? null : failed ?? RULES_CHANGED }
  } catch {
    return { rules: null, problem: failed ?? UNFINISHED }
  }
}

const DOES: Record<RuleAnswer, string> = {
  ask: 'Hybro asks you before each message',
  deny: 'Hybro denies every message',
  allow: 'Hybro lets every message through',
}

/** What Hybro does with the messages to one agent, for the page of that agent. */
export function agentRuleText(rules: RuleView[], agentId: string): { text: string; own: boolean } {
  const own = rules.filter(rule => rule.agent_id === agentId)
  const applied = appliedRule(rules, agentId)
  const does = DOES[applied?.answer ?? 'allow']
  if (applied && own.includes(applied)) return { text: `${does}.`, own: true }
  const why = !own.length ? 'It has no permission of its own.' : own.some(rule => rule.enabled) ? 'Its permission never applies.' : 'Its permission is off.'
  return { text: `${why} ${does}, as for every other agent.`, own: own.length > 0 }
}

/** What applies after a change. */
export function nowText(answer: RuleAnswer, name: string): string {
  return {
    ask: `Hybro now asks you before each message to ${name}.`,
    deny: `Hybro now denies every message to ${name}.`,
    allow: `Messages to ${name} now go through without asking you.`,
  }[answer]
}

/** What the deletion of a rule changes. */
export function afterDeleteText(rules: RuleView[], rule: RuleView, name: string): string {
  if (!rule.enabled) return 'This permission is off, so nothing changes.'
  return {
    ask: `Hybro will then ask you before each message to ${name}, as for every other agent.`,
    deny: `Hybro will then deny every message to ${name}, as for every other agent.`,
    allow: `Messages to ${name} will then go through without asking you.`,
  }[appliedAnswer(rules.filter(({ rule_id: id }) => id !== rule.rule_id), rule.agent_id)]
}
