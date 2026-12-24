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

const {
  applyJsonPatch,
  consumeSseStream,
  drainSseFrames,
  entityRoutePath,
  formatCsvCell,
  isSafeInternalRoute,
  parseSseFrame,
  parseSseFrames,
  serializeCsv,
} = await import('../src/lib/agui.ts')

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

  it('parses STATE_DELTA, STEP_STARTED/FINISHED, interrupt RUN_FINISHED, ui_action, and data_card frames', () => {
    const raw = [
      'data: {"type":"STEP_STARTED","stepName":"query_samples"}',
      '',
      'data: {"type":"STATE_DELTA","delta":[{"op":"replace","path":"/phase","value":"screening"},{"op":"add","path":"/context_redacted","value":true},{"op":"replace","path":"/queue_waiting","value":true}]}',
      '',
      'data: {"type":"STEP_FINISHED","stepName":"query_samples"}',
      '',
      'data: {"type":"CUSTOM","name":"bacmap.ui_action","value":{"action":"ui_navigate","label":"查看样本","route":"/samples","query":{"species":"Salmonella"}}}',
      '',
      'data: {"type":"CUSTOM","name":"bacmap.data_card","value":{"kind":"table","title":"耐药汇总","columns":["sample","amr"],"rows":[["S1",3]]}}',
      '',
      'data: {"type":"RUN_FINISHED","threadId":"t1","runId":"r1","outcome":"interrupt","interrupt":{"type":"plan_confirmation","plan_id":"plan-1","version":2,"plan_hash":"abc123"}}',
      '',
    ].join('\n')

    const events = parseSseFrames(raw)
    assert.equal(events.length, 6)
    assert.equal(events[0].type, 'STEP_STARTED')
    assert.equal(events[1].type, 'STATE_DELTA')
    assert.equal(events[2].type, 'STEP_FINISHED')
    assert.equal(events[3].type, 'CUSTOM')
    assert.equal(events[4].type, 'CUSTOM')
    assert.equal(events[5].type, 'RUN_FINISHED')
    if (events[5].type === 'RUN_FINISHED') {
      assert.equal(events[5].outcome, 'interrupt')
      assert.equal(events[5].interrupt?.plan_id, 'plan-1')
      assert.equal(events[5].interrupt?.version, 2)
    }
  })
})

describe('applyJsonPatch (RFC 6902)', () => {
  it('applies add, replace, and remove immutably across objects and arrays', () => {
    const original: Record<string, unknown> = {
      endpoint: 'local',
      phase: 'idle',
      nested: { a: 1, b: 2 },
      tags: ['x', 'y'],
      'a/b': 'slash',
      'c~d': 'tilde',
    }
    const patched = applyJsonPatch(original, [
      { op: 'add', path: '/context_redacted', value: true },
      { op: 'replace', path: '/phase', value: 'tool_call' },
      { op: 'replace', path: '/nested/b', value: 20 },
      { op: 'add', path: '/tags/-', value: 'z' },
      { op: 'remove', path: '/tags/0' },
      { op: 'replace', path: '/a~1b', value: 'slash2' },
      { op: 'remove', path: '/c~0d' },
      { op: 'remove', path: '/endpoint' },
    ])

    assert.deepEqual(patched, {
      phase: 'tool_call',
      context_redacted: true,
      nested: { a: 1, b: 20 },
      tags: ['y', 'z'],
      'a/b': 'slash2',
    })
    // Original object and nested references must remain completely unmutated.
    assert.equal(original.endpoint, 'local')
    assert.equal(original.phase, 'idle')
    assert.deepEqual(original.nested, { a: 1, b: 2 })
    assert.deepEqual(original.tags, ['x', 'y'])
    assert.equal(original['c~d'], 'tilde')
  })

  it('strictly rejects prototype pollution paths without polluting Object.prototype', () => {
    const base: Record<string, unknown> = { safe: 1, nested: {} }
    const attacks = [
      [{ op: 'add', path: '/__proto__/polluted', value: 'yes' }],
      [{ op: 'replace', path: '/constructor/prototype/polluted', value: 'yes' }],
      [{ op: 'add', path: '/nested/prototype/polluted', value: 'yes' }],
      [{ op: 'remove', path: '/__proto__' }],
      [{ op: 'replace', path: '', value: JSON.parse('{"__proto__":{"polluted":true}}') }],
    ]

    for (const ops of attacks) {
      assert.throws(() => applyJsonPatch(base, ops), /Forbidden JSON Patch/)
    }
    assert.equal(({} as Record<string, unknown>).polluted, undefined)
  })
})

describe('AG-UI route safety and CSV serialization helpers', () => {
  it('validates safe internal routes and builds entity routes', () => {
    assert.equal(isSafeInternalRoute('/samples'), true)
    assert.equal(isSafeInternalRoute('/tasks/abc-123?tab=steps'), true)
    assert.equal(isSafeInternalRoute('//evil.example/phish'), false)
    assert.equal(isSafeInternalRoute('https://evil.example'), false)
    assert.equal(isSafeInternalRoute('javascript:alert(1)'), false)
    assert.equal(isSafeInternalRoute('/\\evil'), false)
    assert.equal(isSafeInternalRoute(''), false)

    assert.equal(entityRoutePath('sample', 'S-01'), '/samples/S-01')
    assert.equal(entityRoutePath('baseline', 'v3'), '/baselines?version=3')
    assert.equal(entityRoutePath('dag', 'task-9'), '/research/dag/task-9')
    assert.equal(entityRoutePath('unknown_kind', 'x'), null)
  })

  it('formats CSV cells per RFC 4180 and neutralizes formula prefixes', () => {
    assert.equal(formatCsvCell('=SUM(A1:A2)'), "'=SUM(A1:A2)")
    assert.equal(formatCsvCell('+cmd'), "'+cmd")
    assert.equal(formatCsvCell('-1+2'), "'-1+2")
    assert.equal(formatCsvCell('@foo'), "'@foo")
    assert.equal(formatCsvCell('a, "b"\nc'), '"a, ""b""\nc"')
    assert.equal(formatCsvCell(null), '')

    const csv = serializeCsv(['ID', 'Note'], [
      ['S1', 'ok'],
      ['S2', '=1+1, "quoted"'],
    ])
    assert.equal(csv, 'ID,Note\r\nS1,ok\r\nS2,"\'=1+1, ""quoted"""')
  })
})
