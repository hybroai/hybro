import { describe, expect, it } from 'vitest'
import { readdirSync, readFileSync } from 'fs'
import { join } from 'path'

const css = readFileSync(join(process.cwd(), 'src/app/globals.css'), 'utf8')

type Rgb = [number, number, number]

/** The color tokens a theme block sets, by name, without the `--color-` prefix. */
function tokens(selector: ':root' | '.dark'): Map<string, string> {
  const block = new RegExp(`^${selector} \\{\\n([\\s\\S]*?)^\\}`, 'm').exec(css)
  if (!block) throw new Error(`globals.css has no ${selector} block`)
  return new Map([...block[1].matchAll(/^\s*--(?:color-)?([\w-]+):\s*([^;]+);/gm)].map(([, name, value]) => [name, value]))
}

const TRIPLET = /^([\d.]+) ([\d.]+)% ([\d.]+)%$/
const root = tokens(':root')
const themes = { light: root, dark: new Map([...root, ...tokens('.dark')]) }

function rgb(theme: Map<string, string>, name: string): Rgb {
  const value = theme.get(name)
  if (!value) throw new Error(`no color token named ${name}`)
  const alias = /^var\(--color-([\w-]+)\)$/.exec(value)
  if (alias) return rgb(theme, alias[1])
  const triplet = TRIPLET.exec(value)
  if (!triplet) throw new Error(`${name} is not an HSL triplet: ${value}`)
  const [h, s, l] = [Number(triplet[1]), Number(triplet[2]) / 100, Number(triplet[3]) / 100]
  const channel = (n: number) => {
    const k = (n + h / 30) % 12
    return Math.round(255 * (l - s * Math.min(l, 1 - l) * Math.max(-1, Math.min(k - 3, 9 - k, 1))))
  }
  return [channel(0), channel(8), channel(4)]
}

function luminance(color: Rgb): number {
  const [r, g, b] = color.map((value) => {
    const c = value / 255
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a: Rgb, b: Rgb): number {
  const [low, high] = [luminance(a), luminance(b)].sort((x, y) => x - y)
  return (high + 0.05) / (low + 0.05)
}

const over = (top: Rgb, bottom: Rgb, alpha: number): Rgb =>
  top.map((value, i) => value * alpha + bottom[i] * (1 - alpha)) as Rgb

const SURFACES = ['sidebar', 'background', 'card', 'popover', 'muted', 'accent', 'secondary', 'search']
const STATES = ['status-online', 'status-offline', 'status-warning', 'status-error', 'status-running', 'status-client']
const TEXTS = ['foreground', 'muted-foreground', 'sidebar-foreground', 'brand', 'link', ...STATES]
const FILLS: [text: string, fill: string][] = [
  ['primary-foreground', 'primary'],
  ['brand', 'brand-soft'],
  ['status-error', 'destructive-soft'],
  ['secondary-foreground', 'secondary'],
  ['sidebar-accent-foreground', 'sidebar-accent'],
  ['status-warning', 'status-warning-soft'],
  ['status-running', 'status-running-soft'],
  ['client-badge', 'client-badge-soft'],
]

describe.each(Object.entries(themes))('%s theme contrast', (_name, theme) => {
  const below = (limit: number, pairs: [string, number][]) =>
    pairs.filter(([, value]) => value < limit).map(([pair, value]) => `${pair}: ${value.toFixed(2)}`)

  it('keeps every text color readable on every surface', () => {
    const pairs = [
      ...TEXTS.flatMap((text) => SURFACES.map((surface) => [text, surface])),
      ...FILLS,
    ].map(([text, surface]): [string, number] =>
      [`${text} on ${surface}`, contrast(rgb(theme, text), rgb(theme, surface))])
    expect(below(4.5, pairs)).toEqual([])
  })

  it('keeps state text readable on a 10% tint of its own color', () => {
    const pairs = STATES.flatMap((state) => ['sidebar', 'background', 'card', 'popover'].map((surface): [string, number] => {
      const text = rgb(theme, state)
      return [`${state} on its tint over ${surface}`, contrast(text, over(text, rgb(theme, surface), 0.1))]
    }))
    expect(below(4.5, pairs)).toEqual([])
  })

  it('keeps a button readable under the mouse, when what is behind it shows through a little', () => {
    const pairs = [['brand', 'brand-soft'], ['brand', 'secondary'], ['status-error', 'destructive-soft']].flatMap(([text, fill]) => ['background', 'card', 'popover'].map((surface): [string, number] =>
      [`${text} on ${fill}/80 over ${surface}`, contrast(rgb(theme, text), over(rgb(theme, fill), rgb(theme, surface), 0.8))]))
    expect(below(4.5, pairs)).toEqual([])
  })

  it('gives the red button the same light as the blue one', () => {
    const apart = (a: string, b: string) => Math.abs(luminance(rgb(theme, a)) - luminance(rgb(theme, b)))
    expect(apart('status-error', 'brand')).toBeLessThan(0.02)
    expect(apart('destructive-soft', 'brand-soft')).toBeLessThan(0.02)
  })

  it('keeps the focus outline visible on every surface', () => {
    const pairs = SURFACES.map((surface): [string, number] =>
      [`ring on ${surface}`, contrast(rgb(theme, 'ring'), rgb(theme, surface))])
    expect(below(3, pairs)).toEqual([])
  })
})

describe.each(Object.entries(themes))('%s theme shapes', (name, theme) => {
  const least = (color: string, surfaces: string[], alpha = 1) => Math.min(...surfaces.map(surface => {
    const under = rgb(theme, surface)
    return contrast(over(rgb(theme, color), under, alpha), under)
  }))

  it('shows an amber bar on a lane, also a chosen one, and an amber dot on every page', () => {
    expect(least('status-warning-fill', ['card', 'accent', 'background', 'popover'])).toBeGreaterThanOrEqual(3)
    // Bright, so that it stands out; the text needs a darker one in light.
    expect(luminance(rgb(theme, 'status-warning-fill'))).toBeGreaterThan(name === 'light' ? 0.2 : 0.4)
  })

  it('shows the bin of a permission before the pointer is on its row', () => {
    const rest = /inline-flex opacity-(\d+) transition-opacity/.exec(readFileSync(join(process.cwd(), 'src/components/rules/rules-page.tsx'), 'utf8'))
    expect(least('muted-foreground', ['background'], Number(rest?.[1]) / 100)).toBeGreaterThanOrEqual(3)
  })
})

describe('color tokens', () => {
  it('gives every color of one theme a value in the other', () => {
    // An alias (`var(--color-x)`) follows the theme by itself, so it is set once.
    const own = (selector: ':root' | '.dark') =>
      [...tokens(selector)].filter(([, value]) => !value.startsWith('var(')).map(([name]) => name).sort()
    expect(own('.dark')).toEqual(own(':root'))
  })

  it('registers the sidebar color under the name the class bg-sidebar uses', () => {
    expect(css).toContain('--color-sidebar: hsl(var(--color-sidebar));')
  })
})

/** Files that keep a look of their own: marketing pages, and the picture viewer, white on black in both themes. */
const OWN_LOOK = ['app/(portal)/about/', 'app/(portal)/pricing/', 'components/portal/portal-footer.tsx', 'components/image-lightbox.tsx']

const PALETTE = 'slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose'
const REMOVED = [
  'sidebar-background', 'sidebar-primary', 'sidebar-ring', 'surface-raised', 'status-unverified', 'agent-color-',
  'graph-highlight', 'graph-agent-offline', 'spaceGrotesk', 'btn-brand-gradient',
]
const FIXED: [what: string, pattern: RegExp, allowed: string[]][] = [
  ['a fixed color', /(?<![\w&])#(?:[\da-f]{8}|[\da-f]{6}|[\da-f]{3,4})\b|\brgba?\(|\bhsla?\(\s*\d/i, [
    'app/globals.css',
    // The shadow of a floating button, the same in both themes.
    'hooks/useTextSelectionQuote.ts',
  ]],
  ['a Tailwind palette class', new RegExp(String.raw`-(?:(?:${PALETTE})-\d{2,3}|black|white)(?=[\s'"\`/\]!]|$)`), []],
  ['a red of its own: the text is status-error, the fill destructive-soft', /\b(?:text|bg|border)-destructive(?!-soft)/, []],
  ['a hidden focus outline', /\boutline-(?:none|hidden)\b|\boutline:\s*none/, [
    // Code moves the focus here, or a parent shows it.
    'components/composer/HitlResponseBar.tsx', 'components/sessions/conversation.tsx',
    'components/ui/questionnaire.tsx', 'components/ui/dropdown-menu.tsx', 'components/room-chat-input.tsx', 'components/groups/groups-map.css',
    'components/portal/portal-frame.tsx', 'components/portal/console-search.tsx', 'components/data-table.tsx', 'components/side-pane.tsx', 'components/settings/provider-dialog.tsx', 'components/settings/form-rows.tsx',
    'components/page-header.tsx', 'components/settings/logs-tab.tsx',
  ]],
  ['its own focus ring', /\bfocus(?:-visible)?:(?:ring|border)\b/, []],
  ['a hover that a card hides', /\bhover:bg-muted(?!-)/, []],
  ['a color token without its prefix, which draws nothing', /\bhsla?\(var\(--(?!color-|graph-)/, ['app/globals.css']],
  ['a fill in the amber of text: a fill is status-warning-fill', /\bbg-status-warning(?![\w/-])/, []],
  ['a removed token', new RegExp(String.raw`\b(?:color-)?(?:${REMOVED.join('|')})|\b(?:color|text|bg|border)-(?:chart-\d|icon-\w+)`), []],
  ['the old brand', /\bhybro-(?:hy|bro)\b/, ['app/globals.css', 'components/logo.tsx']],
]

// A new button takes its look from `ui/button.tsx`; this was the look of the main one.
const OWN_BUTTON = /\bbg-primary(?![\w-]).*\btext-primary-foreground\b|\btext-primary-foreground\b.*\bbg-primary(?![\w-])/

function styleSources(): [file: string, text: string][] {
  const root = join(process.cwd(), 'src')
  return readdirSync(root, { recursive: true, encoding: 'utf8' })
    .filter((file) => /\.(ts|tsx|css)$/.test(file) && !/\.test\.tsx?$/.test(file) && !OWN_LOOK.some((own) => file.startsWith(own)))
    .map((file) => [file, readFileSync(join(root, file), 'utf8')])
}

describe('components take every color from the tokens', () => {
  it.each(FIXED)('finds no file with %s', (_what, pattern, allowed) => {
    const files = styleSources()
    // Zero files means the scan is broken, not that the code is clean.
    expect(files.length).toBeGreaterThan(100)
    const offenders = files
      .filter(([file]) => !allowed.includes(file))
      .flatMap(([file, text]) => text.split('\n').flatMap((line, index) => {
        const found = pattern.exec(line)
        return found ? [`${file}:${index + 1}: ${found[0].trim()}`] : []
      }))
    expect(offenders.join('\n')).toBe('')
  })

  it('finds no button that draws the main look itself', () => {
    const offenders = styleSources()
      .filter(([file]) => !file.startsWith('components/ui/'))
      .flatMap(([file, text]) => text.split('\n').flatMap((line, index) => OWN_BUTTON.test(line) ? [`${file}:${index + 1}`] : []))
    expect(offenders).toEqual([])
  })
})
