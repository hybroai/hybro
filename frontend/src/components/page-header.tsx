export function PageHeader({ title, description }: { title: string; description?: string }) {
  return (
    <header className="flex min-w-0 flex-col gap-1">
      <h1 className="font-title text-[29px] leading-tight">{title}</h1>
      {description ? <p className="text-sm text-muted-foreground">{description}</p> : null}
    </header>
  )
}
