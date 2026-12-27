import type { ReactNode, Ref } from 'react'
import { Ellipsis } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'

/** The "..." at the right of a page's head. A window that an item opens gives the focus back to `button`. */
export function ActionsMenu({ button, name, children }: { button: Ref<HTMLButtonElement>; name: string; children: ReactNode }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button ref={button} variant="ghost" size="iconSm" aria-label={`Actions for ${name}`} className="max-md:size-11 [&_svg]:size-[18px]"><Ellipsis aria-hidden="true" /></Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-[150px]">{children}</DropdownMenuContent>
    </DropdownMenu>
  )
}
