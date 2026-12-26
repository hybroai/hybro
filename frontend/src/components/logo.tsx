import Link from "next/link"
import { cn } from "@/lib/utils"
import { routes } from "@/lib/routes"

interface LogoProps {
  className?: string
  size?: 'sm' | 'md' | 'lg'
  hideOnMobile?: boolean
}

export function Logo({ 
  className, 
  size = 'md', 
  hideOnMobile = false 
}: LogoProps) {
  const sizeClasses = {
    sm: 'text-lg',
    md: 'text-2xl',
    lg: 'text-3xl'
  }

  return (
    <div className={cn(
      "flex items-center",
      "group-data-[collapsible=icon]/sidebar-wrapper:hidden",
      hideOnMobile && "max-sm:hidden",
      className
    )}>
      <Link href={routes.overview} className={cn("font-title text-foreground", sizeClasses[size])}>
        Hybro
      </Link>
    </div>
  )
}
