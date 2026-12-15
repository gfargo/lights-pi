# QLC+ WebSocket API Reference

Notes on the QLC+ 4.x WebSocket API as discovered through live probing.
Useful for debugging or extending the control server.

## Connection

```
ws://<host>:9999/qlcplusWS
```

On a Pi set up by lights-pi, port 9999 is
[closed to the network](OPERATIONS.md#qlcs-own-web-page-port-9999). Connect from
the Pi itself, or forward the port with `./lightsctl.sh open-web` and use
`ws://localhost:9999/qlcplusWS`. The `lights.local:9999` examples below assume
one of these, or `QLC_WEB_LAN=1`.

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

## Simple Desk overrides (`sdResetChannel`, `sdResetUniverse`)

Every `CH|<channel>|<value>` goes through QLC+'s Simple Desk
(`SimpleDesk::setAbsoluteChannelValue`), which makes the channel a Simple Desk
**override**. An override wins over QLC+'s own functions (scenes and chases
started with `setFunctionStatus`) until it is reset. The control server writes
all its looks this way, so a channel it has written stays pinned at that level
against any function QLC+ runs (#447).

`getChannelsValues` says which channels are overridden: from 4.14.2 on, the
fourth field of each channel is `1` for an override
(`<ch>|<value>|<type>|<override>`).

### Requests

```
QLC+API|sdResetChannel|<channel>     absolute channel, 1-based, the same number CH takes
QLC+API|sdResetUniverse|<universe>   1-based
```

QLC+ answers both with a `QLC+API|getChannelsValues|...` message for the
desk's current page of sliders, so send them as requests and take the reply
off the socket: left unread, it would answer the next real read. The reply is
built before the reset is applied (on the master timer's next tick, about
20 ms), so it still shows the old level with the override flag already `0`.

### What a reset does to the output (measured)

Measured in QLC+ 4.14.4 (the `lightspi2` arm64 package, in Docker, headless),
with the universe patched to Art-Net and every changed frame read off the
wire. QLC+ sent a frame about every 20 ms while levels changed. The workspace
had a SlimPAR Pro H (12 channel: dimmer 1, red 2, green 3, strobe 8), a
SlimPAR 56 (red 13, green 14) and a Showtec ACT PC 60 (strobe 36 with
`Default="40"`, master dimmer 37 with `Default="255"`). Scene A sets 1=200,
2=255, 8=50, 13=100. Scene B sets 1=30, 3=255, 8=90, 14=120.

| Before the reset | `sdResetChannel` puts the output at |
|---|---|
| Override, and a running function sets the channel | The function's level, in one frame (77 → 200). No frame of 0 or of anything else. The same for an intensity channel and for the strobe. |
| Override, a scene is fading in on the channel | The fade's current level. The fade starts from the overridden level, not from 0 (77 → 78 → 79 … 200 over the 2 s; from 250 it fades down to 200). |
| Override, no function on the channel | **0.** Dimmer 200 → 0, RGB 80 → 0, a channel with no fixture 99 → 0. The strobe with `Default="40"` goes to 40. The master dimmer with `Default="255"` goes to 0, not 255. |
| Override, and a scene that ran underneath it has stopped | **0** (dimmer 77 → 0, strobe 10 → 0). |
| Not an override, a running function sets the channel | No change. |
| Not an override, no function, still at a level a stopped scene left (strobe at 90) | **0.** The reset zeroes it even though it was never overridden. |
| Channel never written, no desk fader for the universe yet | No change. |

After a reset the channel takes `CH` writes again as before (it becomes an
override again).

`sdResetUniverse` does the same to every channel of the universe at once, and
more: while scene A ran, an overridden channel of A's went to A's level and
an override on another channel went to 0, but with no function running **everything went to
0**, including the strobe's default of 40 and the level a stopped scene had
left. Never ask for a universe QLC+ doesn't have.

When a function stops, its intensity channels go to 0 and its other channels
stay where it left them. That is QLC+'s own behaviour and has nothing to do
with overrides, but it is what shows once a channel has been handed over.

### Handing a channel to a function: start first, then reset

300 hand-overs from a held look (1=77, 3=40, 8=10) to scene B, each way,
commands sent back to back:

| Order | Frames that were neither the look nor scene B |
|---|---|
| `sdResetChannel` × 3, then `setFunctionStatus\|2\|1` | 2 of 300: one all-dark frame `(0, 0, 0)`, one `(0, 0, 10)`. The resets and the start landed in different ticks. |
| `setFunctionStatus\|2\|1`, then `sdResetChannel` × 3 | 3 of 300: `(30, 40, 10)`, one channel handed over a tick before the others. Never a dark frame. |

So a reset is only safe **after** the function is running, and only on
channels that are overridden.

`getFunctionStatus` lags the start. Asked right after
`setFunctionStatus|<id>|1`, QLC+ answered `Stopped` 300 times of 300, and
still 281 times of 300 with a 512-channel read in between. It said `Running`
after a median of 54 ms (75 ms at most). One `Stopped` answer therefore
doesn't mean the function failed to start: ask again for a bounded time.

The control server does this when it starts a chase in QLC+
(`_hand_over_to_chase` in `app.py`): it starts the chase, reads the override
flags, asks `getFunctionStatus` until QLC+ answers `Running` (for up to
0.6 s) and only then resets the chase's overridden channels. Channels a
running effect, audio-react, look fade, cue stack fade, brightness fade,
flash strobe, tap chase, held flash or the channel test is driving are
skipped. A full blackout that comes in while the chase is starting wins: the
chase is stopped, nothing stays handed over and Show mode keeps BLACKOUT.

Through the server, against the same QLC+: the chase's four pinned channels
changed in one frame, 40 ms after the chase's first frame, and an override on
a channel the chase doesn't use stayed. With the start sent the moment before
the hand-over (QLC+ still answering `Stopped`), 100 of 100 hand-overs reset
the four channels, in 83 ms (median; 132 ms at most).

The fixture editor's channel test resets instead of writing the old level
back when the channel was an intensity channel and not an override before the
test (its level was a function's, or 0). Other channels are written back as
before and stay overridden: a reset would move them to their default, which is
not always the level they had.

What the server does not do: reset the channels of a look it is holding with
no function to take them (they would go dark), or reset anything when a chase
stops. A QLC+ chase therefore still doesn't show on a channel that an effect
or fade keeps writing, and a function started from QLC+'s own Virtual Console
doesn't show on channels the server has written.

### When a chase stops, its fixtures stay dark

A chase that stops, or a single-shot chase that reaches its end, leaves its
fixtures dark until the next cue or look. QLC+ takes the chase's intensity
channels to 0 when it stops (its other channels stay where the chase left
them), and the server does not write the look that was up before the chase
back. This is decided, not an omission: it is what QLC+ does with any
function, and the next cue says what the rig should show.

For the operator: follow a chase with a cue or a look. Stopping a chase is
not a way back to the look underneath it.

Not measured: the armhf build the Pi 3 runs (same source, built from the same
tree), a DMX USB Pro output in place of Art-Net, and timing on the Pi itself,
where ticks take longer.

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
