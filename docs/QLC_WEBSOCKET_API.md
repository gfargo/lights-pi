# QLC+ WebSocket API Reference

Notes on the QLC+ 4.x WebSocket API as discovered through live probing.
Useful for debugging or extending the control server.

## Connection

```
ws://<host>:9999/qlcplusWS
```

QLC+ must be started with a workspace loaded, otherwise the API responds but
all channel values are zero and no fixtures are registered:

```bash
# Correct — loads workspace on start
qlcplus --nogui --web --web-port 9999 --open ~/.qlcplus/default.qxw

# Wrong — starts blank, no fixtures
qlcplus --nogui --web --web-port 9999
```

---

## Getting Channel Values

### Request

```
QLC+API|getChannelsValues|<universe>|<start_ch>|<count>
```

- `universe` — **1-based** universe index (universe 0 in workspace = `1` here)
- `start_ch` — **1-based** starting channel number
- `count` — number of channels to return

Example — fetch first 32 channels of universe 1:
```
QLC+API|getChannelsValues|1|1|32
```

### Response

```
QLC+API|getChannelsValues|<ch>|<value>|<pct.color>|<ch>|<value>|<pct.color>|...
```

Pipe-delimited, repeating groups of **3 fields** starting at index 2:
- `ch` — 1-based channel number
- `value` — DMX value 0–255
- `pct.color` — percentage and color hint (e.g. `0.#FF0000`), may be empty when no scene is active

Example response with an active scene:
```
QLC+API|getChannelsValues|1|1|0|0.#000000|2|0|0.#FF0000|3|0|0.#00FF00|4|241|0.#0000FF|...
```

Example response with no scene running (all zeros, empty color):
```
QLC+API|getChannelsValues|1|1|0||2|0||3|0||4|0||...
```

### Parsing (Python)

```python
parts = msg.split("|")
# parts[0] = "QLC+API", parts[1] = "getChannelsValues"
i = 2
while i + 1 < len(parts):
    ch = int(parts[i])       # 1-based channel number
    val = int(parts[i + 1])  # DMX value 0-255
    # parts[i + 2] is pct.color, skip it
    values[ch] = val
    i += 3
```

### Parsing (JavaScript)

```js
const parts = msg.split('|');
const values = {};
for (let i = 2; i + 1 < parts.length; i += 3) {
    const ch = parseInt(parts[i], 10);
    const val = parseInt(parts[i + 1], 10);
    if (!isNaN(ch) && !isNaN(val)) values[ch] = val;
}
```

---

## Setting a Channel Value

### Request

```
CH|<channel>|<value>
```

- `channel` — **1-based** channel number within the current universe page
- `value` — DMX value 0–255

Example — set channel 4 to 200:
```
CH|4|200
```

### Live Push

QLC+ also pushes `CH|` messages to all connected clients when a channel changes:
```
CH|<channel>|<value>
```

---

## Starting / Stopping a Scene

```
QLC+API|setFunctionStatus|<function_id>|<status>
```

- `function_id` — the numeric ID of the function/scene from the workspace XML
- `status` — `1` to start, `0` to stop

Example — start scene with ID 42:
```
QLC+API|setFunctionStatus|42|1
```

QLC+ sends no reply to `setFunctionStatus` (4.14.4 `webaccess.cpp` returns
without one), so a caller that waits for one only times out. Read the result
with `getFunctionStatus` instead:

```
QLC+API|getFunctionStatus|<function_id>
→ QLC+API|getFunctionStatus|Running     (or Stopped; Undefined if QLC+ has no such function)
```

A start or stop takes effect on QLC+'s next master-timer tick (about 20 ms),
so the first read can still show the old status. The control server re-reads
for up to 0.5 s (`_set_function_status_async`). QLC+ also ignores a stop for a
function that hasn't reached its first tick, so the server repeats the stop.

The control server doesn't use this command to apply scenes. It parses the
workspace scene's `FixtureVal` entries and applies their channel values through
`CH|<channel>|<value>` instead. QLC+ only knows the workspace's functions if it
loaded the workspace file; see #434.

---

## Address Mapping

QLC+ workspace XML stores fixture addresses as **0-based**. The WebSocket API
uses **1-based** channel numbers. The mapping is:

```
qlc_channel = fixture.address + channel_offset + 1
```

Where `channel_offset` is 0-based (0 = first channel of the fixture).

Example with fixtures from `default.qxw`:

| Fixture              | Workspace address | Channels | QLC+ channels |
|----------------------|-------------------|----------|---------------|
| SlimPAR Pro H USB [1]| 0 (0-based)       | 7        | 1–7           |
| SlimPAR 56 [4]       | 7                 | 3        | 8–10          |
| SlimPAR 56 [5]       | 10                | 3        | 11–13         |
| SlimPAR Pro H USB [6]| 13                | 7        | 14–20         |

---

## Commands That Do NOT Exist

These were tested and return no response:

- `QLC+API|getChannelValues` (singular — wrong name)
- `getChannelsValues|1|1|32` (missing `QLC+API|` prefix)
- `QLC+API|getChannelsValues|0|1|32` (universe 0 — must be 1-based)
- `QLC+API|getChannelsValues|1|0|32` (start channel 0 — must be 1-based)

---

## Debugging

A probe script is available at `scripts/debug/probe_qlc_ws.py`. Copy it to the
Pi and run it to inspect raw WS responses:

```bash
scp scripts/debug/probe_qlc_ws.py <pi-user>@lights.local:/tmp/
ssh <pi-user>@lights.local "python3 /tmp/probe_qlc_ws.py"
```

---

## Auto-Loading a Workspace at Boot

### The `autostart.qxw` mechanism (recommended)

QLC+ automatically loads `~/.qlcplus/autostart.qxw` on startup when running in
`--nogui --web` mode. This is the most reliable way to ensure your workspace
loads at boot — no command-line flag required.

Create a symlink from `autostart.qxw` to your workspace:

```bash
ln -sf ~/.qlcplus/default.qxw ~/.qlcplus/autostart.qxw
sudo systemctl restart qlcplus-web.service
```

Verify it worked:

```bash
# Should show your fixtures in the Simple Desk
curl -s http://lights.local:9999/simpleDesk | head -20
```

A diagnostic/fix script is available:

```bash
scp scripts/debug/fix_qlc_workspace_autoload.sh <pi-user>@lights.local:/tmp/
ssh <pi-user>@lights.local "bash /tmp/fix_qlc_workspace_autoload.sh"
```

### The `--open` flag

The `-o` / `--open` flag is documented and valid for QLC+ 4.x:

```bash
qlcplus --nogui --web --web-port 9999 --open ~/.qlcplus/default.qxw
```

QLC+ loads the file only if it starts with `<!DOCTYPE Workspace>` (after the
XML declaration). `App::loadXML` reads up to the DTD and drops any file whose
DTD isn't named Workspace, without an error on the console. This is what
used to look like `--open` being "silently ignored" on the Pi: the control
server wrote its workspace without the line (Python's ElementTree drops it),
so QLC+ started with no fixtures or functions (#434). The server now writes
the line on every save. At startup it also adds it to any `.qxw` in its data
folder that lost it, and QLC+ loads the fixed file from its next start.

---

## Common Issues

### SimpleDesk shows all zeros / no fixtures after reboot

QLC+ started without a workspace loaded. Fix with the `autostart.qxw` symlink:

```bash
ln -sf ~/.qlcplus/default.qxw ~/.qlcplus/autostart.qxw
sudo systemctl restart qlcplus-web.service
```

Then verify:

```bash
journalctl -u qlcplus-web.service -n 30
# Look for lines mentioning your workspace file being loaded
```

### QLC+ has no functions or fixtures (`getFunctionsNumber` answers 0)

The workspace file has no `<!DOCTYPE Workspace>` line, so QLC+ ignored it
(see `--open` above). Check with `head -3 ~/.qlcplus/default.qxw`. Restarting
the control server adds the line; then restart `qlcplus-web`.

### Channel writes stop reaching the output after a project load

After QLC+ loads a project into a running instance (`/loadProject`, or
loading a project from QLC+'s own web page), its simple desk keeps writing
through the faders of the universes the load deleted. The `CH|` writes stop
reaching the output, while `getChannelsValues` still reads them back, since
it reads the simple desk's own cache (#420). This is QLC+ 4.14.4's
`SimpleDeskEngine`, which keeps `m_fadersMap` across `clearContents()`.

It only happens if something was written before the load. Fix it with
`QLC+API|sdResetUniverse|<n>` for each universe, or by restarting QLC+. The
control server sends the resets itself after each load it makes (the desktop
host's `restart_qlc()`). Each reset is answered with a
`QLC+API|getChannelsValues|...` message.

Never ask for a universe QLC+ doesn't have, with `sdResetUniverse` or
`getChannelsValues`. In 4.14.4, `SimpleDesk::getAbsoluteChannelValue`
returns early for one without releasing the universes lock, which stops the
output and the web server until QLC+ is restarted. A load replaces the
universes with the ones in the file's `InputOutputMap`, so the studio
workspace has only universe 1.

### Virtual Console shows all zeros despite active scene

The scene was injected into the workspace XML but not activated. After inject +
restart, the control server calls `QLC+API|setFunctionStatus|<id>|1` to start
the scene. If QLC+ hasn't finished booting yet the activation is retried up to
6 times with a 2-second delay between attempts.

### Channel values don't update after AI command

The scene is activated via WebSocket after restart. The Virtual Console polls
`/api/channel_values` on load and subscribes to live `CH|` pushes via the
browser WebSocket connection to `ws://lights.local:9999/qlcplusWS`.

### Web interface not responding when autostart.qxw is present

Known QLC+ bug: if `autostart.qxw` is a large or complex project, the web
interface may be slow to respond on first load. Wait 10–15 seconds after
restart before accessing the web UI.
