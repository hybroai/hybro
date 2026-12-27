import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ballId, GroupsMap, type MapItem } from '@/components/groups/groups-map'
import type { AgentRow } from '@/lib/agent-list-state'
import { groupRows } from '@/lib/group-rows'
import type { AgentGroup } from '@/lib/types/agent-group'
import type { Agent } from '@/lib/types/response'

const agent = (agent_id: string, name: string, more: Partial<Agent> = {}) => ({ agent: { agent_id, name, status: 'active', source: 'cloud', ...more } as Agent, groups: [] }) as AgentRow
const AGENTS = [
  agent('a', 'Test Agent'), agent('b', 'Docs Agent', { status: 'inactive' }),
  agent('c', 'Weather Agent', { status: 'inactive', inactive_reason: 'provider_not_configured' }),
  agent('d', 'An agent with a very long name that does not fit'), agent('e', 'Lone Agent'),
]
const group = (group_id: string, name: string, agents: string[]) => ({ group_id, name, agents, type: 'user', owner_id: 'owner' }) as AgentGroup
const GROUPS = [group('g', 'Finance', ['a', 'b', 'gone']), group('h', 'Travel', ['b', 'c', 'd'])]
const FINANCE: MapItem = { kind: 'group', id: 'g' }

const select = vi.fn()
let stage = { left: 280, width: 1128, height: 664 }
let resized = () => {}
const LETTER = 6

beforeEach(() => {
  stage = { left: 280, width: 1128, height: 664 }
  // Without movement every change is there at once.
  vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('ResizeObserver', class { constructor(callback: () => void) { resized = callback } observe() {} disconnect() {} })
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(() => ({ ...stage, top: 0, right: 0, bottom: 0, x: 0, y: 0, toJSON() {} }))
  Object.assign(SVGElement.prototype, {
    getComputedTextLength(this: SVGElement) { return this.textContent!.length * LETTER },
    setPointerCapture() {}, releasePointerCapture() {}, hasPointerCapture: () => false,
  })
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  select.mockClear()
})

const pane = { current: null as HTMLElement | null }
const map = (selected: MapItem | null = null, agents = AGENTS, groups = GROUPS) => (
  <GroupsMap groups={groupRows(groups, agents)} agents={agents} selected={selected} onSelect={select} sidePane={pane} />
)
const ball = (item: MapItem) => document.getElementById(ballId(item))!
const numbers = (element: Element) => element.getAttribute('transform')!.match(/-?[\d.]+(e-?\d+)?/g)!.map(Number)
const view = () => { const [x, y, k] = numbers(document.querySelector('.groups-map svg > g')!); return { x, y, k } }
const places = () => [...document.querySelectorAll('[data-ball]')].map(item => numbers(item))
/** The box of a ball with its name, on the screen. */
function box(element: Element) {
  const [x, y] = numbers(element)
  const { x: left, y: top, k } = view()
  const half = element.querySelector('text')!.textContent!.length * LETTER / 2
  return { left: (x - half) * k + left, right: (x + half) * k + left, top: (y - 26) * k + top, bottom: (y + 6) * k + top }
}
const boxes = () => [...document.querySelectorAll('[data-ball]')].map(box)
/** No name covers another name or ball. */
function apart() {
  const all = boxes()
  all.forEach((a, index) => all.slice(index + 1).forEach(b => {
    expect(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top).toBe(true)
  }))
}
/** Two frames: the pane is measured in the first. */
const frames = () => act(() => new Promise<void>(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))))

describe('the map of groups', () => {
  it('shows every group and agent with its name, and a line to each member that is there', () => {
    render(map())
    expect(screen.getAllByRole('button', { name: /, (group|agent)/ }).map(item => item.getAttribute('aria-label'))).toEqual([
      'Finance, group, 3 agents', 'Travel, group, 3 agents', 'Test Agent, agent', 'Docs Agent, agent, offline', 'Weather Agent, agent',
      'An agent with a very long name that does not fit, agent', 'Lone Agent, agent',
    ])
    expect(ball({ kind: 'agent', id: 'd' }).querySelector('text')).toHaveTextContent('An agent with a very long nam…')
    expect(document.querySelectorAll('line')).toHaveLength(5)
    // Dashed only when offline, not while it waits for a model provider.
    expect([...document.querySelectorAll('.ball.offline')].map(item => item.id)).toEqual([ballId({ kind: 'agent', id: 'b' })])
  })

  it('opens with everything in view and no name over another', () => {
    render(map())
    const all = boxes()
    for (const { left, right, top, bottom } of all) {
      expect(left).toBeGreaterThanOrEqual(0)
      expect(right).toBeLessThanOrEqual(stage.width)
      expect(top).toBeGreaterThanOrEqual(0)
      expect(bottom).toBeLessThanOrEqual(stage.height - 46)
    }
    apart()
    expect(view().k).toBeLessThanOrEqual(1.41)
    expect(screen.getByText(`${Math.round(view().k * 100)}%`)).toBeInTheDocument()
  })

  it('moves no ball for a new status or name, only when one comes or goes', () => {
    const { rerender } = render(map())
    const before = places()
    rerender(map(null, [agent('a', 'Test Agent', { status: 'inactive' }), ...AGENTS.slice(1)], [group('g', 'Money', ['a', 'b', 'gone']), GROUPS[1]]))
    expect(screen.getByRole('button', { name: 'Money, group, 3 agents' })).toBeInTheDocument()
    expect(places()).toEqual(before)
    rerender(map(null, AGENTS.slice(0, 4)))
    expect(places()).toHaveLength(6)
    expect(places()).not.toEqual(before.slice(0, 6))
  })

  it('moves beside the pane only as far as the chosen ball needs, and back', async () => {
    const { rerender } = render(map())
    const before = view()
    const element = document.createElement('div')
    // The ball, its agents and their names have to fit on the left.
    Object.defineProperty(element, 'offsetLeft', { value: stage.left + 420 })
    pane.current = element
    rerender(map(FINANCE))
    await frames()
    expect(view()).not.toEqual(before)
    for (const item of [FINANCE, { kind: 'agent', id: 'a' }, { kind: 'agent', id: 'b' }] as MapItem[]) {
      expect(box(ball(item)).left).toBeGreaterThanOrEqual(0)
      expect(box(ball(item)).right).toBeLessThanOrEqual(420)
    }
    pane.current = null
    rerender(map())
    await frames()
    expect(view()).toEqual(before)
  })

  it('forgets a zoom made beside the pane when it closes', async () => {
    const { rerender } = render(map())
    const before = view()
    rerender(map(FINANCE))
    await frames()
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    rerender(map())
    await frames()
    expect(view()).toEqual(before)
    resized()
    await frames()
    expect(view()).toEqual(before)
  })

  it.each<[string, (show: (agents?: AgentRow[]) => void) => void]>([
    ['Show all', () => fireEvent.click(screen.getByRole('button', { name: 'Show all' }))],
    ['a new size', () => resized()],
    ['another agent', show => show([...AGENTS, agent('f', 'New Agent')])],
  ])('forgets such a zoom also after %s', async (_, happens) => {
    const { rerender } = render(map())
    const { k } = view()
    rerender(map(FINANCE))
    await frames()
    let agents = AGENTS
    happens((next = AGENTS) => { agents = next; rerender(map(FINANCE, next)) })
    await frames()
    for (let index = 0; index < 2; index++) fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    rerender(map(null, agents))
    await frames()
    expect(view().k).toBeCloseTo(k)
    for (const { left, right } of boxes()) {
      expect(left).toBeGreaterThanOrEqual(0)
      expect(right).toBeLessThanOrEqual(stage.width)
    }
  })

  it('places the balls for the whole map, also beside a pane', async () => {
    const { rerender } = render(map())
    const before = places()
    const element = document.createElement('div')
    Object.defineProperty(element, 'offsetLeft', { configurable: true, value: stage.left + 420 })
    pane.current = element
    rerender(map(FINANCE))
    await frames()
    // The pane comes nearer in a smaller window: the ball gets out from under it.
    Object.defineProperty(element, 'offsetLeft', { value: stage.left + 330 })
    resized()
    await frames()
    expect(box(ball(FINANCE)).right).toBeLessThanOrEqual(330)
    fireEvent.click(screen.getByRole('button', { name: 'Reset layout' }))
    await frames()
    pane.current = null
    places().flat().forEach((value, index) => expect(value).toBeCloseTo(before.flat()[index], 3))
  })

  it('hears a click without a pointer, and none after a cancelled press', () => {
    render(map())
    const graph = document.querySelector('svg[role="group"]')!
    // A screen reader sends only the click.
    fireEvent.click(ball(FINANCE), { detail: 0 })
    expect(select).toHaveBeenLastCalledWith(FINANCE)
    fireEvent.click(graph, { detail: 0 })
    expect(select).toHaveBeenLastCalledWith(null)
    select.mockClear()
    fireEvent.pointerDown(ball(FINANCE), { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
    fireEvent.pointerCancel(ball(FINANCE), { pointerId: 1, clientX: 300, clientY: 9 })
    fireEvent.click(ball(FINANCE), { detail: 1 })
    expect(select).not.toHaveBeenCalled()
  })

  it('makes room for names that a new size draws larger', async () => {
    render(map())
    const before = SVGElement.prototype as unknown as { getComputedTextLength: () => number }
    const measure = before.getComputedTextLength
    try {
      before.getComputedTextLength = function (this: SVGElement) { return this.textContent!.length * LETTER * 1.6 }
      const old = places()
      resized()
      await frames()
      expect(places()).not.toEqual(old)
    } finally {
      before.getComputedTextLength = measure
    }
  })

  it('does not take a sideways swipe for a zoom', async () => {
    render(map())
    const { k } = view()
    fireEvent.wheel(document.querySelector('svg[role="group"]')!, { deltaX: 40, deltaY: 0 })
    stage = { ...stage, width: 500 }
    resized()
    await frames()
    expect(view().k).toBeLessThan(k)
  })

  it('keeps a chosen zoom, of 300% at most, in a new size', async () => {
    render(map())
    for (let index = 0; index < 6; index++) fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    await frames()
    expect(view().k).toBe(3)
    stage = { ...stage, width: 900 }
    resized()
    await frames()
    expect(view().k).toBe(3)
  })

  it('goes on to where it was going when a ball is clicked on the way, and stops for a drag', () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    vi.useFakeTimers({ toFake: ['requestAnimationFrame', 'cancelAnimationFrame', 'performance'] })
    try {
      const { rerender, unmount } = render(map())
      const wait = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })
      const element = document.createElement('div')
      Object.defineProperty(element, 'offsetLeft', { value: stage.left + 420 })
      const show = (item: MapItem | null) => { pane.current = item && element; rerender(map(item)) }
      wait(400)
      const before = view()
      show(FINANCE)
      wait(400)
      const beside = view()
      expect(beside.x).toBeLessThan(before.x)
      show(null)
      wait(100)
      const midway = view()
      expect(midway.x).toBeGreaterThan(beside.x)
      expect(midway.x).toBeLessThan(before.x)
      const at = { pointerId: 1, button: 0, clientX: 500, clientY: 9 }
      fireEvent.pointerDown(ball(FINANCE), at)
      fireEvent.pointerUp(ball(FINANCE), at)
      fireEvent.click(ball(FINANCE), { detail: 1 })
      expect(select).toHaveBeenLastCalledWith(FINANCE)
      show(FINANCE)
      wait(400)
      show(null)
      wait(400)
      expect(view()).toEqual(before)
      show(FINANCE)
      wait(400)
      show(null)
      wait(100)
      // The ground under the pointer goes with it from where the view is now.
      const graph = document.querySelector('.groups-map svg')!
      fireEvent.pointerDown(graph, at)
      const start = view()
      fireEvent.pointerMove(graph, { ...at, clientX: 510 })
      wait(400)
      expect(view()).toEqual({ ...start, x: start.x + 10 })
      fireEvent.pointerUp(graph, { ...at, clientX: 510 })
      fireEvent.keyDown(graph, { key: '0' })
      wait(400)
      expect(view()).toEqual(before)
      // The wheel and the arrow keys stop it too.
      for (const act of [() => fireEvent.wheel(graph, { clientX: 500, clientY: 9, deltaY: 10 }), () => fireEvent.keyDown(graph, { key: 'ArrowLeft' })]) {
        show(FINANCE)
        wait(100)
        act()
        wait(20)
        const stopped = view()
        wait(400)
        expect(view()).toEqual(stopped)
        show(null)
        wait(400)
      }
      // Nothing goes on after the map is gone.
      show(FINANCE)
      wait(100)
      unmount()
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      pane.current = null
      vi.useRealTimers()
    }
  })

  it('goes back to all balls and the old zoom when the size or the names changed beside the pane', async () => {
    let ready = () => {}
    Object.defineProperty(document, 'fonts', { configurable: true, value: { ready: new Promise<void>(done => { ready = done }) } })
    const { rerender } = render(map())
    const { k } = view()
    const zoomIn = () => fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    rerender(map(FINANCE))
    await frames()
    zoomIn()
    resized()
    rerender(map())
    await frames()
    expect(view().k).toBe(k)
    rerender(map(FINANCE))
    await frames()
    const before = places()
    Object.assign(SVGElement.prototype, { getComputedTextLength(this: SVGElement) { return this.textContent!.length * LETTER * 1.6 } })
    ready()
    await waitFor(() => expect(places()).not.toEqual(before))
    rerender(map())
    await frames()
    const closed = view()
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }))
    await frames()
    expect(view()).toEqual(closed)
    Reflect.deleteProperty(document, 'fonts')
  })

  it('never zooms in on Zoom out', async () => {
    const many = Array.from({ length: 70 }, (_, index) => agent(`m${index}`, `An agent with a long name ${index}`))
    const one = [group('g', 'Finance', many.map(row => row.agent.agent_id))]
    stage = { left: 0, width: 860, height: 600 }
    const element = document.createElement('div')
    Object.defineProperty(element, 'offsetLeft', { value: 270 })
    const { rerender } = render(map(null, many, one))
    pane.current = element
    rerender(map(FINANCE, many, one))
    await frames()
    pane.current = null
    const { k } = view()
    expect(k).toBeLessThan(0.5)
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }))
    await frames()
    expect(view().k).toBeLessThanOrEqual(k)
  })

  it('stays where it is when the pane leaves no room', async () => {
    const { rerender } = render(map())
    for (let index = 0; index < 4; index++) fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    await frames()
    const before = view()
    const element = document.createElement('div')
    Object.defineProperty(element, 'offsetLeft', { value: stage.left + 200 })
    pane.current = element
    rerender(map(FINANCE))
    await frames()
    pane.current = null
    expect(view()).toEqual(before)
  })

  it('fits again after a new size, unless a ball is chosen', async () => {
    const { rerender } = render(map())
    const before = view()
    stage = { ...stage, width: 700 }
    resized()
    await frames()
    const narrow = view()
    expect(narrow).not.toEqual(before)
    rerender(map(FINANCE))
    await frames()
    const chosen = view()
    stage = { ...stage, width: 1128 }
    resized()
    await frames()
    expect(view()).toEqual(chosen)
    rerender(map())
    await frames()
    expect(view()).toEqual(before)
  })

  it('opens a ball by a click or a key, and closes by a click beside them', () => {
    render(map())
    const press = (target: Element) => {
      fireEvent.pointerDown(target, { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
      fireEvent.pointerUp(target, { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
      // Only the click counts, so that it cannot press what opens there.
      expect(select).not.toHaveBeenCalled()
      fireEvent.click(target, { detail: 1 })
    }
    const before = places()
    press(ball(FINANCE).querySelector('circle')!)
    expect(select).toHaveBeenLastCalledWith(FINANCE)
    expect(places()).toEqual(before)
    select.mockClear()
    press(document.querySelector('.groups-map svg')!)
    expect(select).toHaveBeenLastCalledWith(null)
    for (const key of ['Enter', ' ']) {
      fireEvent.keyDown(ball({ kind: 'agent', id: 'e' }), { key })
      expect(select).toHaveBeenLastCalledWith({ kind: 'agent', id: 'e' })
    }
    select.mockClear()
    // The pane closes on Escape itself.
    for (const key of ['Escape', 'Enter']) fireEvent.keyDown(document.querySelector('.groups-map svg')!, { key })
    expect(select).not.toHaveBeenCalled()
  })

  it('takes a hand that shakes for a click', () => {
    render(map())
    fireEvent.pointerDown(ball(FINANCE), { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
    fireEvent.pointerMove(ball(FINANCE), { pointerId: 1, clientX: 303, clientY: 9 })
    fireEvent.pointerUp(ball(FINANCE), { pointerId: 1, clientX: 303, clientY: 9 })
    fireEvent.click(ball(FINANCE), { detail: 1 })
    expect(select).toHaveBeenLastCalledWith(FINANCE)
  })

  it('finds places where no lines cross and no names touch', () => {
    // The first start leaves lines that cross here, and without the push names touch.
    const many = Array.from({ length: 14 }, (_, index) => agent(`m${index}`, `Some Agent ${index}`))
    const sets = [[1, 12, 6, 11], [9, 1, 10], [2, 0, 1], [1, 4, 2, 0], [7, 13, 11]]
    render(map(null, many, sets.map((set, index) => group(`${index}`, `Team ${index}`, set.map(id => `m${id}`)))))
    const lines = [...document.querySelectorAll('line')].map(line => ({ from: line.dataset.from, to: line.dataset.to, at: ['x1', 'y1', 'x2', 'y2'].map(name => Number(line.getAttribute(name))) }))
    const side = ([ax, ay, bx, by]: number[], x: number, y: number) => Math.sign((bx - ax) * (y - ay) - (by - ay) * (x - ax))
    const splits = (a: number[], [x1, y1, x2, y2]: number[]) => side(a, x1, y1) * side(a, x2, y2) < 0
    const crossed = lines.flatMap((a, index) => lines.slice(index + 1).filter(b => a.from !== b.from && a.to !== b.to && splits(a.at, b.at) && splits(b.at, a.at)))
    expect(crossed).toEqual([])
    apart()
  })

  it('drags a ball, whose neighbors follow', async () => {
    render(map())
    const [before, neighbor] = [FINANCE, { kind: 'agent', id: 'a' } as const].map(item => numbers(ball(item)))
    const { k } = view()
    const target = ball(FINANCE)
    fireEvent.pointerDown(target, { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
    fireEvent.pointerMove(target, { pointerId: 1, clientX: 500, clientY: 9 })
    await frames()
    expect(numbers(target)[0]).toBeCloseTo(before[0] + 200 / k, 3)
    expect(numbers(ball({ kind: 'agent', id: 'a' }))[0]).toBeGreaterThan(neighbor[0])
    fireEvent.pointerUp(target, { pointerId: 1, clientX: 500, clientY: 9 })
    fireEvent.click(target, { detail: 1 })
    expect(select).not.toHaveBeenCalled()
  })

  it.each(['another size', 'their font'])('lets go of a held ball when %s changes the names beside the pane', async cause => {
    let ready = () => {}
    Object.defineProperty(document, 'fonts', { configurable: true, value: { ready: new Promise<void>(done => { ready = done }) } })
    try {
      const { rerender } = render(map())
      rerender(map(FINANCE))
      await frames()
      const target = ball(FINANCE)
      const graph = document.querySelector('svg[role="group"]')!
      fireEvent.pointerDown(target, { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
      fireEvent.pointerMove(target, { pointerId: 1, clientX: 900, clientY: 9 })
      await frames()
      const [held] = numbers(target)
      expect(graph).toHaveClass('dragging')
      Object.assign(SVGElement.prototype, { getComputedTextLength(this: SVGElement) { return this.textContent!.length * LETTER * 1.6 } })
      if (cause === 'their font') ready()
      else resized()
      await frames()
      expect(graph).not.toHaveClass('dragging')
      // It finds its place with the others instead of staying under the pointer.
      expect(numbers(target)[0]).toBeLessThan(held - 50)
      const settled = places()
      fireEvent.pointerMove(target, { pointerId: 1, clientX: 950, clientY: 9 })
      fireEvent.pointerUp(target, { pointerId: 1, clientX: 950, clientY: 9 })
      await frames()
      expect(places()).toEqual(settled)
    } finally {
      Reflect.deleteProperty(document, 'fonts')
    }
  })

  it('zooms, pans and shows all again, by buttons and keys', async () => {
    render(map())
    const before = view()
    const graph = document.querySelector('.groups-map svg')!
    const buttons = { 'Zoom out': 0.8, 'Zoom in': 1.25 }
    for (const [name, factor] of Object.entries(buttons)) {
      const { k } = view()
      fireEvent.click(screen.getByRole('button', { name }))
      await frames()
      expect(view().k).toBeCloseTo(k * factor)
    }
    fireEvent.keyDown(graph, { key: 'ArrowLeft' })
    fireEvent.keyDown(graph, { key: '-' })
    await frames()
    expect(view()).not.toEqual(before)
    fireEvent.keyDown(graph, { key: '0' })
    await frames()
    expect(view()).toEqual(before)
    fireEvent.keyDown(graph, { key: '+' })
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }))
    await frames()
    expect(view()).toEqual(before)
  })

  it('zooms at the wheel and between two fingers, and moves by its ground', async () => {
    render(map())
    const graph = document.querySelector('.groups-map svg')!
    const at = { clientX: stage.left + 300, clientY: 200 }
    /** What is under a point of the map. */
    const under = (x: number, y: number) => { const now = view(); return [(x - now.x) / now.k, (y - now.y) / now.k] }
    const near = (a: number[], b: number[]) => a.forEach((value, index) => expect(value).toBeCloseTo(b[index], 6))
    const spot = under(300, 200)
    const { k } = view()
    fireEvent.wheel(graph, { ...at, deltaY: 200 })
    await frames()
    expect(view().k).toBeLessThan(k)
    near(under(300, 200), spot)

    // Two fingers go apart around their middle; then one of them goes on alone.
    const start = view()
    const middle = under(300, 200)
    fireEvent.pointerDown(graph, { pointerId: 1, button: 0, clientX: stage.left + 250, clientY: 200 })
    fireEvent.pointerDown(graph, { pointerId: 2, button: 0, clientX: stage.left + 350, clientY: 200 })
    fireEvent.pointerMove(graph, { pointerId: 1, clientX: stage.left + 225, clientY: 200 })
    fireEvent.pointerMove(graph, { pointerId: 2, clientX: stage.left + 375, clientY: 200 })
    await frames()
    expect(view().k).toBeCloseTo(start.k * 1.5)
    near(under(300, 200), middle)
    fireEvent.pointerUp(graph, { pointerId: 1, clientX: stage.left + 225, clientY: 200 })
    const alone = view()
    fireEvent.pointerMove(graph, { pointerId: 2, clientX: stage.left + 395, clientY: 230 })
    await frames()
    expect(view()).toEqual({ x: alone.x + 20, y: alone.y + 30, k: alone.k })
    fireEvent.pointerUp(graph, { pointerId: 2, clientX: stage.left + 395, clientY: 230 })
    fireEvent.click(graph, { detail: 1 })
    expect(select).not.toHaveBeenCalled()
  })

  it('places the balls anew on Reset layout', async () => {
    render(map())
    const before = places()
    const target = ball(FINANCE)
    fireEvent.pointerDown(target, { pointerId: 1, button: 0, clientX: 300, clientY: 9 })
    fireEvent.pointerMove(target, { pointerId: 1, clientX: 700, clientY: 9 })
    fireEvent.pointerUp(target, { pointerId: 1, clientX: 700, clientY: 9 })
    await frames()
    expect(places()).not.toEqual(before)
    fireEvent.click(screen.getByRole('button', { name: 'Reset layout' }))
    await frames()
    places().flat().forEach((value, index) => expect(value).toBeCloseTo(before.flat()[index], 3))
  })

  it('keeps a ball and its neighbors bright, the one under the pointer before the chosen one', () => {
    render(map(FINANCE))
    const dim = () => [...document.querySelectorAll('.ball.dim')].map(item => item.id.replace('ball-', ''))
    expect(dim()).toEqual(['group:h', 'agent:c', 'agent:d', 'agent:e'])
    expect(document.querySelectorAll('line.lit')).toHaveLength(2)
    expect(ball(FINANCE)).toHaveAttribute('aria-pressed', 'true')
    fireEvent.pointerOver(ball({ kind: 'agent', id: 'e' }))
    expect(dim()).toHaveLength(6)
    fireEvent.pointerOut(ball({ kind: 'agent', id: 'e' }))
    expect(dim()).toHaveLength(4)
  })

  it('measures the names again when their font is there', async () => {
    let ready = () => {}
    Object.defineProperty(document, 'fonts', { configurable: true, value: { ready: new Promise<void>(done => { ready = done }) } })
    render(map())
    const before = places()
    Object.assign(SVGElement.prototype, { getComputedTextLength(this: SVGElement) { return this.textContent!.length * LETTER * 1.6 } })
    ready()
    await waitFor(() => expect(places()).not.toEqual(before))
    Reflect.deleteProperty(document, 'fonts')
  })
})
