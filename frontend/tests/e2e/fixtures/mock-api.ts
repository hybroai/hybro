import type { Page, Request } from '@playwright/test'

/** A JSON answer, or a function of the request that gives it. */
export type Answers = Record<string, unknown>

/** Answers the API in the browser by path and signs the owner in, so a spec needs no backend and no account. */
export async function mockApi(page: Page, answers: Answers) {
  const all: Answers = {
    'auth/status': { account_exists: true, owner: { user_id: 'owner', name: 'Owner', email: 'owner@example.com' } },
    ...answers,
  }
  await page.route('**/api/v1/**', route => {
    const request: Request = route.request()
    const answer = all[new URL(request.url()).pathname.split('/api/v1/')[1]]
    const json = typeof answer === 'function' ? answer(request) : answer
    return json ? route.fulfill({ json }) : route.fulfill({ status: 404, json: { detail: 'Not mocked' } })
  })
}

/** Only the settled layout counts, not an animation on the way to it. */
export async function stopAnimations(page: Page) {
  await page.addStyleTag({ content: '*, *::before, *::after { transition: none !important; animation: none !important }' })
}
