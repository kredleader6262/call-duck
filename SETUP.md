# Call Duck - setup & reference

Call Duck lowers (or pauses) everything else while you're on a call, then brings it back.

## Install / migrate from Linkus Duck

1. Extract this folder to `C:\call_duck`.
2. Elevated PowerShell:
   ```powershell
   cd C:\call_duck
   Unblock-File .\migrate_to_call_duck.ps1          # downloaded scripts are blocked by default
   .\migrate_to_call_duck.ps1 -WhatIf               # preview every change
   .\migrate_to_call_duck.ps1                       # do it (A = yes to all)
   ```
   Old folder somewhere else? Add `-OldDir 'C:\path\to\it'`. No old install? It does a fresh install.
3. The script prints the rollback commands in its help: `Get-Help .\migrate_to_call_duck.ps1 -Full`.

## Files

| File | What |
|---|---|
| `call_duck.py` | service (detects calls, ducks/pauses, media backend) |
| `call_duck_overlay.py` | overlay + control panel |
| `call_duck_skins.py`, `skins\` | skin loader + skins (`skins\SKINS.md` to make your own) |
| `call_duck_apps.json` | optional local overrides, created when you choose Edit app list |
| `call_duck_settings.json` | mode / amount / targets / visualizer / share on-off (written by the overlay) |
| `call_duck_share.py` | now-playing share endpoint (read-only HTTP, see below) |
| `call_duck_share.json` | share port / token / allowed IPs / apps (**holds the token**) |
| `call_duck_share.log` | every share request, allowed or refused |
| `call_duck_viz.py` | real-audio spectrum feed for `/viz` (needs numpy) |
| `VISUALIZER.md` | `/viz` protocol for a relay server |
| `setup_share.ps1` | scopes the share: allowed IPs + firewall rule + token-file ACL |
| `call_duck_spotify.py` | optional Spotify link: exact track URLs + album art (`login` / `logout` / `status`) |
| `call_duck_spotify.json` | Spotify refresh token (read-only scope), created by `login` |
| `call_duck_overlay.json` | overlay position, size, skin, toggles |
| `call_duck.log`, `call_duck_crash.log` | logs |
| `call_duck.disabled` | present = stopped from the overlay; the scheduled task won't relaunch it |

## The app list (`call_duck_apps.json`)

Right-click the overlay > Detected apps > Edit app list. The first edit creates a local copy of the built-in defaults. Saved changes apply within a second.
A broken edit keeps the last valid list and shows the error in the overlay. The built-in list is the initial fallback.

```json
{"name": "My Softphone", "exe": ["mysoftphone.exe", "mysoft*.exe"], "audio": "state"}
```
* `exe` - exe names or wildcards; `.exe` optional. Matched against the process that plays
  audio **and its parents**, so helper processes (WebView2, browser audio) resolve to the app.
* `packages` - Store app package prefix (only needed for mic detection of Store apps, e.g. `MSTeams_`).
* `aumid` - media-session id prefix (media apps / browsers) so it can pause & resume them.
* `audio` (call apps): `state` = any open audio stream is a call/ring (softphones);
  `peak` = audible for 1.2 s+ (rings, not chat pings); `off` = microphone only.
* `call_apps` are never ducked. `never_duck` (screen readers by default) are never touched.
* `browser_calls: true` - a browser using the mic counts as a call (Meet, Teams web, ...).

### Finding the right names (read-only)
```powershell
cd C:\call_duck
.\.venv\Scripts\python.exe call_duck.py --list    # audio sessions -> app/kind    (play something / ring)
.\.venv\Scripts\python.exe call_duck.py --mic     # apps holding the mic now     (during a call)
.\.venv\Scripts\python.exe call_duck.py --media   # media session ids            (with music playing)
.\.venv\Scripts\python.exe call_duck.py --write-apps --force   # reset the list to built-ins
```

## How browsers are handled
* A tab using the microphone = a call in that browser.
* That browser's audio is **not** ducked (it carries the call). Media in it that shows
  media controls (YouTube Music, SoundCloud, Spotify web...) is **paused** and resumed after.
* Media in a *different* browser or app is ducked normally.
* Limitation: a browser call is detected when it opens the mic (joining / answering), not
  while a web app is ringing. Desktop apps are detected while ringing.

## Now-playing share (read-only, off by default)

A trusted client on your local network can request the current track.
`GET http://<this-pc>:47813/now-playing` with `Authorization: Bearer <token>`.

```json
{"v":1,"state":"playing","title":"Teardrop","artist":"Massive Attack","album":"Mezzanine",
 "app":"Spotify","position_s":83.2,"duration_s":330.0,"as_of":"2025-01-01T00:00:00Z"}
```
`state` is `playing` / `paused` / `idle` (idle = only `state`, `v`, `as_of`).
Spotify tracks also include `links` (Spotify URLs) and, once Spotify is linked, `art`:
```json
"links": {"spotify": "https://open.spotify.com/track/…", "uri": "spotify:track:…",
          "album": "https://open.spotify.com/album/…", "artist": "https://open.spotify.com/artist/…",
          "search": "https://open.spotify.com/search/Massive%20Attack%20Teardrop", "exact": true},
"art": {"large": "https://i.scdn.co/image/…", "medium": "…", "small": "…", "width": 640, "height": 640}
```

### Spotify link (optional: exact track links + album art)
Without it, `links.search` is the only link and `art` is null. Linking adds the rest.
1. You need **Spotify Premium**: Spotify requires it for developer apps (as of Feb 2026).
2. https://developer.spotify.com/dashboard > **Create app**: any name, **Redirect URI**
   `http://127.0.0.1:47814/callback`, API **Web API**. Copy the **Client ID**.
3. Share panel > **Link Spotify…** (or `.\.venv\Scripts\python.exe call_duck_spotify.py login`).
   Paste the Client ID, then approve in the browser (scope: *read currently playing* only).
4. The panel's **Spotify link** row turns green. No restart is needed.

How it behaves:
- One API call per track change (at most 3 if Spotify is a few seconds behind). Never per
  client request, and only while sharing is on.
- The result is used only if it matches the title and artist Windows shows for Spotify on this
  PC. So if you're playing something else on your phone, it doesn't leak. You just get the
  search link.
- No client secret is stored (it uses PKCE). The refresh token in `call_duck_spotify.json` is
  locked to you, and it can only read what's currently playing.

Unlink: `python call_duck_spotify.py logout`, then remove the app at spotify.com/account/apps.
Check: `python call_duck_spotify.py status`.

**What it can't do:** no controls, no other routes, no session/app list. It only reports apps
in `apps` (Spotify by default), so a YouTube tab or anything else stays invisible.

**Turn on**
1. Elevated PowerShell, with the client's address. Replace the example address before running these commands.
   ```powershell
   cd C:\call_duck
   Unblock-File .\setup_share.ps1
   .\setup_share.ps1 -RemoteAddress 192.0.2.42 -WhatIf
   .\setup_share.ps1 -RemoteAddress 192.0.2.42
   ```
   It sets `allow_ips`, adds a firewall rule for that IP only and locks `call_duck_share.json`
   to you, SYSTEM and Administrators. It also lists any python firewall rules left over from
   Windows' "allow access?" prompt, because they can block or widen access.
2. Right-click the overlay, then **Now-playing share > Sharing on**. The header shows **SHARE**,
   which lights green for 3 s after each successful fetch.
3. Right-click the overlay, then **Now-playing share > Copy token**, and transfer it privately to the client. **Copy URL** gives the address.

**Share panel** (Now-playing share > Share panel & fetch log): on/off, URL, token
(copy / regenerate), allowed IPs, apps, counters, and a live log of every request.

**Off** = untick it. The port closes, so nothing listens at all.
**Leaked token?** Use Regenerate in the panel. The old token stops working within a second.

**Protections** (in order): listener exists only while on; source IP must be in `allow_ips`
(refused before the request is read); 10 bad tokens in 10 min lock that IP out for 10 min;
30 requests/min per IP; bearer token (constant-time check); only `GET /now-playing`.
The token is sent in the clear on the LAN (plain HTTP). That's acceptable only because the
endpoint is read-only and IP-restricted. Don't forward this port to the internet.

### Visualizer feed (`GET /viz`, off by default)

A live stream of ~30 spectrum frames/s computed from what this PC is actually playing, so
a client visualizer can move with the music. Numbers only (32 band levels, a level, a beat
flag), never audio. Same token, same allowed IPs, same port, so there's no new firewall rule.

Turn on:
1. `.\.venv\Scripts\python.exe -m pip install numpy`
2. Test locally with music playing: `.\.venv\Scripts\python.exe call_duck_viz.py` (console bars)
3. Share panel > **Edit settings** > `"viz": true`. Restart the service once (it has to load
   the new modules); after that, toggling `viz` applies within a second.
4. See the [relay protocol](VISUALIZER.md).

When frames carry data: only while an app in `apps` (Spotify) is **playing and audible**
and **no call is ringing or active**. Otherwise one `{"live": false, "why": ...}` heartbeat
per second. The capture only runs while a `/viz` stream is connected and stops 5 s after the
last one disconnects.

Limits: it captures the **default output device** (all of it, not just Spotify). If Spotify
plays somewhere else, the bands come from the wrong device. If another app plays at the same
time as Spotify, its sound gets mixed into the bands. At most 2 streams at once; a new stream
from the same IP replaces the older one. Streams close when sharing goes off, `viz` goes off,
the token is regenerated, or after an hour (clients reconnect).

`call_duck_share.json` (edit with the panel's **Edit settings**; changes apply within a second):
| key | default | |
|---|---|---|
| `port` | 47813 | re-run `setup_share.ps1` after changing it (firewall rule) |
| `bind` | `0.0.0.0` | or one local IP to listen on just that adapter |
| `allow_ips` | `["127.0.0.1"]` | IPs / CIDRs (setup_share.ps1 writes this) |
| `apps` | `["Spotify"]` | substrings of the app name or media id; `["*"]` = any media app |
| `rate_per_min` | 30 | per source IP |
| `token` | random | 43 chars; created automatically |
| `viz` | false | serve `GET /viz` |
| `viz_fps` | 30 | 10-60; applies the next time the capture starts |
| `viz_bands` | 32 | 8-64; applies the next time the capture starts |

Print it all from the command line: `.\.venv\Scripts\python.exe call_duck.py --share-info`.
Undo the network side: `.\setup_share.ps1 -Remove`.

## Recovery and diagnostics

The mixer runs independently of the Windows media worker. The service replaces a crashed or
unresponsive media worker automatically. During recovery, track information may be briefly unavailable.
The service checks final volume writes and saves pending restores in `call_duck_state.json`.
Missing sessions have a 30-second grace period. If two browser players have identical app, title
and artist information, automatic playback skips the ambiguous match.

From the project directory, run the offline tests with the virtual environment's Python.

~~~powershell
.\.venv\Scripts\python.exe -B -m unittest -v
~~~

To time the mixer manually, use the same Python with the command below outside a call.
It writes the current level back to each session. The normal service only times real volume changes.

~~~powershell
.\.venv\Scripts\python.exe call_duck.py --bench
~~~

## Uninstall
```powershell
Stop-ScheduledTask CallDuck; Stop-ScheduledTask CallDuckOverlay
Unregister-ScheduledTask CallDuck -Confirm:$false; Unregister-ScheduledTask CallDuckOverlay -Confirm:$false
.\setup_share.ps1 -Remove        # only if you set up sharing
Remove-Item C:\call_duck -Recurse
```
