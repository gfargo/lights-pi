import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
	applyEvent,
	FEEDBACK,
	findItem,
	initialState,
	setRunningCueLists,
	toItems,
	toStack,
	variableValues,
	VARIABLES,
} from '../src/state.js'
import { sampleCatalog } from './helpers.js'

const stackEvent = {
	active: true,
	stack: { id: 's1', name: 'Act 1', cue_count: 3 },
	current: { number: 2, number_text: '2', label: 'Sunset' },
	next: { number: 2.5, number_text: '2.5', label: '' },
	fade: { elapsed_ms: 100 },
	following: false,
	blackout: false,
}

test('toItems reads id/name rows, ints as strings, and skips rows without an id', () => {
	assert.deepEqual(toItems([{ id: 3, name: 'A' }, { name: 'x' }, { id: 'b' }, null]), [
		{ id: '3', name: 'A' },
		{ id: 'b', name: 'b' },
	])
	assert.deepEqual(toItems(undefined), [])
})

test('findItem matches an id, then a name ignoring case', () => {
	const c = sampleCatalog()
	assert.equal(findItem(c.scenes, '3')?.name, 'Warm wash')
	assert.equal(findItem(c.scenes, 'warm WASH')?.id, '3')
	assert.equal(findItem(c.scenes, 'nope'), undefined)
})

test('a cue_stack event sets current and next cue and clears the last scene', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'scene_activated', { scene_id: '3', scene_name: 'Warm wash' })
	assert.equal(s.activeScene?.id, '3')
	const r = applyEvent(s, c, 'cue_stack', stackEvent)
	assert.ok(r.feedbacks.includes(FEEDBACK.stackActive))
	assert.equal(s.activeScene, null)
	const v = variableValues(s)
	assert.equal(v.cue_current, '2 Sunset')
	assert.equal(v.cue_next, '2.5')
	assert.equal(v.cue_next_number, '2.5')
	assert.equal(v.stack, 'Act 1')
	assert.ok(s.stack.fading)
})

test('an inactive stack state, and a stack blackout', () => {
	assert.deepEqual(toStack({ active: false, blackout: true }).blackout, true)
	assert.equal(toStack(null).active, false)
	const s = initialState()
	applyEvent(s, sampleCatalog(), 'scene_activated', { scene_id: '3' })
	applyEvent(s, sampleCatalog(), 'cue_stack', { ...stackEvent, blackout: true })
	assert.equal(s.activeScene, null)
	assert.equal(s.stack.blackout, true)
})

test('the same cue updating (a fade ending) keeps the scene a later recall set', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'cue_stack', stackEvent)
	applyEvent(s, c, 'scene_activated', { scene_id: '7' })
	applyEvent(s, c, 'cue_stack', { ...stackEvent, fade: null })
	assert.equal(s.activeScene?.id, '7')
})

test('effects: the event lists ids, the API lists objects', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'effects', { running: ['fx1'] })
	assert.equal(s.runningEffects.get('fx1'), 'Rainbow')
	applyEvent(s, c, 'effects', { running: [{ id: 'fx9', name: 'Strobe' }] })
	assert.deepEqual([...s.runningEffects], [['fx9', 'Strobe']])
	assert.equal(variableValues(s).effects_running, 'Strobe')
})

test('flash holds become keys and a count', () => {
	const s = initialState()
	applyEvent(s, sampleCatalog(), 'flash_state', {
		holds: [
			{ id: 1, owner: 'api', key: 'companion:group:Front' },
			{ id: 2, owner: 'sio:abc', key: null },
		],
		owners: 2,
	})
	assert.ok(s.flashKeys.has('companion:group:Front'))
	assert.equal(s.flashCount, 2)
	assert.equal(variableValues(s).flashes_held, '2')
})

test('chases start and stop by id', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'chase_started', { chase_id: 12, chase_name: 'Disco' })
	assert.ok(s.runningChases.has('12'))
	applyEvent(s, c, 'chase_stopped', { chase_id: 12 })
	assert.equal(s.runningChases.size, 0)
})

test('grand master and BPM variables', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'grand_master', { value: 191, percent: 74.9 })
	applyEvent(s, c, 'effects_tempo', { tap_bpm: 120.04, audio_bpm: null, speed_multiplier: 1 })
	let v = variableValues(s)
	assert.equal(v.grand_master, '75')
	assert.equal(v.grand_master_value, '191')
	assert.equal(v.bpm, '120')
	// A shared tempo source wins over the tap.
	applyEvent(s, c, 'tempo_source', { source: 'midi_clock', label: 'MIDI clock', bpm: 128 })
	v = variableValues(s)
	assert.equal(v.bpm, '128')
	assert.equal(v.bpm_tap, '120')
})

test('QLC+ connection from events and the heartbeat', () => {
	const s = initialState()
	const c = sampleCatalog()
	applyEvent(s, c, 'qlc_disconnect', {})
	assert.equal(s.qlcConnected, false)
	assert.deepEqual(applyEvent(s, c, 'service_status', { uptime_s: 5, qlc_connected: false }).feedbacks, [])
	assert.deepEqual(applyEvent(s, c, 'service_status', { qlc_connected: true }).feedbacks, [FEEDBACK.connected])
})

test('unknown events and junk data change nothing', () => {
	const s = initialState()
	assert.deepEqual(applyEvent(s, sampleCatalog(), 'audio_level', { level: 3 }), { feedbacks: [], variables: false })
	assert.doesNotThrow(() => applyEvent(s, sampleCatalog(), 'cue_stack', null))
})

test('running cue lists leave out paused ones and report a change once', () => {
	const s = initialState()
	const reply = { active: [{ id: 'cl1', name: 'Opener', paused: false }, { id: 'cl2', name: 'B', paused: true }] }
	assert.equal(setRunningCueLists(s, reply), true)
	assert.equal(setRunningCueLists(s, reply), false)
	assert.deepEqual([...s.runningCueLists.keys()], ['cl1'])
	assert.equal(setRunningCueLists(s, { active: [] }), true)
})

test('every variable has a value', () => {
	const v = variableValues(initialState())
	for (const d of VARIABLES) assert.ok(d.variableId in v, d.variableId)
	assert.equal(v.connection, 'connecting')
})
