"use client"

import { useTheme } from "next-themes"
import { Toaster as Sonner, ToasterProps } from "sonner"

const Toaster = ({ ...props }: ToasterProps) => {
  const { resolvedTheme } = useTheme()

  return (
    <Sonner
      // A toast is dark on a light page and light on a dark one, so its own
      // text and close button take the colors of the other theme.
      theme={resolvedTheme === "dark" ? "light" : "dark"}
      className="toaster group"
      style={
        {
          "--normal-bg": "hsl(var(--color-primary))",
          "--normal-text": "hsl(var(--color-primary-foreground))",
          "--normal-border": "hsl(var(--color-primary))",
          fontFamily: "inherit",
        } as React.CSSProperties
      }
      {...props}
    />
  )
}

export { Toaster }
