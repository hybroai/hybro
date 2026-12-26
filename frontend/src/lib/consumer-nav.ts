import { Globe, Inbox, LayoutDashboard, MessagesSquare, Plug, Settings, ShieldCheck } from 'lucide-react'
import type { NavAgentItem } from '@/lib/nav-items'
import { routes } from '@/lib/routes'

export const CONSUMER_NAV: NavAgentItem[] = [
  { name: 'Overview', url: routes.overview, icon: LayoutDashboard, exact: true },
  { name: 'Network', url: routes.network, icon: Globe },
  { name: 'Chats', url: routes.chat, activePaths: ['/room'], icon: MessagesSquare },
  { name: 'Inbox', url: routes.sessions, activePaths: ['/sessions'], icon: Inbox },
  { name: 'Rules', url: routes.rules, icon: ShieldCheck },
  { name: 'Access', url: routes.connectClients, activePaths: ['/connect'], icon: Plug },
  { name: 'Settings', url: routes.settingsModelProvider, activePaths: [routes.settings], icon: Settings },
]
