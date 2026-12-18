import type { LightsPiApi } from './api.js'
import type { Catalog, FeedbackId, RigState } from './state.js'

/** What actions and feedbacks need from the module instance. */
export interface ModuleHost {
	api(): LightsPiApi | null
	state: RigState
	catalog: Catalog
	log(level: 'debug' | 'info' | 'warn' | 'error', message: string): void
	/** Re-check feedbacks and variables after the module changed state itself. */
	changed(feedbacks: FeedbackId[], variables?: boolean): void
	/** Re-read the running cue lists now (they have no event). */
	refreshCueLists(): Promise<void>
}
