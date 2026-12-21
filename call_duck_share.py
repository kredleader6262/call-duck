"""
call_duck_share.py - read-only "now playing" HTTP endpoint for Call Duck.

Lets another machine ask what's playing:

    GET http://<this-pc>:47813/now-playing
    Authorization: Bearer <token from call_duck_share.json>

It can only ever report the current track of the apps in "apps" (Spotify by default). There are
no controls, so a leaked token exposes a song title and nothing else.

Optional second route (off unless "viz": true in call_duck_share.json):

    GET http://<this-pc>:47813/viz          (same bearer token)

A Server-Sent Events stream of ~30 spectrum frames/s computed from this PC's real audio output
(call_duck_viz.py). Numbers only - never audio. Frames carry data only while a shared app is
playing and audible and no call is active; otherwise a {"live": false} heartbeat once a second.

Defences, in the order a request meets them:
  1. listener only exists while overlay > Now-playing share > Sharing on is ticked; off = port closed
  2. source IP must be in allow_ips (dropped before the request is even parsed)
  3. 10 bad tokens from an IP in 10 min -> that IP is locked out for 10 min
  4. rate limit per IP (rate_per_min)
  5. bearer token, constant-time compare
  6. only GET /now-playing (and GET /viz when enabled); everything else 404/405
  7. /viz: at most MAX_VIZ_STREAMS at once; a stream ends when sharing goes off, the token is
     regenerated, viz is turned off, or after VIZ_MAX_S (the client just reconnects)
Every request is written to call_duck_share.log (the overlay's Share panel shows it live).

Spotify tracks also carry links.search (a Spotify search URL). If you've linked Spotify
(call_duck_spotify.py), they carry the exact track/album/artist URLs and public album-art URLs too.

Settings: call_duck_share.json (port, bind, token, allow_ips, apps, rate_per_min).
On/off:   "share" in call_duck_settings.json (written by the overlay).
Both the service and the overlay import this module; it is stdlib-only.
"""
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler

import call_duck_spotify as spotify

PATH_NAME = "call_duck_share.json"
LOG_NAME = "call_duck_share.log"
ROUTE = "/now-playing"
VIZ_ROUTE = "/viz"
API_VERSION = 1

DEFAULTS = {
    "port": 47813,
    "bind": "0.0.0.0",
    "token": "",
    "allow_ips": ["127.0.0.1"],     # add the client's IP (setup_share.ps1 does this + the firewall rule)
    "apps": ["Spotify"],            # substring of the app name / media id; ["*"] = any media app
    "rate_per_min": 30,
    "viz": False,                   # serve GET /viz (real-audio spectrum stream)
    "viz_fps": 30,
    "viz_bands": 32,
}
TOKEN_MIN_LEN = 32
LOCKOUT_FAILS = 10
LOCKOUT_S = 600
DENY_LOG_EVERY_S = 60       # log a refused IP at most once a minute (port scans can't flood the log)
MEDIA_STALE_S = 15          # media data older than this = media layer stuck -> 503
MAX_CLIENTS = 8             # concurrent connections; extra ones are closed immediately
REQ_TIMEOUT_S = 5           # per-connection socket timeout (slow / idle clients get dropped)
RETRY_BIND_S = 5
MAX_VIZ_STREAMS = 2         # /viz streams at once
VIZ_MAX_S = 3600            # streams are recycled hourly; clients reconnect
VIZ_AUDIBLE_HOLD_S = 1.5    # shared app's session meter must have shown sound within this
VIZ_GATE_CACHE_S = 0.1


# ---------------- config file (shared with the overlay) ----------------
def new_token():
    return secrets.token_urlsafe(32)          # 43 chars, 256 bits


SERVICE_DEFAULTS = dict(mode="duck", amount=.80, targets="all", visualizer=False, share=False)


def service_settings(data):
    if not isinstance(data, dict):
        raise ValueError("expected a settings object")
    d = {k: data.get(k, v) for k, v in SERVICE_DEFAULTS.items()}
    if d["mode"] not in ("duck", "pause") or d["targets"] not in ("all", "media"):
        raise ValueError("invalid mode or targets")
    if type(d["amount"]) not in (int, float) or not 0.1 <= d["amount"] <= 1:
        raise ValueError("amount must be 0.1 to 1")
    if not all(isinstance(d[k], bool) for k in ("visualizer", "share")):
        raise ValueError("visualizer and share must be boolean")
    d["amount"] = round(d["amount"], 2)
    return d


def _norm(data):
    d = dict(DEFAULTS)
    if not isinstance(data, dict):
        raise ValueError("expected a sharing settings object")
    d.update({k: v for k, v in data.items() if k in d})
    for key in ("allow_ips", "apps"):
        if isinstance(d[key], str):
            d[key] = [d[key]]
        if not isinstance(d[key], list) or not all(isinstance(x, str) for x in d[key]):
            raise ValueError(f"{key} must be a list of strings")
    for k, lo, hi in (("port", 1024, 65535), ("rate_per_min", 1, 600), ("viz_fps", 10, 60), ("viz_bands", 8, 64)):
        if type(d[k]) is not int or not lo <= d[k] <= hi:
            raise ValueError(f"{k} must be an integer from {lo} to {hi}")
    if not isinstance(d["viz"], bool) or not isinstance(d["token"], str):
        raise ValueError("invalid viz or token type")
    if not isinstance(d["bind"], str):
        raise ValueError("bind must be an IPv4 address")
    ipaddress.IPv4Address(d["bind"])
    return d


def load_cfg(path):
    """-> (cfg, error). Missing file = defaults, no error."""
    try:
        return _norm(json.loads(path.read_text("utf-8-sig"))), None   # -sig: tolerate a Notepad BOM
    except FileNotFoundError:
        return _norm({}), None
    except (OSError, ValueError) as e:
        return None, f"{path.name}: {e}"


def save_cfg(path, cfg):
    """Rewrite IN PLACE (not tmp+rename) so a locked-down ACL on the file survives."""
    text = json.dumps({k: cfg[k] for k in DEFAULTS}, indent=2)
    for _ in range(10):
        try:
            with open(path, "r+" if path.exists() else "w", encoding="utf-8") as f:
                f.seek(0)
                f.write(text)
                f.truncate()
            return True
        except OSError:
            time.sleep(0.02)
    return False


def ensure_cfg(path):
    """Create the file / give it a real token if it has none. -> (cfg, error)"""
    cfg, err = load_cfg(path)
    if err:
        return None, err
    if len(cfg["token"]) < TOKEN_MIN_LEN or not path.exists():
        if len(cfg["token"]) < TOKEN_MIN_LEN:
            cfg["token"] = new_token()
        if not save_cfg(path, cfg):
            return None, f"could not write {path.name}"
    return cfg, None


def parse_nets(items):
    nets, bad = [], []
    for s in items:
        try:
            nets.append(ipaddress.ip_network(s.strip(), strict=False))
        except ValueError:
            bad.append(s)
    return nets, bad


def lan_ip():
    """Best guess at this PC's LAN address (no packet is sent: UDP connect just picks a route)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def url_for(cfg):
    host = cfg["bind"] if cfg["bind"] not in ("0.0.0.0", "") else lan_ip()
    return f"http://{host}:{cfg['port']}{ROUTE}"


# ---------------- what gets reported ----------------
def _allowed(item, patterns):
    hay = f"{item.get('app', '')}\n{item.get('aumid', '')}".lower()
    return any(p == "*" or (p and p.lower() in hay) for p in patterns)


def select(items, patterns):
    """The track the share reports: playing beats paused; apps outside `patterns` are invisible."""
    ok = [it for it in items or () if _allowed(it, patterns) and (it.get("title") or it.get("artist"))]
    return next((it for it in ok if it.get("status") == "playing"), None) \
        or next((it for it in ok if it.get("status") == "paused"), None)


def is_spotify(item):
    return "spotify" in f"{item.get('app', '')} {item.get('aumid', '')}".lower()


def pick_track(items, patterns, now=None, linker=None):
    """Build an API response from the current media sessions."""
    now = time.time() if now is None else now
    out = {"v": API_VERSION, "state": "idle",
           "as_of": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    best = select(items, patterns)
    if not best:
        return out
    pos, dur = float(best.get("pos") or 0.0), float(best.get("dur") or 0.0)
    if best["status"] == "playing":
        pos += max(0.0, now - float(best.get("t") or now))
    if dur:
        pos = min(pos, dur)
    out.update(state=best["status"], title=best.get("title") or "", artist=best.get("artist") or "",
               album=best.get("album") or "", app=best.get("app") or "",
               position_s=round(pos, 1), duration_s=round(dur, 1) if dur else None, links=None, art=None)
    if is_spotify(best):
        links = {"spotify": None, "uri": None, "album": None, "artist": None, "exact": False,
                 "search": spotify.search_url(out["title"], out["artist"])}
        hit = linker.lookup(out["title"], out["artist"]) if linker else None
        if hit:
            links.update(spotify=hit["url"], uri=hit["uri"], album=hit["album_url"], artist=hit["artist_url"],
                         exact=bool(hit["url"]))
            out["art"] = hit["art"]
        out["links"] = links
    return out


# ---------------- server ----------------
class _Handler(BaseHTTPRequestHandler):
    server_version = "CallDuck"
    sys_version = ""                 # don't advertise the Python version
    timeout = REQ_TIMEOUT_S

    def log_message(self, fmt, *args):  # silence stderr (pythonw has none); we log ourselves
        pass

    def _reply(self, code, body, what, extra=()):
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except OSError:
            pass
        self.server.owner.record(self.client_address[0], code, what, f"{self.command} {self.path[:60]}")

    def _handle(self):
        sh, ip = self.server.owner, self.client_address[0]
        cfg = sh.cfg
        if sh.locked_out(ip):
            return self._reply(403, {"error": "locked out"}, "locked out (too many bad tokens)")
        if not sh.rate_ok(ip, cfg["rate_per_min"]):
            return self._reply(429, {"error": "rate limited"}, "rate limited", (("Retry-After", "60"),))
        auth = self.headers.get("Authorization", "")
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not given or not hmac.compare_digest(given.encode(), cfg["token"].encode()):
            sh.auth_failed(ip)
            return self._reply(401, {"error": "unauthorized"}, "bad or missing token",
                               (("WWW-Authenticate", 'Bearer realm="call-duck"'),))
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == VIZ_ROUTE and cfg["viz"]:
            if self.command != "GET":
                return self._reply(405, {"error": "method not allowed"}, "wrong method", (("Allow", "GET"),))
            return self._stream_viz(cfg["token"])
        if path != ROUTE:
            return self._reply(404, {"error": "not found"}, "unknown path")
        if self.command not in ("GET", "HEAD"):
            return self._reply(405, {"error": "method not allowed"}, "wrong method", (("Allow", "GET"),))
        items, updated, err = sh.provider()
        if items is None or (updated and time.time() - updated > MEDIA_STALE_S):
            return self._reply(503, {"v": API_VERSION, "error": "media unavailable"},
                               f"media unavailable ({err or 'stale'})", (("Retry-After", "10"),))
        body = pick_track(items, cfg["apps"], linker=sh.spotify)
        what = body["state"] if body["state"] == "idle" else \
            f"{body['state']}: {body.get('artist', '')} - {body.get('title', '')}".strip()
        if body.get("links"):
            what += "  [exact link" + (" + art]" if body.get("art") else "]") if body["links"]["exact"] \
                else "  [search link]"
        self._reply(200, body, what)

    def _stream_viz(self, token):
        sh, ip, srv = self.server.owner, self.client_address[0], self.server
        an = sh.viz
        if not an.available:
            return self._reply(503, {"v": API_VERSION, "error": "viz unavailable: numpy not installed"},
                               "viz unavailable (numpy missing)", (("Retry-After", "60"),))
        kick = sh.viz_open(ip)
        if kick is None:
            return self._reply(503, {"v": API_VERSION, "error": "too many viz streams"},
                               "viz refused (stream limit)", (("Retry-After", "10"),))
        self.close_connection = True
        an.subscribe()
        t0, frames, seq = time.monotonic(), 0, an.current_seq()      # fresh frames only
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            sh.record(ip, 200, "viz stream opened", "")
            self.wfile.write(b"retry: 3000\n\n")
            sent_meta = None
            while True:
                c = sh.cfg
                if sh._srv is not srv or c["token"] != token or not c["viz"] or kick.is_set() \
                        or time.monotonic() - t0 > VIZ_MAX_S:
                    break
                f = an.wait(seq, 1.0)
                if f is None:
                    self.wfile.write(b": ping\n\n")
                else:
                    seq, payload, meta = f
                    if meta is not None and meta is not sent_meta:
                        sent_meta = meta
                        self.wfile.write(b"event: meta\ndata: " +
                                         json.dumps(dict(meta, v=API_VERSION), separators=(",", ":")).encode() + b"\n\n")
                    self.wfile.write(payload)
                    frames += 1
                self.wfile.flush()
        except OSError:
            pass
        finally:
            an.unsubscribe()
            sh.viz_close(kick)
            sh.flog.info("%-15s  ---  viz stream closed after %ds, %d frames", ip, time.monotonic() - t0, frames)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _handle


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows: SO_REUSEADDR would let another process bind the same port and steal requests, so
    # it stays off there. Elsewhere it only means "don't wait out TIME_WAIT" after a toggle.
    allow_reuse_address = os.name != "nt"

    def __init__(self, addr, owner):
        self.owner = owner
        self._slots = threading.BoundedSemaphore(MAX_CLIENTS)
        super().__init__(addr, _Handler)

    def verify_request(self, request, client_address):
        ip = client_address[0]
        if not self.owner.ip_ok(ip):
            self.owner.refused(ip)
            return False
        if not self._slots.acquire(blocking=False):
            return False
        return True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        pass                         # broken connections aren't worth a traceback


class ShareServer:
    """Owned by the service. Call update(enabled) every loop pass; it starts/stops the listener
    and hot-reloads call_duck_share.json. provider() -> (items | None, updated_epoch, err)."""

    def __init__(self, base_dir, provider, log=None):
        self.path = base_dir / PATH_NAME
        self.provider = provider
        self.log = log or logging.getLogger("call_duck")
        self.flog = logging.getLogger("call_duck.share")
        self.flog.propagate = False
        if not self.flog.handlers:
            h = RotatingFileHandler(base_dir / LOG_NAME, maxBytes=256_000, backupCount=1, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S"))
            self.flog.addHandler(h)
            self.flog.setLevel(logging.INFO)
        self.cfg = _norm({})
        self.nets = []
        self.err = None
        self._mtime = None
        self._next_cfg_check = 0.0
        self._next_bind = 0.0
        self._srv = None
        self._thread = None
        self._lock = threading.Lock()
        self._hits = {}              # ip -> deque of request times (rate limit)
        self._fails = {}             # ip -> deque of bad-token times
        self._denied_logged = {}     # ip -> last time a refusal was logged
        self.stats = {"ok": 0, "denied": 0, "last": None}
        self._url = (None, 0.0)      # (url, monotonic time) - status() runs 4x/s, LAN IP lookup doesn't need to
        self.spotify = spotify.SpotifyLinker(base_dir, self.log)
        from call_duck_viz import Analyzer  # keep numpy out of the overlay and media worker
        self.viz = Analyzer(self.viz_gate, self.log)
        self._viz_streams = {}       # kick Event -> client ip
        self._call_busy = False
        self._audible_at = -1e9
        self._gate_cache = (None, -1e9)

    # --- config ---
    def _reload(self, force=False):
        now = time.monotonic()
        if not force and now < self._next_cfg_check:
            return
        self._next_cfg_check = now + 1.0
        try:
            mt = self.path.stat().st_mtime_ns
        except OSError:
            mt = None
        if mt is not None and mt == self._mtime and not force:
            return
        cfg, err = ensure_cfg(self.path)
        if err:                      # half-written file etc: keep the old config, retry next second
            self.err = err
            return
        try:
            self._mtime = self.path.stat().st_mtime_ns
        except OSError:
            self._mtime = None
        nets, bad = parse_nets(cfg["allow_ips"])
        old = self.cfg
        self.cfg, self.nets = cfg, nets
        self.err = f"ignored bad allow_ips entries: {', '.join(bad)}" if bad else None
        if (old["bind"], old["port"]) != (cfg["bind"], cfg["port"]):
            self._url = (None, 0.0)
            if self._srv:
                self._stop("listen address changed")
        self.viz.configure(cfg["viz_fps"], cfg["viz_bands"])   # applies on the next capture start
        if old != cfg:
            self.log.info("share config: port=%s bind=%s allow=%s apps=%s rate=%s/min viz=%s",
                          cfg["port"], cfg["bind"], cfg["allow_ips"], cfg["apps"], cfg["rate_per_min"],
                          cfg["viz"])

    # --- lifecycle ---
    def update(self, enabled):
        self._reload()
        if enabled and self.cfg["token"] and self._srv is None and time.monotonic() >= self._next_bind:
            self._start()
        elif not enabled and self._srv is not None:
            self._stop("turned off")
        if self._srv is not None:    # Spotify lookups only while sharing, only on track changes
            try:
                items, _, _ = self.provider()
                best = select(items, self.cfg["apps"])
                if best and is_spotify(best):
                    self.spotify.observe(best.get("title"), best.get("artist"))
            except Exception as e:   # never let link lookups disturb the service loop
                self.log.warning("spotify observe: %r", e)

    def _start(self):
        addr = (self.cfg["bind"], self.cfg["port"])
        try:
            srv = _Server(addr, self)
        except OSError as e:
            self.err = f"share: can't listen on {addr[0]}:{addr[1]} ({e.strerror or e})"
            self._next_bind = time.monotonic() + RETRY_BIND_S
            self.log.warning(self.err)
            return
        self._srv = srv
        self._thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                                        name="share", daemon=True)
        self._thread.start()
        self.err = None
        self.log.info("share ON: listening on %s:%s", *addr)
        self.flog.info("-- sharing ON  (%s:%s, allowed: %s, apps: %s)", addr[0], addr[1],
                       ", ".join(self.cfg["allow_ips"]), ", ".join(self.cfg["apps"]))

    def _stop(self, why):
        srv, self._srv = self._srv, None
        if srv is None:
            return
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        self.log.info("share OFF (%s)", why)
        self.flog.info("-- sharing OFF (%s)", why)

    def stop(self):
        self._stop("service stopping")

    # --- viz (spectrum stream) ---
    def app_match(self, *names):
        """True if a session name/exe belongs to a shared app (same rule as the now-playing filter)."""
        hay = "\n".join(str(n or "") for n in names).lower()
        return any(p == "*" or (p and p.lower() in hay) for p in self.cfg["apps"])

    def note_audio(self, call_busy, app_peak):
        """Service loop, every poll: is a call ringing/active, and is a shared app's session audible."""
        if bool(call_busy) != self._call_busy:
            self._gate_cache = (None, -1e9)          # re-evaluate the gate right away
        self._call_busy = bool(call_busy)
        if app_peak > 0.002:
            self._audible_at = time.monotonic()

    def viz_gate(self):
        """None = frames may carry spectrum data; else why not. Called by the capture thread."""
        now = time.monotonic()
        why, at = self._gate_cache
        if now - at < VIZ_GATE_CACHE_S:
            return why
        why = self._viz_gate()
        self._gate_cache = (why, now)
        return why

    def _viz_gate(self):
        if self._call_busy:
            return "call"
        items, updated, _ = self.provider()
        if items is None or (updated and time.time() - updated > MEDIA_STALE_S):
            return "media unavailable"
        best = select(items, self.cfg["apps"])
        if not best or best.get("status") != "playing":
            return "not playing"
        if time.monotonic() - self._audible_at > VIZ_AUDIBLE_HOLD_S:
            return "silent"
        return None

    def viz_open(self, ip):
        """-> kick Event for the new stream, or None if at the limit. A new stream from an IP
        replaces that IP's older ones (a reconnecting client never waits on its own dead socket)."""
        with self._lock:
            for ev, who in list(self._viz_streams.items()):
                if who == ip:
                    ev.set()
                    del self._viz_streams[ev]
            if len(self._viz_streams) >= MAX_VIZ_STREAMS:
                return None
            ev = threading.Event()
            self._viz_streams[ev] = ip
            return ev

    def viz_close(self, ev):
        with self._lock:
            self._viz_streams.pop(ev, None)

    # --- checks (called from handler threads) ---
    def ip_ok(self, ip):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return any(a in n for n in self.nets)

    def refused(self, ip):
        now = time.monotonic()
        with self._lock:
            self.stats["denied"] += 1
            last = self._denied_logged.get(ip, -1e9)
            if now - last < DENY_LOG_EVERY_S:
                return
            self._denied_logged[ip] = now
            if len(self._denied_logged) > 1000:
                self._denied_logged.clear()
        self.flog.info("%-15s  ---  refused: IP not in allow_ips (repeats hidden for %ds)", ip, DENY_LOG_EVERY_S)

    def _window(self, table, ip, span, now):
        with self._lock:
            q = table.setdefault(ip, deque())
            while q and now - q[0] > span:
                q.popleft()
            if len(table) > 1000:    # don't let lots of IPs grow memory
                for k in [k for k, v in table.items() if not v]:
                    del table[k]
            return q

    def rate_ok(self, ip, per_min):
        now = time.monotonic()
        q = self._window(self._hits, ip, 60.0, now)
        with self._lock:
            if len(q) >= per_min:
                return False
            q.append(now)
            return True

    def auth_failed(self, ip):
        now = time.monotonic()
        q = self._window(self._fails, ip, LOCKOUT_S, now)
        with self._lock:
            q.append(now)

    def locked_out(self, ip):
        return len(self._window(self._fails, ip, LOCKOUT_S, time.monotonic())) >= LOCKOUT_FAILS

    def record(self, ip, code, what, req):
        with self._lock:
            self.stats["ok" if code == 200 else "denied"] += 1
            self.stats["last"] = {"t": time.time(), "ip": ip, "code": code, "what": what}
        self.flog.info("%-15s  %d  %s%s", ip, code, what, "" if code == 200 else f"  [{req}]")

    def status(self):
        on, now = self._srv is not None, time.monotonic()
        url, at = self._url
        if url is None or now - at > 30 or f":{self.cfg['port']}/" not in url:
            url = url_for(self.cfg)
            self._url = (url, now)
        return {"on": on, "listen": f"{self.cfg['bind']}:{self.cfg['port']}" if on else None,
                "url": url, "err": self.err, "ok": self.stats["ok"],
                "denied": self.stats["denied"], "last": self.stats["last"], "spotify": self.spotify.status(),
                "viz": {"enabled": self.cfg["viz"], "streams": len(self._viz_streams),
                        "err": self.viz.err if self.viz.available else "numpy not installed"}}
