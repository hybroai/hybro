import { describe, expect, it } from 'vitest'
import { HttpResponse } from 'msw'
import { DELETE_FIRST, afterDeleteText, agentRuleText, appliedAnswer, changeRules, neverApplied, nowText, ruleLines, type RuleChange } from '@/lib/rules'
import { RULES_CHANGED, type RuleAnswer, type RuleView } from '@/lib/api/rules'
import { rule, serveRules } from '../../utils/serve-rules'

// The file `rule-changes.json` is written here and read by the backend's
// `test_rule_changes.py`, so neither side can change alone.
const FILE = '../../fixtures/rule-changes.json'
const UNFINISHED = 'Hybro could not finish this. The list shows what is stored now.'
const ANSWERS: RuleAnswer[] = ['ask', 'deny', 'allow']

/** "r1:a:ask:on", with "*" for any agent. */
const written = (rules: RuleView[]) => rules.map(item => `${item.rule_id}:${item.agent_id ?? '*'}:${item.answer}:${item.enabled ? 'on' : 'off'}`).join(' ')
const stored = (text: string) => text.split(' ').filter(Boolean).map(item => {
  const [id, agent, answer, on] = item.split(':')
  return rule(id, agent === '*' ? null : agent, answer as RuleAnswer, on === 'on')
})
const lines = (rules: RuleView[]) => ruleLines(rules).map(({ kind, rule: own }) => `${kind}:${own?.rule_id ?? '-'}`).join(' ')
/** What the page shows for some agents; z never has a rule. */
const answers = (rules: RuleView[], agents: string) => [...agents].map(agent => appliedAnswer(rules, agent)).join(' ')

function everyList(): string[] {
  const kinds = ['a', 'b', '*'].flatMap(agent => ['on', 'off'].map(on => [agent, on]))
  let lists: string[][][] = [[]]
  const all = [...lists]
  for (let size = 1; size <= 3; size += 1) {
    lists = lists.flatMap(list => kinds.map(kind => [...list, kind]))
    all.push(...lists)
  }
  return [['ask', 'deny', 'allow'], ['deny', 'allow', 'ask']].flatMap(given =>
    all.map(list => list.map(([agent, on], index) => `r${index + 1}:${agent}:${given[index]}:${on}`).join(' ')))
}

const CLEAN = [
  '',
  'r1:a:ask:on',
  'r1:*:deny:on',
  'r1:*:ask:off',
  // Any agent above rules that are off.
  'r1:*:allow:on r2:a:deny:off r3:b:ask:off',
  'r1:a:deny:on r2:*:ask:on r3:b:allow:off',
  'r1:a:ask:on r2:b:deny:on r3:*:allow:on',
  // No rule for any agent.
  'r1:a:deny:on r2:b:ask:off',
  // Spare rules.
  'r1:a:deny:off r2:a:ask:on r3:*:deny:on r4:*:allow:off',
  'r1:a:deny:on r2:a:allow:off r3:b:ask:on',
  // Two rules of one agent, both off.
  'r1:*:deny:on r2:a:ask:off r3:a:allow:off',
  // g is an agent that is removed.
  'r1:g:deny:on r2:g:ask:off r3:*:ask:on r4:b:allow:off',
]
const BLOCKED = [
  'r1:*:deny:on r2:a:allow:on',
  'r1:*:ask:on r2:*:deny:on',
  'r1:a:ask:on r2:a:deny:on',
  'r1:a:ask:on r2:*:deny:on r3:b:allow:on r4:a:allow:on r5:*:allow:on',
  'r1:a:deny:off r2:*:allow:on r3:a:ask:on r4:b:deny:off',
  'r1:*:deny:off r2:b:deny:on r3:b:ask:on r4:b:allow:off r5:g:ask:on',
]
const AGENTS = 'abgz'

/** Every change the page offers for a list. */
function everyChange(rules: RuleView[]): RuleChange[] {
  if (neverApplied(rules).length) return [{ kind: 'remove' }]
  const other = (answer: RuleAnswer) => ANSWERS[(ANSWERS.indexOf(answer) + 1) % 3]
  return [
    ...[...'abg'].filter(agent => !rules.some(item => item.agent_id === agent)).map((agentId, index): RuleChange => ({ kind: 'add', agentId, answer: ANSWERS[index] })),
    ...ruleLines(rules).flatMap(({ kind, rule: own }): RuleChange[] => {
      if (!own || kind === 'rest') return []
      if (kind === 'spare') return [{ kind: 'delete', rule: own }]
      return [
        { kind: 'set', rule: own, answer: own.answer, enabled: !own.enabled },
        { kind: 'set', rule: own, answer: other(own.answer), enabled: own.enabled },
        { kind: 'delete', rule: own },
      ]
    }),
    ...ANSWERS.filter(answer => answer !== ruleLines(rules).at(-1)?.rule?.answer).map((answer): RuleChange => ({ kind: 'rest', answer })),
  ]
}
const CASES = [...CLEAN, ...BLOCKED].flatMap(list => everyChange(stored(list)).map(change => ({ list, change })))
const named = (change: RuleChange) => 'rule' in change ? { ...change, rule: change.rule.rule_id, agentId: change.rule.agent_id } : change

/** One change from start to end, with every state of the stored list. */
async function play(list: string, change: RuleChange) {
  const state = serveRules(stored(list))
  const outcome = await changeRules(stored(list), change)
  return { outcome, state, states: [list, ...state.writes.map(({ rules }) => written(rules))] }
}

describe('what the page shows for a stored list', () => {
  it('shows an answer, and one line for every rule', () => {
    const shown = (list: string) => lines(stored(list))
    expect(shown('')).toBe('rest:-')
    expect(shown('r1:a:deny:on r2:*:ask:on')).toBe('agent:r1 rest:r2')
    expect(shown('r1:a:deny:off r2:a:ask:off')).toBe('agent:r1 agent:r2 rest:-')
    expect(shown('r1:a:deny:off r2:a:ask:on r3:a:allow:on')).toBe('agent:r2 spare:r1 never:r3 rest:-')
    expect(shown('r1:*:deny:off r2:*:ask:on r3:*:allow:on r4:b:deny:on')).toBe('never:r4 spare:r1 never:r3 rest:r2')
    expect(answers(stored('r1:*:deny:on r2:a:allow:on'), 'az')).toBe('deny deny')
  })

  it('writes the shared cases', async () => {
    const changes = []
    for (const { list, change } of CASES) {
      const { outcome, state } = await play(list, change)
      expect(outcome.problem, `${list} ${JSON.stringify(named(change))}`).toBeNull()
      expect(written(outcome.rules!)).toBe(written(state.rules))
      changes.push({
        rules: list,
        change: named(change),
        answers: answers(stored(list), AGENTS),
        steps: state.writes.map(({ request, rules }) => ({ request, rules: written(rules), answers: answers(rules, AGENTS) })),
      })
    }
    const lists = everyList().map(list => ({ rules: list, lines: lines(stored(list)), answers: answers(stored(list), 'abz') }))
    const rows = (items: object[]) => items.map(item => `    ${JSON.stringify(item)}`).join(',\n')
    await expect(`{\n  "lists": [\n${rows(lists)}\n  ],\n  "changes": [\n${rows(changes)}\n  ]\n}\n`).toMatchFileSnapshot(FILE)
  }, 60_000)
})

describe('a change', () => {
  it('stops at a request that fails, and says what is stored then', async () => {
    for (const { list, change } of CASES) {
      const { states } = await play(list, change)
      for (let stop = 0; stop < states.length - 1; stop += 1) {
        const about = `${list} ${JSON.stringify(named(change))} at ${stop}`
        const refused = serveRules(stored(list))
        refused.before = request => request !== 'GET' && refused.writes.length === stop ? HttpResponse.json({}, { status: 500 }) : undefined
        expect(await changeRules(stored(list), change).then(({ rules, problem }) => ({ rules: written(rules!), problem })), about).toEqual({ rules: states[stop], problem: UNFINISHED })
        expect(refused.writes, about).toHaveLength(stop)

        // Done, but the answer never comes back.
        const lost = serveRules(stored(list))
        lost.lose = () => lost.writes.length === stop + 1
        const last = stop === states.length - 2
        expect(await changeRules(stored(list), change).then(({ rules, problem }) => ({ rules: written(rules!), problem })), about).toEqual({ rules: states[stop + 1], problem: last ? null : UNFINISHED })
        expect(lost.writes, about).toHaveLength(stop + 1)
      }
    }
  }, 60_000)

  const LIST = 'r1:a:deny:on r2:*:ask:on r3:b:allow:off'
  const OFF: RuleChange = { kind: 'set', rule: stored(LIST)[0], answer: 'deny', enabled: false }
  const ADD: RuleChange = { kind: 'add', agentId: 'g', answer: 'deny' }

  it.each([
    ['another order', 'r2:*:ask:on r1:a:deny:on r3:b:allow:off'],
    ['another answer', 'r1:a:ask:on r2:*:ask:on r3:b:allow:off'],
    ['a rule that was switched off', 'r1:a:deny:off r2:*:ask:on r3:b:allow:off'],
    ['a rule of another agent', 'r1:g:deny:on r2:*:ask:on r3:b:allow:off'],
    ['one rule more', `${LIST} r4:g:ask:off`],
    ['a rule made again', 'r9:a:deny:on r2:*:ask:on r3:b:allow:off'],
  ])('sends nothing when the stored rules have %s', async (_what, now) => {
    const state = serveRules(stored(now))
    const outcome = await changeRules(stored(LIST), { kind: 'rest', answer: 'allow' })
    expect(written(outcome.rules!)).toBe(now)
    // An order that hides a rule is said first.
    expect(outcome.problem).toBe(neverApplied(stored(now)).length ? DELETE_FIRST : RULES_CHANGED)
    expect(state.writes).toEqual([])
  })

  it('sends nothing without a first read', async () => {
    const state = serveRules(stored(LIST))
    let reads = 0
    state.before = request => request === 'GET' && ++reads === 1 ? HttpResponse.json({}, { status: 503 }) : undefined
    expect(await changeRules(stored(LIST), OFF)).toEqual({ rules: stored(LIST), problem: 'Permissions are unavailable right now. Try again.' })
    expect(state.writes).toEqual([])
  })

  it('only removes while a rule never applies', async () => {
    const list = 'r1:*:deny:on r2:a:allow:on'
    const [any, never] = stored(list)
    const changes: RuleChange[] = [ADD, { kind: 'set', rule: any, answer: 'ask', enabled: true }, { kind: 'rest', answer: 'ask' }, { kind: 'delete', rule: never }]
    for (const change of changes) {
      const state = serveRules(stored(list))
      // Also when the page has not seen that rule yet.
      expect(await changeRules(stored('r1:*:deny:on'), change)).toEqual({ rules: stored(list), problem: DELETE_FIRST })
      expect(state.writes).toEqual([])
    }
  })

  it('is no success when the last read fails', async () => {
    const state = serveRules(stored(LIST))
    state.before = request => request === 'GET' && state.writes.length ? HttpResponse.json({}, { status: 500 }) : undefined
    expect(await changeRules(stored(LIST), OFF)).toEqual({ rules: null, problem: UNFINISHED })
  })

  it('leaves a new rule off when the order was refused, because another tab added one', async () => {
    const state = serveRules(stored(LIST))
    state.before = request => { if (request.startsWith('ORDER')) state.rules = [...state.rules, rule('theirs', 'c', 'ask')] }
    const { rules, problem } = await changeRules(stored(LIST), ADD)
    expect(problem).toBe(RULES_CHANGED)
    expect(written(rules!)).toBe(`${LIST} new_1:g:deny:off theirs:c:ask:on`)
  })

  it('counts a rule that is already gone as deleted', async () => {
    const state = serveRules(stored(LIST))
    state.before = request => { if (request.startsWith('DELETE')) state.rules = state.rules.slice(1) }
    expect(await changeRules(stored(LIST), { kind: 'delete', rule: stored(LIST)[0] })).toEqual({ rules: stored(LIST).slice(1), problem: null })
  })

  it.each<[string, string, RuleChange, string, string]>([
    ['the same agent', '', { kind: 'add', agentId: 'a', answer: 'ask' }, 'theirs:a:deny:on', 'theirs:a:deny:on new_1:a:ask:on'],
    ['the same agent and answer', '', { kind: 'add', agentId: 'a', answer: 'ask' }, 'theirs:a:ask:on', 'theirs:a:ask:on new_1:a:ask:on'],
    ['every other agent', '', { kind: 'add', agentId: 'a', answer: 'ask' }, 'theirs:*:deny:on', 'theirs:*:deny:on new_1:a:ask:on'],
    ['every other agent, twice', '', { kind: 'rest', answer: 'ask' }, 'theirs:*:deny:on', 'theirs:*:deny:on new_1:*:ask:on'],
  ])('is no success when a rule of another tab for %s got in between', async (_what, list, change, theirs, after) => {
    const state = serveRules(stored(list))
    state.before = request => { if (request.startsWith('POST')) state.rules = stored(theirs) }
    const { rules, problem } = await changeRules(stored(list), change)
    expect(written(rules!)).toBe(after)
    expect(problem).toBe(RULES_CHANGED)
    expect(neverApplied(rules!).map(item => item.rule_id)).toEqual(['new_1'])
  })

  it('says so when another tab changed the same rule after this one', async () => {
    const state = serveRules(stored(LIST))
    let reads = 0
    state.before = request => { if (request === 'GET' && ++reads === 2) state.rules = stored(LIST) }
    expect((await changeRules(stored(LIST), OFF)).problem).toBe(RULES_CHANGED)
  })
})

describe('the words for an answer', () => {
  it('says what Hybro does with the messages to one agent', () => {
    const text = (list: string) => agentRuleText(stored(list), 'a')
    expect(text('r1:a:ask:on')).toEqual({ text: 'Hybro asks you before each message.', own: true })
    expect(text('r1:a:deny:on')).toEqual({ text: 'Hybro denies every message.', own: true })
    expect(text('r1:a:allow:on r2:*:deny:on')).toEqual({ text: 'Hybro lets every message through.', own: true })
    expect(text('r1:a:deny:off')).toEqual({ text: 'Its permission is off. Hybro lets every message through, as for every other agent.', own: true })
    expect(text('r1:*:deny:on r2:a:allow:on r3:a:ask:off')).toEqual({ text: 'Its permission never applies. Hybro denies every message, as for every other agent.', own: true })
    expect(text('r1:b:deny:on')).toEqual({ text: 'It has no permission of its own. Hybro lets every message through, as for every other agent.', own: false })
  })

  it('says what applies after a change and after a deletion', () => {
    expect(ANSWERS.map(answer => nowText(answer, 'Echo'))).toEqual([
      'Hybro now asks you before each message to Echo.', 'Hybro now denies every message to Echo.', 'Messages to Echo now go through without asking you.',
    ])
    const after = (list: string) => afterDeleteText(stored(list), stored(list)[0], 'Echo')
    expect(after('r1:a:deny:off r2:*:ask:on')).toBe('This permission is off, so nothing changes.')
    expect(after('r1:a:deny:on')).toBe('Messages to Echo will then go through without asking you.')
    expect(after('r1:a:deny:on r2:*:ask:on')).toBe('Hybro will then ask you before each message to Echo, as for every other agent.')
    expect(after('r1:a:ask:on r2:*:deny:on')).toBe('Hybro will then deny every message to Echo, as for every other agent.')
  })
})
