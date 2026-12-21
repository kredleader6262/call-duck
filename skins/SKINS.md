# Call Duck overlay skins

Copy one of the three bundled skin folders to a new directory under `skins/`.
Set a unique `name` in `skin.json`, then right-click the overlay and select it
from **Skin**. Choose **Reload skin** to see edits. Local skin folders stay out of Git by default.

A minimal custom skin only needs a `skin.json` file.

```json
{
  "schema": 1,
  "name": "Moss",
  "palette": {"panel": "#13241C", "ok": "#98E6AA"},
  "labels": {"ducked": "QUIET {pct}"}
}
```

The folder name is the ID stored in your overlay settings. The loader merges nested
objects with the Classic defaults in [call_duck_skins.py](../call_duck_skins.py).
Lists and individual values replace the defaults. If a skin fails validation, the
overlay shows Classic and reports the error.

## Settings

**Colour values** are either `#RRGGBB` or a palette token name (`"ok"`, `"warn"`, …).
**Pixel values** (`slice`, `inset`, `offset`, meter `segment`/`gap`) are in *source-art pixels at 1×*. Multiply them by the pixel zoom.

| key | meaning |
|---|---|
| `schema` | `1` |
| `name` | label shown in the Skin menu |
| `title` | header label (was the literal `"CALL DUCK"`). Status starts at column `max(12, len(title)+1)` |
| `font.family` | list of families. The first one installed wins (check with `Font.actual("family")`). Must be monospaced |
| `font.file` | optional TTF/OTF inside the skin folder, loaded privately before resolving |
| `font.title_bold` | bold header title (Classic: true) |
| `pixel_zoom` | `"auto"` or an integer. Auto = `max(1, round(linespace / 16))`, so the art steps 1×→2× with Size / display scaling |
| `palette` | `panel fg dim title ok warn err info track shadow` |
| `transparent_palette` | overrides merged over `palette` while *Transparent background* is on (dark-ink skins need light text there) |
| `frame` | `null`, or `{ "image", "slice": [l,t,r,b], "inset": [l,t,r,b] }`. `slice` = 9-slice cut lines in the PNG. `inset` = distance from the frame edge to the content box (≥ visible border) |
| `badge` | `null`, or `{ "anchor": "ne"/"nw"/"se"/"sw", "offset": [x,y], "layer": "above"/"below", "fps", "states": {state: [png, …]} }` |
| `glyphs` | `dot` (`circle`/`square`/`diamond`), `playing`, `paused`, `stopped`, `note`, `restore` (the `←` in `18% ←90%`) |
| `visualizer` | `style` (`mirror`/`bars`/`blocks`), `bar` and `gap` (fractions of `cw`), `height` (× linespace), `segments` (blocks), `reflection` (0–1, mirror only), `centerline` (colour or null, mirror only), `colors: {idle, call, off}`. Each value is a colour **or a list of colours** (a list = colour picked by bar height) |
| `meter` | `style` (`solid`/`segments`), `height` (× linespace), `segment`, `gap` (px) |
| `labels` | status/text overrides keyed by id from `CLASSIC["labels"]`. Placeholders `{pct}` (e.g. `80%`) and `{secs}` |

**Badge states.** `idle` = idle, arming. `call` = ducking, ducked, paused, releasing. `restore` = restoring, stopping, and any start/stop/restart in progress. `off` = waiting for service, stopped, NO SIGNAL, audio error. A missing state falls back to `idle`. The frame shown is `frames[int(time.monotonic() * fps) % len(frames)]`.

**Badge position.** `offset` goes from the anchor corner of the *frame box* to the sprite's top-left. Negative values overhang outside the frame. The window grows to include the overhang, and transparent pixels there stay see-through. `layer: "below"` draws the sprite *under* the frame, so the opaque rim hides its lower part. That is how the duck sits behind the tub edge and only its tail shows when it dives.

## Artwork

1. PNG, RGBA, **binary alpha** (0 or 255). Partial alpha blends against `#010101` and leaves a dark fringe.
2. Never use the exact colour `#010101` in art. Those pixels would become holes.
3. Author pixel art at 1×. Zoom is applied with `PhotoImage.zoom(z)` (nearest-neighbour, crisp).
4. 9-slice: corners are copied once, and edges and centre are **tiled from their top-left**. Edge art must be uniform along its length or repeat with a period that divides the source middle span. Put decorations (screws, accents) inside the corner cells.
5. `slice` top + bottom must fit the smallest overlay state (header only). Keep `(t+b) × zoom` under about 28 px at 1×.
6. All badge frames in one skin should be the same size, so the window doesn't change size when the state changes.

## Bundled skins

* **duck**: yellow rubber bezel, pond-water panel with a faint ripple tile. Badge (below the frame, top-right): the duck bobs while idle, dives tail-up while Spotify is ducked, and sleeps when the service is gone. Mirror visualizer with a water reflection. Joke status labels (PADDLING, DIVING…, SURFACING IN 2.4s, WAITING FOR BREAD).
* **cyberpunk**: chamfered neon frame (magenta/yellow corner accents, see-through cut corners), scanline tile. A status tag sits on the top edge: cyan when idle, blinking yellow/magenta during a call. Bottom-up bars coloured by height, segmented meters, diamond dots. Font: OCR A Extended (ships with Office), with Cascadia Mono / Consolas as fallbacks.
* **retro**: silver hi-fi faceplate with screws, recessed reflective LCD with dark ink, segmented LCD visualizer and meters, square dots. Power-LED badge in the bezel: green when ready, amber on a call, blinking amber while restoring, dark when off. Has a light `transparent_palette`, because LCD ink is unreadable on wallpaper.
