import { LightsPiApi } from '../src/api.js'
import type { ModuleHost } from '../src/host.js'
import { emptyCatalog, initialState, type Catalog } from '../src/state.js'

export interface Call {
	method: string
	url: string
	headers: Record<string, string>
	body: unknown
}

/** A fetch that records each call and answers from *routes* ("METHOD /path" → [status, json]). */
export function fakeFetch(routes: Record<string, [number, unknown]> = {}) {
	const calls: Call[] = []
	const impl = (async (url: string, init: RequestInit = {}) => {
		const method = init.method ?? 'GET'
		const path = new URL(url).pathname + new URL(url).search
		calls.push({
			method,
			url: path,
			headers: (init.headers ?? {}) as Record<string, string>,
			body: init.body ? JSON.parse(String(init.body)) : undefined,
		})
		const [status, json] = routes[`${method} ${path}`] ?? [200, { success: true }]
		return new Response(JSON.stringify(json), { status, headers: { 'Content-Type': 'application/json' } })
	}) as unknown as typeof fetch
	return { calls, impl }
}

export function sampleCatalog(): Catalog {
	return {
		...emptyCatalog(),
		scenes: [
			{ id: '3', name: 'Warm wash' },
			{ id: '7', name: 'Blue $(night)' },
		],
		palettes: [{ id: 'p1', name: 'Red' }],
		effects: [{ id: 'fx1', name: 'Rainbow' }],
		stacks: [{ id: 's1', name: 'Act 1' }],
		cueLists: [{ id: 'cl1', name: 'Opener' }],
		chases: [{ id: '12', name: 'Disco' }],
		groups: ['Front', 'Back'],
	}
}

export function fakeHost(routes: Record<string, [number, unknown]> = {}) {
	const { calls, impl } = fakeFetch(routes)
	const api = new LightsPiApi('http://rig:5000', 'pw', impl)
	const logs: string[] = []
	const changed: string[][] = []
	let cueListRefreshes = 0
	const host: ModuleHost = {
		api: () => api,
		state: initialState(),
		catalog: sampleCatalog(),
		log: (_l, m) => logs.push(m),
		changed: (f) => changed.push(f),
		refreshCueLists: async () => {
			cueListRefreshes++
		},
	}
	return { host, calls, logs, changed, cueListRefreshes: () => cueListRefreshes }
}
