/**
 * A Server-Sent Events parser (pure) and a reconnecting client for the
 * server's /api/events stream.
 */

export interface SseEvent {
	event: string
	data: string
}

/**
 * Feed it text as it arrives; it returns the events that are complete.
 * Follows the SSE framing rules: lines end in \n, \r\n or \r; a blank line
 * ends an event; lines starting with ":" are comments; several "data:" lines
 * join with \n; an event with no "event:" field is a "message".
 */
export class SseParser {
	private buffer = ''
	private eventName = ''
	private dataLines: string[] = []
	private pendingCR = false

	feed(chunk: string): SseEvent[] {
		const out: SseEvent[] = []
		let text = chunk
		// A \r at the end of the previous chunk may be the first half of \r\n.
		if (this.pendingCR && text.startsWith('\n')) text = text.slice(1)
		this.pendingCR = false
		this.buffer += text
		for (;;) {
			const m = /\r\n|\r|\n/.exec(this.buffer)
			if (!m) break
			if (m[0] === '\r' && m.index === this.buffer.length - 1) {
				// Can't yet tell \r from \r\n: take the line, skip a following \n.
				this.pendingCR = true
			}
			const line = this.buffer.slice(0, m.index)
			this.buffer = this.buffer.slice(m.index + m[0].length)
			const ev = this.line(line)
			if (ev) out.push(ev)
		}
		return out
	}

	private line(line: string): SseEvent | null {
		if (line === '') {
			if (this.dataLines.length === 0) {
				this.eventName = ''
				return null
			}
			const ev = { event: this.eventName || 'message', data: this.dataLines.join('\n') }
			this.eventName = ''
			this.dataLines = []
			return ev
		}
		if (line.startsWith(':')) return null
		const colon = line.indexOf(':')
		const field = colon === -1 ? line : line.slice(0, colon)
		let value = colon === -1 ? '' : line.slice(colon + 1)
		if (value.startsWith(' ')) value = value.slice(1)
		if (field === 'event') this.eventName = value
		else if (field === 'data') this.dataLines.push(value)
		return null
	}
}

/** Seconds to wait before reconnect attempt *n* (0-based): 1, 2, 4, 8, then 10. Pure. */
export function backoffSeconds(attempt: number): number {
	return Math.min(10, 2 ** Math.max(0, attempt))
}

export interface SseHandlers {
	onOpen(): void
	onEvent(ev: SseEvent): void
	/** The stream ended or failed; *status* is the HTTP status when there was one. */
	onClose(err: Error | null, status?: number): void
}

/**
 * Open one SSE stream with fetch. Returns a function that closes it.
 * Never reconnects by itself: the caller decides (a 401 must not retry, as
 * wrong passwords count toward the server's lockout).
 */
export function openSse(
	url: string,
	headers: Record<string, string>,
	handlers: SseHandlers,
	fetchImpl: typeof fetch = fetch,
	idleMs = 40_000,
): () => void {
	const ctrl = new AbortController()
	let closed = false
	let idle: NodeJS.Timeout | null = null
	const finish = (err: Error | null, status?: number) => {
		if (idle) clearTimeout(idle)
		if (closed) return
		closed = true
		ctrl.abort()
		handlers.onClose(err, status)
	}
	// The server sends a heartbeat at least every 15 s. Silence for longer
	// means the network went away without closing the connection.
	const alive = () => {
		if (idle) clearTimeout(idle)
		idle = setTimeout(() => finish(new Error(`no data for ${Math.round(idleMs / 1000)} s`)), idleMs)
	}
	;(async () => {
		let res: Response
		alive()
		try {
			res = await fetchImpl(url, { headers: { Accept: 'text/event-stream', ...headers }, signal: ctrl.signal })
		} catch (e) {
			finish(e instanceof Error ? e : new Error(String(e)))
			return
		}
		if (!res.ok || !res.body) {
			finish(new Error(`HTTP ${res.status}`), res.status)
			return
		}
		handlers.onOpen()
		const parser = new SseParser()
		const decoder = new TextDecoder()
		const reader = res.body.getReader()
		try {
			for (;;) {
				const { done, value } = await reader.read()
				if (done) break
				alive()
				for (const ev of parser.feed(decoder.decode(value, { stream: true }))) {
					if (closed) return
					handlers.onEvent(ev)
				}
			}
			finish(new Error('stream ended'))
		} catch (e) {
			finish(e instanceof Error ? e : new Error(String(e)))
		}
	})()
	return () => {
		if (idle) clearTimeout(idle)
		closed = true
		ctrl.abort()
	}
}
