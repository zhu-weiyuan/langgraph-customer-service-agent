/** Small, dependency-free SSE decoder used by the chat client.
 *
 * It deliberately buffers incomplete UTF-8 and incomplete event separators so
 * a token is never lost just because the browser split a network chunk in the
 * middle of a multibyte character or CRLF delimiter.
 */
export class SseDecoder {
  private buffer = ''
  private readonly decoder = new TextDecoder('utf-8')

  push(value: Uint8Array): string[] {
    this.buffer += this.decoder.decode(value, { stream: true })
    return this.drain(false)
  }

  finish(): string[] {
    this.buffer += this.decoder.decode()
    return this.drain(true)
  }

  private drain(flush: boolean): string[] {
    const frames: string[] = []
    while (true) {
      const match = this.buffer.match(/\r\n\r\n|\n\n|\r\r/)
      if (!match || match.index === undefined) break
      frames.push(this.buffer.slice(0, match.index))
      this.buffer = this.buffer.slice(match.index + match[0].length)
    }
    if (flush && this.buffer.trim()) {
      frames.push(this.buffer)
      this.buffer = ''
    }
    return frames
  }
}

/** Extract the SSE data payload; comments and non-data fields are ignored. */
export function sseData(frame: string): string | null {
  const dataLines = frame
    .split(/\r\n|\n|\r/)
    .filter((line) => line.trimStart().startsWith('data:'))
    .map((line) => line.trimStart().slice(5).replace(/^ /, ''))
  return dataLines.length ? dataLines.join('\n').trim() : null
}
