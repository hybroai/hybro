import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { HitlResponseBar, type HitlPromptView } from '@/components/composer/HitlResponseBar'
import { ApiError } from '@/lib/api-client'
import { resetUnsentHitlDrafts } from '@/lib/hitl/interaction-controller'
import { parseHitlPresentation } from '@/lib/hitl/presentation'

const baseHitl: HitlPromptView = {
  hitlId: 'hitl-1',
  interactionId: 'interaction-1',
  source: 'agent',
  agentName: 'HITL Mock Agent',
  prompt: 'Human approval required.',
  promptType: 'approval',
  lifecycleState: 'open',
}

function renderBar(hitls: HitlPromptView[], onSubmit = vi.fn().mockResolvedValue(undefined)) {
  return render(
    <HitlResponseBar
      hitls={hitls}
      onSubmit={onSubmit}
      onCancel={vi.fn().mockResolvedValue(undefined)}
      onRefresh={vi.fn().mockResolvedValue(undefined)}
    />,
  )
}

afterEach(() => {
  cleanup()
  resetUnsentHitlDrafts()
})

describe('HitlResponseBar', () => {

  it('uses one-question focus, preserves drafts by request id, and submits directly', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([
      { ...baseHitl, hitlId: 'hitl-1', prompt: 'Company name?', promptType: 'text', groupIndex: 0 },
      { ...baseHitl, hitlId: 'hitl-2', prompt: 'Renewal date?', promptType: 'date', groupIndex: 1 },
    ], onSubmit)

    const steps = screen.getByRole('tablist', { name: 'Questions' })
    expect(within(steps).getAllByRole('tab').map(tab => tab.textContent)).toEqual(['Question 1', 'Question 2'])
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Acme' } })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect(screen.getByText('Renewal date?')).toBeDefined()

    fireEvent.change(document.querySelector('input[type="date"]') as HTMLInputElement, { target: { value: '2027-01-02' } })
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    expect((screen.getByPlaceholderText('Type your answer…') as HTMLInputElement).value).toBe('Acme')
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [
        { requestId: 'hitl-1', answer: 'Acme' },
        { requestId: 'hitl-2', answer: '2027-01-02' },
      ],
      undefined,
    ))
    expect(await screen.findByText('Applying your answers')).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Check status' })).toBeNull()
  })

  it('keeps an unsent draft when the bar remounts, and submits it with Return', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const hitl = {
      ...baseHitl,
      interactionId: 'interaction-remount',
      prompt: 'Who signs the emails?',
      promptType: 'text' as const,
    }
    const first = renderBar([hitl], onSubmit)
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Morgan Reyes' } })
    // A reconnect or snapshot refresh changes the composer key and remounts.
    first.unmount()
    renderBar([hitl], onSubmit)
    const input = screen.getByPlaceholderText('Type your answer…') as HTMLInputElement
    expect(input.value).toBe('Morgan Reyes')

    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-remount',
      [{ requestId: 'hitl-1', answer: 'Morgan Reyes' }],
      undefined,
    ))
    // A sent answer is not restored into a later card for the same interaction.
    cleanup()
    renderBar([hitl], onSubmit)
    expect((screen.getByPlaceholderText('Type your answer…') as HTMLInputElement).value).toBe('')
  })

  it('cancels the exact interaction without submitting an unanswered questionnaire', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const onCancel = vi.fn().mockResolvedValue(undefined)
    render(
      <HitlResponseBar
        hitls={[
          { ...baseHitl, hitlId: 'reused-question', interactionId: 'interaction-2', prompt: 'Company name?', promptType: 'text', groupIndex: 0 },
          { ...baseHitl, hitlId: 'second-question', interactionId: 'interaction-2', prompt: 'Renewal date?', promptType: 'date', groupIndex: 1 },
        ]}
        onSubmit={onSubmit}
        onCancel={onCancel}
      />,
    )

    const reject = screen.getByRole('button', { name: 'Reject' })
    expect((reject as HTMLButtonElement).type).toBe('button')
    fireEvent.click(reject)
    expect(onCancel).not.toHaveBeenCalled()
    fireEvent.click(await screen.findByRole('button', { name: 'Reject request' }))

    await waitFor(() => expect(onCancel).toHaveBeenCalledWith(
      'reused-question',
      'interaction-2',
    ))
    expect(onSubmit).not.toHaveBeenCalled()
    expect(screen.getAllByText('Choose an answer to continue.')).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ hidden: true }),
      ]),
    )
  })

  it('submits a single question in one step without a review screen', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{ ...baseHitl, prompt: 'Where are you going?', promptType: 'text' }], onSubmit)

    expect(screen.queryByRole('tablist')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Review answers' })).toBeNull()
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'New York City' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'New York City' }],
      undefined,
    ))
  })

  it('auto-refreshes while applying and autofocuses the follow-up open prompt', async () => {
    const onRefresh = vi.fn().mockResolvedValue(undefined)
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const { rerender } = render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, prompt: 'Where are you going?', promptType: 'text' }]}
        onSubmit={onSubmit}
        onRefresh={onRefresh}
      />,
    )

    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'New York City' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalled())
    expect(await screen.findByText('Applying your answers')).toBeDefined()
    await waitFor(() => expect(onRefresh).toHaveBeenCalled())

    rerender(
      <HitlResponseBar
        hitls={[{
          ...baseHitl,
          hitlId: 'hitl-2',
          interactionId: 'interaction-2',
          prompt: 'How many days/nights do you plan to spend in New York City?',
          promptType: 'text',
          lifecycleState: 'open',
        }]}
        onSubmit={onSubmit}
        onRefresh={onRefresh}
      />,
    )

    expect(await screen.findByText('How many days/nights do you plan to spend in New York City?')).toBeDefined()
    expect(screen.queryByText('Applying your answers')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Check status' })).toBeNull()
    await waitFor(() => {
      expect(document.activeElement).toBe(screen.getByPlaceholderText('Type your answer…'))
    })
  })

  it('autofocuses the next question control when advancing within an interaction', async () => {
    renderBar([
      { ...baseHitl, hitlId: 'hitl-1', prompt: 'Company name?', promptType: 'text', groupIndex: 0 },
      { ...baseHitl, hitlId: 'hitl-2', prompt: 'Budget?', promptType: 'text', groupIndex: 1 },
    ])

    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Acme' } })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect(screen.getByText('Budget?')).toBeDefined()
    await waitFor(() => {
      expect(document.activeElement).toBe(screen.getByPlaceholderText('Type your answer…'))
    })
  })

  it('renders accessible single and multi-choice controls', () => {
    const { rerender } = render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'single_choice', choices: ['Use latest data', 'Use cached data'] }]}
        onSubmit={vi.fn()}
      />,
    )
    const latest = screen.getByRole('radio', { name: 'Use latest data' })
    fireEvent.click(latest)
    expect((latest as HTMLInputElement).checked).toBe(true)

    rerender(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'multi_choice', choices: ['Email', 'Phone'] }]}
        onSubmit={vi.fn()}
      />,
    )
    const email = screen.getByRole('checkbox', { name: 'Email' })
    fireEvent.click(email)
    expect((email as HTMLInputElement).checked).toBe(true)
  })

  it('registers textarea answers and submits directly', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{
      ...baseHitl,
      prompt: 'Add itinerary details',
      promptType: 'textarea',
    }], onSubmit)

    const textarea = screen.getByPlaceholderText('Add the details needed to continue…')
    fireEvent.change(textarea, { target: { value: 'Window seat and vegetarian meal' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'Window seat and vegetarian meal' }],
      undefined,
    ))
  })

  it('never asks for authentication secrets in free text', () => {
    renderBar([{ ...baseHitl, prompt: 'Sign in to the carrier', promptType: 'authentication' }])

    expect(screen.getByText(/Never paste passwords/)).toBeDefined()
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(screen.getByRole('radio', { name: 'Authentication complete' })).toBeDefined()
  })

  it('renders generic prompts and delivery uncertainty as recovery states', () => {
    const { rerender } = renderBar([{
      ...baseHitl,
      prompt: 'The agent needs additional information.',
      promptType: 'text',
    }])
    expect(screen.getByText('This input request cannot be answered')).toBeDefined()
    expect(screen.queryByPlaceholderText('Type your answer…')).toBeNull()

    rerender(
      <HitlResponseBar
        hitls={[{ ...baseHitl, lifecycleState: 'delivery_uncertain' }]}
        onSubmit={vi.fn()}
        onRefresh={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    expect(screen.getByText('Checking whether your answers were received')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Check status' })).toBeDefined()
  })
})


describe('HitlResponseBar structured questions', () => {

  const destination: HitlPromptView = {
    ...baseHitl,
    hitlId: 'destination',
    prompt: 'Where would you like to go?',
    promptType: 'single_choice',
    choices: ['Kyoto', 'Osaka'],
    groupIndex: 0,
    presentation: {
      header: 'Destination',
      allowOther: true,
      choiceOptions: [
        { value: 'Kyoto', description: 'Temples and food' },
        { value: 'Osaka', label: 'Osaka city' },
      ],
    },
  }
  const budget: HitlPromptView = {
    ...baseHitl,
    hitlId: 'budget',
    prompt: 'Any budget?',
    promptType: 'text',
    groupIndex: 1,
    presentation: { header: 'Budget', allowOther: false },
  }

  it('labels each question by its header and lets the owner jump between them', () => {
    renderBar([destination, budget])

    const steps = screen.getByRole('tablist', { name: 'Questions' })
    const [first, second] = within(steps).getAllByRole('tab')
    expect(first.textContent).toBe('Destination')
    expect(first.getAttribute('aria-selected')).toBe('true')

    fireEvent.click(second)
    expect(second.getAttribute('aria-selected')).toBe('true')
    expect(screen.getByText('Any budget?')).toBeDefined()
  })

  it('shows choice labels and descriptions', () => {
    renderBar([destination])

    expect(screen.getByRole('radio', { name: /Kyoto/ })).toBeDefined()
    expect(screen.getByText('Temples and food')).toBeDefined()
    expect(screen.getByRole('radio', { name: /Osaka city/ })).toBeDefined()
  })

  it('submits a typed Other answer for a choice question', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([destination], onSubmit)

    fireEvent.click(screen.getByRole('radio', { name: /Other/ }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Other answer' }), { target: { value: 'Lisbon' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'destination', answer: 'Lisbon' }],
      undefined,
    ))
  })

  it('needs text before an Other answer counts', () => {
    renderBar([destination])
    fireEvent.click(screen.getByRole('radio', { name: /Other/ }))
    expect((screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('combines picked choices and Other text for multi-choice questions', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{
      ...destination,
      promptType: 'multi_choice',
      choices: ['Food', 'Temples'],
      presentation: { header: 'Interests', allowOther: true },
    }], onSubmit)

    fireEvent.click(screen.getByRole('checkbox', { name: 'Food' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /Other/ }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Other answer' }), { target: { value: 'Hiking' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'destination', answer: 'Food, Hiking' }],
      undefined,
    ))
  })

  it('wants an answer to a question that the agent marks optional, and offers no Skip', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const optional = { ...baseHitl, promptType: 'text' as const, presentation: parseHitlPresentation({ required: false }) }
    renderBar([
      { ...optional, hitlId: 'name', prompt: 'Name?', groupIndex: 0 },
      { ...optional, hitlId: 'notes', prompt: 'Notes?', groupIndex: 1 },
    ], onSubmit)

    for (const [button, answer] of [['Next', 'Acme'], ['Send', 'No preference']]) {
      expect(screen.queryByRole('button', { name: /Skip/ })).toBeNull()
      expect(screen.getByRole('button', { name: button })).toBeDisabled()
      fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: answer } })
      fireEvent.click(screen.getByRole('button', { name: button }))
    }

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'name', answer: 'Acme' }, { requestId: 'notes', answer: 'No preference' }],
      undefined,
    ))
  })
})


describe('HitlResponseBar decisions', () => {

  it('names a check rule as the asker of a system approval', () => {
    renderBar([{
      ...baseHitl,
      source: 'system',
      agentName: undefined,
      prompt: 'Allow this call to Echo?',
      choices: ['Approve', 'Reject'],
    }])

    expect(screen.getByRole('heading', { name: 'Your check rule needs your approval' })).toBeDefined()
    expect(screen.queryByText(/HYBRO AI/)).toBeNull()
  })

  it('wraps a long unbroken prompt so none of it runs out of view', () => {
    const prompt = `Allow this call to Echo?\n\n${'x'.repeat(1500)}`
    renderBar([{ ...baseHitl, source: 'system', agentName: undefined, prompt, choices: ['Approve', 'Reject'] }])

    const shown = screen.getByText((_content, element) => element?.textContent === prompt && element.tagName === 'P')
    expect(shown.className).toContain('[overflow-wrap:anywhere]')
  })

  it('keeps HYBRO AI as the asker of a supervisor question', () => {
    renderBar([{ ...baseHitl, source: 'supervisor', agentName: undefined }])

    expect(screen.getByRole('heading', { name: 'HYBRO AI needs your approval' })).toBeDefined()
  })

  it('answers a single approval with one click on Approve', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const onCancel = vi.fn().mockResolvedValue(undefined)
    render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, prompt: 'Share floor-plan.pdf with the client?' }]}
        onSubmit={onSubmit}
        onCancel={onCancel}
      />,
    )

    expect(screen.getByRole('heading', { name: 'HITL Mock Agent needs your approval' })).toBeDefined()
    expect(screen.queryByRole('radio')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'Approve' }],
      undefined,
    ))
    expect(onCancel).not.toHaveBeenCalled()
  })

  it('answers Reject as the decision and shows it in red', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{ ...baseHitl, prompt: 'Share floor-plan.pdf with the client?' }], onSubmit)

    const reject = screen.getByRole('button', { name: 'Reject' })
    expect(reject.className).toContain('bg-destructive-soft')
    fireEvent.click(reject)

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'Reject' }],
      undefined,
    ))
  })

  it('offers Confirm and Decline for a yes-or-no question', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{ ...baseHitl, prompt: 'Book the hotel?', promptType: 'confirmation' }], onSubmit)

    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'Confirm' }],
      undefined,
    ))
    expect(screen.queryByRole('button', { name: 'Decline' })).toBeNull()
  })

  it('shows the cancel Reject in red for other questions and confirms first', async () => {
    const onCancel = vi.fn().mockResolvedValue(undefined)
    render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, prompt: 'Where?', promptType: 'text' }]}
        onSubmit={vi.fn()}
        onCancel={onCancel}
      />,
    )
    const reject = screen.getByRole('button', { name: 'Reject' })
    expect(reject.className).toContain('bg-destructive-soft')
    fireEvent.click(reject)
    fireEvent.click(await screen.findByRole('button', { name: 'Reject request' }))
    await waitFor(() => expect(onCancel).toHaveBeenCalledWith('hitl-1', 'interaction-1'))
  })
})


describe('HitlResponseBar server lifecycle reconciliation', () => {

  it('leaves applying when the authoritative lifecycle reports failed', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const { rerender } = render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'text', lifecycleState: 'open' }]}
        onSubmit={onSubmit}
        onRefresh={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Ok' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalled())
    expect(await screen.findByText('Applying your answers')).toBeDefined()

    rerender(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'text', lifecycleState: 'expired' }]}
        onSubmit={onSubmit}
        onRefresh={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(await screen.findByText('Input request expired')).toBeDefined()
    expect(screen.queryByText('Applying your answers')).toBeNull()
  })

  it('clears stale local recovery state when the server returns to open', async () => {
    const { rerender } = render(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'text', lifecycleState: 'routing_failed' }]}
        onSubmit={vi.fn()}
      />,
    )
    expect(screen.getByText('This input request cannot be answered')).toBeDefined()

    rerender(
      <HitlResponseBar
        hitls={[{ ...baseHitl, promptType: 'text', lifecycleState: 'open' }]}
        onSubmit={vi.fn()}
      />,
    )

    expect(await screen.findByPlaceholderText('Type your answer…')).toBeDefined()
  })

  it('advances to the next question when Enter is pressed on an intermediate answer', () => {
    renderBar([
      { ...baseHitl, hitlId: 'hitl-1', prompt: 'Company name?', promptType: 'text', groupIndex: 0 },
      { ...baseHitl, hitlId: 'hitl-2', prompt: 'Renewal date?', promptType: 'date', groupIndex: 1 },
    ])

    const input = screen.getByPlaceholderText('Type your answer…')
    fireEvent.change(input, { target: { value: 'Acme' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(screen.getByText('Renewal date?')).toBeDefined()
  })

  it('submits from the last question when Enter is pressed', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderBar([{ ...baseHitl, prompt: 'Where are you going?', promptType: 'text' }], onSubmit)

    const input = screen.getByPlaceholderText('Type your answer…')
    fireEvent.change(input, { target: { value: 'Tokyo' } })
    fireEvent.keyDown(input, { key: 'Enter' })

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(
      'interaction-1',
      [{ requestId: 'hitl-1', answer: 'Tokyo' }],
      undefined,
    ))
  })
})

describe('HitlResponseBar 503 on an answer', () => {
  const UNCERTAIN_TITLE = 'Checking whether your answers were received'

  async function answerWith(error: unknown) {
    const onSubmit = vi.fn().mockRejectedValue(error)
    renderBar([{ ...baseHitl, prompt: 'Where are you going?', promptType: 'text' }], onSubmit)
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Rome' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1))
    return onSubmit
  }

  function http503(details: unknown, body = JSON.stringify(details)) {
    return new ApiError(503, `HTTP error! status: 503, message: ${body}`, details)
  }

  it('shows the server text of a plain 503 and keeps the card answerable', async () => {
    const onSubmit = await answerWith(
      http503({ detail: 'The question cannot be answered right now; try again.' }),
    )

    expect(await screen.findByText('The question cannot be answered right now; try again.')).toBeDefined()
    expect(screen.queryByText(UNCERTAIN_TITLE)).toBeNull()
    expect(screen.queryByText(/HTTP error!/)).toBeNull()
    // Still answerable: the answer can be sent again.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2))
  })

  it('reads a 503 whose detail says delivery_uncertain as uncertain', async () => {
    await answerWith(http503({
      detail: {
        message: 'HITL answer delivery could not be confirmed.',
        code: 'HITL_DELIVERY_UNCERTAIN',
        lifecycle_state: 'delivery_uncertain',
      },
    }))

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
  })

  it('reads a 503 with no body as uncertain', async () => {
    await answerWith(new ApiError(503, 'HTTP error! status: 503, message: ', undefined))

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
  })

  it('shows a padded plain 503 text trimmed and keeps the card answerable', async () => {
    await answerWith(http503({ detail: '  Try again.  ' }))

    // The default matcher trims too; the identity normalizer pins the shown text.
    expect(await screen.findByText('Try again.', { normalizer: text => text })).toBeDefined()
    expect(screen.queryByText(UNCERTAIN_TITLE)).toBeNull()
    expect(screen.getByRole('button', { name: 'Send' })).toBeDefined()
  })

  it.each(['', '   '])('reads a 503 whose detail is the blank string %j as uncertain', async detail => {
    await answerWith(http503({ detail }))

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
  })

  it('reads a 503 with a proxy page as uncertain', async () => {
    await answerWith(new ApiError(503, 'HTTP error! status: 503, message: <html>busy</html>', undefined))

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
  })

  it('keeps the Sessions page answer uncertain on the manager 503', async () => {
    // The Sessions page answers a Step question through the HITL manager,
    // whose only 503 is HITLDeliveryUncertainError, with this body.
    await answerWith(http503({
      detail: {
        message: 'The answer may not have reached the agent.',
        code: 'HITL_DELIVERY_UNCERTAIN',
        lifecycle_state: 'delivery_uncertain',
      },
    }))

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
  })

  it('keeps an aborted answer uncertain', async () => {
    const aborted = new Error('aborted')
    aborted.name = 'AbortError'
    await answerWith(aborted)

    expect(await screen.findByText(UNCERTAIN_TITLE)).toBeDefined()
  })
})

describe('HitlResponseBar after a failed answer', () => {
  async function failWith(error: unknown) {
    const onSubmit = vi.fn().mockRejectedValue(error)
    renderBar([{ ...baseHitl, prompt: 'Where are you going?', promptType: 'text' }], onSubmit)
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Rome' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    return screen.findByRole('alert')
  }

  it.each([
    ['a lost connection', new TypeError('Failed to fetch'), "Hybro couldn't confirm your answers. Send them again."],
    ['a 500', new ApiError(500, 'HTTP error! status: 500'), "Hybro couldn't confirm your answers. Send them again."],
    ['a 502', new ApiError(502, 'HTTP error! status: 502, message: <html>'), "Hybro couldn't confirm your answers. Send them again."],
    ['a 422', new ApiError(422, 'HTTP error! status: 422', { detail: [] }), 'Hybro did not accept these answers.'],
    ['a send that another view of it already started', new Error('This questionnaire is already being submitted.'), 'This questionnaire is already being submitted.'],
  ])('says what it knows after %s, and can be sent again', async (_name, error, text) => {
    expect(await failWith(error)).toHaveTextContent(text)
    expect(screen.getByPlaceholderText('Type your answer…')).toHaveValue('Rome')
    expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled()
  })
})

describe('HitlResponseBar beside others', () => {
  const question = { ...baseHitl, prompt: 'Where are you going?', promptType: 'text' as const }
  const nextFrame = () => new Promise(resolve => window.requestAnimationFrame(resolve))

  it('shares no id with another one, and each has its own name', () => {
    renderBar([{ ...question, interactionId: 'one', agentName: 'First' }])
    renderBar([{ ...question, interactionId: 'two', agentName: 'Second' }])
    renderBar([{ ...baseHitl, interactionId: 'three', agentName: 'Third' }])
    const ids = Array.from(document.querySelectorAll('[id]'), element => element.id)
    expect(new Set(ids).size).toBe(ids.length)
    expect(screen.getByRole('region', { name: 'First needs your input' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Second needs your input' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Third needs your approval' })).toBeInTheDocument()
  })

  it.each([
    ['a text box', <input key="x" aria-label="Elsewhere" />],
    ['a dialog', <div key="x" role="dialog" aria-label="Elsewhere" tabIndex={-1} />],
    ['a button in a dialog', <div key="x" role="dialog"><button type="button" aria-label="Elsewhere" /></div>],
  ])('leaves the focus in %s when it appears', async (_name, elsewhere) => {
    render(elsewhere)
    const owner = screen.getByLabelText('Elsewhere')
    owner.focus()
    renderBar([question])
    await nextFrame()
    await nextFrame()
    expect(owner).toHaveFocus()
  })

  it.each([
    ['nothing', null],
    ['a link', <a key="x" href="#chat" aria-label="Elsewhere">Chat</a>],
  ])('takes the focus from %s when it appears', async (_name, elsewhere) => {
    if (elsewhere) {
      render(elsewhere)
      screen.getByLabelText('Elsewhere').focus()
    }
    renderBar([question])
    await waitFor(() => expect(screen.getByPlaceholderText('Type your answer…')).toHaveFocus())
  })

  it('goes on to its own next question inside a dialog', async () => {
    render(
      <div role="dialog">
        <HitlResponseBar
          hitls={[
            { ...question, hitlId: 'a', prompt: 'Company?', groupIndex: 0 },
            { ...question, hitlId: 'b', prompt: 'Budget?', groupIndex: 1 },
          ]}
          onSubmit={vi.fn()}
        />
      </div>,
    )
    const first = screen.getByPlaceholderText('Type your answer…')
    first.focus()
    fireEvent.change(first, { target: { value: 'Acme' } })
    fireEvent.keyDown(first, { key: 'Enter' })
    await waitFor(() => expect(screen.getByPlaceholderText('Type your answer…')).toHaveFocus())
    expect(screen.getByRole('tab', { name: 'Question 2' })).toHaveAttribute('aria-selected', 'true')
  })

  it.each(['approval', 'confirmation'] as const)('shows the hidden characters of what an agent wants, as %s', promptType => {
    renderBar([{ ...baseHitl, promptType, prompt: 'Push to main\u200b?\nNow' }])
    const shown = screen.getByText(/Push to main/)
    expect(shown.textContent).toBe('Push to main??\nNow')
    // In Chat it scrolls in its own box.
    expect(shown.className).toContain('max-h-[40vh]')
    expect(shown).toHaveAttribute('tabindex', '0')
  })

  it('shows it whole where the owner can scroll past it', () => {
    render(<HitlResponseBar whole hitls={[baseHitl]} onSubmit={vi.fn()} />)
    const shown = screen.getByText('Human approval required.')
    expect(shown.className).not.toMatch(/max-h|overflow-y/)
    expect(shown).not.toHaveAttribute('tabindex')
  })

  it('takes the focus back there after a failed answer without a scroll', async () => {
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    render(<HitlResponseBar whole hitls={[baseHitl]} onSubmit={vi.fn().mockRejectedValue(new TypeError('Failed to fetch'))} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await screen.findByRole('alert')
    await nextFrame()
    await nextFrame()
    expect(focus).toHaveBeenCalled()
    for (const [options] of focus.mock.calls) expect(options).toEqual({ preventScroll: true })
    focus.mockRestore()
  })

  it('forgets the draft of a saved answer, also when it goes at once', async () => {
    const view = renderBar([question], vi.fn(async () => { view.unmount() }))
    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Rome' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Send' })).toBeNull())
    renderBar([question])
    expect(screen.getByPlaceholderText('Type your answer…')).toHaveValue('')
  })
})
