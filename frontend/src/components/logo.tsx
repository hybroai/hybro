import { useId } from 'react'
import { cn } from '@/lib/utils'

const FLAP_PATH = 'M 33 49.5 H 76 L 41.32 88.12 H 33 Z'
const STEM_PATH =
  'M 0 8.5 A 8.5 8.5 0 0 1 8.5 0 H 29.8 A 4.2 4.2 0 0 1 34 4.2 V 60 C 34 73.5 39 81.5 45.2 83.8 L 41.32 88.12 Q 37.84 92 32.64 92 H 8.5 A 8.5 8.5 0 0 1 0 83.5 Z'

/** The folded-ribbon H mark in the two brand colors from globals.css. */
export function LogoMark({ className }: { className?: string }) {
  const gradientId = useId()
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 120 92"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={cn('h-[1em] w-auto shrink-0', className)}
    >
      <defs>
        <linearGradient id={gradientId} x1="34" y1="68" x2="64" y2="57" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="black" stopOpacity={0.28} />
          <stop offset="35%" stopColor="black" stopOpacity={0.14} />
          <stop offset="72%" stopColor="black" stopOpacity={0.03} />
          <stop offset="100%" stopColor="black" stopOpacity={0} />
        </linearGradient>
      </defs>
      <path d={FLAP_PATH} fill="hsl(var(--color-hybro-hy))" />
      <path d={FLAP_PATH} fill={`url(#${gradientId})`} />
      <path d={STEM_PATH} fill="hsl(var(--color-hybro-hy))" />
      <g transform="rotate(180 60 46)">
        <path d={FLAP_PATH} fill="hsl(var(--color-hybro-bro))" />
        <path d={FLAP_PATH} fill={`url(#${gradientId})`} />
        <path d={STEM_PATH} fill="hsl(var(--color-hybro-bro))" />
      </g>
    </svg>
  )
}

/** "HYBRO" in its two brand colors; the font and size come from the place that shows it. */
export function Logo() {
  return (
    <>
      <span className="text-hybro-hy">HY</span>
      <span className="text-hybro-bro">BRO</span>
    </>
  )
}
