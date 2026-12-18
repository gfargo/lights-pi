import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { CompanionActionEvent, CompanionButtonPresetDefinition } from '@companion-module/base'
import { actionDefinitions } from '../src/actions.js'
import { catalogPart, loadCatalog } from '../src/catalog.js'
import { LightsPiApi, ApiError } from '../src/api.js'
import { feedbackDefinitions } from '../src/feedbacks.js'
import { buttonText, buildPresets } from '../src/presets.js'
import { FEEDBACK } from '../src/state.js'
import { fakeFetch, fakeHost, sampleCatalog } from './helpers.js'

function run(host: ReturnType<typeof fakeHost>['host'], id: string, options: Record<string, unknown>) {
	const def = actionDefinitions(host)[id]
	assert.ok(def, id)
	return def.callback({ options } as unknown as CompanionActionEvent, {} as any)
}

test('scene and palette actions post to their routes, by id or by name', async () => {
	const h = fakeHost()
	await run(h.host, 'scene', { scene: 'warm wash', fade: '1.5' })
	await run(h.host, 'palette', { palette: 'p1', fade: '' })
	assert.deepEqual(
		h.calls.map((c) => [c.method, c.url, c.body]),
		[
			['POST', '/api/scenes/3/activate', { fade_ms: 1500 }],
			['POST', '/api/palettes/p1/apply', {}],
		],
	)
})

test('effect toggle stops a running effect and starts a stopped one', async () => {
	const h = fakeHost()
	await run(h.host, 'effect', { effect: 'fx1', mode: 'toggle' })
	h.host.state.runningEffects.set('fx1', 'Rainbow')
	await run(h.host, 'effect', { effect: 'fx1', mode: 'toggle' })
	await run(h.host, 'effect', { effect: 'fx1', mode: 'start' })
	assert.deepEqual(
		h.calls.map((c) => c.url),
		['/api/effects/fx1/start', '/api/effects/fx1/stop', '/api/effects/fx1/start'],
	)
})

test('cue stack GO, Back and cue list toggle', async () => {
	const h = fakeHost()
	await run(h.host, 'stack_go', { stack: 's1' })
	await run(h.host, 'stack_back', { stack: 'Act 1' })
	await run(h.host, 'cue_list', { cue_list: 'cl1', mode: 'toggle' })
	h.host.state.runningCueLists.set('cl1', 'Opener')
	await run(h.host, 'cue_list', { cue_list: 'cl1', mode: 'toggle' })
	assert.deepEqual(
		h.calls.map((c) => c.url),
		['/api/cue_stacks/s1/go', '/api/cue_stacks/s1/back', '/api/cue_lists/cl1/go', '/api/cue_lists/cl1/stop'],
	)
	assert.equal(h.cueListRefreshes(), 2)
})

test('flash press and release use the same key', async () => {
	const h = fakeHost()
	const o = { target: 'group', group: 'Front', level: 100, solo: false }
	await run(h.host, 'flash_press', o)
	await run(h.host, 'flash_release', o)
	assert.deepEqual(h.calls[0].body, { key: 'companion:group:Front', group: 'Front', level: 255 })
	assert.equal(h.calls[1].url, '/api/flash/release')
	assert.deepEqual(h.calls[1].body, { key: 'companion:group:Front' })
})

test('tap, blackout and grand master', async () => {
	const h = fakeHost()
	h.host.state.activeScene = { id: '3', name: 'Warm wash' }
	h.host.state.gmPercent = 50
	await run(h.host, 'tap_tempo', {})
	await run(h.host, 'blackout', { groups: [] })
	await run(h.host, 'blackout', { groups: ['Front'] })
	await run(h.host, 'grand_master', { mode: 'up', step: 10 })
	assert.deepEqual(
		h.calls.map((c) => [c.url, c.body]),
		[
			['/api/effects/tap', {}],
			['/api/blackout', {}],
			['/api/blackout', { groups: ['Front'] }],
			['/api/grand_master', { percent: 60 }],
		],
	)
	assert.equal(h.host.state.activeScene, null)
})

test('a failed action is logged, not thrown', async () => {
	const h = fakeHost({ 'POST /api/cue_stacks/s1/go': [404, { success: false, error: 'Cue stack not found: s1' }] })
	await run(h.host, 'stack_go', { stack: 's1' })
	assert.match(h.logs[0], /GO failed: Cue stack not found/)
	await run(h.host, 'scene', { scene: '' })
	assert.match(h.logs[1], /Choose a scene/)
})

test('feedbacks read the state', () => {
	const h = fakeHost()
	const f = feedbackDefinitions(h.host)
	const check = (id: string, options: Record<string, unknown>) =>
		(f[id] as any).callback({ options, type: 'boolean' }, {} as any)
	h.host.state.connection = 'connected'
	h.host.state.activeScene = { id: '3', name: 'Warm wash' }
	h.host.state.flashKeys.add('companion:palette:p1')
	h.host.state.stack = { ...h.host.state.stack, active: true, id: 's1', name: 'Act 1' }
	h.host.state.gmPercent = 80
	assert.equal(check(FEEDBACK.connected, {}), true)
	assert.equal(check(FEEDBACK.sceneActive, { scene: 'Warm wash' }), true)
	assert.equal(check(FEEDBACK.sceneActive, { scene: '7' }), false)
	assert.equal(check(FEEDBACK.flashHeld, { target: 'palette', palette: 'p1' }), true)
	assert.equal(check(FEEDBACK.stackActive, { stack: 's1' }), true)
	assert.equal(check(FEEDBACK.gmBelow, { percent: 100 }), true)
	assert.equal(check(FEEDBACK.effectRunning, { effect: 'fx1' }), false)
})

test('presets only use actions and feedbacks the module defines', () => {
	const h = fakeHost()
	const actions = actionDefinitions(h.host)
	const feedbacks = feedbackDefinitions(h.host)
	const presets = buildPresets(sampleCatalog(), 'lights')
	const buttons = Object.values(presets) as CompanionButtonPresetDefinition[]
	assert.ok(buttons.length > 15)
	for (const b of buttons) {
		for (const step of b.steps) {
			for (const a of [...step.down, ...step.up]) assert.ok(actions[a.actionId], `${b.name}: ${a.actionId}`)
		}
		for (const fb of b.feedbacks) assert.ok(feedbacks[fb.feedbackId], `${b.name}: ${fb.feedbackId}`)
	}
	const go = presets.stack_go_s1 as CompanionButtonPresetDefinition
	assert.equal(go.style.text, 'GO\\n$(lights:cue_next)')
	const flash = presets.flash_group_Front as CompanionButtonPresetDefinition
	assert.equal(flash.steps[0].up[0].actionId, 'flash_release')
	// A name holding "$(" isn't read as a variable.
	assert.equal((presets.scene_7 as CompanionButtonPresetDefinition).style.text, buttonText('Blue $(night)'))
	assert.equal(buttonText('a $(b)'), 'a $\\(b)')
})

test('the catalog reads each list reply; a password failure stops the load', async () => {
	assert.deepEqual(catalogPart('stacks', { cue_stacks: [{ id: 's1', name: 'Act 1' }], state: {} }), {
		stacks: [{ id: 's1', name: 'Act 1' }],
	})
	assert.deepEqual(catalogPart('groups', { groups: [{ name: 'Front' }, {}] }), { groups: ['Front'] })
	const ok = fakeFetch({
		'GET /api/scenes': [200, { scenes: [{ id: '3', name: 'Warm wash' }] }],
		'GET /api/chases': [500, { error: 'boom', chases: [] }],
	})
	const c = await loadCatalog(new LightsPiApi('http://rig:5000', '', ok.impl))
	assert.deepEqual(c.scenes, [{ id: '3', name: 'Warm wash' }])
	assert.deepEqual(c.chases, [])
	const denied = fakeFetch({ 'GET /api/palettes': [401, { error: 'unauthorized' }] })
	await assert.rejects(loadCatalog(new LightsPiApi('http://rig:5000', 'bad', denied.impl)), ApiError)
})
