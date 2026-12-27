'use client'

import { WIDE_DETAILS } from '@/components/clients/client-details'
import { CreateClient, TokenHttpWarning } from '@/components/clients/client-windows'
import { DetailList } from '@/components/detail-list'
import { PageHeader } from '@/components/page-header'
import { useUrlState } from '@/hooks/useUrlState'
import { FIRST_PROGRAM, PROGRAMS, ProgramTabs, Snippet, useProgram } from './program-setup'
import { useCopy } from './use-copy'

const TITLE = 'text-[15px] font-medium'
const TOOLS: [string, string][] = [
  ['find_agents', 'Find the agents that fit a task'],
  ['get_agent', 'Read what an agent can do before choosing it'],
  ['send_message', 'Give a task to an agent, or continue one'],
  ['check_session', 'See whether the agent is done, or the message waits for your approval'],
]

const parse = (params: URLSearchParams) => ({ program: PROGRAMS.find(({ id }) => id === params.get('with'))?.id ?? FIRST_PROGRAM })
const serialize = ({ program }: { program: string }) => (program === FIRST_PROGRAM ? '' : `with=${program}`)

/** How a program connects to Hybro. */
export function ConnectPage() {
  const [{ program }, update] = useUrlState(parse, serialize)
  const { isHttp, address, texts } = useProgram(program)
  const copy = useCopy()
  const change = (next: string) => {
    copy.clear()
    update({ program: next })
  }
  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader title="Connect" description="Connect a program to Hybro, so it can use your agents." action={<CreateClient />} />
      <TokenHttpWarning />
      <div className="max-w-[820px]">
        <ProgramTabs program={program} onProgram={change} className="flex flex-col gap-8 pt-8">
          <section aria-labelledby="address">
            <h2 id="address" className={`mb-3 ${TITLE}`}>Address</h2>
            <div className="flex items-center gap-3 rounded-[9px] bg-card py-2 pr-2 pl-[15px]">
              <span ref={copy.text('address')} tabIndex={-1} className="min-w-0 flex-1 font-mono text-xs wrap-anywhere">{address}</span>
              {copy.button('address', address, 'address')}
            </div>
            {copy.problem('address')}
          </section>
          {texts().map(text => (
            <section key={text.id} aria-labelledby={text.id} className="pb-2.5">
              <h2 id={text.id} className={TITLE}>{text.title}</h2>
              <Snippet copy={copy} {...text} />
            </section>
          ))}
          <p className="-mt-6 text-[13px] text-muted-foreground">Replace &lt;client token&gt; with the token you got when you created the client.</p>
          {isHttp ? null : (
            <section aria-labelledby="tools">
              <h2 id="tools" className={`mb-2 ${TITLE}`}>What the assistant can do</h2>
              <DetailList rows={TOOLS} className={`${WIDE_DETAILS} [&>dt]:font-mono [&>dt]:text-[12.5px]`} />
            </section>
          )}
        </ProgramTabs>
      </div>
    </div>
  )
}
