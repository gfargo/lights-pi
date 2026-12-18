import { ApiError, type LightsPiApi } from './api.js'
import { emptyCatalog, toItems, type Catalog } from './state.js'

/** Fetch every list the actions and presets offer. A password failure
 * throws; any other failed list is left empty (an older server may lack it). */
export async function loadCatalog(api: LightsPiApi, debug: (m: string) => void = () => {}): Promise<Catalog> {
	const paths = {
		scenes: '/api/scenes',
		palettes: '/api/palettes',
		effects: '/api/effects',
		stacks: '/api/cue_stacks',
		cueLists: '/api/cue_lists?summary=1',
		chases: '/api/chases',
		groups: '/api/groups',
	} as const
	const keys = Object.keys(paths) as Array<keyof typeof paths>
	const replies = await Promise.allSettled(keys.map((k) => api.get(paths[k])))
	const out = emptyCatalog()
	replies.forEach((r, i) => {
		const key = keys[i]
		if (r.status === 'rejected') {
			const err = r.reason
			if (err instanceof ApiError && (err.status === 401 || err.status === 429)) throw err
			debug(`${paths[key]}: ${err instanceof Error ? err.message : String(err)}`)
			return
		}
		Object.assign(out, catalogPart(key, r.value))
	})
	return out
}

/** One list reply as its part of the catalog. Pure. */
export function catalogPart(key: keyof Catalog, reply: any): Partial<Catalog> {
	switch (key) {
		case 'scenes':
			return { scenes: toItems(reply?.scenes) }
		case 'palettes':
			return { palettes: toItems(reply?.palettes) }
		case 'effects':
			return { effects: toItems(reply?.effects) }
		case 'stacks':
			return { stacks: toItems(reply?.cue_stacks) }
		case 'cueLists':
			return { cueLists: toItems(reply?.cue_lists) }
		case 'chases':
			return { chases: toItems(reply?.chases) }
		case 'groups':
			return {
				groups: Array.isArray(reply?.groups)
					? reply.groups.map((g: any) => String(g?.name ?? '')).filter((g: string) => g)
					: [],
			}
	}
}

/** A string that changes when anything the definitions show changes. Pure. */
export function catalogKey(c: Catalog): string {
	return JSON.stringify(c)
}
