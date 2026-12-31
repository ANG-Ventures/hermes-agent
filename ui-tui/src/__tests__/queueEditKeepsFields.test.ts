import { describe, expect, it } from 'vitest'

import { takeQueueItem } from '../hooks/useQueue.js'

const destination = { sid: 'chat-a', storedSid: 'chat-a' } as any
const attachments = [{ mime: 'image/png', path: '/w/shot.png' }]

describe('editing the text of a local queued item', () => {
  it('keeps its attachments, destination and control intent, and starts a new submission', () => {
    const queue = [
      {
        attachments,
        controlMethod: 'session.steer' as const,
        destination,
        display: 'look at this',
        executionGeneration: 4,
        failed: true,
        goalResume: 'resume-token',
        ownerDestination: destination,
        preparedText: 'look at this [image]',
        submissionId: 'sub-1',
        text: 'look at this'
      }
    ]

    const edited = takeQueueItem(queue, 0, 'look at this closely')

    expect(edited).toEqual({
      attachments,
      controlMethod: 'session.steer',
      destination,
      display: 'look at this closely',
      executionGeneration: 4,
      ownerDestination: destination,
      text: 'look at this closely'
    })
  })
  it('plain text typed over a sent slash command is raw composer input again', () => {
    const queue = [{ display: '/review foo', preparedText: 'BODY', submissionId: 'sub-1', text: 'BODY' }]

    expect(takeQueueItem(queue, 0, 'today is {!date}')).toEqual({ display: 'today is {!date}', text: 'today is {!date}' })
  })
})
