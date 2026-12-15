import test from 'node:test'
import assert from 'node:assert/strict'
import { SseDecoder, sseData } from '../src/api/sse.ts'

function bytes(text) {
  return new TextEncoder().encode(text)
}

test('decodes CRLF frames split across chunks and preserves UTF-8', () => {
  const decoder = new SseDecoder()
  const wire = 'data: {"token":"你"}\r\n\r\ndata: {"token":"好"}\r\n\r\n'
  const encoded = bytes(wire)
  const first = decoder.push(encoded.slice(0, 18))
  const second = decoder.push(encoded.slice(18, 27))
  const third = decoder.push(encoded.slice(27))
  const frames = [...first, ...second, ...third, ...decoder.finish()]
  assert.deepEqual(frames.map(sseData), ['{"token":"你"}', '{"token":"好"}'])
})

test('flushes a final unterminated frame', () => {
  const decoder = new SseDecoder()
  decoder.push(bytes('data: {"done":true}'))
  assert.deepEqual(decoder.finish().map(sseData), ['{"done":true}'])
})

test('joins multiple data lines and ignores comments', () => {
  assert.equal(sseData(': keepalive\ndata: one\ndata: two'), 'one\ntwo')
})
