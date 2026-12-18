import type { SomeCompanionConfigField } from '@companion-module/base'

export interface ModuleConfig {
	host: string
	port: number
	https: boolean
	/** The server's LIGHTS_PASSWORD, sent as a Bearer token. Empty in open mode. */
	password: string
	/** How often to re-read lists and cue list state, in seconds. */
	pollSeconds: number
}

export const DEFAULT_CONFIG: ModuleConfig = {
	host: 'lights.local',
	port: 5000,
	https: false,
	password: '',
	pollSeconds: 10,
}

/** The config with every field present and sane. Pure. */
export function normalizeConfig(raw: Partial<ModuleConfig> | undefined): ModuleConfig {
	const c = { ...DEFAULT_CONFIG, ...(raw ?? {}) }
	const port = Number(c.port)
	const poll = Number(c.pollSeconds)
	return {
		host: String(c.host ?? '').trim(),
		port: Number.isInteger(port) && port > 0 && port < 65536 ? port : DEFAULT_CONFIG.port,
		https: Boolean(c.https),
		password: String(c.password ?? ''),
		pollSeconds: Number.isFinite(poll) && poll >= 2 ? Math.min(poll, 300) : DEFAULT_CONFIG.pollSeconds,
	}
}

/** "http://host:port", with IPv6 addresses in brackets. Pure. */
export function baseUrl(c: ModuleConfig): string {
	let host = c.host
	if (host.includes(':') && !host.startsWith('[')) host = `[${host}]`
	return `${c.https ? 'https' : 'http'}://${host}:${c.port}`
}

export function configFields(): SomeCompanionConfigField[] {
	return [
		{
			type: 'static-text',
			id: 'info',
			width: 12,
			label: '',
			value:
				'Connects to the Lights Pi control server (the web UI on port 5000). ' +
				'Leave the password empty if the server runs in open mode; ' +
				'otherwise use the same password you sign in to the web UI with.',
		},
		{
			type: 'textinput',
			id: 'host',
			label: 'Host',
			width: 8,
			default: DEFAULT_CONFIG.host,
			required: true,
		},
		{
			type: 'number',
			id: 'port',
			label: 'Port',
			width: 4,
			min: 1,
			max: 65535,
			default: DEFAULT_CONFIG.port,
		},
		{
			type: 'checkbox',
			id: 'https',
			label: 'HTTPS',
			width: 4,
			default: false,
		},
		{
			type: 'textinput',
			id: 'password',
			label: 'Password (LIGHTS_PASSWORD; empty for open mode)',
			width: 8,
			default: '',
		},
		{
			type: 'number',
			id: 'pollSeconds',
			label: 'Refresh lists every (seconds)',
			width: 4,
			min: 2,
			max: 300,
			default: DEFAULT_CONFIG.pollSeconds,
		},
	]
}
