"""
call_duck_spotify.py - optional Spotify link for the now-playing share: exact track URLs + album art.

Without it, the share still sends a Spotify *search* link built from title + artist.
With it, when the shared Spotify track changes, Call Duck asks Spotify's Web API what your
account is playing (GET /me/player/currently-playing, scope user-read-currently-playing), and,
only if that matches the title/artist Windows shows for Spotify on this PC, adds:
track / album / artist URLs, the spotify: URI, and public album-art URLs (i.scdn.co).

  - One API call per track change (retried at most twice while Spotify catches up), never per
    client request, and only while sharing is on.
  - The match check means it never reveals anything this PC isn't already showing (e.g. your
    phone playing something else while the desktop app is paused).
  - Auth: Authorization Code + PKCE (no client secret stored). The refresh token in
    call_duck_spotify.json can only read what's currently playing.

One-time setup (needs a Spotify Premium account: Spotify requires it for developer apps):
  1. https://developer.spotify.com/dashboard > Create app. Redirect URI:
     http://127.0.0.1:47814/callback   (APIs: Web API). Copy the Client ID.
  2. .venv\\Scripts\\python.exe call_duck_spotify.py login     (or the Share panel's "Link Spotify")
Unlink: python call_duck_spotify.py logout  (and remove the app's access at spotify.com/account/apps)
Check:  python call_duck_spotify.py status
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

FILE_NAME = "call_duck_spotify.json"
REDIRECT_PORT = 47814
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPE = "user-read-currently-playing"
ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
RETRY_DELAYS = (1.5, 4.0, 10.0)   # after a track change: Spotify's API can lag the desktop app a few s
CACHE_MAX = 64
HTTP_TIMEOUT = 8
LOGIN_TIMEOUT_S = 300


# ---------------- helpers (pure, tested) ----------------
def search_url(title, artist):
    q = f"{artist} {title}".strip()
    return "https://open.spotify.com/search/" + urllib.parse.quote(q, safe="") if q else None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


def same_track(title, artist, api_name, api_artists):
    """Desktop (SMTC) title/artist vs the API's track. Tolerant of punctuation/accents/suffixes."""
    def base(value):
        # Strip only explicit, recognized edition or guest credits.
        return norm(re.sub(r"\s*(?:[-–—]\s*|[\[(])(?:\d{4}\s+)?(?:remaster(?:ed)?(?:\s+\d{4})?|feat\.?\s+[^)\]]+)[)\]]?$",
                           "", value or "", flags=re.I))
    local = base(title)
    if not local or local != base(api_name):
        return False
    artists = {norm(artist), *(norm(x) for x in re.split(r"\s*(?:,|;|\bfeat\b\.?)\s*", artist or "", flags=re.I))}
    return any(norm(name) in artists - {""} for name in api_artists)


def extract(j):
    """currently-playing JSON -> our link/art dict, or None (nothing / ad / unknown type)."""
    item = (j or {}).get("item") or {}
    kind = item.get("type")
    if kind == "track":
        album = item.get("album") or {}
        artists = item.get("artists") or []
        images = album.get("images") or []
        names = [a.get("name", "") for a in artists]
        album_url = (album.get("external_urls") or {}).get("spotify")
        artist_url = ((artists[0] if artists else {}).get("external_urls") or {}).get("spotify")
    elif kind == "episode":
        show = item.get("show") or {}
        images = item.get("images") or show.get("images") or []
        names = [show.get("name", "")]
        album_url = (show.get("external_urls") or {}).get("spotify")
        artist_url = None
    else:
        return None
    sized = sorted((i for i in images if i.get("url")), key=lambda i: i.get("width") or 0, reverse=True)
    art = None
    if sized:
        mid = min(sized, key=lambda i: abs((i.get("width") or 0) - 300))
        art = {"large": sized[0]["url"], "medium": mid["url"], "small": sized[-1]["url"],
               "width": sized[0].get("width"), "height": sized[0].get("height")}
    return {"name": item.get("name", ""), "artists": names, "kind": kind,
            "url": (item.get("external_urls") or {}).get("spotify"), "uri": item.get("uri"),
            "album_url": album_url, "artist_url": artist_url, "art": art}


# ---------------- token file ----------------
def _path(base_dir):
    return Path(base_dir) / FILE_NAME


def load_link(base_dir):
    try:
        d = json.loads(_path(base_dir).read_text("utf-8-sig"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_link(base_dir, data):
    """In place (keeps a locked-down ACL), then best-effort lock it to this user on Windows."""
    p = _path(base_dir)
    new = not p.exists()
    with open(p, "r+" if not new else "w", encoding="utf-8") as f:
        f.seek(0)
        f.write(json.dumps(data, indent=2))
        f.truncate()
    if new and os.name == "nt":
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
        try:
            subprocess.run(["icacls", str(p), "/inheritance:r", "/grant:r", f"{user}:(M)",
                            "*S-1-5-18:(F)", "*S-1-5-32-544:(F)"], capture_output=True, timeout=15,
                           creationflags=0x08000000)
        except (OSError, subprocess.SubprocessError):
            pass


# ---------------- HTTP ----------------
class ApiError(Exception):
    def __init__(self, status, msg, retry_after=None):
        super().__init__(msg)
        self.status, self.retry_after = status, retry_after


def _http(method, url, data=None, headers=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read() or b"{}")
        except ValueError:
            j = {}
        err = j.get("error")
        msg = (err.get("message") if isinstance(err, dict) else
               f"{err}: {j.get('error_description', '')}" if err else e.reason)
        ra = e.headers.get("Retry-After") if e.headers else None
        raise ApiError(e.code, str(msg), int(ra) if ra and ra.isdigit() else None)
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise ApiError(0, f"network: {getattr(e, 'reason', e)}")


def refresh_access(link):
    """-> (access_token, expires_in, maybe-new refresh_token). Raises ApiError."""
    _, j = _http("POST", f"{ACCOUNTS}/api/token", {"grant_type": "refresh_token",
                 "refresh_token": link["refresh_token"], "client_id": link["client_id"]})
    return j["access_token"], int(j.get("expires_in", 3600)), j.get("refresh_token")


def currently_playing(access):
    """-> dict or None (204 = nothing playing / private session)."""
    status, j = _http("GET", f"{API}/me/player/currently-playing?additional_types=track,episode",
                      headers={"Authorization": f"Bearer {access}"})
    return j if status == 200 else None


# ---------------- linker (used by the share server) ----------------
class SpotifyLinker:
    """observe(title, artist) on every loop pass (cheap); lookup(title, artist) from request
    threads. A worker thread does at most len(RETRY_DELAYS) API calls per track change."""

    def __init__(self, base_dir, log=None):
        self.base = Path(base_dir)
        self.log = log or logging.getLogger("call_duck")
        self.link = {}
        self.err = None
        self._mtime = None
        self._next_load = 0.0
        self._access = (None, 0.0)          # (token, monotonic expiry)
        self._cache = {}                    # key -> result dict | None (no match)
        self._generation = 0
        self._want = None                   # latest key to resolve
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._backoff_until = 0.0
        self._dead = False                  # Spotify rejected the link: stop until the file changes
        self._thread = None

    @property
    def linked(self):
        return bool(self.link.get("refresh_token") and self.link.get("client_id")) and not self._dead

    def _load(self):
        now = time.monotonic()
        if now < self._next_load:
            return
        self._next_load = now + 2.0
        try:
            mt = _path(self.base).stat().st_mtime_ns
        except OSError:
            mt = None
        if mt == self._mtime:
            return
        self._mtime = mt
        self.link = load_link(self.base) if mt else {}
        self._access = (None, 0.0)
        self.err = None
        self._dead = False
        with self._lock:
            self._generation += 1
            self._cache.clear()
            self._want = None
            self._backoff_until = 0

    def status(self):
        self._load()
        return {"linked": self.linked, "err": self.err}

    def observe(self, title, artist):
        self._load()
        if not self.linked or not (title or artist):
            return
        key = (title or "", artist or "")
        with self._lock:
            if key in self._cache or key == self._want:
                return
            self._want = key
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="spotify", daemon=True)
            self._thread.start()
        self._wake.set()

    def lookup(self, title, artist):
        with self._lock:
            return self._cache.get((title or "", artist or "")) if self.linked else None

    # --- worker ---
    def _token(self):
        tok, exp = self._access
        if tok and time.monotonic() < exp - 60:
            return tok
        link = self.link
        tok, ttl, new_rt = refresh_access(link)
        if link is not self.link or not _path(self.base).exists():
            raise ApiError(0, "Spotify account changed")
        self._access = (tok, time.monotonic() + ttl)
        if new_rt and new_rt != self.link.get("refresh_token"):
            self.link["refresh_token"] = new_rt
            try:
                save_link(self.base, self.link)
                self._mtime = _path(self.base).stat().st_mtime_ns
            except OSError as e:
                self.log.warning("spotify: could not save rotated refresh token: %s", e)
        return tok

    def _attempt(self, key):
        """-> result dict (match), None (no match yet), raises ApiError."""
        try:
            j = currently_playing(self._token())
        except ApiError as e:
            if e.status == 401:                      # access token rejected: refresh once
                self._access = (None, 0.0)
                j = currently_playing(self._token())
            else:
                raise
        res = extract(j)
        if res and same_track(key[0], key[1], res["name"], res["artists"]):
            return res
        return None

    def _run(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                key, generation = self._want, self._generation
            if key is None:
                continue
            result, start = None, time.monotonic()
            for delay in RETRY_DELAYS:
                wait = start + delay - time.monotonic()
                if wait > 0 and self._wake.wait(wait):
                    break                            # a newer track arrived: drop this one
                with self._lock:
                    if self._want != key or generation != self._generation:
                        break
                if time.monotonic() < self._backoff_until or not self.linked:
                    break
                try:
                    result = self._attempt(key)
                    self.err = None
                except ApiError as e:
                    if generation != self._generation:
                        break
                    if e.status == 429:
                        self._backoff_until = time.monotonic() + (e.retry_after or 30)
                        self.err = "Spotify rate-limited Call Duck; backing off"
                    elif e.status == 403 or (e.status in (400, 401) and "invalid_grant" in str(e)):
                        self._dead = True       # don't keep hammering a revoked/refused link
                        self.err = (f"Spotify refused the link ({e}). Relink; developer apps need the "
                                    "owner on Premium and you listed under User Management")
                    else:
                        self.err = f"Spotify API: {e}" if e.status else f"Spotify API unreachable ({e})"
                    self.log.warning("spotify: %s", self.err)
                    if self._dead or e.status == 429:
                        break
                if result:
                    break
            with self._lock:
                if self._want == key and generation == self._generation:
                    self._cache[key] = result
                    self._want = None
                    while len(self._cache) > CACHE_MAX:
                        self._cache.pop(next(iter(self._cache)))
            if result:
                self.log.info("spotify: linked %s - %s -> %s", key[1], key[0], result["url"])


# ---------------- CLI: login / logout / status ----------------
def _pkce():
    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def login(base_dir, client_id=None, open_browser=True):
    base_dir = Path(base_dir)
    client_id = (client_id or load_link(base_dir).get("client_id") or "").strip()
    if not client_id:
        print("Spotify developer app Client ID (dashboard > your app > Settings).")
        print(f"The app's Redirect URI must be exactly: {REDIRECT_URI}")
        client_id = input("Client ID: ").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", client_id):
        print("That doesn't look like a Spotify Client ID (32 hex characters).")
        return 1
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    got = {}

    class CB(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()})
            ok = "code" in got and got.get("state") == state
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((f"<html><body style='font-family:sans-serif'><h3>Call Duck: "
                              f"{'Spotify linked. You can close this tab.' if ok else 'Spotify link failed. See the console.'}"
                              f"</h3></body></html>").encode())

    try:
        srv = HTTPServer(("127.0.0.1", REDIRECT_PORT), CB)
    except OSError as e:
        print(f"Can't listen on 127.0.0.1:{REDIRECT_PORT} ({e}). Is another login running?")
        return 1
    srv.timeout = 1.0
    url = f"{ACCOUNTS}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "scope": SCOPE, "redirect_uri": REDIRECT_URI,
        "code_challenge_method": "S256", "code_challenge": challenge, "state": state})
    print("\nApprove access in your browser (read-only: currently playing). If it didn't open:\n" + url + "\n")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    deadline = time.monotonic() + LOGIN_TIMEOUT_S
    try:
        while not got and time.monotonic() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if not got:
        print("Timed out waiting for Spotify.")
        return 1
    if got.get("state") != state:
        print("State mismatch - ignoring that response (possible CSRF). Try again.")
        return 1
    if "error" in got:
        print(f"Spotify said: {got['error']}")
        return 1
    try:
        _, j = _http("POST", f"{ACCOUNTS}/api/token", {
            "grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT_URI,
            "client_id": client_id, "code_verifier": verifier})
    except ApiError as e:
        print(f"Token exchange failed: {e}")
        return 1
    if not j.get("refresh_token"):
        print("Spotify didn't return a refresh token.")
        return 1
    save_link(base_dir, {"client_id": client_id, "refresh_token": j["refresh_token"], "scope": j.get("scope", SCOPE),
                         "linked_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print(f"Linked. Saved to {_path(base_dir)} (only you, SYSTEM and Administrators can read it).")
    try:
        res = extract(currently_playing(j["access_token"]))
        print(f"Test: Spotify says you're playing {res['name']} - {', '.join(res['artists'])}" if res
              else "Test: API works (nothing playing right now).")
    except ApiError as e:
        print(f"Linked, but a test call failed: {e}")
    print("Call Duck picks this up within a few seconds; no restart needed.")
    return 0


def logout(base_dir):
    p = _path(base_dir)
    if p.exists():
        p.unlink()
        print(f"Removed {p}. Also revoke the app at https://www.spotify.com/account/apps/")
    else:
        print("Not linked.")
    return 0


def status(base_dir):
    link = load_link(base_dir)
    if not link.get("refresh_token"):
        print("Not linked (share sends Spotify search links only, no album art).")
        return 0
    print(f"Linked since {link.get('linked_at', '?')} (client {link.get('client_id', '?')[:6]}..., scope {link.get('scope')})")
    try:
        tok, _, rotated = refresh_access(link)
        if rotated:
            save_link(base_dir, dict(link, refresh_token=rotated))
        res = extract(currently_playing(tok))
        print(f"Now: {res['name']} - {', '.join(res['artists'])}  {res['url']}" if res else "Now: nothing playing")
    except ApiError as e:
        print(f"API check failed: {e}")
        return 1
    return 0


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    arg = next((a for a in sys.argv[2:] if not a.startswith("--")), None)
    rc = {"login": lambda: login(base, arg),
          "logout": lambda: logout(base), "status": lambda: status(base)}.get(cmd, lambda: (print(__doc__), 2)[1])()
    if "--pause" in sys.argv:
        input("\nPress Enter to close.")
    sys.exit(rc)
