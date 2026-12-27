import type { RefObject } from 'react'
import {
  forceCollide,
  forceLink,
  forceManyBody,
  forceSimulation,
  forceX,
  forceY,
  type SimulationNodeDatum
} from 'd3-force'

interface Point {
  x: number
  y: number
}
interface View extends Point {
  k: number
}
interface Ball extends SimulationNodeDatum {
  key: string
  group: boolean
  x: number
  y: number
  element: SVGGElement
  /** Half the width of its name. */
  half: number
}
interface Line {
  source: Ball
  target: Ball
  element: SVGLineElement
}
type Drag = { pointerId: number; x: number; y: number; moved: boolean; ox: number; oy: number } & (
  | { kind: 'node'; node: Ball }
  | { kind: 'pan' }
)

export interface MapProps {
  /** The key of the chosen ball. */
  selected: string | null
  /** null for a click beside the balls. */
  onSelect: (key: string | null) => void
  onZoomChange: (percent: number) => void
  /** The pane over the right side of the page while a ball is chosen. */
  sidePane: RefObject<HTMLElement | null>
}

export interface MapController {
  update: (props: MapProps) => void
  zoom: (factor: number) => void
  /** Shows all balls. */
  fitAll: () => void
  /** Places the balls anew. */
  resetLayout: () => void
  destroy: () => void
}

const MAX_FIT = 1.41
/** A map this narrow has its legend above the balls (`groups-map.tsx`). */
const NARROW = 520
/** The room of the buttons below the balls. */
const BOTTOM = 56
/** What a ball takes above its middle, with the name, and below it. */
const ABOVE = 28
const BELOW = 10
/** With less room beside the pane the map stays as it is. */
const MIN_ROOM = 240

/** Moves the balls of a map, which React draws, and its view. */
export function createMapController(graph: SVGSVGElement, scene: SVGGElement): MapController {
  const stage = graph.parentElement
  if (!stage) throw new Error('The map needs an element around it.')
  const listeners = new AbortController()
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
  const pointers = new Map<number, Point>()
  let ballsByKey = new Map<string, Ball>()
  let linesByKey = new Map<string, Line>()
  let balls: Ball[] = []
  let lines: Line[] = []
  let props: MapProps | undefined
  /** The zoom the reader chose; without one the map shows everything. */
  let chosenZoom: number | null = null
  let view: View = { x: 0, y: 0, k: 1 }
  /** From before the pane opened: the zoom the reader chose, and the view while it still fits. */
  let home: { view: View | null; zoom: number | null } | null = null
  let showNext = false
  let minimumZoom = 0.5
  let animation: { started: number; from: View; to: View } | null = null
  let frame = 0
  let suspended = document.hidden
  let disposed = false
  let initialized = false
  let drag: Drag | null = null
  /** What was pressed without a drag, for the click that follows; its key is null beside the balls. */
  let pressed: { key: string | null } | null = null
  let pinch: { distance: number; k: number; wx: number; wy: number } | null = null
  const linkForce = forceLink<Ball, Line>()
    .id((node) => node.key)
    .distance(85)
  const acrossForce = forceX<Ball>()
  const downForce = forceY<Ball>()
  const simulation = forceSimulation<Ball, Line>([])
    .stop()
    .force('link', linkForce)
    .force('charge', forceManyBody<Ball>().strength(-180).distanceMax(260))
    .force('x', acrossForce)
    .force('y', downForce)
    .force(
      'collision',
      forceCollide<Ball>((node) => (node.group ? 24 : 18))
    )
    .force('names', apart)
    .on('tick', requestPaint)
    .on('end', requestPaint)

  function notifyZoom() {
    props?.onZoomChange(Math.round(view.k * 100))
  }
  function requestPaint() {
    if (!frame && !suspended && !disposed) frame = requestAnimationFrame(renderFrame)
  }
  function runSimulation() {
    if (suspended || disposed || !(simulation.alpha() > simulation.alphaMin() || simulation.alphaTarget() > 0)) {
      simulation.stop()
    } else if (motion.matches) {
      simulation.stop().tick(drag?.kind === 'node' ? 12 : 300)
      if (drag?.kind !== 'node') simulation.alpha(0)
      requestPaint()
    } else simulation.restart()
  }
  /** Pushes balls apart until no name covers another name or ball. */
  function apart() {
    for (let i = 0; i < balls.length; i++) {
      const a = balls[i]
      for (let j = i + 1; j < balls.length; j++) {
        const b = balls[j]
        const dx = b.x - a.x
        const dy = b.y - a.y
        const across = a.half + b.half - Math.abs(dx)
        const down = ABOVE + BELOW - Math.abs(dy)
        if (across <= 0 || down <= 0) continue
        const axis = across < down ? 'x' : 'y'
        const push = (axis === 'x' ? across : down) * 0.3 * ((axis === 'x' ? dx : dy) < 0 ? -1 : 1)
        if (a.fx == null) a[axis] -= push
        if (b.fx == null) b[axis] += push
      }
    }
  }
  /** True when a name got another width. */
  function measure() {
    let changed = false
    for (const ball of balls) {
      const half = ball.element.querySelector('text')!.getComputedTextLength() / 2 + 5
      changed ||= half !== ball.half
      ball.half = half
    }
    return changed
  }
  function bounds(of: Ball[]) {
    return {
      left: Math.min(...of.map((ball) => ball.x - ball.half)),
      right: Math.max(...of.map((ball) => ball.x + ball.half)),
      top: Math.min(...of.map((ball) => ball.y - ABOVE)),
      bottom: Math.max(...of.map((ball) => ball.y + BELOW))
    }
  }
  /** The most zoom that shows this much of the map. */
  function largest({ left, right, top, bottom }: ReturnType<typeof bounds>, width: number) {
    const { height, topInset } = room()
    return Math.max(0.05, Math.min((width - 24) / (right - left), (height - topInset - BOTTOM - 10) / (bottom - top)))
  }
  function crossings() {
    const side = (p: Ball, q: Ball, r: Ball) => Math.sign((q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x))
    let count = 0
    lines.forEach(({ source: a, target: b }, index) => {
      for (const { source: c, target: d } of lines.slice(index + 1)) {
        if (a === c || a === d || b === c || b === d) continue
        if (side(a, b, c) !== side(a, b, d) && side(c, d, a) !== side(c, d, b)) count++
      }
    })
    return count
  }
  /**
   * Finds the balls their places. `anew` tries a few starts and keeps the one where
   * the fewest lines cross, then the one that shows largest; else they go on from
   * where they are.
   */
  function settle(anew: boolean) {
    // A held ball would stay where it is held.
    cancelDrag()
    if (home) home.view = null
    if (!balls.length) return
    const { full: width, height } = room()
    // A tall, narrow map pulls the balls into a tall, narrow shape.
    const shape = Math.max(0.35, Math.min(2.4, width / height))
    acrossForce.strength(0.045 / shape)
    downForce.strength(0.045 * shape)
    // It holds up the page, so many balls get fewer.
    const starts = anew ? Math.max(1, Math.min(8, Math.floor(160 / balls.length))) : 1
    let best: { crossed: number; size: number; at: Point[] } | null = null
    for (let start = 0; start < starts; start++) {
      if (anew) {
        balls.forEach((ball, index) => {
          const distance = 60 * Math.sqrt(0.5 + index)
          const angle = index * 2.39996 + start * 0.785
          ball.x = distance * Math.cos(angle) * shape
          ball.y = distance * Math.sin(angle)
          ball.vx = ball.vy = 0
        })
        // Agents start around their group, so that the groups do not mix.
        lines.toReversed().forEach(({ source, target }, index) => {
          target.x = source.x + 20 * Math.cos(index * 2.39996)
          target.y = source.y + 20 * Math.sin(index * 2.39996)
        })
      }
      simulation.stop().alpha(1).alphaTarget(0).tick(400)
      const crossed = crossings()
      const size = largest(bounds(balls), width)
      if (!best || crossed < best.crossed || (crossed === best.crossed && size > best.size)) {
        best = { crossed, size, at: balls.map(({ x, y }) => ({ x, y })) }
      }
      if (!crossed && size >= 1.2) break
    }
    balls.forEach((ball, index) => {
      Object.assign(ball, best!.at[index])
      ball.vx = ball.vy = 0
    })
    simulation.alpha(0)
    requestPaint()
  }
  function paint() {
    scene.setAttribute('transform', `translate(${view.x} ${view.y}) scale(${view.k})`)
    for (const node of balls) node.element.setAttribute('transform', `translate(${node.x} ${node.y})`)
    for (const link of lines) {
      link.element.setAttribute('x1', String(link.source.x))
      link.element.setAttribute('y1', String(link.source.y))
      link.element.setAttribute('x2', String(link.target.x))
      link.element.setAttribute('y2', String(link.target.y))
    }
  }
  function renderFrame(now: number) {
    frame = 0
    if (suspended || disposed) return
    if (showNext) {
      showNext = false
      show()
    }
    if (animation) {
      const t = Math.max(0, Math.min(1, (now - animation.started) / 300))
      const ease = 1 - (1 - t) ** 3
      view.x = animation.from.x + (animation.to.x - animation.from.x) * ease
      view.y = animation.from.y + (animation.to.y - animation.from.y) * ease
      view.k = animation.from.k + (animation.to.k - animation.from.k) * ease
      if (t === 1) {
        animation = null
        notifyZoom()
      }
    }
    paint()
    if (animation) requestPaint()
  }
  function finishDrag() {
    if (drag?.kind !== 'node') return
    drag.node.fx = drag.node.fy = null
    simulation.alphaTarget(0)
    // Clear the held subject before reduced-motion settling.
    drag = null
    runSimulation()
    requestPaint()
  }
  function cancelDrag() {
    finishDrag()
    drag = null
    pinch = null
    const captured = Array.from(pointers.keys())
    pointers.clear()
    for (const id of captured) if (graph.hasPointerCapture(id)) graph.releasePointerCapture(id)
    graph.classList.remove('dragging')
  }
  /** Takes over what React drew. A ball or a line that comes or goes moves the others. */
  function reconcile() {
    const nextBalls = new Map<string, Ball>()
    const nextLines = new Map<string, Line>()
    let changed = false
    for (const element of scene.querySelectorAll<SVGGElement>('[data-ball]')) {
      const key = element.dataset.ball!
      let ball = ballsByKey.get(key)
      if (!ball) {
        // D3 places a ball without a position.
        ball = { key, group: key.startsWith('group:'), x: NaN, y: NaN, element, half: 0 }
        changed = true
      }
      ball.element = element
      nextBalls.set(key, ball)
    }
    for (const element of scene.querySelectorAll<SVGLineElement>('line')) {
      const source = nextBalls.get(element.dataset.from!)!
      const target = nextBalls.get(element.dataset.to!)!
      const key = JSON.stringify([source.key, target.key])
      let line = linesByKey.get(key)
      if (!line || line.source !== source || line.target !== target) {
        line = { source, target, element }
        changed = true
      }
      line.element = element
      nextLines.set(key, line)
    }
    changed ||= ballsByKey.size !== nextBalls.size || linesByKey.size !== nextLines.size
    if (changed) cancelDrag()
    ballsByKey = nextBalls
    linesByKey = nextLines
    if (changed) {
      balls = Array.from(ballsByKey.values())
      lines = Array.from(linesByKey.values())
      simulation.stop()
      linkForce.links([])
      simulation.nodes(balls)
      linkForce.links(lines)
    }
    measure()
    if (changed) settle(!initialized)
    return changed
  }
  function room() {
    const { left, width, height } = stage!.getBoundingClientRect()
    // Not its rectangle: the pane slides in with a transform.
    const pane = props?.selected ? props.sidePane.current : null
    const beside = pane ? pane.offsetLeft - left - 12 : width
    return { width: beside < MIN_ROOM ? width : Math.min(beside, width), narrow: beside < MIN_ROOM, full: width, height: Math.max(1, height), topInset: width < NARROW ? 44 : 14 }
  }
  function goTo(target: View, now = false) {
    if (now || motion.matches || suspended) {
      view = target
      animation = null
      notifyZoom()
    } else animation = { started: performance.now(), from: { ...view }, to: target }
    requestPaint()
  }
  /** Stops the view where it is now. */
  function halt() {
    animation = null
    notifyZoom()
  }
  function fit(now = false) {
    cancelDrag()
    if (home) home.view = null
    if (!balls.length) return
    const { width, height, topInset } = room()
    const all = bounds(balls)
    const largestFit = Math.min(MAX_FIT, largest(all, width))
    minimumZoom = Math.min(0.5, largestFit)
    const k = chosenZoom ?? largestFit
    goTo({
      k,
      x: width / 2 - ((all.left + all.right) / 2) * k,
      y: topInset + (height - topInset - BOTTOM) / 2 - ((all.top + all.bottom) / 2) * k
    }, now)
  }
  /** Beside the pane: moves only as far as the chosen ball and its lines need. */
  function show() {
    const ball = props?.selected ? ballsByKey.get(props.selected) : undefined
    if (!ball) return
    const near = new Set([ball])
    for (const { source, target } of lines) {
      if (source === ball) near.add(target)
      if (target === ball) near.add(source)
    }
    const { width, height, topInset, narrow } = room()
    if (narrow) return
    const { left, right, top, bottom } = bounds([...near])
    const k = Math.min(view.k, largest({ left, right, top, bottom }, width))
    const x = view.x + ((left + right) / 2) * (view.k - k)
    const y = view.y + ((top + bottom) / 2) * (view.k - k)
    goTo({
      k,
      x: x + Math.max(0, 12 - (left * k + x)) - Math.max(0, right * k + x - (width - 12)),
      y: y + Math.max(0, topInset - (top * k + y)) - Math.max(0, bottom * k + y - (height - BOTTOM))
    })
  }
  function fitAll() {
    chosenZoom = null
    if (home) home.zoom = null
    fit()
  }
  function localPoint(event: MouseEvent): Point {
    const rect = graph.getBoundingClientRect()
    return { x: event.clientX - rect.left, y: event.clientY - rect.top }
  }
  function pointerDistance() {
    const [a, b] = pointers.values()
    return { distance: Math.hypot(a.x - b.x, a.y - b.y), x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
  }
  function onPointerDown(event: PointerEvent) {
    if (!initialized || event.button !== 0 || pointers.size >= 2) return
    pressed = null
    const p = localPoint(event)
    pointers.set(event.pointerId, p)
    graph.setPointerCapture(event.pointerId)
    if (pointers.size === 2) {
      finishDrag()
      drag = null
      halt()
      const d = pointerDistance()
      pinch = { distance: d.distance, k: view.k, wx: (d.x - view.x) / view.k, wy: (d.y - view.y) / view.k }
      return
    }
    const node = ballsByKey.get(ballAt(event.target) ?? '')
    const start = { pointerId: event.pointerId, x: p.x, y: p.y, moved: false }
    if (node) {
      drag = { ...start, kind: 'node', node, ox: node.x, oy: node.y }
    } else drag = { ...start, kind: 'pan', ox: view.x, oy: view.y }
    ;(node?.element ?? graph).focus({ preventScroll: true })
    graph.classList.add('dragging')
  }
  function onPointerMove(event: PointerEvent) {
    if (!pointers.has(event.pointerId)) return
    const p = localPoint(event)
    pointers.set(event.pointerId, p)
    if (pinch && pointers.size === 2) {
      const d = pointerDistance()
      const k = Math.max(Math.min(minimumZoom, pinch.k), Math.min(3, (pinch.k * d.distance) / Math.max(1, pinch.distance)))
      chosenZoom = k
      view = { k, x: d.x - pinch.wx * k, y: d.y - pinch.wy * k }
      notifyZoom()
      requestPaint()
      return
    }
    if (!drag || drag.pointerId !== event.pointerId) return
    const dx = p.x - drag.x
    const dy = p.y - drag.y
    if (!drag.moved) {
      if (Math.hypot(dx, dy) <= 4) return
      drag.moved = true
      // A click lets the view go on to where it was going.
      halt()
      if (drag.kind === 'pan') {
        drag.ox = view.x
        drag.oy = view.y
      }
      if (drag.kind === 'node') simulation.alphaTarget(0.3)
    }
    if (drag.kind === 'pan') {
      view.x = drag.ox + dx
      view.y = drag.oy + dy
    } else {
      drag.node.fx = drag.ox + dx / view.k
      drag.node.fy = drag.oy + dy / view.k
      runSimulation()
    }
    requestPaint()
  }
  function releasePointer(event: PointerEvent) {
    if (!pointers.delete(event.pointerId)) return
    if (graph.hasPointerCapture(event.pointerId)) graph.releasePointerCapture(event.pointerId)
    if (pinch) {
      pinch = null
      const remaining = pointers.entries().next().value
      drag = remaining
        ? {
            kind: 'pan',
            pointerId: remaining[0],
            x: remaining[1].x,
            y: remaining[1].y,
            moved: true,
            ox: view.x,
            oy: view.y
          }
        : null
      if (!drag) graph.classList.remove('dragging')
      return
    }
    if (drag?.pointerId !== event.pointerId) return
    const released = drag
    finishDrag()
    drag = null
    graph.classList.remove('dragging')
    if (!released.moved && event.type === 'pointerup')
      pressed = { key: released.kind === 'node' ? released.node.key : null }
  }
  function ballAt(target: EventTarget | null) {
    const element = target instanceof Element ? target.closest<SVGGElement>('[data-ball]') : null
    return element?.dataset.ball ?? null
  }
  function zoom(factor: number, x = room().width / 2, y = stage!.clientHeight / 2) {
    if (!Number.isFinite(factor) || factor <= 0) return
    animation = null
    cancelDrag()
    const k = Math.max(Math.min(minimumZoom, view.k), Math.min(3, view.k * factor))
    chosenZoom = k
    view = { k, x: x - ((x - view.x) / view.k) * k, y: y - ((y - view.y) / view.k) * k }
    notifyZoom()
    requestPaint()
  }
  function onKeyDown(event: KeyboardEvent) {
    if (event.metaKey || event.ctrlKey || event.altKey) return
    const ball = ballAt(event.target)
    if (ball && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault()
      if (!event.repeat) props?.onSelect(ball)
      return
    }
    if (event.key === '0') {
      event.preventDefault()
      fitAll()
      return
    }
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', '+', '=', '-'].includes(event.key)) return
    event.preventDefault()
    if (event.key === '+' || event.key === '=') zoom(1.2)
    else if (event.key === '-') zoom(1 / 1.2)
    else {
      halt()
      cancelDrag()
      view.x += event.key === 'ArrowLeft' ? 40 : event.key === 'ArrowRight' ? -40 : 0
      view.y += event.key === 'ArrowUp' ? 40 : event.key === 'ArrowDown' ? -40 : 0
      requestPaint()
    }
  }
  function suspend() {
    suspended = true
    cancelDrag()
    simulation.stop()
    if (animation) view = animation.to
    animation = null
    cancelAnimationFrame(frame)
    frame = 0
  }
  function resume() {
    if (document.hidden || disposed) return
    suspended = false
    runSimulation()
    notifyZoom()
    requestPaint()
  }
  const { signal } = listeners
  graph.addEventListener('pointerdown', onPointerDown, { signal })
  graph.addEventListener('pointermove', onPointerMove, { signal })
  graph.addEventListener('pointerup', releasePointer, { signal })
  graph.addEventListener('pointercancel', releasePointer, { signal })
  graph.addEventListener('lostpointercapture', releasePointer, { signal })
  graph.addEventListener('keydown', onKeyDown, { signal })
  graph.addEventListener(
    'click',
    (event) => {
      // Not before: the click of a tap would press the pane that opens under the finger.
      // One from a screen reader comes without a pointer.
      if (!event.detail) props?.onSelect(ballAt(event.target))
      else if (pressed) props?.onSelect(pressed.key)
      pressed = null
    },
    { signal }
  )
  graph.addEventListener(
    'wheel',
    (event) => {
      if (!initialized) return
      event.preventDefault()
      if (!event.deltaY) return
      const p = localPoint(event)
      zoom(
        Math.exp(
          -event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? stage!.clientHeight : 1) * 0.0015
        ),
        p.x,
        p.y
      )
    },
    { passive: false, signal }
  )
  motion.addEventListener(
    'change',
    () => {
      if (motion.matches && animation) {
        view = animation.to
        animation = null
        notifyZoom()
      }
      runSimulation()
      requestPaint()
    },
    { signal }
  )
  document.addEventListener('visibilitychange', () => (document.hidden ? suspend() : resume()), { signal })
  window.addEventListener('pagehide', suspend, { signal })
  window.addEventListener('pageshow', resume, { signal })
  window.addEventListener('blur', cancelDrag, { signal })
  const observer = new ResizeObserver(() => {
    if (!initialized) return
    // On a narrow page the names are larger.
    if (measure()) settle(false)
    if (props?.selected) {
      if (home) home.view = null
      // The pane has moved too.
      showNext = true
      requestPaint()
    } else fit()
  })
  observer.observe(stage)
  // The names are drawn in another font until theirs is there.
  void document.fonts?.ready.then(() => {
    if (disposed || !initialized || !measure()) return
    settle(true)
    if (props?.selected) showNext = true
    else fit(true)
  })

  return {
    update(next) {
      const before = props?.selected ?? null
      props = next
      const changed = reconcile()
      if (!initialized) {
        initialized = true
        fit(true)
      } else if (next.selected) {
        if (changed || next.selected !== before) {
          if (!before) home = { view: changed ? null : (animation?.to ?? { ...view }), zoom: chosenZoom }
          // The pane is there in the next frame.
          showNext = true
        }
      } else if (home) {
        const { view: old, zoom: chosen } = home
        home = null
        chosenZoom = chosen
        if (old) goTo(old)
        else fit()
      } else if (changed) fit()
      notifyZoom()
      paint()
      requestPaint()
    },
    zoom: (factor) => zoom(factor),
    fitAll,
    resetLayout() {
      settle(true)
      fitAll()
    },
    destroy() {
      disposed = true
      listeners.abort()
      observer.disconnect()
      suspend()
      simulation.on('tick', null).on('end', null)
      ballsByKey.clear()
      linesByKey.clear()
      balls = []
      lines = []
    }
  }
}
