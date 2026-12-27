import { describe, expect, it } from 'vitest'
import { readFileSync, readdirSync } from 'fs'
import { join, relative } from 'path'

// Every request to the owner API carries the browser token. The four calls
// below go elsewhere: the health of the backend, the health of the MCP server
// (read by the /hybro-mcp route, and the route by the browser), and a blob.
const ELSEWHERE = [
  "src/app/hybro-mcp/route.ts: fetch('http://127.0.0.1:8001/health'",
  'src/components/image-lightbox.tsx: fetch(src)',
  'src/hooks/useServiceChecks.ts: fetch(`${publicConfig().api_base_url}/health`',
  "src/hooks/useServiceChecks.ts: fetch('/hybro-mcp'",
]
const FETCH = /(?<![\w.])fetch\(/g
const TOKEN = /\b(?:browserTokenHeader|getClientAuthHeaders)\(/
// These send no header of ours at all.
const OTHER_WAYS = /\b(?:EventSource|XMLHttpRequest|sendBeacon)\b/

function sources(): { path: string; text: string }[] {
  return (readdirSync(join(process.cwd(), 'src'), { recursive: true, encoding: 'utf8' }))
    .filter(path => /\.tsx?$/.test(path) && !path.includes('__tests__'))
    .map(path => join(process.cwd(), 'src', path))
    .map(path => ({ path: relative(process.cwd(), path), text: readFileSync(path, 'utf8') }))
}

/** The fetch calls of a file that have no token between the call before and them. */
function withoutToken(path: string, text: string): string[] {
  let from = 0
  return [...text.matchAll(FETCH)].flatMap(match => {
    const before = text.slice(from, match.index)
    from = match.index + match[0].length
    return TOKEN.test(before) ? [] : [`${path}: ${text.slice(match.index, match.index + 80).split('\n')[0]}`]
  })
}

describe('requests to the owner API', () => {
  it('all send the browser token', () => {
    const files = sources()
    expect(files.flatMap(({ text }) => [...text.matchAll(FETCH)]).length).toBeGreaterThan(ELSEWHERE.length)
    const found = files.flatMap(({ path, text }) => withoutToken(path, text))
    expect(found.filter(call => !ELSEWHERE.some(known => call.startsWith(known)))).toEqual([])
    expect(found).toHaveLength(ELSEWHERE.length)
  })

  it('are made with fetch only', () => {
    expect(sources().filter(({ text }) => OTHER_WAYS.test(text.replace(/\/\/.*$|\/\*[\s\S]*?\*\//gm, ''))).map(({ path }) => path)).toEqual([])
  })

  it('is seen by the guard when one forgets it', () => {
    expect(withoutToken('x.ts', 'const headers = browserTokenHeader()\nawait fetch(a, { headers })\nawait fetch(b)')).toEqual(['x.ts: fetch(b)'])
  })
})
