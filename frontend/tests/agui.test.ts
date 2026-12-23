import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import type { AgUiEvent } from '../src/types.ts'

// Stub browser-dependent modules imported by agui.ts so node --test imports the real agui.ts directly.
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '../api' && context.parentURL?.endsWith('/lib/agui.ts')) {
      return { shortCircuit: true, url: 'data:text/javascript,export class ApiError extends Error {} export const csrfToken = () => ""; export const handleUnauthorized = () => {}; export const parseApiError = () => new ApiError("err"); export const readResponseBody = async () => null;' }
    }
    if (specifier === './format' && context.parentURL?.endsWith('/lib/agui.ts')) {
      return { shortCircuit: true, url: 'data:text/javascript,export const appUrl = (p) => p;' }
    }
    return nextResolve(specifier, context)
  },
})

const { consumeSseStream, drainSseFrames, parseSseFrame, parseSseFrames } = await import(
  '../src/lib/agui.ts'
)

function streamFromChunks(chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  let i = 0
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (i < chunks.length) {
        controller.enqueue(chunks[i++])
      } else {
        controller.close()
      }
    },
  })
}

describe('agui SSE parser', () => {
  it('ignores comment lines, keepalives, and malformed JSON while parsing valid frames', () => {
    const raw = [
      ': keepalive',
      '',
      'data: not-json',
      '',
      'data: {"no_type": 1}',
      '',
      ': leading comment',
      'data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"hello"}',
      '',
      'data: {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}',
      '',
    ].join('\n')

    const events = parseSseFrames(raw)
    assert.equal(events.length, 2)
    assert.deepEqual(events[0], {
      type: 'TEXT_MESSAGE_CONTENT',
      messageId: 'm1',
      delta: 'hello',
    })
    assert.equal(events[1].type, 'RUN_FINISHED')
    assert.equal(parseSseFrame(': only comment'), null)
  })

  it('handles cross-chunk UTF-8 multi-byte characters and split CRLF delimiters', async () => {
    const encoder = new TextEncoder()
    const payload =
      'data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"沙门氏菌"}\r\n\r\n' +
      ': keepalive\r\n\r\n' +
      'data: {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}\r\n\r\n'
    const fullBytes = encoder.encode(payload)

    // Split inside a 3-byte UTF-8 character AND right between \r and \n\r\n
    const chineseIdx = payload.indexOf('沙')
    const byteBeforeChinese = encoder.encode(payload.slice(0, chineseIdx)).length
    const crlfIdx = encoder.encode(payload.slice(0, payload.indexOf('\r\n\r\n'))).length

    const chunks = [
      fullBytes.slice(0, byteBeforeChinese + 1),
      fullBytes.slice(byteBeforeChinese + 1, crlfIdx + 1), // ends on '\r'
      fullBytes.slice(crlfIdx + 1, crlfIdx + 3), // '\n\r'
      fullBytes.slice(crlfIdx + 3),
    ]

    const stream = streamFromChunks(chunks)
    const received: AgUiEvent[] = []
    await consumeSseStream(stream, { onEvent: (ev) => received.push(ev) })

    assert.equal(stream.locked, false)
    assert.equal(received.length, 2)
    assert.equal(received[0].type, 'TEXT_MESSAGE_CONTENT')
    if (received[0].type === 'TEXT_MESSAGE_CONTENT') {
      assert.equal(received[0].delta, '沙门氏菌')
    }
    assert.equal(received[1].type, 'RUN_FINISHED')
  })

  it('does not swallow runtime exceptions thrown by onEvent and releases reader lock', async () => {
    const encoder = new TextEncoder()
    assert.throws(() => {
      drainSseFrames(
        'data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"ok"}\n\n',
        () => {
          throw new Error('handler boom')
        },
      )
    }, /handler boom/)

    let cancelled = false
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode('data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"x"}\n\n'),
        )
        controller.enqueue(
          encoder.encode('data: {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}\n\n'),
        )
      },
      cancel() {
        cancelled = true
      },
    })

    await assert.rejects(
      consumeSseStream(stream, {
        onEvent() {
          throw new Error('runtime handler failure')
        },
      }),
      /runtime handler failure/,
    )
    assert.equal(cancelled, true)
    assert.equal(stream.locked, false)
  })

  it('emits RUN_ERROR when a stream ends without RUN_FINISHED or RUN_ERROR', async () => {
    const encoder = new TextEncoder()
    const stream = streamFromChunks([
      encoder.encode('data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"partial"}\n\n'),
    ])
    const received: AgUiEvent[] = []
    await consumeSseStream(stream, { onEvent: (ev) => received.push(ev) })

    assert.equal(stream.locked, false)
    assert.equal(received.length, 2)
    assert.equal(received[0].type, 'TEXT_MESSAGE_CONTENT')
    assert.equal(received[1].type, 'RUN_ERROR')
    if (received[1].type === 'RUN_ERROR') {
      assert.equal(received[1].code, 'stream_truncated')
    }
  })

  it('does not emit stream_truncated RUN_ERROR when aborted or when RUN_ERROR already arrived', async () => {
    const encoder = new TextEncoder()
    const ac = new AbortController()
    ac.abort()
    const abortedStream = streamFromChunks([
      encoder.encode('data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"cut"}\n\n'),
    ])
    const abortedEvents: AgUiEvent[] = []
    await consumeSseStream(abortedStream, {
      signal: ac.signal,
      onEvent: (ev) => abortedEvents.push(ev),
    })
    assert.equal(abortedEvents.length, 1)
    assert.equal(abortedEvents[0].type, 'TEXT_MESSAGE_CONTENT')

    const errStream = streamFromChunks([
      encoder.encode('data: {"type":"RUN_ERROR","message":"upstream failed"}\n\n'),
    ])
    const errEvents: AgUiEvent[] = []
    await consumeSseStream(errStream, { onEvent: (ev) => errEvents.push(ev) })
    assert.equal(errEvents.length, 1)
    assert.equal(errEvents[0].type, 'RUN_ERROR')
  })
})
