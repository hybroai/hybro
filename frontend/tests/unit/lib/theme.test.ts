import { describe, expect, it } from 'vitest'
import { readFileSync } from 'fs'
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

const SURFACES = ['sidebar', 'background', 'card', 'popover', 'muted', 'accent', 'secondary']
const STATES = ['status-online', 'status-offline', 'status-warning', 'status-error', 'status-running', 'status-client']
const TEXTS = ['foreground', 'muted-foreground', 'sidebar-foreground', 'link', ...STATES]
const FILLS: [text: string, fill: string][] = [
  ['primary-foreground', 'primary'],
  ['destructive-foreground', 'destructive'],
  ['secondary-foreground', 'secondary'],
  ['sidebar-accent-foreground', 'sidebar-accent'],
  ['status-warning', 'status-warning-soft'],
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

  it('keeps the focus outline visible on every surface', () => {
    const pairs = SURFACES.map((surface): [string, number] =>
      [`ring on ${surface}`, contrast(rgb(theme, 'ring'), rgb(theme, surface))])
    expect(below(3, pairs)).toEqual([])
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
