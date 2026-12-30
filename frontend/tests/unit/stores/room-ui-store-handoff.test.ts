import { describe, it, expect, beforeEach } from "vitest"
import { useRoomUiStore } from "@/stores/room-ui-store"
import { createAgent } from "../../fixtures"

describe("pendingChatHandoff", () => {
  beforeEach(() => {
    useRoomUiStore.setState({ pendingChatHandoff: null })
  })

  it("keeps a single-agent chat handoff until the composer clears it", () => {
    const store = useRoomUiStore.getState()
    store.setPendingChatHandoff({
      draft: "Tell me a story",
      seedAgents: [createAgent({ agent_id: "agent-1", name: "Weather Agent" })],
    })

    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({
      draft: "Tell me a story",
      seedAgents: [createAgent({ agent_id: "agent-1", name: "Weather Agent" })],
    })

    useRoomUiStore.getState().clearPendingChatHandoff()
    expect(useRoomUiStore.getState().pendingChatHandoff).toBeNull()
  })
})
