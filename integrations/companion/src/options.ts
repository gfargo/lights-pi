/** Turning button options into request bodies. Pure. */

import type { CompanionOptionValues } from '@companion-module/base'

export type FlashTarget = 'group' | 'palette'

/** {"fade_ms": n} from a seconds option; {} when it's blank (the look's own fade). */
export function fadeBody(seconds: unknown): Record<string, number> {
	if (seconds === undefined || seconds === null || String(seconds).trim() === '') return {}
	const n = Number(String(seconds).trim())
	if (!Number.isFinite(n) || n < 0) return {}
	return { fade_ms: Math.round(Math.min(n, 3600) * 1000) }
}

function target(o: CompanionOptionValues): { kind: FlashTarget; ref: string } {
	const kind: FlashTarget = o.target === 'palette' ? 'palette' : 'group'
	const ref = String((kind === 'palette' ? o.palette : o.group) ?? '').trim()
	return { kind, ref }
}

/** The key this module presses a flash under, so the release (and the
 * feedback) find the same hold: one per target. */
export function flashKey(o: CompanionOptionValues): string {
	const t = target(o)
	return `companion:${t.kind}:${t.ref}`
}

/** The POST /api/flash body for a press, or null when no target is chosen. */
export function flashBody(o: CompanionOptionValues): Record<string, unknown> | null {
	const t = target(o)
	if (!t.ref) return null
	const body: Record<string, unknown> = { key: flashKey(o) }
	if (t.kind === 'palette') {
		body.palette = t.ref
	} else {
		body.group = t.ref
		const pct = Number(o.level)
		if (Number.isFinite(pct)) body.level = Math.round((Math.max(0, Math.min(100, pct)) / 100) * 255)
		if (o.solo) body.solo = true
	}
	return body
}

export type GmMode = 'set' | 'up' | 'down' | 'toggle'

/** The grand master percent to set, from the action's mode and the level now.
 * "toggle" goes to 0 from anything above it, and back to 100 from 0. */
export function gmTarget(mode: GmMode, percent: number, step: number, current: number | null): number {
	const now = current ?? 100
	let out: number
	switch (mode) {
		case 'up':
			out = now + step
			break
		case 'down':
			out = now - step
			break
		case 'toggle':
			out = now > 0 ? 0 : 100
			break
		default:
			out = percent
	}
	return Math.max(0, Math.min(100, Math.round(out)))
}
