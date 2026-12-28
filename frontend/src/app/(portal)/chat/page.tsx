'use client'

import { useState, useEffect, useMemo, useCallback } from "react"
import { useUser, useAuth } from "@/lib/auth"
import { Logo } from "@/components/logo"
import { RoomChatInput } from "@/components/room-chat-input"
import { PickedGroupWindow } from "@/components/groups/group-windows"
import { toast } from "sonner"
import { Loader2 } from "lucide-react"
import { useChatRoomCreation } from "@/hooks/useChatRoomCreation"
import { useGroupManagement } from "@/hooks/useGroupManagement"
import { useAgentCatalog } from "@/hooks/room/useAgentCatalog"
import type { QuoteData } from "@/lib/types/quote"
import type { PendingAttachment } from "@/lib/types/attachments"
import type { Agent } from "@/lib/types/agent"
import type { ChatMode } from "@/lib/types/chat-mode"
import { DEFAULT_CHAT_MODE, chatModeToExecutionMode } from "@/lib/types/chat-mode"
import { useRoomUiStore } from "@/stores/room-ui-store"
import { UseCaseCard } from "@/components/use-case-card"
import { BLOCKED_COMPOSER_PLACEHOLDER, SetupBanner } from "@/components/setup/setup-banner"
import { useSetupStatus } from "@/hooks/useSetupStatus"
import { setupNotice } from "@/lib/setup-notice"
import { templateUnavailableReason, useCaseTemplates } from "@/lib/use-case-templates"
import type { UseCaseTemplate } from "@/lib/use-case-templates"
import { ensureUseCaseTeam } from '@/lib/use-case-team'
import { isMentionDispatchInput, type MessageDispatchInput } from "@/lib/types/agent-group"
import {
  BUILTIN_GROUP_ROOM_TEAM,
  type AgentGroup,
} from "@/lib/types/agent-group"
import { log } from '@/lib/log'

export default function ChatPage() {
    return <ChatPageContent />
}

function ChatPageContent() {
    const { user, isLoaded } = useUser()
    const { getToken } = useAuth()
    const [promptPrefill, setPromptPrefill] = useState("")
    const [seedAgents, setSeedAgents] = useState<Agent[]>([])
    // The default choice of this chat. It stays when another scope is picked:
    // to pick the default again only clears that choice.
    const [seedGroup, setSeedGroup] = useState<AgentGroup>()
    const [settingUpTemplate, setSettingUpTemplate] = useState<string | null>(null)

    // Local chat mode selection
    const [localChatMode, setLocalChatMode] = useState<ChatMode>(DEFAULT_CHAT_MODE)

    const setupStatus = useSetupStatus().data
    const notice = setupNotice(setupStatus)

    useEffect(() => {
        // Peek first so an App Router/Strict Mode remount cannot consume the
        // handoff before the composer has actually applied it.
        const handoff = useRoomUiStore.getState().pendingChatHandoff
        if (!handoff) return
        setPromptPrefill(handoff.draft)
        if (handoff.seedAgents?.length) {
            setSeedAgents(handoff.seedAgents)
        }
        setSeedGroup(handoff.seedGroup)
        // Empty drafts never reach RoomChatInput's consumer; clear the store
        // once the seeds are copied into local state.
        if (!handoff.draft) {
            useRoomUiStore.getState().clearPendingChatHandoff()
        }
    }, [])

    const handleRequireAuth = useCallback(() => {
        window.location.href = `/sign-in?redirect_url=${encodeURIComponent(window.location.pathname + window.location.search)}`
    }, [])

    const {
        creating,
        createAndNavigate,
    } = useChatRoomCreation({
        userId: user?.id,
        userName: user?.firstName || user?.username || 'User',
        getToken,
        onRequireAuth: handleRequireAuth,
    })

    // Group management (extracted hook)
    const seedLabel = seedAgents.length === 1
      ? seedAgents[0].name
      : seedAgents.length > 1
        ? `Room agents (${seedAgents.length})`
        : undefined

    const gm = useGroupManagement({
        userId: user?.id,
        getToken,
        isLoaded,
        onRequireAuth: handleRequireAuth,
        defaultGroup: seedAgents.length > 0 ? BUILTIN_GROUP_ROOM_TEAM : seedGroup?.group_id,
        defaultGroupName: seedLabel ?? seedGroup?.name,
        defaultTargetMode: seedAgents.length > 0
          ? { message_target_mode: 'room_default' }
          : undefined,
    })

    // The full catalog, including sample agents that wait for setup. Use
    // cards read their reason from it and, once it loads, their agents too,
    // so a settings save re-enables a card without a reload.
    const { allAgentsData } = useAgentCatalog(user?.id, getToken)
    const useCaseCatalog = useMemo(
        () => allAgentsData?.filter(agent => agent.status === "active") ?? gm.availableAgents,
        [allAgentsData, gm.availableAgents],
    )

    // Agent list for mentions
    const agentListForMentions = useMemo(() => {
        return gm.availableAgents.map(agent => ({
            id: agent.agent_id,
            name: agent.name,
            iconUrl: agent.icon_url,
        }))
    }, [gm.availableAgents])

    // On `false` the composer puts the draft and its attachments back.
    const handleSubmit = async (value: string, dispatch: MessageDispatchInput, _quote?: QuoteData | null, attachments?: PendingAttachment[]): Promise<boolean> => {
        if (!user?.id) {
            handleRequireAuth()
            return false
        }

        // Single-agent handoff seeds room membership and uses room_default,
        // unless the user explicitly @mentioned agents in this message.
        const seeded = seedAgents.length > 0
        // createAndNavigate logs a failure and shows it.
        const created = await createAndNavigate(value, {
            useSupervisor: chatModeToExecutionMode(localChatMode) === 'supervisor',
            selectedAgents: seeded ? seedAgents : undefined,
            dispatch: seeded && !isMentionDispatchInput(dispatch)
                ? { message_target_mode: 'room_default' as const }
                : dispatch,
            targetGroup: isMentionDispatchInput(dispatch) || seeded
                ? undefined
                : gm.selectedGroup,
            attachments,
        })
        if (created) setSeedAgents([])
        return created
    }

    // Cards disabled only for logged-in users while catalog loads
    const catalogLoading = !!user && (
      gm.loadingAgents ||
      (!gm.loadingAgents && gm.availableAgents.length === 0 && !gm.agentsError)
    )

    const handleTemplateClick = async (template: UseCaseTemplate) => {
      if (!user?.id) {
        handleRequireAuth()
        return
      }

      setSettingUpTemplate(template.id)
      try {
        const team = await ensureUseCaseTeam({
          template,
          ownerId: user.id,
          catalog: useCaseCatalog,
          getToken,
        })
        gm.handleGroupCreated(team)
        // Use-case scope replaces a single-agent handoff seed.
        setSeedAgents([])
        setPromptPrefill(template.prefillMessage)
      } catch (error) {
        log.error('use_case_prepare_failed', { error })
        toast.error(error instanceof Error ? error.message : 'Failed to prepare use case')
      } finally {
        setSettingUpTemplate(null)
      }
    }

    const handlePromptPrefillConsumed = useCallback(() => {
        setPromptPrefill("")
        useRoomUiStore.getState().clearPendingChatHandoff()
    }, [])

    if (!isLoaded) {
        return (
            <div className="flex flex-1 items-center justify-center">
                <Loader2 className="h-8 w-8 animate-spin text-status-running" />
            </div>
        )
    }

    return (
        <div className="flex flex-1 flex-col bg-background">
            <div className="flex-1 flex items-center justify-center p-4">
                <div className="w-full flex flex-col items-center">
                    {/* Header */}
                    <div className="w-full max-w-3xl text-center mb-6 md:mb-8">
                        <h1 className="font-title text-[40px] leading-tight mb-2"><Logo />!</h1>
                        <p className="text-muted-foreground">
                            What would you like to work on today?
                        </p>
                    </div>

                    {/* Creating state */}
                    {(creating || settingUpTemplate) && (
                        <div className="w-full max-w-3xl flex items-center justify-center mb-6" role="status" aria-live="polite">
                            <div className="flex items-center gap-3 px-4 py-2 bg-primary/10 rounded-lg border border-primary/20">
                                <Loader2 className="h-4 w-4 animate-spin text-status-running" />
                                <span className="text-sm">
                                    {settingUpTemplate ? 'Preparing your preset group…' : 'Finding the best agents for you...'}
                                </span>
                            </div>
                        </div>
                    )}

                    {/* Chat Input with Group Selector */}
                    <div className="w-full max-w-3xl mb-6 flex flex-col gap-3">
                        <SetupBanner notice={notice} />
                        <RoomChatInput
                            onSubmit={handleSubmit}
                            disabled={notice?.blocking ?? false}
                            placeholder={notice?.blocking ? BLOCKED_COMPOSER_PLACEHOLDER : undefined}
                            disableSend={creating || settingUpTemplate !== null}
                            agents={agentListForMentions}
                            showGroupSelector={true}
                            groups={gm.groups}
                            loadingGroups={gm.loadingGroups}
                            selectedGroup={gm.selectedGroup}
                            selectedGroupName={gm.selectedGroupName}
                            roomMembershipLabel={gm.roomMembershipLabel}
                            selectedGroupDispatch={gm.resolvedTargetMode}
                            onGroupChange={(groupId) => {
                              // User took over scope selection; stop forcing the
                              // single-agent seed label/dispatch.
                              setSeedAgents([])
                              gm.handleGroupChange(groupId)
                            }}
                            onCreateGroup={gm.handleCreateGroup}
                            onEditGroup={gm.handleEditGroup}
                            onDeleteGroup={gm.handleDeleteGroup}
                            externalValue={promptPrefill}
                            onExternalValueConsumed={handlePromptPrefillConsumed}
                            chatMode={localChatMode}
                            onChatModeChange={setLocalChatMode}
                        />
                    </div>

                    {/* Use Case Cards */}
                    <div className="@container w-full max-w-3xl mx-auto">
                        {/* Separator */}
                        <div className="flex items-center gap-3 px-4 mb-6">
                            <div className="flex-1 h-px bg-border/60" />
                            <span className="text-xs text-muted-foreground">
                                Featured use cases
                            </span>
                            <div className="flex-1 h-px bg-border/60" />
                        </div>

                        {gm.agentsError && gm.availableAgents.length === 0 ? (
                            <div className="flex items-center justify-center py-8">
                                <p className="text-sm text-muted-foreground">
                                    To Be Continued
                                </p>
                            </div>
                        ) : (
                            <div className="grid grid-cols-1 sm:@lg:grid-cols-2 gap-4 px-2">
                                {useCaseTemplates.map((template) => (
                                    <UseCaseCard
                                        key={template.id}
                                        template={template}
                                        catalog={useCaseCatalog}
                                        onClick={() => handleTemplateClick(template)}
                                        disabled={(notice?.blocking ?? false) || creating || settingUpTemplate !== null || catalogLoading || gm.loadingGroups}
                                        unavailableReason={templateUnavailableReason(template, allAgentsData ?? [])}
                                    />
                                ))}
                            </div>
                        )}
                    </div>

                </div>
            </div>

            {/* A group made here replaces a single-agent handoff seed. */}
            <PickedGroupWindow gm={gm} onCreated={() => setSeedAgents([])} />
        </div>
    )
}
