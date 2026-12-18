import assert from 'node:assert/strict'
import { test } from 'node:test'
import { apiPath, ApiError, authHeaders, errorMessage, LightsPiApi } from '../src/api.js'
import { baseUrl, normalizeConfig } from '../src/config.js'
import { fakeFetch } from './helpers.js'

test('apiPath encodes each reference', () => {
	assert.equal(apiPath`/api/scenes/${'Warm / wash?'}/activate`, '/api/scenes/Warm%20%2F%20wash%3F/activate')
	assert.equal(apiPath`/api/cue_stacks/${7}/go`, '/api/cue_stacks/7/go')
})

test('auth headers carry the password as a Bearer token, none in open mode', () => {
	assert.equal(authHeaders('s3cret').Authorization, 'Bearer s3cret')
	assert.equal(authHeaders('').Authorization, undefined)
})

test('errorMessage prefers the server error', () => {
	assert.equal(errorMessage(404, { error: 'Cue stack not found: x' }), 'Cue stack not found: x')
	assert.equal(errorMessage(401, null), 'Wrong or missing password')
	assert.equal(errorMessage(500, 'nope'), 'HTTP 500')
})

test('posts JSON with the token and returns the reply', async () => {
	const { calls, impl } = fakeFetch({ 'POST /api/grand_master': [200, { success: true, percent: 50 }] })
	const api = new LightsPiApi('http://rig:5000', 'pw', impl)
	const r = await api.post('/api/grand_master', { percent: 50 })
	assert.equal(r.percent, 50)
	assert.equal(calls[0].headers.Authorization, 'Bearer pw')
	assert.equal(calls[0].headers['Content-Type'], 'application/json')
	assert.deepEqual(calls[0].body, { percent: 50 })
})

test('a refused or unsuccessful reply throws ApiError with the status', async () => {
	const { impl } = fakeFetch({
		'GET /api/scenes': [401, { error: 'unauthorized' }],
		'POST /api/effects/x/start': [200, { success: false, error: 'No effect x' }],
	})
	const api = new LightsPiApi('http://rig:5000', '', impl)
	await assert.rejects(api.get('/api/scenes'), (e: unknown) => e instanceof ApiError && e.status === 401)
	await assert.rejects(api.post('/api/effects/x/start'), /No effect x/)
})

test('config is normalised and the URL built', () => {
	const c = normalizeConfig({ host: ' 10.0.0.5 ', port: 0 as any, pollSeconds: 1 })
	assert.deepEqual([c.host, c.port, c.pollSeconds], ['10.0.0.5', 5000, 10])
	assert.equal(baseUrl(c), 'http://10.0.0.5:5000')
	assert.equal(baseUrl({ ...c, host: 'fe80::1', https: true, port: 5443 }), 'https://[fe80::1]:5443')
})
