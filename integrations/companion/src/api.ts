/** A small HTTP client for the Lights Pi control server's /api routes. */

export class ApiError extends Error {
	constructor(
		message: string,
		readonly status: number,
	) {
		super(message)
		this.name = 'ApiError'
	}
}

/** Headers for every request: JSON, and a Bearer token when there is a password. Pure. */
export function authHeaders(password: string): Record<string, string> {
	const h: Record<string, string> = { 'X-Lights-Client': 'companion' }
	if (password) h.Authorization = `Bearer ${password}`
	return h
}

/** A path with each reference URL-encoded: path`/api/scenes/${id}/activate`. Pure. */
export function apiPath(strings: TemplateStringsArray, ...refs: Array<string | number>): string {
	return strings.reduce((out, s, i) => out + s + (i < refs.length ? encodeURIComponent(String(refs[i])) : ''), '')
}

/** The message to show for a failed reply: the server's "error" if it gave one. Pure. */
export function errorMessage(status: number, body: unknown): string {
	if (body && typeof body === 'object' && 'error' in body) {
		const err = (body as { error: unknown }).error
		if (typeof err === 'string' && err) return err
	}
	if (status === 401) return 'Wrong or missing password'
	if (status === 429) return 'Too many failed sign-ins; wait and check the password'
	return `HTTP ${status}`
}

export class LightsPiApi {
	constructor(
		readonly base: string,
		private readonly password: string,
		private readonly fetchImpl: typeof fetch = fetch,
		private readonly timeoutMs = 5000,
	) {}

	headers(): Record<string, string> {
		return authHeaders(this.password)
	}

	get<T = any>(path: string): Promise<T> {
		return this.request<T>('GET', path)
	}

	post<T = any>(path: string, body?: unknown): Promise<T> {
		return this.request<T>('POST', path, body ?? {})
	}

	async request<T>(method: string, path: string, body?: unknown): Promise<T> {
		const headers = this.headers()
		const init: RequestInit = { method, headers, signal: AbortSignal.timeout(this.timeoutMs) }
		if (body !== undefined) {
			headers['Content-Type'] = 'application/json'
			init.body = JSON.stringify(body)
		}
		const res = await this.fetchImpl(this.base + path, init)
		let parsed: unknown = null
		const text = await res.text()
		if (text) {
			try {
				parsed = JSON.parse(text)
			} catch {
				parsed = null
			}
		}
		if (!res.ok) throw new ApiError(errorMessage(res.status, parsed), res.status)
		if (parsed && typeof parsed === 'object' && (parsed as { success?: unknown }).success === false) {
			throw new ApiError(errorMessage(res.status, parsed), res.status)
		}
		return parsed as T
	}
}
