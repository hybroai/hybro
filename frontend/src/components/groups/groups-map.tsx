'use client'

import { useLayoutEffect, useMemo, useRef, useState, type FocusEvent, type RefObject } from 'react'
import { Maximize, Minus, Plus, RotateCcw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { agentName, agentStatusKey, type AgentRow } from '@/lib/agent-list-state'
import { groupSize, type GroupRow } from '@/lib/group-rows'
import { cn } from '@/lib/utils'
import { createMapController, type MapController } from './map-controller'
import './groups-map.css'

export interface MapItem {
  kind: 'group' | 'agent'
  id: string
}

const keyOf = ({ kind, id }: MapItem) => `${kind}:${id}`
const itemOf = (key: string): MapItem => ({ kind: key.startsWith('group:') ? 'group' : 'agent', id: key.slice(key.indexOf(':') + 1) })

/** The id of a ball, which gets the focus back from the pane. */
export const ballId = (item: MapItem) => `ball-${keyOf(item)}`

function short(name: string) {
  const letters = Array.from(name)
  return letters.length > 30 ? `${letters.slice(0, 29).join('')}…` : name
}

const LEGEND = <><li><i className="group-ball" />Group</li><li><i />Agent</li><li><i className="offline" />Offline</li></>

/** The groups and the agents as balls, with a line from each group to its agents. */
export function GroupsMap({ groups, agents, selected, onSelect, sidePane }: {
  groups: GroupRow[]
  agents: AgentRow[]
  selected: MapItem | null
  /** null for a click beside the balls. */
  onSelect: (item: MapItem | null) => void
  /** The pane over the right side of the page while a ball is chosen. */
  sidePane: RefObject<HTMLElement | null>
}) {
  const graph = useRef<SVGSVGElement>(null)
  const scene = useRef<SVGGElement>(null)
  const controller = useRef<MapController | null>(null)
  const [zoom, setZoom] = useState(100)
  const [hovered, setHovered] = useState<string | null>(null)

  const balls = useMemo(() => [
    ...groups.map(row => ({ key: keyOf({ kind: 'group', id: row.group.group_id }), name: row.group.name, label: `${row.group.name}, group, ${groupSize(row)}`, group: true, offline: false })),
    ...agents.map(({ agent }) => {
      const offline = agentStatusKey(agent) === 'offline'
      return { key: keyOf({ kind: 'agent', id: agent.agent_id }), name: agentName(agent), label: `${agentName(agent)}, agent${offline ? ', offline' : ''}`, group: false, offline }
    }),
  ], [groups, agents])
  // A deleted agent has no ball.
  const lines = useMemo(() => groups.flatMap(({ group, members }) => members.filter(({ row }) => row).map(({ id }) => (
    { from: keyOf({ kind: 'group', id: group.group_id }), to: keyOf({ kind: 'agent', id }) }
  ))), [groups])

  const chosen = selected && keyOf(selected)
  // The ball under the pointer or the keyboard goes before the chosen one.
  const lit = [hovered, chosen].find(key => key && balls.some(ball => ball.key === key))
  const near = new Set(lines.flatMap(({ from, to }) => (from === lit ? [to] : to === lit ? [from] : [])))

  useLayoutEffect(() => {
    const made = createMapController(graph.current!, scene.current!)
    controller.current = made
    return () => {
      controller.current = null
      made.destroy()
    }
  }, [])
  useLayoutEffect(() => {
    controller.current?.update({ selected: chosen, onSelect: key => onSelect(key ? itemOf(key) : null), onZoomChange: setZoom, sidePane })
  }, [balls, lines, chosen, onSelect, sidePane])

  const leave = (key: string) => () => setHovered(current => (current === key ? null : current))
  return (
    <div className="groups-map @container relative min-h-[380px] grow overflow-hidden rounded-xl bg-card">
      <svg
        ref={graph}
        role="group"
        tabIndex={0}
        aria-label="Map of groups and agents. Lines join a group to its agents. Tab to a ball and press Enter to open it. Arrow keys move the map, plus and minus zoom, zero shows all."
      >
        <g ref={scene}>
          <g aria-hidden="true">
            {lines.map(({ from, to }) => (
              <line key={JSON.stringify([from, to])} data-from={from} data-to={to} className={cn(lit && (from === lit || to === lit ? 'lit' : 'dim'))} />
            ))}
          </g>
          {balls.map(({ key, name, label, group, offline }) => (
            <g
              key={key}
              id={ballId(itemOf(key))}
              data-ball={key}
              role="button"
              tabIndex={0}
              aria-label={label}
              aria-pressed={key === chosen}
              className={cn('ball', group && 'group-ball', offline && 'offline', lit && (key === lit || near.has(key) ? 'lit' : 'dim'))}
              onPointerEnter={() => setHovered(key)}
              onPointerLeave={leave(key)}
              // Not when a pane gives the focus back after a click.
              onFocus={(event: FocusEvent<SVGGElement>) => { if (event.currentTarget.matches(':focus-visible')) setHovered(key) }}
              onBlur={leave(key)}
            >
              <title>{name}</title>
              <circle className="hit" r={24} />
              <circle className="dot" r={6} />
              <text y={group ? -14 : -12}>{short(name)}</text>
            </g>
          ))}
        </g>
      </svg>
      <div className="pointer-events-none absolute inset-x-3 bottom-3 flex items-center gap-4 text-xs text-muted-foreground @max-[519px]:right-1.5 @max-[519px]:bottom-1.5 @max-[519px]:justify-end">
        <div className="pointer-events-auto flex items-center gap-0.5">
          <MapButton label="Zoom out" icon={Minus} onClick={() => controller.current?.zoom(0.8)} />
          <span className="w-[42px] text-center tabular-nums">{zoom}%</span>
          <MapButton label="Zoom in" icon={Plus} onClick={() => controller.current?.zoom(1.25)} />
          <MapButton label="Show all" icon={Maximize} onClick={() => controller.current?.fitAll()} />
          <MapButton label="Reset layout" icon={RotateCcw} onClick={() => controller.current?.resetLayout()} />
        </div>
        <ul className="legend flex gap-4 @max-[519px]:hidden">{LEGEND}</ul>
      </div>
      {/* On a narrow map the buttons need the row below. */}
      <ul className="legend pointer-events-none absolute top-2 left-3.5 hidden h-8 gap-4 text-xs text-muted-foreground @max-[519px]:flex">{LEGEND}</ul>
    </div>
  )
}

function MapButton({ label, icon: Icon, onClick }: { label: string; icon: typeof Plus; onClick: () => void }) {
  return <Button variant="ghost" size="iconSm" aria-label={label} title={label} className="max-md:size-11" onClick={onClick}><Icon aria-hidden="true" /></Button>
}
