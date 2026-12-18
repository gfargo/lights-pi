import { combineRgb, type CompanionFeedbackDefinitions } from '@companion-module/base'
import { flashFields, pick } from './actions.js'
import type { ModuleHost } from './host.js'
import { flashKey } from './options.js'
import { FEEDBACK, findItem, type Item } from './state.js'

export const COLORS = {
	white: combineRgb(255, 255, 255),
	black: combineRgb(0, 0, 0),
	live: combineRgb(0, 160, 60),
	amber: combineRgb(230, 140, 20),
	red: combineRgb(200, 0, 0),
	blue: combineRgb(0, 90, 200),
	grey: combineRgb(60, 60, 60),
}

function idOf(raw: unknown, items: Item[]): string {
	const s = String(raw ?? '').trim()
	return findItem(items, s)?.id ?? s
}

export function feedbackDefinitions(host: ModuleHost): CompanionFeedbackDefinitions {
	const s = host.state
	const c = host.catalog
	return {
		[FEEDBACK.connected]: {
			type: 'boolean',
			name: 'Connected to the rig',
			description: 'On while the server answers and QLC+ is connected',
			defaultStyle: { bgcolor: COLORS.live, color: COLORS.white },
			options: [],
			callback: () => s.connection === 'connected' && s.qlcConnected !== false,
		},
		[FEEDBACK.sceneActive]: {
			type: 'boolean',
			name: 'Scene is live',
			description: 'The scene was the last one recalled (a cue stack GO or a blackout clears it)',
			defaultStyle: { bgcolor: COLORS.live, color: COLORS.white },
			options: [pick('scene', 'Scene', c.scenes)],
			callback: ({ options }) => {
				const id = idOf(options.scene, c.scenes)
				return s.activeScene !== null && (s.activeScene.id === id || s.activeScene.name === options.scene)
			},
		},
		[FEEDBACK.effectRunning]: {
			type: 'boolean',
			name: 'Effect is running',
			defaultStyle: { bgcolor: COLORS.live, color: COLORS.white },
			options: [pick('effect', 'Effect', c.effects)],
			callback: ({ options }) => s.runningEffects.has(idOf(options.effect, c.effects)),
		},
		[FEEDBACK.chaseRunning]: {
			type: 'boolean',
			name: 'Chase is running',
			defaultStyle: { bgcolor: COLORS.live, color: COLORS.white },
			options: [pick('chase', 'Chase', c.chases)],
			callback: ({ options }) => s.runningChases.has(idOf(options.chase, c.chases)),
		},
		[FEEDBACK.flashHeld]: {
			type: 'boolean',
			name: 'Flash is held',
			description: 'A flash pressed from Companion with these settings is held',
			defaultStyle: { bgcolor: COLORS.amber, color: COLORS.black },
			options: flashFields(host).filter((f) => f.id === 'target' || f.id === 'group' || f.id === 'palette'),
			callback: ({ options }) => s.flashKeys.has(flashKey(options)),
		},
		[FEEDBACK.stackActive]: {
			type: 'boolean',
			name: 'Cue stack is active',
			defaultStyle: { bgcolor: COLORS.blue, color: COLORS.white },
			options: [pick('stack', 'Cue stack', c.stacks)],
			callback: ({ options }) => {
				if (!s.stack.active) return false
				const id = idOf(options.stack, c.stacks)
				return s.stack.id === id || s.stack.name === options.stack
			},
		},
		[FEEDBACK.cueListRunning]: {
			type: 'boolean',
			name: 'Cue list is running',
			defaultStyle: { bgcolor: COLORS.live, color: COLORS.white },
			options: [pick('cue_list', 'Cue list', c.cueLists)],
			callback: ({ options }) => s.runningCueLists.has(idOf(options.cue_list, c.cueLists)),
		},
		[FEEDBACK.blackout]: {
			type: 'boolean',
			name: 'Cue stack blackout',
			description: 'The cue stack is in a blackout',
			defaultStyle: { bgcolor: COLORS.red, color: COLORS.white },
			options: [],
			callback: () => s.stack.blackout,
		},
		[FEEDBACK.gmBelow]: {
			type: 'boolean',
			name: 'Grand master below a level',
			defaultStyle: { bgcolor: COLORS.red, color: COLORS.white },
			options: [{ type: 'number', id: 'percent', label: 'Below (%)', min: 1, max: 100, default: 100 }],
			callback: ({ options }) => s.gmPercent !== null && s.gmPercent < Number(options.percent ?? 100),
		},
	}
}
