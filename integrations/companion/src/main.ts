import { InstanceBase, InstanceStatus, runEntrypoint, type SomeCompanionConfigField } from '@companion-module/base'
import { actionDefinitions } from './actions.js'
import { ApiError, LightsPiApi } from './api.js'
import { baseUrl, configFields, normalizeConfig, type ModuleConfig } from './config.js'
import { feedbackDefinitions } from './feedbacks.js'
import type { ModuleHost } from './host.js'
import { buildPresets } from './presets.js'
import { backoffSeconds, openSse, type SseEvent } from './sse.js'
import { loadCatalog, catalogKey } from './catalog.js'
import {
	applyEvent,
	emptyCatalog,
	FEEDBACK,
	flashKeysOf,
	initialState,
	setRunningCueLists,
	toRunningEffects,
	toStack,
	variableValues,
	VARIABLES,
	type Catalog,
	type FeedbackId,
	type RigState,
} from './state.js'

/** Events after which the lists (scenes, stacks, groups...) may have changed. */
const CATALOG_EVENTS = new Set(['cue_stack_modified', 'group_modified', 'show_changed', 'qlc_reconnect'])

/** The catalog is re-read this many cue-list polls apart even without an event. */
const CATALOG_EVERY_POLLS = 10

export class LightsPiInstance extends InstanceBase<ModuleConfig> implements ModuleHost {
	config: ModuleConfig = normalizeConfig(undefined)
	state: RigState = initialState()
	catalog: Catalog = emptyCatalog()

	private client: LightsPiApi | null = null
	private closeSse: (() => void) | null = null
	private reconnectTimer: NodeJS.Timeout | null = null
	private pollTimer: NodeJS.Timeout | null = null
	private catalogTimer: NodeJS.Timeout | null = null
	private attempt = 0
	private polls = 0
	private generation = 0
	private lastCatalogKey = ''

	async init(config: ModuleConfig): Promise<void> {
		this.config = normalizeConfig(config)
		this.setVariableDefinitions(VARIABLES)
		this.publishDefinitions()
		this.start()
	}

	async configUpdated(config: ModuleConfig): Promise<void> {
		this.config = normalizeConfig(config)
		this.stop()
		this.state = initialState()
		this.start()
	}

	async destroy(): Promise<void> {
		await this.releaseOwnFlashes()
		this.stop()
	}

	getConfigFields(): SomeCompanionConfigField[] {
		return configFields()
	}

	// -- ModuleHost ------------------------------------------------------------

	api(): LightsPiApi | null {
		return this.client
	}

	changed(feedbacks: FeedbackId[], variables = false): void {
		if (feedbacks.length) this.checkFeedbacks(...new Set(feedbacks))
		if (variables) this.setVariableValues(variableValues(this.state))
	}

	async refreshCueLists(): Promise<void> {
		const api = this.client
		if (!api) return
		try {
			const reply = await api.get('/api/cue_lists/active')
			if (setRunningCueLists(this.state, reply)) this.changed([FEEDBACK.cueListRunning], true)
		} catch (e) {
			this.log('debug', `cue lists: ${msg(e)}`)
		}
	}

	/** The mic's BPM only streams with the audio levels, so it's polled instead. */
	private async refreshTempo(): Promise<void> {
		const api = this.client
		if (!api) return
		try {
			const t = await api.get('/api/effects/tempo')
			const audio = typeof t?.audio_bpm === 'number' ? t.audio_bpm : null
			const tap = typeof t?.bpm === 'number' ? t.bpm : null
			if (audio !== this.state.audioBpm || tap !== this.state.tapBpm) {
				this.state.audioBpm = audio
				this.state.tapBpm = tap
				this.changed([], true)
			}
		} catch (e) {
			this.log('debug', `tempo: ${msg(e)}`)
		}
	}

	// -- Connection ------------------------------------------------------------

	private start(): void {
		const gen = ++this.generation
		if (!this.config.host) {
			this.setConnection('disconnected', InstanceStatus.BadConfig, 'Set the host')
			return
		}
		this.client = new LightsPiApi(baseUrl(this.config), this.config.password)
		this.setConnection('connecting', InstanceStatus.Connecting)
		void this.connect(gen)
	}

	private stop(): void {
		this.generation++
		this.closeSse?.()
		this.closeSse = null
		for (const t of [this.reconnectTimer, this.pollTimer, this.catalogTimer]) if (t) clearTimeout(t)
		this.reconnectTimer = this.pollTimer = this.catalogTimer = null
		this.client = null
	}

	private async connect(gen: number): Promise<void> {
		const api = this.client
		if (!api) return
		try {
			// One request first: with a wrong password, only it counts toward
			// the server's sign-in lockout, not one per list.
			const gm = await api.get('/api/grand_master')
			this.state.gmValue = gm?.value ?? null
			this.state.gmPercent = gm?.percent ?? null
			await this.refreshCatalog()
			await this.loadLiveState(api)
		} catch (e) {
			if (gen !== this.generation) return
			this.failed(e instanceof ApiError ? e.status : undefined, e)
			return
		}
		if (gen !== this.generation) return
		this.closeSse = openSse(
			`${api.base}/api/events?filter=scenes,qlc,status,effects,flash,master,tempo,chases,cues,groups,show`,
			api.headers(),
			{
				onOpen: () => {
					if (gen !== this.generation) return
					this.attempt = 0
					this.setConnection('connected', InstanceStatus.Ok)
				},
				onEvent: (ev) => {
					if (gen === this.generation) this.onEvent(ev)
				},
				onClose: (err, status) => {
					if (gen === this.generation) this.failed(status, err)
				},
			},
		)
		this.schedulePoll(gen)
	}

	/** The connection failed: stop on a password problem, else retry with backoff. */
	private failed(status: number | undefined, err: unknown): void {
		this.closeSse?.()
		this.closeSse = null
		if (status === 401 || status === 429) {
			// Wrong passwords count toward the server's sign-in lockout: never retry them.
			this.setConnection('auth_failed', InstanceStatus.BadConfig, 'Wrong or missing password')
			return
		}
		const wait = backoffSeconds(this.attempt++)
		this.setConnection('disconnected', InstanceStatus.ConnectionFailure, `${msg(err)}; retrying in ${wait} s`)
		const gen = this.generation
		if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
		this.reconnectTimer = setTimeout(() => {
			if (gen === this.generation) void this.connect(gen)
		}, wait * 1000)
	}

	private setConnection(state: RigState['connection'], status: InstanceStatus, message?: string): void {
		this.state.connection = state
		this.updateStatus(status, message ?? null)
		this.changed([FEEDBACK.connected], true)
	}

	private schedulePoll(gen: number): void {
		if (this.pollTimer) clearTimeout(this.pollTimer)
		this.pollTimer = setTimeout(async () => {
			if (gen !== this.generation) return
			await this.refreshCueLists()
			await this.refreshTempo()
			if (++this.polls % CATALOG_EVERY_POLLS === 0) await this.refreshCatalog().catch(() => undefined)
			if (gen === this.generation) this.schedulePoll(gen)
		}, this.config.pollSeconds * 1000)
	}

	// -- State -----------------------------------------------------------------

	private async refreshCatalog(): Promise<void> {
		const api = this.client
		if (!api) return
		const next = await loadCatalog(api, (m) => this.log('debug', m))
		const key = catalogKey(next)
		this.catalog = next
		// The definitions close over the catalog: rebuild them when it changes.
		if (key !== this.lastCatalogKey) {
			this.lastCatalogKey = key
			this.publishDefinitions()
		}
	}

	private scheduleCatalogRefresh(): void {
		if (this.catalogTimer) return
		this.catalogTimer = setTimeout(() => {
			this.catalogTimer = null
			this.refreshCatalog().catch((e) => this.log('debug', `catalog: ${msg(e)}`))
		}, 1000)
	}

	private async loadLiveState(api: LightsPiApi): Promise<void> {
		const s = this.state
		const [fx, stack, flash, lists] = await Promise.allSettled([
			api.get('/api/effects/tempo').then(async (tempo) => ({ tempo, fx: await api.get('/api/effects') })),
			api.get('/api/cue_stacks/active'),
			api.get('/api/flash'),
			api.get('/api/cue_lists/active'),
		])
		if (fx.status === 'fulfilled') {
			const running = (fx.value.fx?.effects ?? []).filter((e: any) => e?.running)
			s.runningEffects = toRunningEffects(running, this.catalog)
			s.tapBpm = fx.value.tempo?.bpm ?? null
			s.audioBpm = fx.value.tempo?.audio_bpm ?? null
		}
		if (stack.status === 'fulfilled') s.stack = toStack(stack.value)
		if (flash.status === 'fulfilled') {
			s.flashKeys = flashKeysOf(flash.value?.holds)
			s.flashCount = Array.isArray(flash.value?.holds) ? flash.value.holds.length : 0
		}
		if (lists.status === 'fulfilled') setRunningCueLists(s, lists.value)
		this.checkFeedbacks()
		this.setVariableValues(variableValues(s))
	}

	private onEvent(ev: SseEvent): void {
		let data: unknown = {}
		try {
			data = ev.data ? JSON.parse(ev.data) : {}
		} catch {
			return
		}
		if (CATALOG_EVENTS.has(ev.event)) this.scheduleCatalogRefresh()
		const { feedbacks, variables } = applyEvent(this.state, this.catalog, ev.event, data)
		this.changed(feedbacks, variables)
	}

	private publishDefinitions(): void {
		this.setActionDefinitions(actionDefinitions(this))
		this.setFeedbackDefinitions(feedbackDefinitions(this))
		this.setPresetDefinitions(buildPresets(this.catalog, this.label))
		this.checkFeedbacks()
	}

	/** Let go of the flashes this module holds, so a closed Companion can't leave one on. */
	private async releaseOwnFlashes(): Promise<void> {
		const api = this.client
		if (!api) return
		const keys = [...this.state.flashKeys].filter((k) => k.startsWith('companion:'))
		await Promise.allSettled(keys.map((key) => api.post('/api/flash/release', { key })))
	}
}

function msg(e: unknown): string {
	return e instanceof Error ? e.message : String(e)
}

runEntrypoint(LightsPiInstance, [])
