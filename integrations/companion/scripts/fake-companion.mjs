#!/usr/bin/env node
/**
 * Boot the built module the way Companion does (a child process over IPC)
 * and drive it against a running server, without installing Companion.
 *
 *   npm run build
 *   node scripts/fake-companion.mjs http://127.0.0.1:5000 [password]
 *
 * It initialises the module, subscribes two feedbacks, runs a few actions
 * and checks the variables, feedbacks and status the module reports back.
 * Use a mock rig (MOCK_DMX=1): it sets the grand master and presses GO.
 */
import { fork } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import EJSON from 'ejson'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.join(here, '..')
const target = new URL(process.argv[2] ?? 'http://127.0.0.1:5000')
const password = process.argv[3] ?? ''

const child = fork(path.join(root, 'dist/src/main.js'), [], {
	env: {
		...process.env,
		MODULE_MANIFEST: path.join(root, 'companion/manifest.json'),
		CONNECTION_ID: 'lights-test',
		VERIFICATION_TOKEN: 'test',
	},
	stdio: ['ignore', 'inherit', 'inherit', 'ipc'],
})

const seen = { status: [], variables: {}, feedbacks: {}, presets: null, actions: null, logs: [] }
let nextId = 1
const pending = new Map()

function call(name, payload) {
	const callbackId = nextId++
	child.send({ direction: 'call', name, payload: EJSON.stringify(payload), callbackId })
	return new Promise((resolve, reject) => pending.set(callbackId, { resolve, reject }))
}

child.on('message', (msg) => {
	if (msg.direction === 'response') {
		const p = pending.get(msg.callbackId)
		pending.delete(msg.callbackId)
		const data = msg.payload ? EJSON.parse(msg.payload) : undefined
		if (p) (msg.success ? p.resolve : p.reject)(data)
		return
	}
	const data = msg.payload ? EJSON.parse(msg.payload) : undefined
	if (process.env.DEBUG_IPC) console.log('<-', msg.name, String(msg.payload).slice(0, 160))
	switch (msg.name) {
		case 'set-status':
			seen.status.push(data.status + (data.message ? `: ${data.message}` : ''))
			break
		case 'setVariableValues':
			for (const v of data.newValues) seen.variables[v.id] = v.value
			break
		case 'updateFeedbackValues':
			for (const f of data.values) seen.feedbacks[f.id] = f.value
			break
		case 'setPresetDefinitions':
			seen.presets = data.presets
			break
		case 'setActionDefinitions':
			seen.actions = data.actions
			break
		case 'log-message':
			seen.logs.push(`${data.level}: ${data.message}`)
			break
	}
	if (msg.callbackId) {
		child.send({ direction: 'response', callbackId: msg.callbackId, success: true, payload: EJSON.stringify(null) })
	}
})

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
async function until(what, pred, ms = 8000) {
	const start = Date.now()
	while (!pred()) {
		if (Date.now() - start > ms) throw new Error(`timed out waiting for ${what}`)
		await sleep(50)
	}
}
const action = (actionId, options) =>
	call('executeAction', { action: { id: `a${nextId}`, controlId: 'bank:1', actionId, options }, surfaceId: undefined })

let failed = false
try {
	await sleep(300)
	await call('init', {
		label: 'lights',
		isFirstInit: false,
		lastUpgradeIndex: -1,
		actions: {},
		feedbacks: {},
		config: { host: target.hostname, port: Number(target.port || 80), https: target.protocol === 'https:', password, pollSeconds: 2 },
	})
	await until('status ok', () => seen.status.at(-1) === 'ok')
	console.log('status:', seen.status.join(' -> '))
	await until('presets', () => seen.presets && seen.presets.length > 0)
	console.log(`presets: ${seen.presets.length}, actions: ${seen.actions.length}`)

	await call('updateFeedbacks', {
		feedbacks: {
			gm: { id: 'gm', controlId: 'bank:1', feedbackId: 'grand_master_below', options: { percent: 100 }, isInverted: false },
			up: { id: 'up', controlId: 'bank:2', feedbackId: 'connected', options: {}, isInverted: false },
		},
	})
	await until('connected feedback', () => seen.feedbacks.up === true)

	await action('grand_master', { mode: 'set', percent: 30, step: 10 })
	await until('grand master variable', () => seen.variables.grand_master === '30')
	await until('grand master feedback', () => seen.feedbacks.gm === true)
	await action('grand_master', { mode: 'set', percent: 100, step: 10 })
	await until('grand master back to 100', () => seen.feedbacks.gm === false)
	console.log('grand master: variable and feedback follow the server')

	const go = seen.presets.find((p) => p.name?.startsWith('GO '))
	if (go) {
		const stack = go.steps[0].down[0].options.stack
		await action('stack_go', { stack })
		await until('current cue', () => seen.variables.cue_current)
		console.log(`GO: cue_current="${seen.variables.cue_current}" cue_next="${seen.variables.cue_next}"`)
		await action('stack_release', { stack })
	}
	await call('destroy', {})
} catch (e) {
	failed = true
	console.error('FAILED:', e.message)
	console.error('status:', seen.status, '\nlogs:', seen.logs.slice(-10))
}
const warnings = seen.logs.filter((l) => l.startsWith('warn') || l.startsWith('error'))
if (warnings.length) {
	failed = true
	console.error('module warnings:', warnings)
}
child.kill()
console.log(failed ? 'FAIL' : 'PASS')
process.exit(failed ? 1 : 0)
