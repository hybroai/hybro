import { Search } from 'lucide-react'
import { Input } from '@/components/ui/input'

export function SearchBox({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <div className="relative min-w-[180px] max-w-80 flex-[0_1_320px] max-md:max-w-none max-md:flex-1">
      <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
      <Input
        type="search"
        aria-label={label}
        placeholder={label}
        value={value}
        onChange={event => onChange(event.target.value)}
        className="h-[34px] rounded-lg border-0 pl-[33px] pr-2.5 text-[13px] max-md:h-11 max-md:text-base md:text-[13px] [&::-webkit-search-cancel-button]:hidden"
      />
    </div>
  )
}
