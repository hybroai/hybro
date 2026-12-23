import type { TurnActivityItem } from './types'

/**
 * The text the backend gives a call that a check rule holds for the owner
 * (`OWNER_WAIT_TEXT` in `backend/chat/orchestrator/steps.py`).
 */
const OWNER_WAIT_TEXT = "Waiting for the owner's decision."

export const OWNER_WAIT_LABEL = 'Waiting for your decision'

/** Whether the call waits for the owner's decision in the Inbox, not for input in the chat. */
export function awaitsOwner(item: Extract<TurnActivityItem, { kind: 'tool' }>): boolean {
  return item.status === 'suspended' && item.partialResult === OWNER_WAIT_TEXT
}
