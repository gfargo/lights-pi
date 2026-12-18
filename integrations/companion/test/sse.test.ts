import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { test } from 'node:test'
import { backoffSeconds, openSse, SseParser, type SseEvent } from '../src/sse.js'

test('parses events the way the server frames them', () => {
	const p = new SseParser()
	const out = p.feed(': connected\n\nevent: grand_master\ndata: {"value":128}\n\n')
	assert.deepEqual(out, [{ event: 'grand_master', data: '{"value":128}' }])
})

test('joins events split across chunks, anywhere', () => {
	const text = 'event: effects\ndata: {"running":["a"]}\n\nevent: flash_state\ndata: {"holds":[]}\n\n'
	for (let cut = 1; cut < text.length; cut++) {
		const p = new SseParser()
		const out = [...p.feed(text.slice(0, cut)), ...p.feed(text.slice(cut))]
		assert.equal(out.length, 2, `cut at ${cut}`)
		assert.equal(out[1].event, 'flash_state')
	}
})

test('handles CRLF and CR line ends, including a CR at a chunk end', () => {
	const p = new SseParser()
	const out = [...p.feed('event: a\r\ndata: 1\r'), ...p.feed('\n\r\n'), ...p.feed('event: b\rdata: 2\r\r')]
	assert.deepEqual(out, [
		{ event: 'a', data: '1' },
		{ event: 'b', data: '2' },
	])
})

test('joins data lines, defaults the name, skips empty events', () => {
	const p = new SseParser()
	assert.deepEqual(p.feed('data: x\ndata: y\n\nevent: lonely\n\n'), [{ event: 'message', data: 'x\ny' }])
	assert.deepEqual(p.feed('data:z\n\n'), [{ event: 'message', data: 'z' }])
})

test('backs off 1, 2, 4, 8, then 10 seconds', () => {
	assert.deepEqual([0, 1, 2, 3, 4, 9].map(backoffSeconds), [1, 2, 4, 8, 10, 10])
})

async function server(handler: Parameters<typeof createServer>[1]) {
	const srv = createServer(handler)
	await new Promise<void>((r) => srv.listen(0, '127.0.0.1', r))
	return { srv, url: `http://127.0.0.1:${(srv.address() as AddressInfo).port}` }
}

test('openSse streams events from a real HTTP server and sends the token', async () => {
	let auth: string | undefined
	const { srv, url } = await server((req, res) => {
		auth = req.headers.authorization
		res.writeHead(200, { 'Content-Type': 'text/event-stream' })
		res.write(': connected\n\n')
		res.write('event: scene_activated\ndata: {"scene_id":"3"}\n\n')
		setTimeout(() => res.end(), 20)
	})
	const events: SseEvent[] = []
	let opened = false
	const closed = await new Promise<Error | null>((resolve) => {
		openSse(`${url}/api/events`, { Authorization: 'Bearer pw' }, {
			onOpen: () => (opened = true),
			onEvent: (e) => events.push(e),
			onClose: (err) => resolve(err),
		})
	})
	srv.close()
	assert.equal(auth, 'Bearer pw')
	assert.ok(opened)
	assert.deepEqual(events, [{ event: 'scene_activated', data: '{"scene_id":"3"}' }])
	assert.match(String(closed?.message), /ended/)
})

test('openSse reports the status of a refused stream', async () => {
	const { srv, url } = await server((_req, res) => {
		res.writeHead(401, { 'Content-Type': 'application/json' })
		res.end('{"error":"unauthorized"}')
	})
	const status = await new Promise<number | undefined>((resolve) => {
		openSse(`${url}/api/events`, {}, { onOpen: () => {}, onEvent: () => {}, onClose: (_e, s) => resolve(s) })
	})
	srv.close()
	assert.equal(status, 401)
})

test('closing the stream calls nothing further', async () => {
	const { srv, url } = await server((_req, res) => {
		res.writeHead(200, { 'Content-Type': 'text/event-stream' })
		res.write(': connected\n\n')
	})
	let closes = 0
	await new Promise<void>((resolve) => {
		const close = openSse(`${url}/api/events`, {}, {
			onOpen: () => {
				close()
				setTimeout(resolve, 50)
			},
			onEvent: () => {},
			onClose: () => closes++,
		})
	})
	srv.closeAllConnections()
	srv.close()
	assert.equal(closes, 0)
})

test('a silent stream is closed after the idle time', async () => {
	const { srv, url } = await server((_req, res) => {
		res.writeHead(200, { 'Content-Type': 'text/event-stream' })
		res.write(': connected\n\n')
	})
	const err = await new Promise<Error | null>((resolve) => {
		openSse(`${url}/api/events`, {}, { onOpen: () => {}, onEvent: () => {}, onClose: (e) => resolve(e) }, fetch, 150)
	})
	srv.closeAllConnections()
	srv.close()
	assert.match(String(err?.message), /no data/)
})
