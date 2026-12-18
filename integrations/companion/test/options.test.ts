import assert from 'node:assert/strict'
import { test } from 'node:test'
import { fadeBody, flashBody, flashKey, gmTarget } from '../src/options.js'

test('fadeBody: seconds to ms; blank or bad leaves the look its own fade', () => {
	assert.deepEqual(fadeBody('2.5'), { fade_ms: 2500 })
	assert.deepEqual(fadeBody(0), { fade_ms: 0 })
	assert.deepEqual(fadeBody(''), {})
	assert.deepEqual(fadeBody('soon'), {})
	assert.deepEqual(fadeBody(-1), {})
	assert.deepEqual(fadeBody(99999), { fade_ms: 3600000 })
})

test('a group flash: level as 0-255, solo, and a key per target', () => {
	const o = { target: 'group', group: 'Front', level: 50, solo: true }
	assert.deepEqual(flashBody(o), { key: 'companion:group:Front', group: 'Front', level: 128, solo: true })
	assert.equal(flashKey({ target: 'group', group: 'Front' }), 'companion:group:Front')
})

test('a palette flash ignores level and solo', () => {
	assert.deepEqual(flashBody({ target: 'palette', palette: 'p1', level: 10, solo: true }), {
		key: 'companion:palette:p1',
		palette: 'p1',
	})
})

test('no target, no flash', () => {
	assert.equal(flashBody({ target: 'group', group: '' }), null)
})

test('grand master targets', () => {
	assert.equal(gmTarget('set', 42, 10, 100), 42)
	assert.equal(gmTarget('up', 0, 10, 95), 100)
	assert.equal(gmTarget('down', 0, 10, 5), 0)
	assert.equal(gmTarget('toggle', 0, 0, 30), 0)
	assert.equal(gmTarget('toggle', 0, 0, 0), 100)
	assert.equal(gmTarget('down', 0, 10, null), 90)
})
