import type React from 'react'

export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  return <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-4 max-md:pt-[22px]">{children}</div>
}
