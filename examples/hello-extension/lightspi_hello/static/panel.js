// The Hello tab. The page imports this module the first time the tab opens
// and calls mount(element, api); see docs/EXTENSIONS.md#ui-panels-through-a-manifest.
// Uses the template's own classes, so it follows the install's theme.

export async function mount(el, api) {
    const panel = document.createElement('div');
    panel.className = 'tool-panel';

    const header = document.createElement('div');
    header.className = 'tool-header';
    const title = document.createElement('span');
    title.className = 'tool-title';
    title.textContent = 'Hello from an extension';
    header.appendChild(title);

    const result = document.createElement('div');
    result.className = 'result-bar';

    const button = document.createElement('button');
    button.className = 'btn-primary btn-tiny';
    button.textContent = 'Ping';
    button.addEventListener('click', () => ping(api, result));
    header.appendChild(button);

    panel.append(header, result);
    el.replaceChildren(panel);
    await ping(api, result);
}

async function ping(api, result) {
    try {
        const data = await api.fetchJSON('/ping');
        const flag = api.flag('ready') ? 'ready' : 'not ready';
        result.className = 'result-bar ok';
        result.textContent = `${data.greeting}: this workspace has ${data.scenes} scenes (${flag}).`;
    } catch (e) {
        result.className = 'result-bar err';
        result.textContent = `Ping failed: ${e.message}`;
    }
}
