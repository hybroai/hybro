import type { RoomSSEFrameMap } from '@/lib/types/sse'
import type { ProcessingLifecycle } from '../../processing-lifecycle'

export function handleRunEvent(
  lifecycle: ProcessingLifecycle,
  sseMessage: RoomSSEFrameMap['run_event'],
): void {
  const correlationId = sseMessage.data?.correlation_id
  if (typeof correlationId === 'string' && correlationId.length > 0) {
    const pendingAckClientRequestId = lifecycle.getPendingRunEventAck()
    if (pendingAckClientRequestId && pendingAckClientRequestId === correlationId) {
      lifecycle.clearPendingRunEventAck()
    }
  }
}
