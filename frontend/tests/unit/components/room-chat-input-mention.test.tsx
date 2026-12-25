import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react'
import { RoomChatInput } from '@/components/room-chat-input'

vi.mock('@/components/group-selector', () => ({
  GroupSelector: () => <div data-testid="group-selector" />,
}))

vi.mock('@/components/file-attachment-button', () => ({
  FileAttachmentButton: () => <button data-testid="file-attach" />,
  ACCEPTED_MIME_SET: new Set(['image/png']),
  MAX_FILE_SIZE: 10_000_000,
  MAX_ATTACHMENTS: 10,
}))

const catalog = vi.hoisted(() => {
  const loaded = [{ agent_id: 'r-7', name: 'Retired Agent' }]
  return { loaded, agents: loaded as { agent_id: string; name: string }[] | undefined }
})
vi.mock('@/hooks/room/useAgentCatalog', () => ({ useCachedAgentCatalog: () => catalog.agents }))

vi.mock('@/components/attachment-preview', () => ({
  AttachmentPreview: () => null,
}))

if (!globalThis.URL.createObjectURL) {
  globalThis.URL.createObjectURL = vi.fn(() => 'blob:mock')
}
if (!globalThis.URL.revokeObjectURL) {
  globalThis.URL.revokeObjectURL = vi.fn()
}

if (!Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = vi.fn()
}

const agents = [
  { id: 'a-1', name: 'Alpha Agent' },
  { id: 'a-2', name: 'Beta Agent' },
  { id: 'a-3', name: 'Gamma Agent' },
]

const defaultProps = {
  onSubmit: vi.fn(),
  agents,
}

function renderInput(overrides: Record<string, unknown> = {}) {
  return render(<RoomChatInput {...defaultProps} {...overrides} />)
}

function getEditor(container: HTMLElement) {
  return container.querySelector('[contenteditable="true"]') as HTMLDivElement
}

function typeInEditor(editor: HTMLDivElement, text: string) {
  editor.focus()
  editor.textContent = text
  const sel = window.getSelection()!
  const range = document.createRange()
  range.selectNodeContents(editor)
  range.collapse(false)
  sel.removeAllRanges()
  sel.addRange(range)
  fireEvent.input(editor)
}

describe('RoomChatInput – @mention behavior', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    cleanup()
  })

  it('should show mention dropdown when @ is typed', () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')

    expect(screen.getByText('Mention an agent')).toBeTruthy()
    expect(screen.getByText('Alpha Agent')).toBeTruthy()
    expect(screen.getByText('Beta Agent')).toBeTruthy()
    expect(screen.getByText('Gamma Agent')).toBeTruthy()
  })

  it('should show an empty mention dropdown when no agents are available', () => {
    const { container } = renderInput({ agents: [] })
    const editor = getEditor(container)

    typeInEditor(editor, '@')

    expect(screen.getByText('Mention an agent')).toBeTruthy()
    expect(screen.getByText('No agents available')).toBeTruthy()
  })

  it('should not submit when Enter is pressed in an empty mention dropdown', () => {
    const onSubmit = vi.fn()
    const { container } = renderInput({ agents: [], onSubmit })
    const editor = getEditor(container)

    typeInEditor(editor, '@')
    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(onSubmit).not.toHaveBeenCalled()
    expect(screen.getByText('No agents available')).toBeTruthy()
  })

  it('anchors the mention dropdown flush at the conversation body width', () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')

    const dropdown = screen.getByText('Mention an agent').closest('.absolute')

    expect(dropdown).toBeTruthy()
    expect(dropdown?.className).toContain('left-[var(--conversation-body-inset)]')
    expect(dropdown?.className).toContain('right-[var(--conversation-body-inset)]')
    expect(dropdown?.className).toContain('-mb-px')
    expect(dropdown?.className).not.toContain('left-0')
    expect(dropdown?.className).not.toContain('right-0')
    expect(dropdown?.className).not.toContain('left-4')
    expect(dropdown?.className).not.toContain('right-4')
    expect(dropdown?.className).not.toContain('mb-3')
  })

  it('should filter agents by text typed after @', () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@Beta')

    expect(screen.getByText('Mention an agent')).toBeTruthy()
    expect(screen.getByText('Beta Agent')).toBeTruthy()
    expect(screen.queryByText('Alpha Agent')).toBeNull()
    expect(screen.queryByText('Gamma Agent')).toBeNull()
  })

  it('should insert mention when an agent is clicked in the dropdown', async () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')

    const alphaButton = screen.getByText('Alpha Agent')
    fireEvent.click(alphaButton)

    await waitFor(() => {
      expect(screen.queryByText('Mention an agent')).toBeNull()
    })

    const mentionSpan = editor.querySelector('.room-mention')
    expect(mentionSpan).toBeTruthy()
    expect(mentionSpan?.textContent).toBe('Alpha Agent')
    expect(mentionSpan?.getAttribute('data-id')).toBe('a-1')
  })

  it('should close mention dropdown on Escape key', () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')
    expect(screen.getByText('Mention an agent')).toBeTruthy()

    fireEvent.keyDown(editor, { key: 'Escape' })

    expect(screen.queryByText('Mention an agent')).toBeNull()
  })

  it('should remove mention token when its span is deleted', async () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')
    fireEvent.click(screen.getByText('Alpha Agent'))

    await waitFor(() => {
      expect(editor.querySelector('.room-mention')).toBeTruthy()
    })

    const mentionSpan = editor.querySelector('.room-mention')!
    mentionSpan.remove()
    fireEvent.input(editor)

    expect(editor.querySelector('.room-mention')).toBeNull()
  })

  it('should support multiple mentions in the same message', async () => {
    const { container } = renderInput()
    const editor = getEditor(container)

    typeInEditor(editor, '@')
    fireEvent.click(screen.getByText('Alpha Agent'))

    await waitFor(() => {
      expect(editor.querySelector('.room-mention')).toBeTruthy()
    })

    const currentText = editor.textContent || ''
    typeInEditor(editor, currentText + ' hello @')

    expect(screen.getByText('Mention an agent')).toBeTruthy()

    fireEvent.click(screen.getByText('Beta Agent'))

    await waitFor(() => {
      const mentions = editor.querySelectorAll('.room-mention')
      expect(mentions.length).toBeGreaterThanOrEqual(1)
    })
  })
})

describe('RoomChatInput – @mention typed by hand', () => {
  const namedAgents = [
    { id: 'r-1b', name: 'Researcher One B' },
    { id: 'r-1', name: 'Researcher One' },
    { id: 'w-1', name: 'fact-checker 2.0' },
    { id: 'c-1', name: '研究员 小王' },
  ]

  beforeEach(() => {
    vi.clearAllMocks()
    catalog.agents = catalog.loaded
  })

  afterEach(() => {
    cleanup()
  })

  function setup(text: string, overrides: Record<string, unknown> = {}) {
    const onSubmit = vi.fn()
    const { container } = renderInput({ agents: namedAgents, onSubmit, ...overrides })
    const editor = getEditor(container)
    typeInEditor(editor, text)
    return { editor, onSubmit }
  }

  const isListOpen = () => screen.queryByText('Mention an agent') !== null
  const mentionIds = (editor: HTMLElement) =>
    Array.from(editor.querySelectorAll('.room-mention')).map((node) => node.getAttribute('data-id'))

  it.each([
    '@Researcher ',
    '@Researcher O',
    '@one b',
    'ask @fact-',
    '@fact-checker 2.',
    '@研究',
    '请@研究员 小',
  ])('keeps the list open while %j can still become a name', (text) => {
    setup(text)
    expect(isListOpen()).toBe(true)
  })

  it.each([
    ['@Researcher One', 'Enter', 'r-1'],
    ['@researcher one', 'Tab', 'r-1'],
    ['@Researcher One ', 'Enter', 'r-1'],
    ['@Researcher One B', 'Enter', 'r-1b'],
    ['@fact-checker 2.0', 'Tab', 'w-1'],
    ['请@研究员 小王', 'Enter', 'c-1'],
  ])('mentions exactly the agent whose full name is typed: %j + %s', (text, key, id) => {
    const { editor, onSubmit } = setup(text)

    fireEvent.keyDown(editor, { key })

    expect(mentionIds(editor)).toEqual([id])
    expect(onSubmit).not.toHaveBeenCalled()
    expect(isListOpen()).toBe(false)
  })

  it.each([
    ['loaded', catalog.loaded],
    ['not loaded', undefined],
  ])('sends the chosen mention in the storage format and keeps the text around it, catalog %s', (_state, agents) => {
    catalog.agents = agents
    const { editor, onSubmit } = setup('ask @Researcher Onenow')
    window.getSelection()!.collapse(editor.firstChild, 'ask @Researcher One'.length)
    fireEvent.input(editor)

    fireEvent.keyDown(editor, { key: 'Enter' })
    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(onSubmit.mock.calls[0][0]).toBe('ask <@r-1|Researcher One> now')
    expect(onSubmit.mock.calls[0][1]).toEqual({ mentioned_agent_ids: ['r-1'] })
  })

  it.each([
    '@Researcher Two',
    '@Researcher Ones do this',
    '@Researcher One-off do this',
    'mail a@Researcher One now',
    '@nobody',
    'joe@one',
    'mail joe@fact',
    'mail josé@one',
    'see https://example.com/@one',
    'meet @ one',
    'meet @ ',
    '@Researcher\nOne',
  ])('closes the list and sends %j as plain text on Enter', (text) => {
    const { editor, onSubmit } = setup(text)
    expect(isListOpen()).toBe(false)

    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(onSubmit.mock.calls[0][0]).toBe(text.trim())
    expect(onSubmit.mock.calls[0][1]).not.toHaveProperty('mentioned_agent_ids')
  })

  it('mentions the typed agent after pasted line breaks', () => {
    const { editor, onSubmit } = setup('')
    fireEvent.paste(editor, {
      clipboardData: {
        items: [],
        getData: (type: string) => (type === 'text/plain' ? 'a\nb\n@Researcher One' : ''),
      },
    })
    const typed = editor.lastChild!
    window.getSelection()!.collapse(typed, typed.textContent!.length)
    fireEvent.input(editor)

    fireEvent.keyDown(editor, { key: 'Enter' })
    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(onSubmit.mock.calls[0][0]).toBe('a\nb\n<@r-1|Researcher One>')
  })

  it('reads only the text before the caret after a paste in front of a typed name', () => {
    const { editor, onSubmit } = setup('@Researcher One')
    fireEvent.keyDown(editor, { key: 'Escape' })
    window.getSelection()!.collapse(editor.firstChild, 0)
    fireEvent.paste(editor, {
      clipboardData: {
        items: [],
        getData: (type: string) => (type === 'text/plain' ? 'hi ' : ''),
      },
    })
    expect(isListOpen()).toBe(false)

    fireEvent.keyDown(editor, { key: 'Enter' })
    expect(onSubmit.mock.calls[0][0]).toBe('hi <@r-1|Researcher One>')
  })

  it('opens the list from the mention button right after a word', () => {
    const { editor } = setup('hello')
    document.execCommand = vi.fn((_command: string, _ui?: boolean, value?: string) => {
      typeInEditor(editor, editor.textContent + value!)
      return true
    })

    fireEvent.click(screen.getByLabelText('Mention an agent'))
    expect(isListOpen()).toBe(true)

    fireEvent.keyDown(editor, { key: 'Enter' })
    expect(mentionIds(editor)).toEqual(['r-1b'])
    expect(editor.textContent).toBe('hello Researcher One B ')
  })

  it('does not reopen the list on a finished mention that begins another name', () => {
    const { editor, onSubmit } = setup('@Researcher One')
    fireEvent.keyDown(editor, { key: 'Enter' })

    const selection = window.getSelection()!
    selection.selectAllChildren(editor)
    selection.collapseToEnd()
    fireEvent.input(editor)
    expect(isListOpen()).toBe(false)

    fireEvent.keyDown(editor, { key: 'Enter' })
    expect(onSubmit.mock.calls[0][0]).toBe('<@r-1|Researcher One>')
  })

  it('opens the list for an @ typed right after a finished mention', () => {
    const { editor } = setup('@Researcher One')
    fireEvent.keyDown(editor, { key: 'Enter' })

    editor.lastChild!.textContent = '@fact'
    const selection = window.getSelection()!
    selection.collapse(editor.lastChild, 5)
    fireEvent.input(editor)
    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(mentionIds(editor)).toEqual(['r-1', 'w-1'])
  })

  it('sends a full name as a mention after Escape closed the list', () => {
    const { editor, onSubmit } = setup('@Researcher One')

    fireEvent.keyDown(editor, { key: 'Escape' })
    fireEvent.keyDown(editor, { key: 'Enter' })

    expect(onSubmit.mock.calls[0][0]).toBe('<@r-1|Researcher One>')
    expect(onSubmit.mock.calls[0][1]).toEqual({ mentioned_agent_ids: ['r-1'] })
  })

  describe('at send', () => {
    const agents = [{ id: 'r-0', name: 'Researcher' }, ...namedAgents]

    function send(text: string, overrides: Record<string, unknown> = {}) {
      const { editor, onSubmit } = setup(text, { agents, ...overrides })
      fireEvent.keyDown(editor, { key: 'Enter' })
      expect(onSubmit).toHaveBeenCalledTimes(1)
      return onSubmit.mock.calls[0]
    }

    it.each([
      ['@Researcher One do this', '<@r-1|Researcher One> do this', ['r-1']],
      ['@researcher one: do this', '<@r-1|Researcher One>: do this', ['r-1']],
      ['@Researcher One B do this', '<@r-1b|Researcher One B> do this', ['r-1b']],
      ['@Researcher One Be quick', '<@r-1|Researcher One> Be quick', ['r-1']],
      ['@Researcher do this', '<@r-0|Researcher> do this', ['r-0']],
      ['@Researcher One看看', '<@r-1|Researcher One>看看', ['r-1']],
      ['@Researcher  One\u00a0B do this', '<@r-1b|Researcher One B> do this', ['r-1b']],
      ['@fact-checker 2.0看看', '<@w-1|fact-checker 2.0>看看', ['w-1']],
      ['ask (@fact-checker 2.0). Now', 'ask (<@w-1|fact-checker 2.0>). Now', ['w-1']],
      ['请@研究员 小王 看看', '请<@c-1|研究员 小王> 看看', ['c-1']],
      ['@Researcher One and @fact-checker 2.0 go', '<@r-1|Researcher One> and <@w-1|fact-checker 2.0> go', ['r-1', 'w-1']],
    ])('reads %j as a mention', (text, message, ids) => {
      const [sent, dispatch] = send(text)
      expect(sent).toBe(message)
      expect(dispatch).toEqual({ mentioned_agent_ids: ids })
    })

    it.each([
      '@Researcher@example.com hi',
      '@研究员 小王-看 hi',
      '@Researcher One-off task',
      '@Researcher One.Please look',
      '@Researcher One@fact-checker 2.0 compare',
      '@Researcher One/Researcher compare',
      // Every reader of the storage format would take the stray `<@` as the start of the mention.
      '<@U123> said @Researcher One look',
    ])('leaves %j as text', (text) => {
      const [sent, dispatch] = send(text)
      expect(sent).toBe(text)
      expect(dispatch).not.toHaveProperty('mentioned_agent_ids')
    })

    it('does not fall back to a shorter name inside the name of an inactive agent', () => {
      catalog.agents = [{ agent_id: 'r-9', name: 'Researcher Nine' }]
      const [sent, dispatch] = send('@Researcher Nine do this')
      expect(sent).toBe('@Researcher Nine do this')
      expect(dispatch).not.toHaveProperty('mentioned_agent_ids')
    })

    it.each([
      ['not loaded', undefined],
      ['empty after a load that timed out', []],
    ])('leaves a typed name as text while the agent catalog is %s', (_state, agents) => {
      catalog.agents = agents
      const [sent, dispatch] = send('@Researcher Nine do this')
      expect(sent).toBe('@Researcher Nine do this')
      expect(dispatch).not.toHaveProperty('mentioned_agent_ids')
    })

    it('does not guess where a Chinese name ends, nor fall back to a shorter name', () => {
      const [sent, dispatch] = send('@研究员 小王子看看', { agents: [...agents, { id: 'c-0', name: '研究员' }] })
      expect(sent).toBe('@研究员 小王子看看')
      expect(dispatch).not.toHaveProperty('mentioned_agent_ids')
    })

    it('does not guess between two agents of the same name, nor fall back to a shorter name', () => {
      const [sent, dispatch] = send('@Researcher One do this', {
        agents: [...agents, { id: 'r-2', name: 'Researcher One' }],
      })
      expect(sent).toBe('@Researcher One do this')
      expect(dispatch).not.toHaveProperty('mentioned_agent_ids')
    })

    it('leaves the name of an agent outside the chosen scope as text', () => {
      const [sent, dispatch] = send('@Researcher One do this', {
        roomAgentIds: ['r-0'],
        selectedGroupDispatch: { message_target_mode: 'room_default' },
      })
      expect(sent).toBe('@Researcher One do this')
      expect(dispatch).toEqual({ message_target_mode: 'room_default' })
    })

    it('puts the draft back as it was typed when the send fails', async () => {
      const { editor } = setup('@Researcher One do this', { onSubmit: vi.fn().mockResolvedValue(false) })
      fireEvent.keyDown(editor, { key: 'Enter' })
      await waitFor(() => expect(editor.textContent).toBe('@Researcher One do this'))
    })
  })

  it.each([
    ['@研究', { isComposing: true }],
    ['@研九', { isComposing: true }],
    ['@研究', { keyCode: 229 }],
  ])('leaves Enter to the input method while %j is being composed (%o)', (text, composing) => {
    const { editor, onSubmit } = setup(text)

    fireEvent.keyDown(editor, { key: 'Enter', ...composing })

    expect(mentionIds(editor)).toEqual([])
    expect(onSubmit).not.toHaveBeenCalled()
  })
})
