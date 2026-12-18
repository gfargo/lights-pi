/**
 * Against a running server, opt-in:
 *   LIGHTS_PI_URL=http://127.0.0.1:5000 LIGHTS_PI_PASSWORD=... npm run test:live
 * Use a mock rig (MOCK_DMX=1): it recalls scenes, flashes and sets the master.
 */
import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import type { CompanionActionEvent } from '@companion-module/base'
import { actionDefinitions } from '../src/actions.js'
import { ApiError, LightsPiApi } from '../src/api.js'
import { loadCatalog } from '../src/catalog.js'
import type { ModuleHost } from '../src/host.js'
import { openSse, type SseEvent } from '../src/sse.js'
import { applyEvent, emptyCatalog, initialState, setRunningCueLists, variableValues } from '../src/state.js'

const url = process.env.LIGHTS_PI_URL
const skip = url ? false : 'set LIGHTS_PI_URL to run against a server'
const api = new LightsPiApi(url ?? 'http://127.0.0.1:1', process.env.LIGHTS_PI_PASSWORD ?? '')
const events: SseEvent[] = []
const logs: string[] = []
const host: ModuleHost = {
	api: () => api,
	state: initialState(),
	catalog: emptyCatalog(),
	log: (_l, m) => logs.push(m),
	changed: () => {},
	refreshCueLists: async () => {
		setRunningCueLists(host.state, await api.get('/api/cue_lists/active'))
	},
}
let close = () => {}

function waitFor(type: string, pred: (d: any) => boolean = () => true, ms = 5000): Promise<any> {
	const start = Date.now()
	return new Promise((resolve, reject) => {
		const tick = () => {
			const hit = events.find((e) => e.event === type && pred(JSON.parse(e.data)))
			if (hit) return resolve(JSON.parse(hit.data))
			if (Date.now() - start > ms) return reject(new Error(`no ${type} event; got ${events.map((e) => e.event)}`))
			setTimeout(tick, 25)
		}
		tick()
	})
}

const run = (id: string, options: Record<string, unknown>) =>
	actionDefinitions(host)[id]!.callback({ options } as unknown as CompanionActionEvent, {} as any)

before(async () => {
	if (!url) return
	host.catalog = await loadCatalog(api)
	await new Promise<void>((resolve, reject) => {
		close = openSse(`${url}/api/events?filter=scenes,qlc,status,effects,flash,master,tempo,chases,cues,groups,show`, api.headers(), {
			onOpen: () => resolve(),
			onEvent: (e) => {
				events.push(e)
				applyEvent(host.state, host.catalog, e.event, JSON.parse(e.data))
			},
			onClose: (err) => reject(err),
		})
	})
})

after(() => close())

test('a wrong password is refused with 401', { skip }, async () => {
	const bad = new LightsPiApi(url!, 'definitely-wrong')
	if (!process.env.LIGHTS_PI_PASSWORD) return
	await assert.rejects(bad.get('/api/grand_master'), (e: unknown) => e instanceof ApiError && e.status === 401)
})

test('the catalog lists the rig', { skip }, () => {
	assert.ok(host.catalog.scenes.length > 0, 'scenes')
	assert.ok(host.catalog.groups.length > 0, 'groups')
})

test('grand master: the action sets it and the event comes back', { skip }, async () => {
	await run('grand_master', { mode: 'set', percent: 40 })
	await waitFor('grand_master', (d) => Math.round(d.percent) === 40)
	assert.equal(variableValues(host.state).grand_master, '40')
	await run('grand_master', { mode: 'up', step: 10 })
	await waitFor('grand_master', (d) => Math.round(d.percent) === 50)
	await run('grand_master', { mode: 'set', percent: 100 })
	await waitFor('grand_master', (d) => Math.round(d.percent) === 100)
})

test('scene recall shows as the live scene', { skip }, async () => {
	const scene = host.catalog.scenes[0]
	await run('scene', { scene: scene.name, fade: '0' })
	await waitFor('scene_activated', (d) => String(d.scene_id) === scene.id)
	assert.equal(host.state.activeScene?.id, scene.id)
})

test('a group flash is held under its key, then released', { skip }, async () => {
	const group = host.catalog.groups[0]
	const o = { target: 'group', group, level: 100, solo: false }
	await run('flash_press', o)
	await waitFor('flash_state', (d) => d.holds.some((h: any) => h.key === `companion:group:${group}`))
	assert.ok(host.state.flashKeys.has(`companion:group:${group}`))
	await run('flash_release', o)
	await waitFor('flash_state', (d) => d.holds.length === 0)
	assert.equal(host.state.flashKeys.size, 0)
})

test('tap tempo sets the BPM variable', { skip }, async () => {
	for (let i = 0; i < 4; i++) {
		await run('tap_tempo', {})
		await new Promise((r) => setTimeout(r, 500))
	}
	await waitFor('effects_tempo', (d) => d.tap_bpm > 0)
	await new Promise((r) => setTimeout(r, 300))
	// Request latency moves the taps, so check the variable follows the server.
	const last = JSON.parse(events.filter((e) => e.event === 'effects_tempo').at(-1)!.data)
	assert.equal(variableValues(host.state).bpm_tap, String(Math.round(last.tap_bpm * 10) / 10))
})

test('cue stack GO moves the cue variables', { skip }, async (t) => {
	const stack = host.catalog.stacks.find(() => true)
	if (!stack) return t.skip('no cue stack on this rig')
	await run('stack_go', { stack: stack.id })
	await waitFor('cue_stack', (d) => d.active && String(d.stack.id) === stack.id)
	assert.ok(variableValues(host.state).cue_current)
	await run('stack_release', { stack: stack.id })
})

test('blackout', { skip }, async () => {
	await run('blackout', { groups: [] })
	assert.equal(host.state.activeScene, null)
})

test('no action logged a failure', { skip }, () => {
	assert.deepEqual(logs, [])
})
