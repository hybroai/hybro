import { createServer, type IncomingHttpHeaders, type RequestListener } from 'node:http'
import type { AddressInfo } from 'node:net'

/** A server of an agent on this computer: another port of the host that the console's cookie belongs to. */
export async function agentServer(answer: RequestListener) {
  const requests: { url: string; headers: IncomingHttpHeaders }[] = []
  const server = createServer((request, response) => {
    requests.push({ url: request.url ?? '', headers: request.headers })
    answer(request, response)
  })
  await new Promise<void>(resolve => { server.listen(0, resolve) })
  return { requests, port: (server.address() as AddressInfo).port, close: () => server.close() }
}
