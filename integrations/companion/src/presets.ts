import type {
	CompanionButtonPresetDefinition,
	CompanionButtonStyleProps,
	CompanionPresetDefinitions,
} from '@companion-module/base'
import { COLORS } from './feedbacks.js'
import { FEEDBACK, type Catalog } from './state.js'

const MAX_PER_CATEGORY = 64

/** The style a preset's feedback puts on the key, the same as its default. */
const FEEDBACK_STYLE: Record<string, { bgcolor: number; color: number }> = {
	default: { bgcolor: COLORS.live, color: COLORS.white },
	[FEEDBACK.flashHeld]: { bgcolor: COLORS.amber, color: COLORS.black },
	[FEEDBACK.stackActive]: { bgcolor: COLORS.blue, color: COLORS.white },
	[FEEDBACK.blackout]: { bgcolor: COLORS.red, color: COLORS.white },
	[FEEDBACK.gmBelow]: { bgcolor: COLORS.red, color: COLORS.white },
}

function style(text: string, size: CompanionButtonStyleProps['size'] = 'auto'): CompanionButtonStyleProps {
	return { text, size, color: COLORS.white, bgcolor: COLORS.black }
}

/** Escape "$(" so a scene called "$(x)" isn't read as a variable. Pure. */
export function buttonText(name: string): string {
	return name.replace(/\$\(/g, '$\\(')
}

function button(
	category: string,
	name: string,
	text: string,
	down: Array<{ actionId: string; options: Record<string, any> }>,
	feedbacks: Array<{ feedbackId: string; options: Record<string, any> }> = [],
	up: Array<{ actionId: string; options: Record<string, any> }> = [],
	size: CompanionButtonStyleProps['size'] = 'auto',
): CompanionButtonPresetDefinition {
	return {
		type: 'button',
		category,
		name,
		style: style(text, size),
		steps: [{ down, up }],
		feedbacks: feedbacks.map((f) => ({ ...f, style: FEEDBACK_STYLE[f.feedbackId] ?? FEEDBACK_STYLE.default })),
	}
}

/**
 * A ready-made page from the rig: a key per scene, palette, effect, cue list
 * and group flash, GO / Back / now-and-next for each cue stack, and the
 * tempo, blackout and master keys. *label* is the connection's label in
 * Companion, for the variables. Pure.
 */
export function buildPresets(catalog: Catalog, label: string): CompanionPresetDefinitions {
	const v = (id: string) => `$(${label}:${id})`
	const out: CompanionPresetDefinitions = {}

	for (const sc of catalog.scenes.slice(0, MAX_PER_CATEGORY)) {
		out[`scene_${sc.id}`] = button('Scenes', sc.name, buttonText(sc.name), [{ actionId: 'scene', options: { scene: sc.id, fade: '' } }], [
			{ feedbackId: FEEDBACK.sceneActive, options: { scene: sc.id } },
		])
	}
	for (const p of catalog.palettes.slice(0, MAX_PER_CATEGORY)) {
		out[`palette_${p.id}`] = button('Palettes', p.name, buttonText(p.name), [
			{ actionId: 'palette', options: { palette: p.id, fade: '' } },
		])
		out[`flash_palette_${p.id}`] = button(
			'Flash',
			`Flash ${p.name}`,
			`⚡ ${buttonText(p.name)}`,
			[{ actionId: 'flash_press', options: { target: 'palette', palette: p.id } }],
			[{ feedbackId: FEEDBACK.flashHeld, options: { target: 'palette', palette: p.id } }],
			[{ actionId: 'flash_release', options: { target: 'palette', palette: p.id } }],
		)
	}
	for (const g of catalog.groups.slice(0, MAX_PER_CATEGORY)) {
		out[`flash_group_${g}`] = button(
			'Flash',
			`Flash ${g}`,
			`⚡ ${buttonText(g)}`,
			[{ actionId: 'flash_press', options: { target: 'group', group: g, level: 100, solo: false } }],
			[{ feedbackId: FEEDBACK.flashHeld, options: { target: 'group', group: g } }],
			[{ actionId: 'flash_release', options: { target: 'group', group: g } }],
		)
	}
	for (const e of catalog.effects.slice(0, MAX_PER_CATEGORY)) {
		out[`effect_${e.id}`] = button('Effects', e.name, buttonText(e.name), [
			{ actionId: 'effect', options: { effect: e.id, mode: 'toggle', fade: '' } },
		], [{ feedbackId: FEEDBACK.effectRunning, options: { effect: e.id } }])
	}
	for (const ch of catalog.chases.slice(0, MAX_PER_CATEGORY)) {
		out[`chase_${ch.id}`] = button('Chases', ch.name, buttonText(ch.name), [
			{ actionId: 'chase', options: { chase: ch.id, mode: 'toggle' } },
		], [{ feedbackId: FEEDBACK.chaseRunning, options: { chase: ch.id } }])
	}
	for (const st of catalog.stacks.slice(0, MAX_PER_CATEGORY)) {
		const cat = `Cue stack: ${st.name}`
		const fb = [{ feedbackId: FEEDBACK.stackActive, options: { stack: st.id } }]
		out[`stack_go_${st.id}`] = button(cat, `GO ${st.name}`, `GO\\n${v('cue_next')}`, [
			{ actionId: 'stack_go', options: { stack: st.id } },
		], fb)
		out[`stack_back_${st.id}`] = button(cat, `Back ${st.name}`, 'BACK', [
			{ actionId: 'stack_back', options: { stack: st.id } },
		], fb)
		out[`stack_now_${st.id}`] = button(cat, `Now ${st.name}`, `${buttonText(st.name)}\\n${v('cue_current')}`, [], fb, [], '14')
		out[`stack_release_${st.id}`] = button(cat, `Release ${st.name}`, 'RELEASE', [
			{ actionId: 'stack_release', options: { stack: st.id } },
		])
	}
	for (const cl of catalog.cueLists.slice(0, MAX_PER_CATEGORY)) {
		out[`cue_list_${cl.id}`] = button('Cue lists', cl.name, `▶ ${buttonText(cl.name)}`, [
			{ actionId: 'cue_list', options: { cue_list: cl.id, mode: 'toggle' } },
		], [{ feedbackId: FEEDBACK.cueListRunning, options: { cue_list: cl.id } }])
	}

	const m = 'Master and tempo'
	out.tap = button(m, 'Tap tempo', `TAP\\n${v('bpm')}`, [{ actionId: 'tap_tempo', options: {} }])
	out.blackout = button(m, 'Blackout', 'BLACK\\nOUT', [{ actionId: 'blackout', options: { groups: [] } }], [
		{ feedbackId: FEEDBACK.blackout, options: {} },
	])
	out.gm_toggle = button(m, 'Grand master 0 / 100%', `GM\\n${v('grand_master')}%`, [
		{ actionId: 'grand_master', options: { mode: 'toggle', percent: 100, step: 10 } },
	], [{ feedbackId: FEEDBACK.gmBelow, options: { percent: 100 } }])
	out.gm_up = button(m, 'Grand master up', 'GM +10', [{ actionId: 'grand_master', options: { mode: 'up', percent: 100, step: 10 } }])
	out.gm_down = button(m, 'Grand master down', 'GM -10', [
		{ actionId: 'grand_master', options: { mode: 'down', percent: 100, step: 10 } },
	])
	out.release_flashes = button(m, 'Release all flashes', 'FLASH\\nOFF', [{ actionId: 'flash_release_all', options: {} }])
	out.stop_effects = button(m, 'Stop all effects', 'FX\\nOFF', [{ actionId: 'effects_stop_all', options: { fade: '' } }])
	out.status = button(m, 'Connection', `Lights Pi\\n${v('connection')}`, [], [
		{ feedbackId: FEEDBACK.connected, options: {} },
	], [], '14')
	return out
}
