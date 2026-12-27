// The page's half of the owner's sign-in; the other half is the HttpOnly
// cookie, which the browser sends itself. The backend asks for both. This half
// is in localStorage, which is separate for each scheme, host and port, and it
// goes only with requests to Hybro's own API. It is read for each request, so
// a new sign-in in another tab counts at once.

export const BROWSER_TOKEN_KEY = 'hybro-browser-token'
export const BROWSER_TOKEN_HEADER = 'X-Hybro-Browser-Token'

/** Sign-in ends in a full page load, so it cannot go on without storage. */
export class BrowserStorageRefused extends Error {
  constructor() {
    super('Your browser did not let Hybro save the sign-in. Allow this address to store site data, then sign in again.')
    this.name = 'BrowserStorageRefused'
  }
}

export function saveBrowserToken(token: string): void {
  try {
    localStorage.setItem(BROWSER_TOKEN_KEY, token)
  } catch {
    throw new BrowserStorageRefused()
  }
}

export function clearBrowserToken(): void {
  try {
    localStorage.removeItem(BROWSER_TOKEN_KEY)
  } catch {
    // A browser that stores nothing has nothing to forget.
  }
}

/** The header for a request to Hybro's API; empty when signed out. */
export function browserTokenHeader(): Record<string, string> {
  try {
    const token = localStorage.getItem(BROWSER_TOKEN_KEY)
    return token ? { [BROWSER_TOKEN_HEADER]: token } : {}
  } catch {
    return {}
  }
}
