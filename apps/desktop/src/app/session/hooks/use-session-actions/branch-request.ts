import { BRANCH_REQUEST_TIMEOUT_MS } from '@/hermes'
import { requestGatewayForAgent } from '@/store/gateway'
import type { AgentProfileRoute } from '@/store/profile'

import type { SessionActionsOptions } from './options'

/** Requests that create a branch: sent to the parent's own backend, with the time a long copy takes. */
export function branchGatewayRequest(
  ownerRoute: AgentProfileRoute | null | undefined,
  requestGateway: SessionActionsOptions['requestGateway']
) {
  return <T>(method: string, params: Record<string, unknown>): Promise<T> =>
    ownerRoute
      ? requestGatewayForAgent<T>(
          ownerRoute.connectionId,
          ownerRoute.profile,
          method,
          params,
          BRANCH_REQUEST_TIMEOUT_MS
        )
      : requestGateway<T>(method, params, BRANCH_REQUEST_TIMEOUT_MS)
}
