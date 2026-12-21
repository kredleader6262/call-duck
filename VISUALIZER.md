# Visualizer feed (`GET /viz`)

Call Duck computes a spectrum from the default Windows audio output.
A relay server holds **one** stream and distributes frames to viewers.

```
Relay server ──(1 SSE stream, token)──> Call Duck :47813/viz
Viewers <──(relay push channel)── Relay server
```

Allow only the relay's IP address and keep the token on the server. Browsers connect to the relay.

## Request

```
GET http://<call-duck-host>:47813/viz
Authorization: Bearer <same token as /now-playing>
```

The response is `text/event-stream` (Server-Sent Events) and never ends on its own. Read it
line by line.

| status | meaning | do |
|---|---|---|
| 200 | stream | read until it closes, then reconnect after ~3 s |
| 401 | bad token | stop; 10 bad tries in 10 min = 10 min IP lockout |
| 404 | visualizer disabled on the host | retry in a few minutes |
| 429 / 503 | rate limited / busy / numpy missing | honour `Retry-After` |
| connection refused | sharing is off | retry every 30-60 s |

The stream can close at any time: sharing turned off, token regenerated, or the hourly
recycle. Reconnecting is normal. Opening a new stream from the same IP closes the old one, so
a reconnect never fights a dead socket. Each connect counts once against the 30/min rate limit.

## Events

**`event: meta`** is sent first, and again if the capture restarts (device change):
```
event: meta
data: {"v":1,"fps":30,"bands":32,"rate":48000,"edges_hz":[40.0,48.2,...,16000.0],"scale_db":[-66,-6],"tilt_db_per_oct":3}
```

**Frames** (no event name) arrive at `fps` while music is live:
```
data: {"v":1,"live":true,"t":1765481400.123,"level":0.61,"beat":false,"bands":[201,188,...],"seq":5120}
```
| field | |
|---|---|
| `bands` | `bands` ints 0-255, log-spaced from `edges_hz[0]` to `edges_hz[-1]`, low to high. Already in dB (`scale_db` maps to 0-255) with +3 dB/octave tilt around 1 kHz, so it's ready to draw. |
| `level` | overall loudness 0-1 (RMS, -60..0 dBFS) |
| `beat` | `true` on a bass onset (at most every 250 ms) |
| `t` | host clock (epoch s) when the frame was computed |
| `seq` | increasing; a gap = dropped frames, which is harmless |

**Idle heartbeat**, once a second when there's nothing to show:
```
data: {"v":1,"live":false,"why":"not playing","seq":5121}
```
`why` is one of `not playing`, `silent`, `call` (a call is active, so the feed is
deliberately blank), `media unavailable`, or `capture unavailable`. Fall back to an idle
animation; don't show `why` to viewers if `call` should stay private.

`: ping` comment lines are keep-alives; ignore them.

## Minimal relay (Python, stdlib)

```python
import json, time, urllib.request

import os
URL, TOKEN = os.environ["CALL_DUCK_VIZ_URL"], os.environ["CALL_DUCK_TOKEN"]

def frames():
    while True:
        try:
            req = urllib.request.Request(URL, headers={"Authorization": f"Bearer {TOKEN}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                event = None
                for raw in r:
                    line = raw.decode().rstrip("\r\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        yield event or "frame", json.loads(line[5:])
                        event = None
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise
            time.sleep(int(e.headers.get("Retry-After", 10)))
        except OSError:
            time.sleep(5)

for kind, msg in frames():
    broadcast_to_viewers(kind, msg)      # your websocket / SSE fan-out
```
Node: `fetch()` with the header, then read `res.body` and split on blank lines. (`EventSource`
can't send headers; that's fine, because this runs server-side anyway.)

## Rendering tips

- **Smooth on the client.** Rise fast and fall slow, per band:
  `v = target > v ? target : v * 0.85 + target * 0.15`. Raw frames look jittery.
- **Jitter buffer.** Frames cross two network hops. Render ~100 ms behind the newest frame
  and interpolate between neighbours by `t`, or just ease toward the latest frame. Viewers
  don't hear the audio, so a small constant delay is invisible.
- **Normalize per viewer** if you want consistent motion. The host's output volume changes the
  absolute values. A slow AGC on `level` works (track a running max that decays over ~10 s).
- `beat` is good for pulses and flashes. Bass bands are roughly the first 8 at 32 bands.
- Fewer bars? Average adjacent bands. Don't ask for a different `bands` count unless you
  need one. Set `viz_bands` (8-64) on the host if you do.
