import type {
	CompanionActionDefinitions,
	CompanionInputFieldCheckbox,
	CompanionInputFieldDropdown,
	CompanionInputFieldNumber,
	CompanionOptionValues,
	SomeCompanionActionInputField,
} from '@companion-module/base'
import { apiPath } from './api.js'
import type { ModuleHost } from './host.js'
import { fadeBody, flashBody, flashKey, gmTarget, type GmMode } from './options.js'
import { FEEDBACK, findItem, type Item } from './state.js'

export function pick(id: string, label: string, items: Item[]): CompanionInputFieldDropdown {
	return {
		type: 'dropdown',
		id,
		label,
		choices: items.map((i) => ({ id: i.id, label: i.name })),
		default: items[0]?.id ?? '',
		allowCustom: true,
		tooltip: 'Pick one, or type its name or id',
	}
}

const fadeField: SomeCompanionActionInputField = {
	type: 'textinput',
	id: 'fade',
	label: 'Fade (seconds; empty for its own fade)',
	default: '',
}

export function flashFields(
	host: ModuleHost,
): Array<CompanionInputFieldDropdown | CompanionInputFieldNumber | CompanionInputFieldCheckbox> {
	return [
		{
			type: 'dropdown',
			id: 'target',
			label: 'Flash',
			choices: [
				{ id: 'group', label: 'A group at a level' },
				{ id: 'palette', label: 'A palette' },
			],
			default: 'group',
		},
		{
			...pick(
				'group',
				'Group',
				host.catalog.groups.map((g) => ({ id: g, name: g })),
			),
			isVisible: (o) => o.target !== 'palette',
		},
		{
			...pick('palette', 'Palette', host.catalog.palettes),
			isVisible: (o) => o.target === 'palette',
		},
		{
			type: 'number',
			id: 'level',
			label: 'Level (%)',
			min: 0,
			max: 100,
			default: 100,
			isVisible: (o) => o.target !== 'palette',
		},
		{
			type: 'checkbox',
			id: 'solo',
			label: 'Solo (hold every other fixture at 0)',
			default: false,
			isVisible: (o) => o.target !== 'palette',
		},
	]
}

const toggleMode: CompanionInputFieldDropdown = {
	type: 'dropdown',
	id: 'mode',
	label: 'Do',
	choices: [
		{ id: 'toggle', label: 'Toggle' },
		{ id: 'start', label: 'Start' },
		{ id: 'stop', label: 'Stop' },
	],
	default: 'toggle',
}

function ref(o: CompanionOptionValues, key: string, items: Item[]): string {
	const raw = String(o[key] ?? '').trim()
	if (!raw) throw new Error(`Choose a ${key.replace('_', ' ')}`)
	// A name typed in (or a preset from another rig) resolves to the id here.
	return findItem(items, raw)?.id ?? raw
}

export function actionDefinitions(host: ModuleHost): CompanionActionDefinitions {
	const run = async (what: string, fn: (api: NonNullable<ReturnType<ModuleHost['api']>>) => Promise<unknown>) => {
		const api = host.api()
		if (!api) {
			host.log('warn', `${what}: not connected`)
			return
		}
		try {
			await fn(api)
		} catch (e) {
			host.log('warn', `${what} failed: ${e instanceof Error ? e.message : String(e)}`)
		}
	}
	const c = host.catalog

	return {
		scene: {
			name: 'Scene: recall',
			options: [pick('scene', 'Scene', c.scenes), fadeField],
			callback: async ({ options }) =>
				run('Scene', (api) =>
					api.post(apiPath`/api/scenes/${ref(options, 'scene', c.scenes)}/activate`, fadeBody(options.fade)),
				),
		},
		palette: {
			name: 'Palette: apply',
			options: [pick('palette', 'Palette', c.palettes), { ...fadeField, label: 'Fade (seconds; empty snaps)' }],
			callback: async ({ options }) =>
				run('Palette', (api) =>
					api.post(apiPath`/api/palettes/${ref(options, 'palette', c.palettes)}/apply`, fadeBody(options.fade)),
				),
		},
		effect: {
			name: 'Effect: start / stop / toggle',
			options: [pick('effect', 'Effect', c.effects), toggleMode, fadeField],
			callback: async ({ options }) =>
				run('Effect', async (api) => {
					const id = ref(options, 'effect', c.effects)
					const stop = options.mode === 'stop' || (options.mode === 'toggle' && host.state.runningEffects.has(id))
					await api.post(apiPath`/api/effects/${id}/${stop ? 'stop' : 'start'}`, fadeBody(options.fade))
				}),
		},
		effects_stop_all: {
			name: 'Effect: stop all',
			options: [fadeField],
			callback: async ({ options }) => run('Stop effects', (api) => api.post('/api/effects/stop', fadeBody(options.fade))),
		},
		stack_go: {
			name: 'Cue stack: GO',
			options: [pick('stack', 'Cue stack', c.stacks)],
			callback: async ({ options }) =>
				run('GO', (api) => api.post(apiPath`/api/cue_stacks/${ref(options, 'stack', c.stacks)}/go`)),
		},
		stack_back: {
			name: 'Cue stack: Back',
			options: [pick('stack', 'Cue stack', c.stacks)],
			callback: async ({ options }) =>
				run('Back', (api) => api.post(apiPath`/api/cue_stacks/${ref(options, 'stack', c.stacks)}/back`)),
		},
		stack_release: {
			name: 'Cue stack: release',
			options: [pick('stack', 'Cue stack', c.stacks)],
			callback: async ({ options }) =>
				run('Release', (api) => api.post(apiPath`/api/cue_stacks/${ref(options, 'stack', c.stacks)}/release`)),
		},
		cue_list: {
			name: 'Cue list: go / stop / toggle',
			options: [pick('cue_list', 'Cue list', c.cueLists), { ...toggleMode, choices: [
				{ id: 'toggle', label: 'Toggle' },
				{ id: 'start', label: 'Go' },
				{ id: 'stop', label: 'Stop' },
			] }],
			callback: async ({ options }) =>
				run('Cue list', async (api) => {
					const id = ref(options, 'cue_list', c.cueLists)
					const stop = options.mode === 'stop' || (options.mode === 'toggle' && host.state.runningCueLists.has(id))
					await api.post(apiPath`/api/cue_lists/${id}/${stop ? 'stop' : 'go'}`)
					await host.refreshCueLists()
				}),
		},
		chase: {
			name: 'Chase: start / stop / toggle',
			options: [pick('chase', 'Chase', c.chases), toggleMode],
			callback: async ({ options }) =>
				run('Chase', async (api) => {
					const id = ref(options, 'chase', c.chases)
					const stop = options.mode === 'stop' || (options.mode === 'toggle' && host.state.runningChases.has(id))
					await api.post(apiPath`/api/chases/${id}/${stop ? 'stop' : 'start'}`)
				}),
		},
		flash_press: {
			name: 'Flash: press (hold until released)',
			description: 'Put this on the key-down and "Flash: release" with the same settings on the key-up.',
			options: flashFields(host),
			callback: async ({ options }) =>
				run('Flash', async (api) => {
					const body = flashBody(options)
					if (!body) throw new Error('Choose a group or palette')
					await api.post('/api/flash', body)
				}),
		},
		flash_release: {
			name: 'Flash: release',
			options: flashFields(host).filter((f) => f.id === 'target' || f.id === 'group' || f.id === 'palette'),
			callback: async ({ options }) =>
				run('Flash release', (api) => api.post('/api/flash/release', { key: flashKey(options) })),
		},
		flash_release_all: {
			name: 'Flash: release all',
			options: [],
			callback: async () => run('Flash release', (api) => api.post('/api/flash/release')),
		},
		tap_tempo: {
			name: 'Tap tempo',
			options: [],
			callback: async () => run('Tap', (api) => api.post('/api/effects/tap')),
		},
		blackout: {
			name: 'Blackout',
			options: [
				{
					type: 'multidropdown',
					id: 'groups',
					label: 'Groups (none for the whole rig)',
					choices: c.groups.map((g) => ({ id: g, label: g })),
					default: [],
				},
			],
			callback: async ({ options }) =>
				run('Blackout', async (api) => {
					const groups = Array.isArray(options.groups) ? options.groups.map(String) : []
					await api.post('/api/blackout', groups.length ? { groups } : {})
					if (!groups.length) {
						host.state.activeScene = null
						host.changed([FEEDBACK.sceneActive], true)
					}
				}),
		},
		grand_master: {
			name: 'Grand master',
			options: [
				{
					type: 'dropdown',
					id: 'mode',
					label: 'Do',
					choices: [
						{ id: 'set', label: 'Set to' },
						{ id: 'up', label: 'Raise by' },
						{ id: 'down', label: 'Lower by' },
						{ id: 'toggle', label: 'Toggle 0 / 100%' },
					],
					default: 'set',
				},
				{
					type: 'number',
					id: 'percent',
					label: 'Percent',
					min: 0,
					max: 100,
					default: 100,
					isVisible: (o) => o.mode === 'set',
				},
				{
					type: 'number',
					id: 'step',
					label: 'Step (%)',
					min: 1,
					max: 100,
					default: 10,
					isVisible: (o) => o.mode === 'up' || o.mode === 'down',
				},
			],
			callback: async ({ options }) =>
				run('Grand master', async (api) => {
					const percent = gmTarget(
						(options.mode as GmMode) ?? 'set',
						Number(options.percent ?? 100),
						Number(options.step ?? 10),
						host.state.gmPercent,
					)
					await api.post('/api/grand_master', { percent })
				}),
		},
	}
}
