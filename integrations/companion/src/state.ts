/**
 * What the module knows about the rig, and how each server event changes it.
 * Everything here is pure: no Companion, no network.
 */

export interface Item {
	id: string
	name: string
}

export interface Catalog {
	scenes: Item[]
	palettes: Item[]
	effects: Item[]
	stacks: Item[]
	cueLists: Item[]
	chases: Item[]
	groups: string[]
}

export interface CueBrief {
	number: string
	label: string
}

export interface StackState {
	active: boolean
	id: string | null
	name: string | null
	current: CueBrief | null
	next: CueBrief | null
	fading: boolean
	blackout: boolean
}

export type ConnectionState = 'connecting' | 'connected' | 'disconnected' | 'auth_failed'

export interface RigState {
	connection: ConnectionState
	qlcConnected: boolean | null
	activeScene: Item | null
	runningEffects: Map<string, string>
	runningChases: Map<string, string>
	runningCueLists: Map<string, string>
	/** Keys of the flashes held through the API (this module presses with keys). */
	flashKeys: Set<string>
	flashCount: number
	stack: StackState
	tapBpm: number | null
	audioBpm: number | null
	sharedBpm: number | null
	gmValue: number | null
	gmPercent: number | null
}

export const FEEDBACK = {
	connected: 'connected',
	sceneActive: 'scene_active',
	effectRunning: 'effect_running',
	chaseRunning: 'chase_running',
	flashHeld: 'flash_held',
	stackActive: 'stack_active',
	cueListRunning: 'cue_list_running',
	blackout: 'blackout',
	gmBelow: 'grand_master_below',
} as const

export type FeedbackId = (typeof FEEDBACK)[keyof typeof FEEDBACK]

export function emptyCatalog(): Catalog {
	return { scenes: [], palettes: [], effects: [], stacks: [], cueLists: [], chases: [], groups: [] }
}

export function emptyStack(): StackState {
	return { active: false, id: null, name: null, current: null, next: null, fading: false, blackout: false }
}

export function initialState(): RigState {
	return {
		connection: 'connecting',
		qlcConnected: null,
		activeScene: null,
		runningEffects: new Map(),
		runningChases: new Map(),
		runningCueLists: new Map(),
		flashKeys: new Set(),
		flashCount: 0,
		stack: emptyStack(),
		tapBpm: null,
		audioBpm: null,
		sharedBpm: null,
		gmValue: null,
		gmPercent: null,
	}
}

// ---------------------------------------------------------------------------
// Reading the server's JSON
// ---------------------------------------------------------------------------

type Json = any

function str(v: unknown): string | null {
	if (v === null || v === undefined || v === '') return null
	return String(v)
}

function num(v: unknown): number | null {
	if (v === null || v === undefined || v === '' || typeof v === 'boolean') return null
	const n = Number(v)
	return Number.isFinite(n) ? n : null
}

/** [{id, name}] from a list reply's array, skipping rows without an id. */
export function toItems(rows: unknown): Item[] {
	if (!Array.isArray(rows)) return []
	const out: Item[] = []
	for (const r of rows as Json[]) {
		if (!r || typeof r !== 'object') continue
		const id = str(r.id ?? r.ID)
		if (id === null) continue
		out.push({ id, name: str(r.name ?? r.Name) ?? id })
	}
	return out
}

export function toCue(raw: Json): CueBrief | null {
	if (!raw || typeof raw !== 'object') return null
	return {
		number: str(raw.number_text ?? raw.number) ?? '',
		label: str(raw.label) ?? '',
	}
}

/** The cue_stack event (and /api/cue_stacks/active) as StackState. */
export function toStack(raw: Json): StackState {
	if (!raw || typeof raw !== 'object' || !raw.active) {
		return { ...emptyStack(), blackout: Boolean(raw?.blackout) }
	}
	return {
		active: true,
		id: str(raw.stack?.id),
		name: str(raw.stack?.name),
		current: toCue(raw.current),
		next: toCue(raw.next),
		fading: Boolean(raw.fade),
		blackout: Boolean(raw.blackout),
	}
}

/** Running effects from either {"running": ["id", ...]} (the event) or
 * {"running": [{id, name}, ...]} (the API replies). */
export function toRunningEffects(running: unknown, catalog: Catalog): Map<string, string> {
	const out = new Map<string, string>()
	if (!Array.isArray(running)) return out
	for (const r of running as Json[]) {
		if (r && typeof r === 'object') {
			const id = str(r.id)
			if (id !== null) out.set(id, str(r.name) ?? nameOf(catalog.effects, id))
		} else {
			const id = str(r)
			if (id !== null) out.set(id, nameOf(catalog.effects, id))
		}
	}
	return out
}

export function flashKeysOf(holds: unknown): Set<string> {
	const out = new Set<string>()
	if (!Array.isArray(holds)) return out
	for (const h of holds as Json[]) {
		const key = str(h?.key)
		if (key !== null) out.add(key)
	}
	return out
}

function nameOf(items: Item[], id: string): string {
	return items.find((i) => i.id === id)?.name ?? id
}

/** Find an item by id, or by name ignoring case (a preset made on another rig). */
export function findItem(items: Item[], ref: string): Item | undefined {
	return items.find((i) => i.id === ref) ?? items.find((i) => i.name.toLowerCase() === ref.toLowerCase())
}

// ---------------------------------------------------------------------------
// Events
// ---------------------------------------------------------------------------

/**
 * Apply one server event to *state* in place. Returns the feedbacks that may
 * have changed and whether variables need updating.
 */
export function applyEvent(
	state: RigState,
	catalog: Catalog,
	type: string,
	data: Json,
): { feedbacks: FeedbackId[]; variables: boolean } {
	data = data && typeof data === 'object' ? data : {}
	switch (type) {
		case 'scene_activated': {
			const id = str(data.scene_id)
			state.activeScene = id === null ? null : { id, name: str(data.scene_name) ?? nameOf(catalog.scenes, id) }
			return { feedbacks: [FEEDBACK.sceneActive], variables: true }
		}
		case 'effects':
			state.runningEffects = toRunningEffects(data.running, catalog)
			return { feedbacks: [FEEDBACK.effectRunning], variables: true }
		case 'effects_tempo':
			if ('tap_bpm' in data) state.tapBpm = num(data.tap_bpm)
			if ('audio_bpm' in data) state.audioBpm = num(data.audio_bpm)
			if ('shared' in data) state.sharedBpm = num(data.shared?.bpm)
			return { feedbacks: [], variables: true }
		case 'tempo_source':
			state.sharedBpm = data.source ? num(data.bpm) : state.sharedBpm
			return { feedbacks: [], variables: true }
		case 'audio_bpm':
			state.audioBpm = num(data.bpm)
			return { feedbacks: [], variables: true }
		case 'flash_state':
			state.flashKeys = flashKeysOf(data.holds)
			state.flashCount = Array.isArray(data.holds) ? data.holds.length : 0
			return { feedbacks: [FEEDBACK.flashHeld], variables: true }
		case 'grand_master':
			state.gmValue = num(data.value)
			state.gmPercent = num(data.percent)
			return { feedbacks: [FEEDBACK.gmBelow], variables: true }
		case 'chase_started': {
			const id = str(data.chase_id)
			if (id !== null) state.runningChases.set(id, str(data.chase_name) ?? nameOf(catalog.chases, id))
			return { feedbacks: [FEEDBACK.chaseRunning], variables: false }
		}
		case 'chase_stopped': {
			const id = str(data.chase_id)
			if (id !== null) state.runningChases.delete(id)
			return { feedbacks: [FEEDBACK.chaseRunning], variables: false }
		}
		case 'cue_stack': {
			const before = state.stack
			state.stack = toStack(data)
			// A GO moves to a cue stack's look: the last scene is no longer what's up.
			if (state.stack.active && state.stack.current && before.current?.number !== state.stack.current.number) {
				state.activeScene = null
			}
			if (state.stack.blackout) state.activeScene = null
			return {
				feedbacks: [FEEDBACK.stackActive, FEEDBACK.blackout, FEEDBACK.sceneActive],
				variables: true,
			}
		}
		case 'qlc_disconnect':
			state.qlcConnected = false
			return { feedbacks: [FEEDBACK.connected], variables: true }
		case 'qlc_reconnect':
			state.qlcConnected = true
			return { feedbacks: [FEEDBACK.connected], variables: true }
		case 'service_status':
			if ('qlc_connected' in data) {
				const was = state.qlcConnected
				state.qlcConnected = Boolean(data.qlc_connected)
				if (was !== state.qlcConnected) return { feedbacks: [FEEDBACK.connected], variables: true }
			}
			return { feedbacks: [], variables: false }
		default:
			return { feedbacks: [], variables: false }
	}
}

/** Running cue lists from /api/cue_lists/active. Returns whether they changed. */
export function setRunningCueLists(state: RigState, reply: Json): boolean {
	const next = new Map<string, string>()
	for (const r of Array.isArray(reply?.active) ? reply.active : []) {
		const id = str(r?.id)
		if (id !== null && !r?.paused) next.set(id, str(r?.name) ?? id)
	}
	const same =
		next.size === state.runningCueLists.size && [...next.keys()].every((k) => state.runningCueLists.has(k))
	state.runningCueLists = next
	return !same
}

// ---------------------------------------------------------------------------
// Variables
// ---------------------------------------------------------------------------

export const VARIABLES: Array<{ variableId: string; name: string }> = [
	{ variableId: 'connection', name: 'Connection state (connected, connecting, disconnected, auth_failed)' },
	{ variableId: 'qlc_connected', name: 'QLC+ connected (true/false)' },
	{ variableId: 'scene', name: 'Last scene recalled' },
	{ variableId: 'stack', name: 'Active cue stack' },
	{ variableId: 'cue_current', name: 'Current cue (number and label)' },
	{ variableId: 'cue_current_number', name: 'Current cue number' },
	{ variableId: 'cue_current_label', name: 'Current cue label' },
	{ variableId: 'cue_next', name: 'Next cue (number and label)' },
	{ variableId: 'cue_next_number', name: 'Next cue number' },
	{ variableId: 'cue_next_label', name: 'Next cue label' },
	{ variableId: 'bpm', name: 'BPM effects follow (shared tempo, else tap, else audio)' },
	{ variableId: 'bpm_tap', name: 'Tap tempo BPM' },
	{ variableId: 'bpm_audio', name: 'BPM heard by the mic' },
	{ variableId: 'grand_master', name: 'Grand master (percent)' },
	{ variableId: 'grand_master_value', name: 'Grand master (0-255)' },
	{ variableId: 'effects_running', name: 'Running effects' },
	{ variableId: 'cue_lists_running', name: 'Running cue lists' },
	{ variableId: 'flashes_held', name: 'Number of flashes held' },
]

export function cueText(c: CueBrief | null): string {
	if (!c) return ''
	return c.label ? `${c.number} ${c.label}`.trim() : c.number
}

function bpmText(n: number | null): string {
	if (n === null) return ''
	return String(Math.round(n * 10) / 10)
}

/** The BPM effects follow: the shared tempo when one drives it, else tap, else audio. */
export function effectiveBpm(s: RigState): number | null {
	return s.sharedBpm ?? s.tapBpm ?? s.audioBpm
}

export function variableValues(s: RigState): Record<string, string> {
	return {
		connection: s.connection,
		qlc_connected: s.qlcConnected === null ? '' : String(s.qlcConnected),
		scene: s.activeScene?.name ?? '',
		stack: s.stack.name ?? '',
		cue_current: cueText(s.stack.current),
		cue_current_number: s.stack.current?.number ?? '',
		cue_current_label: s.stack.current?.label ?? '',
		cue_next: cueText(s.stack.next),
		cue_next_number: s.stack.next?.number ?? '',
		cue_next_label: s.stack.next?.label ?? '',
		bpm: bpmText(effectiveBpm(s)),
		bpm_tap: bpmText(s.tapBpm),
		bpm_audio: bpmText(s.audioBpm),
		grand_master: s.gmPercent === null ? '' : String(Math.round(s.gmPercent)),
		grand_master_value: s.gmValue === null ? '' : String(s.gmValue),
		effects_running: [...s.runningEffects.values()].join(', '),
		cue_lists_running: [...s.runningCueLists.values()].join(', '),
		flashes_held: String(s.flashCount),
	}
}
