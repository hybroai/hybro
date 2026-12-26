import { create } from 'zustand'

/** Whether the Notifications pane is open. A store, because a chat's trace opens it too. */
export const useNotificationsStore = create<{ open: boolean; setOpen: (open: boolean) => void }>(set => ({
  open: false,
  setOpen: open => set({ open }),
}))
