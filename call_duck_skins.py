"""
call_duck_skins.py - Skin loader, validation and 9-slice compositor for call_duck_overlay.py.

A skin is a folder skins/<id>/ with skin.json (+ optional PNGs). skin.json is deep-merged
over the built-in CLASSIC dict, validated up front (bad colours would otherwise raise inside
the render loop), and any failure falls back to Classic with a readable reason.
Pure tkinter: Tk 8.6 loads PNGs natively and `photo copy -to` tiles regions, so no Pillow.
"""
import json
import ctypes
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont

SKINS_DIR = Path(__file__).resolve().parent / "skins"

CLASSIC = {
    "schema": 1,
    "name": "Classic",
    "title": "CALL DUCK",
    "font": {"family": ["Consolas"], "file": None, "title_bold": True},
    "pixel_zoom": "auto",
    "palette": {
        "panel": "#111111", "fg": "#E6E6E6", "dim": "#7A7A7A", "title": "#7A7A7A",
        "ok": "#3CCB6B", "warn": "#FFB020", "err": "#FF5A5A", "info": "#5AB0FF",
        "track": "#3A3A3A", "shadow": "#000000",
    },
    "transparent_palette": {},
    "frame": None,
    "badge": None,
    "glyphs": {"dot": "circle", "playing": "▶", "paused": "‖", "stopped": "■",
               "note": "♪", "restore": "←"},
    "visualizer": {
        "style": "mirror", "bar": 0.34, "gap": 0.17, "height": 1.6, "segments": 6,
        "reflection": 0, "centerline": "track",
        "colors": {"idle": "ok", "call": "warn", "off": "dim"},
    },
    "meter": {"style": "solid", "height": 0.4, "segment": 3, "gap": 1},
    "labels": {
        "idle": "IDLE", "arming": "CALL…", "ducking": "FADING DOWN", "ducked": "DUCKED -{pct}",
        "muted": "MUTED", "muted_paused": "MUTED + PAUSED", "paused_for_call": "PAUSED FOR CALL",
        "on_call": "ON CALL", "releasing": "RESTORE IN {secs}s", "restoring": "RESTORING",
        "stopping": "STOPPING…", "error": "AUDIO ERROR", "no_signal": "NO SIGNAL {secs}s",
        "waiting": "WAITING FOR SERVICE", "stopped": "SERVICE STOPPED", "starting": "STARTING…",
        "restarting": "RESTARTING…", "not_running": "not running",
        "nothing_playing": "nothing playing", "share": "SHARE",
        "toast_amount": "DUCK -{pct}", "toast_mute": "DUCK 100% \u00b7 MUTE + PAUSE",
        "toast_pause_mode": "(pause mode - applies in duck mode)",
    },
}

PALETTE_KEYS = ("panel", "fg", "dim", "title", "ok", "warn", "err", "info", "track", "shadow")
BADGE_STATES = ("idle", "call", "restore", "off")
FRAME_CACHE_MAX = 8
FR_PRIVATE = 0x10


class SkinError(Exception):
    pass


# ---------------- discovery / helpers ----------------
def list_skins():
    out = [("classic", "Classic (built-in)")]
    if SKINS_DIR.is_dir():
        for d in sorted(p for p in SKINS_DIR.iterdir() if p.is_dir()):
            f = d / "skin.json"
            if f.is_file():
                try:
                    data = json.loads(f.read_text("utf-8"))
                    out.append((d.name, (data.get("name") if isinstance(data, dict) else None) or d.name))
                except (OSError, ValueError):
                    out.append((d.name, f"{d.name} (broken)"))
    return out


def merge(base, over):
    """Deep-merge dicts; lists and scalars in `over` replace."""
    out = dict(base)
    for k, v in over.items():
        out[k] = merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def mix(a, b, t):
    """Blend hex colour a toward b by t (0..1)."""
    pa = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    pb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(pa, pb))


def load_font_file(path):
    """Register a TTF/OTF for this process only (call before resolving families)."""
    try:
        return ctypes.windll.gdi32.AddFontResourceExW(str(path), FR_PRIVATE, 0) > 0
    except Exception:
        return False


def pick_family(root, families):
    """First installed family wins (Tk silently substitutes missing ones, so compare)."""
    for fam in families:
        try:
            if tkfont.Font(root=root, family=fam, size=10).actual("family").lower() == fam.lower():
                return fam
        except tk.TclError:
            continue
    return "Consolas"


def nine_slice(master, src, W, H, l, t, r, b):
    """src is already zoomed; l,t,r,b already multiplied by zoom. Edges/centre are tiled."""
    sw, sh = src.width(), src.height()
    l, r = min(l, W // 2), min(r, W - min(l, W // 2))
    t, b = min(t, H // 2), min(b, H - min(t, H // 2))
    dst = tk.PhotoImage(master=master, width=W, height=H)

    def cp(sx0, sy0, sx1, sy1, dx0, dy0, dx1, dy1):
        if sx1 > sx0 and sy1 > sy0 and dx1 > dx0 and dy1 > dy0:
            # -to with 4 coords tiles the source region to fill the target (Tk photo copy)
            dst.tk.call(str(dst), "copy", str(src), "-from", sx0, sy0, sx1, sy1,
                        "-to", dx0, dy0, dx1, dy1)

    cp(0, 0, l, t,              0, 0, l, t)                 # corners
    cp(sw - r, 0, sw, t,        W - r, 0, W, t)
    cp(0, sh - b, l, sh,        0, H - b, l, H)
    cp(sw - r, sh - b, sw, sh,  W - r, H - b, W, H)
    cp(l, 0, sw - r, t,         l, 0, W - r, t)             # edges (tiled)
    cp(l, sh - b, sw - r, sh,   l, H - b, W - r, H)
    cp(0, t, l, sh - b,         0, t, l, H - b)
    cp(sw - r, t, sw, sh - b,   W - r, t, W, H - b)
    cp(l, t, sw - r, sh - b,    l, t, W - r, H - b)         # centre (tiled)
    return dst


# ---------------- validation ----------------
def _req(cond, msg):
    if not cond:
        raise SkinError(msg)


def _ints(v, n, name, minimum=None):
    _req(isinstance(v, list) and len(v) == n and all(isinstance(x, int) and not isinstance(x, bool) for x in v),
         f"{name} must be a list of {n} integers")
    if minimum is not None:
        _req(all(x >= minimum for x in v), f"{name} values must be >= {minimum}")


def _num(v, name, lo=None, hi=None):
    _req(isinstance(v, (int, float)) and not isinstance(v, bool), f"{name} must be a number")
    _req(lo is None or v >= lo, f"{name} must be >= {lo}")
    _req(hi is None or v <= hi, f"{name} must be <= {hi}")


def validate_structure(d):
    _req(isinstance(d.get("title"), str), "title must be text")
    fam = d["font"].get("family")
    _req(isinstance(fam, (str, list)) and fam, "font.family must be a name or a list of names")
    pz = d["pixel_zoom"]
    _req(pz == "auto" or (isinstance(pz, int) and not isinstance(pz, bool) and 1 <= pz <= 8),
         "pixel_zoom must be \"auto\" or 1-8")
    _req(isinstance(d["palette"], dict) and isinstance(d["transparent_palette"] or {}, dict),
         "palette / transparent_palette must be objects")
    g = d["glyphs"]
    _req(g.get("dot") in ("circle", "square", "diamond"), "glyphs.dot must be circle, square or diamond")
    for k in ("playing", "paused", "stopped", "note", "restore"):
        _req(isinstance(g.get(k), str), f"glyphs.{k} must be text")
    v = d["visualizer"]
    _req(v.get("style") in ("mirror", "bars", "blocks"), "visualizer.style must be mirror, bars or blocks")
    _num(v.get("bar"), "visualizer.bar", 0.01, 4)
    _num(v.get("gap"), "visualizer.gap", 0, 4)
    _num(v.get("height"), "visualizer.height", 0.5, 6)
    _req(isinstance(v.get("segments"), int) and 1 <= v["segments"] <= 32, "visualizer.segments must be 1-32")
    _num(v.get("reflection"), "visualizer.reflection", 0, 1)
    _req(isinstance(v.get("colors"), dict), "visualizer.colors must be an object")
    mt = d["meter"]
    _req(mt.get("style") in ("solid", "segments"), "meter.style must be solid or segments")
    _num(mt.get("height"), "meter.height", 0.1, 1.5)
    _req(isinstance(mt.get("segment"), int) and mt["segment"] >= 1, "meter.segment must be an integer >= 1")
    _req(isinstance(mt.get("gap"), int) and mt["gap"] >= 0, "meter.gap must be an integer >= 0")
    _req(isinstance(d["labels"], dict) and all(isinstance(x, str) for x in d["labels"].values()),
         "labels must map ids to text")
    fr = d["frame"]
    if fr is not None:
        _req(isinstance(fr, dict) and isinstance(fr.get("image"), str), "frame.image must be a file name")
        _ints(fr.get("slice"), 4, "frame.slice", 0)
        _ints(fr.get("inset"), 4, "frame.inset", 0)
    bd = d["badge"]
    if bd is not None:
        _req(isinstance(bd, dict), "badge must be an object or null")
        _req(bd.get("anchor") in ("ne", "nw", "se", "sw"), "badge.anchor must be ne, nw, se or sw")
        _ints(bd.get("offset"), 2, "badge.offset")
        _req(bd.get("layer", "above") in ("above", "below"), "badge.layer must be above or below")
        _num(bd.get("fps", 2), "badge.fps", 0.1, 60)
        st = bd.get("states")
        _req(isinstance(st, dict) and st, "badge.states must be an object")
        for k, lst in st.items():
            _req(isinstance(lst, list) and lst and all(isinstance(x, str) for x in lst),
                 f"badge.states.{k} must be a non-empty list of file names")


# ---------------- skin ----------------
class Skin:
    def __init__(self, root, sid, data, folder):
        self.root, self.id, self.d, self.folder = root, sid, data, folder
        self.name = data["name"]
        self.title = data["title"]
        self.glyphs = data["glyphs"]
        self.vis = data["visualizer"]
        self.meter = data["meter"]
        self.labels = data["labels"]
        self.title_bold = bool(data["font"].get("title_bold", True))
        fam = data["font"]["family"]
        self.families = [fam] if isinstance(fam, str) else list(fam)
        bd = data["badge"] or {}
        self.badge_layer = bd.get("layer", "above")
        self.zoom = None
        self.frame = None            # {"slice_px", "inset_px"} once zoomed (None = no frame)
        self.colors = {}
        self.vis_colors, self.vis_lower = {}, {}
        self.centerline = None
        # Python references to every PhotoImage, or Tk blanks them
        self._raw_frame, self._frame_src = None, None
        self._raw_badges, self._badges = {}, {}
        self._frame_cache = {}
        self._family = None

    # ----- loading -----
    def _png(self, name):
        path = (self.folder / name).resolve()
        _req(self.folder is not None and path.parent == self.folder.resolve(),
             f"{name}: images must sit directly in the skin folder")
        _req(path.is_file(), f"{name} not found")
        try:
            return tk.PhotoImage(master=self.root, file=str(path))
        except tk.TclError as e:
            raise SkinError(f"{name}: {e}")

    def prepare(self):
        """Validate everything that could otherwise fail mid-render. Raises SkinError/TclError."""
        validate_structure(self.d)
        fr = self.d["frame"]
        if fr:
            self._raw_frame = self._png(fr["image"])
            l, t, r, b = fr["slice"]
            _req(l + r < self._raw_frame.width() and t + b < self._raw_frame.height(),
                 "frame.slice leaves no middle span in the frame image")
        bd = self.d["badge"]
        if bd:
            cache = {}
            for st, names in bd["states"].items():
                self._raw_badges[st] = [cache.setdefault(n, self._png(n)) for n in names]
        if self.d["font"].get("file") and self.folder is not None:
            load_font_file((self.folder / self.d["font"]["file"]).resolve())
        self.set_zoom(16)
        self.set_mode(True)    # resolves + validates transparent_palette too
        self.set_mode(False)

    def family(self):
        if self._family is None:
            self._family = pick_family(self.root, self.families)
        return self._family

    # ----- zoom / mode -----
    def set_zoom(self, linespace):
        pz = self.d["pixel_zoom"]
        z = max(1, round(linespace / 16)) if pz == "auto" else int(pz)
        if z == self.zoom:
            return
        self.zoom = z
        self._frame_src = self._raw_frame.zoom(z) if self._raw_frame else None
        zcache = {}
        self._badges = {st: [zcache.setdefault(id(im), im.zoom(z)) for im in lst]
                        for st, lst in self._raw_badges.items()}
        fr = self.d["frame"]
        self.frame = ({"slice_px": [v * z for v in fr["slice"]], "inset_px": [v * z for v in fr["inset"]]}
                      if fr and self._frame_src else None)
        self._frame_cache.clear()

    def _hex(self, c):
        r, g, b = self.root.winfo_rgb(c)      # raises TclError on a bad colour
        return "#%02x%02x%02x" % (r >> 8, g >> 8, b >> 8)

    def col(self, v):
        """Palette token or colour -> hex."""
        if v in self.colors:
            return self.colors[v]
        _req(isinstance(v, str), f"bad colour {v!r}")
        return self._hex(v)

    def set_mode(self, transparent):
        pal = dict(self.d["palette"])
        if transparent:
            pal.update(self.d.get("transparent_palette") or {})
        missing = [k for k in PALETTE_KEYS if k not in pal]
        _req(not missing, f"palette is missing {', '.join(missing)}")
        try:
            self.colors = {k: self._hex(v) for k, v in pal.items()}
        except tk.TclError as e:
            raise SkinError(f"palette: {e}")
        V = self.vis
        refl = V.get("reflection") or 0
        try:
            for st in ("idle", "call", "off"):
                spec = V["colors"].get(st, V["colors"].get("idle", "ok"))
                lst = [self.col(x) for x in (spec if isinstance(spec, list) else [spec])]
                _req(lst, f"visualizer.colors.{st} is empty")
                self.vis_colors[st] = lst
                self.vis_lower[st] = ([mix(c, self.colors["panel"], refl) for c in lst]
                                      if refl > 0 and not transparent and V["style"] == "mirror" else None)
            self.centerline = self.col(V["centerline"]) if V.get("centerline") else None
        except tk.TclError as e:
            raise SkinError(f"visualizer colours: {e}")

    # ----- runtime -----
    def label(self, key, **kw):
        default = CLASSIC["labels"].get(key, key.upper())
        try:
            return self.labels.get(key, default).format(**kw)
        except (KeyError, IndexError, ValueError):
            return default.format(**kw)

    def frame_image(self, W, H):
        key = (W, H, self.zoom)
        img = self._frame_cache.get(key)
        if img is None:
            l, t, r, b = self.frame["slice_px"]
            img = nine_slice(self.root, self._frame_src, W, H, l, t, r, b)
            if len(self._frame_cache) >= FRAME_CACHE_MAX:
                self._frame_cache.pop(next(iter(self._frame_cache)))
            self._frame_cache[key] = img
        return img

    def badge(self, state, now, FW, FH):
        """(img, x, y) relative to the frame box, or None."""
        bd = self.d["badge"]
        frames = self._badges.get(state) or self._badges.get("idle")
        if not bd or not frames:
            return None
        img = frames[int(now * bd.get("fps", 2)) % len(frames)]
        a, (ox, oy) = bd["anchor"], bd["offset"]
        ax = FW if a[1] == "e" else 0
        ay = FH if a[0] == "s" else 0
        return img, ax + ox * self.zoom, ay + oy * self.zoom


def load(root, skin_id):
    """-> (Skin, error_or_None). Never raises; broken skins fall back to Classic."""
    classic = Skin(root, "classic", CLASSIC, None)
    classic.prepare()
    if not skin_id or skin_id == "classic":
        return classic, None
    folder = SKINS_DIR / skin_id
    try:
        f = folder / "skin.json"
        _req(f.is_file(), "skin.json not found")
        data = json.loads(f.read_text("utf-8"))
        _req(isinstance(data, dict), "skin.json must be an object")
        _req(data.get("schema") == 1, f"unsupported schema {data.get('schema')!r}")
        sk = Skin(root, skin_id, merge(CLASSIC, data), folder)
        sk.prepare()
        return sk, None
    except (SkinError, OSError, ValueError, TypeError, KeyError, AttributeError, tk.TclError) as e:
        reason = str(e) if isinstance(e, SkinError) else f"{type(e).__name__}: {e}"
        return classic, f"skin '{skin_id}': {reason}"
