import { http, HttpResponse } from 'msw'
import { describe, expect, it, vi } from 'vitest'
import { LOG_PAGE, readLog } from '@/lib/api/diagnostics'
import { getApiUrl } from '@/lib/utils'
import { server } from '../../setup/msw-server'
import { logEntry } from '../../fixtures/log-entry'

const range = (from: number, to: number) => Array.from({ length: from - to + 1 }, (_, index) => logEntry(from - index))
const ids = (entries: { id: string }[]) => entries.map(entry => Number(entry.id))

/** Two stores that answer as the backend does: newest first, before a cursor, and a cursor back when the page is full. */
function stores(events: number[], logs: number[]) {
  const asked: string[] = []
  const answer = (numbers: number[]) => ({ request }: { request: Request }) => {
    const { search, searchParams } = new URL(request.url)
    asked.push(search)
    const before = searchParams.get('before')
    const limit = Number(searchParams.get('limit'))
    const items = numbers.filter(id => !before || id < Number(before)).sort((a, b) => b - a).slice(0, limit).map(id => logEntry(id))
    return HttpResponse.json({ items, next_before: items.length === limit ? items.at(-1)!.id : null })
  }
  server.use(
    http.get(getApiUrl('diagnostics/events'), answer(events)),
    http.get(getApiUrl('diagnostics/logs'), answer(logs)),
  )
  return asked
}

describe('readLog', () => {
  it('puts both stores together, newest first, and an entry of both only once', async () => {
    stores([105, 103, 101], [104, 103, 102])
    const page = await readLog({})
    expect(ids(page.entries)).toEqual([105, 104, 103, 102, 101])
    expect(page.before).toBeNull()
  })

  it('sends both the same filters', async () => {
    const asked = stores([], [])
    await readLog({ level: 'warning', since: '2026-12-26T10:00:00.000Z', before: '120' })
    expect(asked).toEqual(Array(2).fill('?limit=50&level=warning&since=2026-12-26T10%3A00%3A00.000Z&before=120'))
  })

  it('loses nothing at the cut, whichever store is fuller', async () => {
    const events = range(400, 300).map(entry => Number(entry.id))
    const logs = [399, 350, 340, 301, 250, 240]
    stores(events, logs)
    const all: number[] = []
    let before: string | null | undefined
    for (let page = 0; before !== null && page < 9; page++) {
      const read = await readLog({ before })
      expect(read.entries.length).toBeLessThanOrEqual(LOG_PAGE)
      all.push(...ids(read.entries))
      before = read.before
    }
    expect(all).toEqual([...new Set([...events, ...logs])].sort((a, b) => b - a))
  })

  it('offers older entries when only the cut left some out', async () => {
    stores(range(240, 200).map(entry => Number(entry.id)), range(140, 100).map(entry => Number(entry.id)))
    const page = await readLog({})
    expect(page.entries).toHaveLength(50)
    expect(page.before).toBe(page.entries.at(-1)!.id)
  })

  it('gives up after 10 seconds, also when the backend waits for its database', async () => {
    vi.useFakeTimers()
    stores([101], [102])
    server.use(http.get(getApiUrl('diagnostics/logs'), () => new Promise<never>(() => {})))
    const failed = expect(readLog({})).rejects.toThrow()
    await vi.advanceTimersByTimeAsync(10_000)
    await failed
    vi.useRealTimers()
  })

  it('fails when one store fails, instead of showing half a log', async () => {
    stores([101], [102])
    server.use(http.get(getApiUrl('diagnostics/logs'), () => HttpResponse.json({ detail: 'Down' }, { status: 503 })))
    await expect(readLog({})).rejects.toThrow()
  })
})
