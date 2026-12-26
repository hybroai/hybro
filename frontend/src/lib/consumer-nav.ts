import { Bot, Cpu, Globe, House, Layers, MessageCircle, Plug, Server, Settings, ShieldCheck, SlidersHorizontal, type LucideIcon } from 'lucide-react'
import { routes } from '@/lib/routes'

export interface NavEntry {
  name: string
  url: string
  icon: LucideIcon
  /** More paths that belong to this entry. */
  paths?: string[]
  /** Its pages, listed below it while it is open. */
  pages?: NavEntry[]
  /** It has a menu of its own, which takes the place of the main menu. */
  ownMenu?: boolean
}

export interface NavGroup {
  label?: string
  entries: NavEntry[]
}

export const CONSUMER_NAV: NavGroup[] = [
  { entries: [{ name: 'Overview', url: routes.overview, icon: House }] },
  {
    label: 'Work',
    entries: [
      { name: 'Sessions', url: routes.sessions, icon: Layers },
      { name: 'Chat', url: routes.chat, paths: ['/room'], icon: MessageCircle, ownMenu: true },
    ],
  },
  {
    label: 'Manage',
    entries: [
      { name: 'Agents', url: routes.agents, icon: Bot },
      { name: 'Network', url: routes.network, icon: Globe },
      { name: 'Access', url: routes.connectClients, paths: ['/connect'], icon: Plug },
      { name: 'Rules', url: routes.rules, icon: ShieldCheck },
      {
        name: 'Settings',
        url: routes.settingsModelProvider,
        paths: [routes.settings],
        icon: Settings,
        pages: [
          { name: 'Model provider', url: routes.settingsModelProvider, icon: Cpu },
          { name: 'Configuration', url: routes.settingsConfiguration, icon: SlidersHorizontal },
          { name: 'System', url: routes.settingsSystem, icon: Server },
        ],
      },
    ],
  },
]
