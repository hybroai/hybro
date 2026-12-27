import { http, HttpResponse } from 'msw'
import { server } from '../setup/msw-server'
import { getApiUrl } from '@/lib/utils'
import type { RuleAnswer, RuleFields, RuleView } from '@/lib/api/rules'

const AT = '2026-11-20T10:00:00Z'
export const rule = (rule_id: string, agent_id: string | null, answer: RuleAnswer, enabled = true): RuleView => ({
  rule_id, kind: 'check', agent_id, answer, enabled, created_at: AT, updated_at: AT,
})

const refuse = (status: number, code: string) => HttpResponse.json({ detail: { code, message: 'Backend text that is not shown.' } }, { status })

/**
 * Answers the rule routes from `state`, which a test can change. `test_rule_changes.py`
 * replays the same requests on the real service, so this one cannot drift from it.
 */
export function serveRules(rules: RuleView[]) {
  const state = {
    rules,
    /** Each write with the rules after it, as "PUT rule_1 writer:deny:on". */
    writes: [] as { request: string; rules: RuleView[] }[],
    reads: 0,
    /** Called with each request ("GET", or as in `writes`) before it is done: throws or gives an answer in place of it. */
    before: undefined as ((request: string) => Response | void | Promise<Response | void>) | undefined,
    /** The answer to this request is lost after it was done. */
    lose: undefined as ((request: string) => boolean) | undefined,
  }
  const at = (path: string) => getApiUrl(path)
  const fields = ({ agent_id, answer, enabled }: RuleFields) => `${agent_id ?? '*'}:${answer}:${enabled ? 'on' : 'off'}`
  const write = async (request: string, run: () => Response) => {
    const instead = await state.before?.(request)
    if (instead) return instead
    const answer = run()
    if (answer.ok) state.writes.push({ request, rules: state.rules })
    return state.lose?.(request) ? HttpResponse.error() : answer
  }
  const missing = () => refuse(404, 'rule_not_found')
  server.use(
    http.get(at('rules'), async () => {
      const instead = await state.before?.('GET')
      if (instead) return instead
      state.reads += 1
      return HttpResponse.json({ rules: state.rules })
    }),
    http.post(at('rules'), async ({ request }) => {
      const body = await request.json() as RuleFields
      return write(`POST ${fields(body)}`, () => {
        if (state.rules.length >= 100) return refuse(409, 'rule_limit_reached')
        const created = rule(`new_${state.writes.length + 1}`, body.agent_id, body.answer, body.enabled)
        state.rules = [...state.rules, created]
        return HttpResponse.json(created, { status: 201 })
      })
    }),
    http.put(at('rules/order'), async ({ request }) => {
      const { rule_ids: ids } = await request.json() as { rule_ids: string[] }
      return write(`ORDER ${ids.join(' ')}`, () => {
        const ordered = ids.map(id => state.rules.find(item => item.rule_id === id))
        if (ids.length !== state.rules.length || new Set(ids).size !== ids.length || ordered.includes(undefined)) return refuse(409, 'rule_order_mismatch')
        state.rules = ordered as RuleView[]
        return HttpResponse.json({ rules: state.rules })
      })
    }),
    http.put(at('rules/:id'), async ({ request, params: { id } }) => {
      const body = await request.json() as RuleFields
      return write(`PUT ${String(id)} ${fields(body)}`, () => {
        if (!state.rules.some(item => item.rule_id === id)) return missing()
        state.rules = state.rules.map(item => item.rule_id === id ? { ...item, ...body } : item)
        return HttpResponse.json(state.rules.find(item => item.rule_id === id))
      })
    }),
    http.delete(at('rules/:id'), ({ params: { id } }) => write(`DELETE ${String(id)}`, () => {
      if (!state.rules.some(item => item.rule_id === id)) return missing()
      state.rules = state.rules.filter(item => item.rule_id !== id)
      return new HttpResponse(null, { status: 204 })
    })),
  )
  return state
}
