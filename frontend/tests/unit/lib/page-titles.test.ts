import { expect, it } from 'vitest'
import { metadata as agent } from '@/app/(portal)/agents/[id]/layout'
import { metadata as chat } from '@/app/(portal)/chat/layout'
import { metadata as room } from '@/app/(portal)/room/[id]/layout'

it('names the page in the browser tab', () => {
  expect([agent, chat, room].map(({ title }) => title)).toEqual(['Agent – Hybro', 'Chat – Hybro', 'Chat – Hybro'])
})
