import type React from "react"
import type { Metadata } from "next"
import { Geist, Geist_Mono } from "next/font/google"
import Script from "next/script"
import "./globals.css"
import "streamdown/styles.css"
import { ThemeProvider } from "@/components/theme-provider"
import { QueryProvider } from "@/components/providers/query-provider"
import { Toaster } from "@/components/ui/sonner"
import { CookieBanner } from "@/components/cookie-banner"

const geist = Geist({ subsets: ["latin"], variable: "--font-geist" })
const geistMono = Geist_Mono({ subsets: ["latin"], variable: "--font-geist-mono" })

// Pages render per request: server code reads the deployment's projection from
// the container, which the image build does not have, so nothing is prerendered
// with one deployment's settings.
export const dynamic = "force-dynamic"

export const metadata: Metadata = {
  title: "Hybro AI",
  description:
    "Hybro AI is a hybrid AI agent platform that connects local and remote AI agents into an interoperable network. Build, discover, and orchestrate agents in a unified interface.",
  openGraph: {
    title: "Hybro AI – Hybrid AI Agent Platform",
    description:
      "Connect local and remote AI agents into an interoperable A2A network. Build, discover, and orchestrate agents in a unified interface.",
    url: "https://hybro.ai",
    siteName: "Hybro AI",
    type: "website",
  },
  twitter: {
    card: "summary_large_image",
    title: "Hybro AI – Hybrid AI Agent Platform",
    description:
      "Connect local and remote AI agents into an interoperable A2A network. Build, discover, and orchestrate agents in a unified interface.",
  },
}

export default function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return (
    <html lang="en" className={`${geist.variable} ${geistMono.variable}`} suppressHydrationWarning>
      <head>
        {/* The projection is deployment configuration, not build input: the tag
            is static but this route answers per request, so one image serves
            every install. It must be a real tag in the served HTML — a React
            rendered one is created during hydration and never executes — and it
            must block, because application modules read the projection while
            they initialize. The response is a few hundred bytes, uncached. */}
        {/* eslint-disable-next-line @next/next/no-sync-scripts */}
        <script src="/hybro-runtime-config" />
        <Script
          id="json-ld"
          type="application/ld+json"
          dangerouslySetInnerHTML={{
            __html: JSON.stringify({
              "@context": "https://schema.org",
              "@type": "SoftwareApplication",
              name: "Hybro AI",
              description:
                "A hybrid AI agent platform for building and connecting interoperable local and remote AI agents via A2A Agent-to-Agent protocol.",
              applicationCategory: "DeveloperApplication",
              url: "https://hybro.ai",
              operatingSystem: "Web",
              offers: { "@type": "Offer", price: "0", priceCurrency: "USD" },
              creator: {
                "@type": "Organization",
                name: "Hybro AI",
                url: "https://hybro.ai",
                email: "info@hybro.ai",
              },
            }),
          }}
        />
      </head>
      <body className="font-sans antialiased">
        <ThemeProvider attribute="class" defaultTheme="dark" enableSystem disableTransitionOnChange>
          <QueryProvider>
            {children}
          </QueryProvider>
          <Toaster closeButton />
          <CookieBanner />
        </ThemeProvider>
      </body>
    </html>
  )
}
