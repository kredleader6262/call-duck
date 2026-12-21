"""
call_duck.py - Call Duck service: while you're on a call, duck (or pause) everything else.

How a call is detected (per app in call_duck_apps.json -> "call_apps"):
  mic     the app holds the microphone right now (Windows' privacy usage records in
          HKCU\\...\\CapabilityAccessManager\\ConsentStore\\microphone - the same data that
          drives the taskbar mic icon). Covers the whole call, including silences.
  audio   "state": the app has an active audio stream (softphones like Linkus ring this way)
          "peak":  the app is audibly playing for >= PEAK_ARM_S (rings, not short pings)
          "off":   mic only (chatty apps like Discord/Slack whose sounds aren't calls)
Browsers (Chrome/Edge/...) count as a call only by mic: a tab using the mic = Meet, Teams
web, Zoom web, Slack huddle... Browser audio is never treated as a call, because music tabs
play through the same browser process.

What gets ducked: every other app's audio session ("all", default) or only media players +
browsers ("media"). Sessions are matched to apps by exe name, walking up the process tree
(so WebView2 / browser audio helpers resolve to Teams / Chrome). Call apps, screen readers
and "never_duck" entries are never touched.

Browser conflict: if the call runs in a browser, that browser's audio can't be ducked (it is
the call). Instead, media in that browser (YouTube Music, SoundCloud... any tab that exposes
media controls) is PAUSED for the call and resumed after.

Pausing / now playing / media controls use Windows' media sessions (SMTC): Spotify, Apple
Music, Media Player, Pandora, browsers' media tabs, ... no accounts or APIs.

Modes (overlay menu -> call_duck_settings.json, picked up live):
  duck   fade other audio down by `amount` (1.0 = silent, then pause media)
  pause  leave volumes alone; pause playing media for the call, resume after

Requires (Python 3.13 venv):  pip install -r requirements.txt
Diagnostics (read-only):
  python call_duck.py --list     audio sessions -> exe, resolved app, kind
  python call_duck.py --mic      apps holding the microphone right now
  python call_duck.py --media    media sessions Windows knows about (app ids for the app list)
  python call_duck.py --share-info   create call_duck_share.json if needed; print URL + token

Now-playing share (off by default; overlay menu -> Now-playing share -> Sharing on): a read-only HTTP endpoint
other machines can query with a bearer token. See call_duck_share.py.
Run:  pythonw.exe call_duck.py
"""
import os
import sys
import json
import hashlib
import time
import queue
import multiprocessing
import ctypes
import socket
import asyncio
import fnmatch
import logging
import threading
import faulthandler
import concurrent.futures
from collections import deque
from dataclasses import dataclass, field
from datetime import timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    import winreg
except ImportError:  # non-Windows (tests)
    winreg = None

# COM must be multithreaded (MTA) on this thread. comtypes defaults to a single-threaded
# apartment (STA), which needs a Windows message loop that this service never runs: the audio
# engine's change notifications then queue up on the thread, and every later COM call
# (SetMasterVolume during a fade) has to wade through the backlog - calls got slower with uptime
# until a fade froze the loop for seconds and the overlay showed NO SIGNAL. In MTA, notifications
# arrive on COM's own worker threads and nothing queues. Must be set before comtypes is imported.
sys.coinit_flags = 0  # COINIT_MULTITHREADED
import comtypes
import psutil
from comtypes import CLSCTX_ALL, GUID, COMError
from pycaw.pycaw import (
    AudioUtilities,
    IMMDeviceEnumerator,
    IAudioSessionManager2,
    IAudioSessionControl2,
    ISimpleAudioVolume,
)
from pycaw.api.endpointvolume import IAudioMeterInformation

import call_duck_share

APP_NAME = "Call Duck"

# ---------------- config ----------------
DEFAULT_MODE    = "duck"             # "duck" | "pause"          (overridden by the settings file)
MIN_ACTIVE_S    = 0.75               # a call signal must hold this long before ducking starts
RELEASE_S       = 3.0                # quiet time after the call before restoring
PEAK_THRESH     = 0.01               # "audible" for audio=peak apps
PEAK_ARM_S      = 1.2                # ...must be audible this long within PEAK_WINDOW_S (a ring, not a ping)
PEAK_WINDOW_S   = 4.0
PEAK_HOLD_S     = 5.0                # ...then stays "ringing" through gaps between rings
MIC_POLL_S      = 0.5
MAX_CALL_S      = 8 * 3600           # watchdog: a mic stuck "in use" this long stops counting
FADE_DOWN_S     = 1.5
FADE_UP_S       = 3.0
FADE_STEP_S     = 0.05               # 20 volume steps/s: inaudible in log space, 60% fewer calls
FADE_FLOOR      = 0.01               # fades to/from silence pass through -40 dB in log space
POLL_S          = 0.25
METER_S         = 0.033              # visualizer feed (only while the overlay asks for it)
MEDIA_POLL_S    = 1.0
OWNER_TTL_S     = 10.0               # process -> app resolution cache
STOP_GRACE_S    = FADE_UP_S + 3.0
RESTART_DELAY   = 5.0
SLOW_LOOP_S     = 0.4                # log a timing breakdown when one loop pass takes longer
SLOW_CALL_S     = 0.15               # log volume changes slower than this (Windows audio lagging)
VOLUME_WORKERS  = 4                  # volume changes run off the main loop, in parallel per app
SLOW_FADE_S     = 0.3                # if a volume change took longer than this in the last 2 min, skip fades
MISSING_GRACE_S = 30.0
STATUS_ADDR     = ("127.0.0.1", 47811)   # -> overlay
CMD_ADDR        = ("127.0.0.1", 47812)   # <- overlay (media controls)
# ----------------------------------------

CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
E_RENDER, DEVICE_STATE_ACTIVE = 0, 1
SESSION_STATES = {0: "Inactive", 1: "Active", 2: "Expired"}
ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Local\\CallDuck"
STOP_EVENT_NAME = "Local\\CallDuckStop"
MIC_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"

BASE_DIR      = Path(__file__).resolve().parent
LOG_PATH      = BASE_DIR / "call_duck.log"
CRASH_PATH    = BASE_DIR / "call_duck_crash.log"
STATE_PATH    = BASE_DIR / "call_duck_state.json"
SETTINGS_PATH = BASE_DIR / "call_duck_settings.json"
APPS_PATH     = BASE_DIR / "call_duck_apps.json"
DISABLED_PATH = BASE_DIR / "call_duck.disabled"

# Built-in app list. call_duck_apps.json (same format) replaces it when present and valid.
# exe: exe names or wildcard patterns ("linkus*.exe"); ".exe" is optional ("spotify").
# packages: Store/MSIX package family prefixes (mic records for packaged apps use these).
# aumid: media-session app id prefixes (see --media) - lets Call Duck pause/resume that app.
DEFAULT_APPS = {
    "schema": 1,
    "browser_calls": True,
    "call_apps": [
        {"name": "Linkus", "exe": ["linkus desktop client.exe", "linkus*.exe"], "audio": "state"},
        {"name": "Teams", "exe": ["ms-teams.exe", "teams.exe"], "packages": ["MSTeams_"], "audio": "peak"},
        {"name": "Zoom", "exe": ["zoom.exe"], "audio": "peak"},
        {"name": "Slack", "exe": ["slack.exe"], "audio": "off"},
        {"name": "Webex", "exe": ["webex.exe", "ciscocollabhost.exe", "atmgr.exe", "webexmta.exe"], "audio": "peak"},
        {"name": "3CX", "exe": ["3cxdesktopapp.exe", "3cx.exe", "3cxphone.exe", "3cxwin8phone.exe"], "audio": "state"},
        {"name": "RingEX", "exe": ["ringcentral.exe", "ringex.exe", "ringcentral phone.exe"], "audio": "peak"},
        {"name": "CloudTalk", "exe": ["cloudtalk*.exe"], "audio": "peak"},
        {"name": "GoTo", "exe": ["goto.exe", "gotomeeting.exe", "g2mcomm.exe"], "audio": "peak"},
        {"name": "Dialpad", "exe": ["dialpad.exe"], "audio": "peak"},
        {"name": "Aircall", "exe": ["aircall*.exe"], "audio": "peak"},
        {"name": "8x8 Work", "exe": ["8x8*.exe"], "audio": "peak"},
        {"name": "Zoiper", "exe": ["zoiper*.exe"], "audio": "state"},
        {"name": "MicroSIP", "exe": ["microsip.exe"], "audio": "state"},
        {"name": "Bria", "exe": ["bria*.exe"], "audio": "state"},
        {"name": "Discord", "exe": ["discord.exe"], "audio": "off"},
        {"name": "WhatsApp", "exe": ["whatsapp*.exe"], "packages": ["5319275A.WhatsAppDesktop_"], "audio": "off"},
        {"name": "Signal", "exe": ["signal.exe"], "audio": "off"},
    ],
    "media_apps": [
        {"name": "Spotify", "exe": ["spotify.exe"], "aumid": ["Spotify", "SpotifyAB.SpotifyMusic_"]},
        {"name": "Apple Music", "exe": ["applemusic.exe", "itunes.exe"], "aumid": ["AppleInc.AppleMusicWin_", "iTunes"]},
        {"name": "Media Player", "exe": ["microsoft.media.player.exe", "wmplayer.exe"], "aumid": ["Microsoft.ZuneMusic_", "Microsoft.ZuneVideo_"]},
        {"name": "Pandora", "exe": ["pandora.exe"], "aumid": ["PandoraMediaInc."]},
        {"name": "Amazon Music", "exe": ["amazon music.exe", "amazonmusic.exe"], "aumid": ["AmazonMobileLLC.AmazonMusic_", "Amazon Music"]},
        {"name": "TIDAL", "exe": ["tidal.exe"], "aumid": ["TIDAL"]},
        {"name": "Deezer", "exe": ["deezer.exe"], "aumid": ["Deezer"]},
        {"name": "YouTube Music", "exe": ["youtube music.exe"], "aumid": ["YouTube Music"]},
        {"name": "SoundCloud", "exe": ["soundcloud.exe"], "aumid": ["SoundCloud"]},
        {"name": "VLC", "exe": ["vlc.exe"], "aumid": ["vlc", "VideoLAN"]},
        {"name": "foobar2000", "exe": ["foobar2000.exe"], "aumid": ["foobar2000"]},
        {"name": "MusicBee", "exe": ["musicbee.exe"], "aumid": ["MusicBee"]},
        {"name": "AIMP", "exe": ["aimp.exe"], "aumid": ["AIMP"]},
        {"name": "Winamp", "exe": ["winamp.exe"], "aumid": ["Winamp"]},
        {"name": "MPC", "exe": ["mpc-hc*.exe", "mpc-be*.exe"], "aumid": ["MPC"]},
        {"name": "PotPlayer", "exe": ["potplayer*.exe"], "aumid": ["PotPlayer", "Daum.PotPlayer"]},
        {"name": "Plex", "exe": ["plex.exe", "plexamp.exe"], "aumid": ["Plex"]},
    ],
    "browsers": [
        {"name": "Chrome", "exe": ["chrome.exe"], "aumid": ["Chrome"]},
        {"name": "Edge", "exe": ["msedge.exe"], "aumid": ["MSEdge"]},
        {"name": "Firefox", "exe": ["firefox.exe"], "aumid": ["308046B0AF4A39CB", "Firefox"]},
        {"name": "Brave", "exe": ["brave.exe"], "aumid": ["Brave"]},
        {"name": "Opera", "exe": ["opera.exe"], "aumid": ["Opera"]},
        {"name": "Vivaldi", "exe": ["vivaldi.exe"], "aumid": ["Vivaldi"]},
        {"name": "Arc", "exe": ["arc.exe"], "aumid": ["TheBrowserCompany.Arc_"]},
    ],
    "never_duck": ["nvda.exe", "narrator.exe", "jfw.exe", "zt.exe", "zoomtext*.exe", "dolphin*.exe"],
}

log = logging.getLogger("call_duck")
_mutex = None
_stop_evt = None
_k32 = None
_crash_fh = None
_enum = None
_mgrs = {}
_devnames = {}
_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
_cmd = None
media = None

settings = dict(call_duck_share.SERVICE_DEFAULTS)
sharer = None   # call_duck_share.ShareServer
_settings_mtime = settings_err = None


# ---------------- app database ----------------
def _norm_pattern(p):
    p = str(p).strip().lower()
    return p if ("." in p or "*" in p or "?" in p) else p + ".exe"


@dataclass
class App:
    name: str
    kind: str                     # "call" | "media" | "browser"
    exe: list
    packages: list = field(default_factory=list)
    aumid: list = field(default_factory=list)
    audio: str = "peak"           # call apps: "state" | "peak" | "off"

    def match_exe(self, exe):
        return any(fnmatch.fnmatchcase(exe, p) for p in self.exe)

    def match_aumid(self, aumid):
        a = (aumid or "").lower()
        return any(a.startswith(p) for p in self.aumid)

    def match_pkg(self, pkg):
        return any(pkg.startswith(p) for p in self.packages)


class AppDB:
    def __init__(self, data):
        _check(isinstance(data, dict) and data.get("schema") == 1, "schema must be 1")
        self.browser_calls = data.get("browser_calls", True)
        _check(isinstance(self.browser_calls, bool), "browser_calls must be boolean")
        self.apps = []
        for key, kind in (("call_apps", "call"), ("browsers", "browser"), ("media_apps", "media")):
            lst = data.get(key, [])
            _check(isinstance(lst, list), f"{key} must be a list")
            for i, e in enumerate(lst):
                _check(isinstance(e, dict) and isinstance(e.get("name"), str), f"{key}[{i}] needs a name")
                exe = e.get("exe", [])
                exe = [exe] if isinstance(exe, str) else exe
                _check(isinstance(exe, list) and all(isinstance(x, str) for x in exe), f"{e['name']}: exe must be a list of names")
                for field_name in ("aumid", "packages"):
                    values = e.get(field_name, [])
                    _check(isinstance(values, list) and all(isinstance(v, str) and v for v in values),
                           f"{field_name} must be a list of names")
                audio = e.get("audio", "peak")
                _check(audio in ("state", "peak", "off"), f"{e['name']}: audio must be state, peak or off")
                self.apps.append(App(
                    name=e["name"], kind=kind, exe=[_norm_pattern(x) for x in exe],
                    packages=[str(x).lower() for x in e.get("packages", [])],
                    aumid=[str(x).lower() for x in e.get("aumid", [])], audio=audio))
        nd = data.get("never_duck", [])
        _check(isinstance(nd, list) and all(isinstance(v, str) for v in nd), "never_duck must be a list of names")
        self.never = [_norm_pattern(x) for x in nd]
        self.calls = [a for a in self.apps if a.kind == "call"]

    def by_exe(self, exe):
        for a in self.apps:          # call apps first, then browsers, then media
            if a.match_exe(exe):
                return a
        return None

    def by_aumid(self, aumid):
        for a in self.apps:
            if a.match_aumid(aumid):
                return a
        return None

    def by_pkg(self, pkg):
        for a in self.apps:
            if a.match_pkg(pkg):
                return a
        return None

    def excluded(self, exe):
        return any(fnmatch.fnmatchcase(exe, p) for p in self.never)


class ConfigError(Exception):
    pass


def _check(cond, msg):
    if not cond:
        raise ConfigError(msg)


apps = AppDB(DEFAULT_APPS)
apps_err = None
_apps_mtime = None


def reload_apps():
    """On a bad edit keep the last valid list, initially the built-in defaults."""
    global apps, apps_err, _apps_mtime
    try:
        mt = APPS_PATH.stat().st_mtime_ns
    except OSError:
        if _apps_mtime is not None:  # file removed -> built-ins
            apps, apps_err, _apps_mtime = AppDB(DEFAULT_APPS), None, None
            _owner_cache.clear()
        return
    if mt == _apps_mtime:
        return
    _apps_mtime = mt
    try:
        apps = AppDB(json.loads(APPS_PATH.read_text("utf-8-sig")))
        apps_err = None
        log.info("app list loaded: %d apps", len(apps.apps))
    except (OSError, ValueError, ConfigError, TypeError) as e:
        apps_err = f"{APPS_PATH.name}: {e} (using last valid list)"
        log.warning(apps_err)
    _owner_cache.clear()


# ---------------- process -> app ----------------
_owner_cache = {}   # pid -> (expires, exe, owner_exe, App|None)


def resolve(pid):
    """exe of pid, plus the first process up its parent chain that matches a known app
    (msedgewebview2.exe -> ms-teams.exe, chrome audio helper -> chrome.exe)."""
    now = time.monotonic()
    hit = _owner_cache.get(pid)
    if hit and hit[0] > now:
        return hit[1:]
    exe, owner, app = "?", None, None
    try:
        p = psutil.Process(pid)
        exe = p.name().lower()
        cur, depth = p, 0
        while cur is not None and depth < 5:
            n = cur.name().lower()
            a = apps.by_exe(n)
            if a:
                owner, app = n, a
                break
            cur, depth = cur.parent(), depth + 1
    except psutil.Error:
        pass
    res = (exe, owner or exe, app)
    _owner_cache[pid] = (now + OWNER_TTL_S,) + res
    if len(_owner_cache) > 512:
        for k in [k for k, v in _owner_cache.items() if v[0] < now]:
            del _owner_cache[k]
    return res


def pretty_exe(exe):
    n = exe[:-4] if exe.endswith(".exe") else exe
    return n[:1].upper() + n[1:]


# ---------------- microphone usage ----------------
class MicMonitor:
    """Which apps hold the microphone right now, from Windows' privacy usage records."""

    def __init__(self):
        self.users = set()      # {("exe", "zoom.exe"), ("pkg", "msteams_8wekyb3d8bbwe"), ...}
        self.err = None
        self._next = 0.0
        self._running, self._running_next = set(), 0.0

    def _running_names(self, now):
        if now >= self._running_next:
            self._running_next = now + 3.0
            names = set()
            for p in psutil.process_iter(["name"]):
                n = p.info.get("name")
                if n:
                    names.add(n.lower())
            self._running = names
        return self._running

    @staticmethod
    def _in_use(key):
        try:
            stop = winreg.QueryValueEx(key, "LastUsedTimeStop")[0]
            start = winreg.QueryValueEx(key, "LastUsedTimeStart")[0]
        except OSError:
            return False
        return stop == 0 and start != 0

    @staticmethod
    def _subkeys(key):
        i = 0
        while True:
            try:
                yield winreg.EnumKey(key, i)
            except OSError:
                return
            i += 1

    def poll(self, now):
        if now < self._next or winreg is None:
            return self.users
        self._next = now + MIC_POLL_S
        found = set()
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, MIC_KEY) as root:
                for name in list(self._subkeys(root)):
                    try:
                        with winreg.OpenKey(root, name) as k:
                            if name == "NonPackaged":
                                for sub in list(self._subkeys(k)):
                                    with winreg.OpenKey(k, sub) as sk:
                                        if self._in_use(sk):
                                            found.add(("exe", sub.split("#")[-1].lower()))
                            elif self._in_use(k):
                                found.add(("pkg", name.lower()))
                    except OSError:
                        continue
            self.err = None
        except OSError as e:
            self.err = f"mic records unreadable: {e}"
            found = set()
        # A process that crashed while recording can leave its record "in use" forever:
        # only trust desktop-app records whose exe is actually running.
        running = self._running_names(now) if any(k == "exe" for k, _ in found) else set()
        self.users = {(k, v) for k, v in found if k == "pkg" or v in running}
        return self.users


mic = MicMonitor()


# ---------------- call detection ----------------
class Detector:
    """Turns mic records + call-app audio sessions into the list of active call sources."""

    def __init__(self):
        self.mic_since = {}
        self.peak = {}   # app name -> {"hist": deque[(t, audible)], "last": t, "armed": bool}

    def update(self, now, sessions, mic_users):
        sources = {}     # app name -> (App, how)
        self.mic_since = {key: self.mic_since.get(key, now) for key in mic_users}
        for (kind, v), since in self.mic_since.items():
            if now - since >= MAX_CALL_S:
                continue
            a = apps.by_exe(v) if kind == "exe" else apps.by_pkg(v)
            if a and (a.kind == "call" or (a.kind == "browser" and apps.browser_calls)):
                sources[a.name] = (a, "mic")
        for a in apps.calls:
            if a.audio == "off":
                continue
            mine = [s for s in sessions if s.app and s.app.name == a.name]
            if a.audio == "state":
                if any(s.state == 1 for s in mine):
                    sources.setdefault(a.name, (a, "audio"))
                continue
            st = self.peak.setdefault(a.name, {"hist": deque(), "last": -1e9, "armed": False})
            audible = any(s.peak > PEAK_THRESH for s in mine)
            st["hist"].append((now, audible))
            while st["hist"] and now - st["hist"][0][0] > PEAK_WINDOW_S:
                st["hist"].popleft()
            if audible:
                st["last"] = now
            heard = POLL_S * sum(1 for _, x in st["hist"] if x)
            if heard >= PEAK_ARM_S:
                st["armed"] = True
            if st["armed"] and now - st["last"] > PEAK_HOLD_S:
                st["armed"] = False
            if st["armed"]:
                sources.setdefault(a.name, (a, "audio"))
        return sources


detector = Detector()


# ---------------- data ----------------
@dataclass
class Sess:
    dev: str
    exe: str           # the process that owns the audio session
    owner: str         # resolved app process (after the parent walk)
    app: object        # App or None
    kind: str          # "call" | "browser" | "media" | "other" | "exclude"
    sid: str
    state: int
    peak: float
    vol: float
    ctl: object
    meter: object = None

    @property
    def label(self):
        return self.app.name if self.app else pretty_exe(self.exe)


@dataclass
class Duck:
    sid: str
    name: str
    orig: float
    last: float
    ctl: object = None
    target: float = None
    restoring: bool = False
    fade: tuple = None
    missing: float = None
    retry_at: float = 0
    attempts: int = 0
    receipt: object = None


@dataclass
class Call:
    active: bool = False
    mode: str = DEFAULT_MODE     # latched at call start
    since: float = None
    sources: list = field(default_factory=list)   # names of apps currently signalling the call
    paused: set = field(default_factory=set)      # media session ids WE paused
    tried_spec: tuple = None
    pending: object = None
    pending_kind: str = None
    pending_set: frozenset = frozenset()
    retries: int = 0
    retry_at: float = 0
    spec: tuple = None
    pending_at: float = 0.0


ducks = {}
call = Call()


# ---------------- infrastructure ----------------
def setup_logging():
    global _crash_fh
    h = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    _crash_fh = open(CRASH_PATH, "a", encoding="utf-8")
    faulthandler.enable(file=_crash_fh)


def setup_kernel_objects():
    global _mutex, _stop_evt, _k32
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateMutexW.restype = ctypes.c_void_p
    _k32.CreateEventW.restype = ctypes.c_void_p
    _k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
    _k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    _k32.ResetEvent.argtypes = [ctypes.c_void_p]
    _mutex = _k32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return False
    _stop_evt = _k32.CreateEventW(None, True, False, STOP_EVENT_NAME)
    if _stop_evt:
        _k32.ResetEvent(_stop_evt)
    return True


def setup_command_socket():
    global _cmd
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(CMD_ADDR)
        s.setblocking(False)
        _cmd = s
    except OSError as e:
        log.warning("command port %s unavailable (%s); overlay media controls disabled", CMD_ADDR, e)


def poll_commands():
    if _cmd is None:
        return
    while True:
        try:
            data, _ = _cmd.recvfrom(4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return
        try:
            msg = json.loads(data)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("cmd") == "media" and msg.get("action") in ("playpause", "next", "prev") and media:
            media.control(msg["action"])


def stop_requested():
    return bool(_stop_evt) and _k32.WaitForSingleObject(_stop_evt, 0) == 0


def save_state():
    try:
        data = {"ducks": {sid: {"name": d.name, "orig": d.orig} for sid, d in ducks.items()},
                "paused": sorted(call.paused), "mode": call.mode, "since": call.since,
                "sources": call.sources, "active": call.active}
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), "utf-8")
        os.replace(tmp, STATE_PATH)
    except OSError:
        log.exception("could not write state file")


def load_state():
    try:
        data = json.loads(STATE_PATH.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        log.warning("Invalid recovery state")
        return
    entries = data.get("ducks")
    for sid, v in (entries.items() if isinstance(entries, dict) else ()):
        if isinstance(v, dict) and isinstance(v.get("name"), str) and isinstance(v.get("orig"), (int, float)) and 0 <= v["orig"] <= 1:
            ducks[sid] = Duck(sid, v["name"], v["orig"], v["orig"])
    for key in ("paused", "sources"):
        values = data.get(key)
        if isinstance(values, list):
            setattr(call, key, [x for x in values if isinstance(x, str)])
    call.paused = set(call.paused)
    call.mode = data.get("mode") if data.get("mode") in ("duck", "pause") else settings["mode"]
    call.active = data.get("active", bool(ducks or call.paused)) is True
    since = data.get("since")
    if call.active:
        call.since = since if isinstance(since, (int, float)) and 0 < since <= time.time() else time.time()
    if ducks or call.paused:
        log.info("recovered previous call state: %d ducked session(s), %d paused player(s)",
                 len(ducks), len(call.paused))


def reload_settings():
    global _settings_mtime, settings_err
    try:
        mt = SETTINGS_PATH.stat().st_mtime_ns
    except OSError:
        return
    if mt == _settings_mtime:
        return
    try:
        data = json.loads(SETTINGS_PATH.read_text("utf-8-sig"))
        new = call_duck_share.service_settings(data)
    except (OSError, ValueError) as e:
        settings_err = f"Settings unchanged: {e}"
        return
    settings_err = None
    _settings_mtime = mt
    if new != settings:
        log.info("settings: %s", new)
        settings.update(new)


def duck_level(orig):
    return 0.0 if settings["amount"] >= 1.0 else orig * (1.0 - settings["amount"])


# ---------------- media (SMTC) ----------------
def spec_matches(spec, aumid):
    """spec: ("all", exclude_prefixes) | ("only", include_prefixes) | None"""
    if spec is None:
        return False
    a = (aumid or "").lower()
    kind, prefixes = spec
    hit = any(a.startswith(p) for p in prefixes)
    return (not hit) if kind == "all" else hit


def player_key(item):
    # An app ID alone may refer to several tabs. Avoid putting titles into recovery logs.
    track = json.dumps([item["title"], item["artist"]]).encode()
    return item["aumid"] + "\0" + hashlib.sha256(track).hexdigest()


async def playback(rows, action, arg):
    """Return only successful operations. Never guess between identical sessions."""
    done = []
    keys = [player_key(it) for it, _ in rows]
    for key, (it, session) in zip(keys, rows):
        try:
            if action == "pause":
                if (it["status"] == "playing" and spec_matches(arg, it["aumid"])
                        and keys.count(key) == 1 and await session.try_pause_async()):
                    done.append(key)
            elif action == "play":
                legacy = it["aumid"]
                if legacy in arg and sum(x["aumid"] == legacy for x, _ in rows) == 1:
                    key = legacy
                elif key not in arg or keys.count(key) != 1:
                    continue
                if it["status"] == "playing" or (it["status"] == "paused" and await session.try_play_async()):
                    done.append(key)
            elif key == arg:
                op = {"playpause": session.try_toggle_play_pause_async, "next": session.try_skip_next_async,
                      "prev": session.try_skip_previous_async}[action]
                await op()
                break
        except Exception:
            continue
    return done


async def media_loop(pipe):
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    import winrt.windows.foundation.collections
    manager = None
    while True:
        action, arg = pipe.recv()
        try:
            if manager is None:
                manager = await Manager.request_async()
            rows = []
            for session in manager.get_sessions():
                try:
                    info = session.get_playback_info()
                    props = await session.try_get_media_properties_async()
                    item = dict(aumid=session.source_app_user_model_id or "",
                                status={4: "playing", 5: "paused", 3: "stopped"}.get(int(info.playback_status), "other"),
                                title=getattr(props, "title", "") or "", artist=getattr(props, "artist", "") or "",
                                album=getattr(props, "album_title", "") or "", pos=0, dur=0, t=time.time())
                    rows.append((item, session))
                    if action == "poll":
                        tl = session.get_timeline_properties()
                        controls = info.controls
                        item.update(can_next=bool(controls and controls.is_next_enabled),
                                    can_prev=bool(controls and controls.is_previous_enabled))
                        if tl:
                            pos = tl.position.total_seconds()
                            updated = tl.last_updated_time
                            if item["status"] == "playing" and updated:
                                pos += max(0, item["t"] - updated.replace(tzinfo=updated.tzinfo or timezone.utc).timestamp())
                            dur = tl.end_time.total_seconds()
                            item.update(pos=round(min(pos, dur) if dur else pos, 1), dur=round(dur, 1))
                except Exception:
                    continue
            if action == "poll":
                cur = manager.get_current_session()
                result = ([it for it, _ in rows], cur.source_app_user_model_id if cur else None)
            else:
                result = await playback(rows, action, arg)
            pipe.send((result, None))
        except Exception as e:
            manager = None
            pipe.send((None, repr(e)))


def media_worker(pipe):
    # A native WinRT fault must not kill the mixer. Only plain data crosses this pipe.
    with pipe, open(CRASH_PATH, "a") as crash:
        faulthandler.enable(file=crash)
        try:
            asyncio.run(media_loop(pipe))
        except (EOFError, BrokenPipeError):
            pass


class Media:
    def __init__(self):
        self.items = []
        self.updated = 0
        self.err = self.focus = None
        self.jobs = queue.SimpleQueue()
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._run, name="media", daemon=True)
        self.thread.start()

    def _run(self):
        ctx = multiprocessing.get_context("spawn")
        while not self.closed.is_set():
            pipe, other = ctx.Pipe()
            proc = ctx.Process(target=media_worker, args=(other,), daemon=True)
            future = None
            try:
                proc.start()
                other.close()
                wait = 0
                while not self.closed.is_set():
                    try:
                        action, arg, future = self.jobs.get(timeout=wait)
                    except queue.Empty:
                        action, arg, future = "poll", None, None
                    if action == "stop":
                        break
                    if future and future.cancelled():
                        continue
                    pipe.send((action, arg))
                    if not pipe.poll(5):
                        raise TimeoutError("media request stalled")
                    result, error = pipe.recv()
                    if error:
                        raise RuntimeError(error)
                    if action == "poll":
                        items, current = result
                        for it in items:
                            app = apps.by_aumid(it["aumid"])
                            it["app"] = app.name if app else pretty_aumid(it["aumid"])
                        candidates = [it for it in items if it["status"] == "playing" or it["aumid"] == current]
                        self.focus = max(candidates, key=lambda it: (it["status"] == "playing", it["aumid"] == current),
                                         default=None)
                        self.items = items
                        self.updated, self.err = time.time(), None
                    elif not future.done():
                        future.set_result(result)
                    wait = MEDIA_POLL_S if action == "poll" else 0
            except Exception as e:
                self.err = f"Media recovering: {e!r}"
                self.items = []
                self.focus = None
                if future and not future.done():
                    future.set_exception(e)
            finally:
                pipe.close()
                other.close()
                if proc.pid:
                    proc.join(.25)
                    if proc.is_alive():
                        proc.terminate()
                        proc.join(1)
            if not self.closed.is_set():
                log.warning("%s (worker exit %s)", self.err, proc.exitcode)
                self.closed.wait(RESTART_DELAY)

    def submit(self, action, arg):
        future = concurrent.futures.Future()
        self.jobs.put((action, arg, future))
        return future

    def control(self, action):
        if self.focus:
            self.submit(action, player_key(self.focus))

    def close(self):
        self.closed.set()
        self.jobs.put(("stop", None, None))
        self.thread.join(1)


def pretty_aumid(aumid):
    a = aumid or "?"
    a = a.split("!")[0].split("_")[0]
    a = a.rsplit(".", 1)[-1] if "." in a and not a.lower().endswith(".exe") else a
    return pretty_exe(a.lower()) if a.lower().endswith(".exe") else a


def call_app_prefixes():
    return tuple(p for a in apps.calls for p in a.aumid)


def media_reconcile(spec):
    """Drive playback toward `spec` (what should be paused right now), one request at a time."""
    if media is None:
        return
    f = call.pending
    if f is not None:
        if not f.done():
            if time.monotonic() - call.pending_at < 6.0:
                return
            log.warning("media %s timed out; giving up on it", call.pending_kind)
            f.cancel()
            result = []
        else:
            try:
                result = list(f.result() or [])
            except Exception:
                log.exception("media %s failed", call.pending_kind)
                result = []
        if call.pending_kind == "pause":
            if result:
                log.info("paused for call: %s", ", ".join(k.split(chr(0))[0] for k in result))
            call.paused |= set(result)
            if not f.done() or f.cancelled() or f.exception():
                call.tried_spec = None
        else:
            if result:
                log.info("resumed: %s", ", ".join(k.split(chr(0))[0] for k in result))
            call.paused.difference_update(result)
            if call.pending_set & call.paused:
                call.retries += 1
                call.retry_at = time.monotonic() + min(8, 2 ** call.retries)
            else:
                call.retries = 0
                call.retry_at = 0
        call.pending, call.pending_kind, call.pending_set = None, None, frozenset()
        save_state()
    to_resume = {key for key in call.paused if not spec_matches(spec, key.split("\0")[0])}
    if spec is None:
        call.tried_spec = None
    if to_resume and call.retries < 4 and time.monotonic() >= call.retry_at:
        call.pending_kind, call.pending_set = "play", frozenset(to_resume)
        call.pending = media.submit("play", to_resume)
        call.pending_at = time.monotonic()
    elif spec and spec != call.tried_spec:
        call.tried_spec = spec
        call.pending_kind = "pause"
        call.pending = media.submit("pause", spec)
        call.pending_at = time.monotonic()


# ---------------- audio ----------------
def _get_enum():
    global _enum
    if _enum is None:
        _enum = comtypes.CoCreateInstance(
            CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER
        )
    return _enum


def _device_name(dev, did, idx):
    if did not in _devnames:
        try:
            _devnames[did] = AudioUtilities.CreateDevice(dev).FriendlyName or f"dev{idx}"
        except Exception:
            _devnames[did] = f"dev{idx}"
    return _devnames[did]


def _session_manager(dev, did):
    # QueryInterface, NOT ctypes.cast: cast() makes a second owning pointer without an AddRef,
    # so the object gets Released twice when both are garbage-collected -> 0xC0000005.
    if did not in _mgrs:
        _mgrs[did] = dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None) \
                        .QueryInterface(IAudioSessionManager2)
    return _mgrs[did]


def classify(exe, owner, app):
    if apps.excluded(exe) or apps.excluded(owner):
        return "exclude"
    return app.kind if app else "other"


def snapshot():
    global _enum
    try:
        devices = _get_enum().EnumAudioEndpoints(E_RENDER, DEVICE_STATE_ACTIVE)
    except Exception:
        _enum = None
        _mgrs.clear()
        raise
    out, seen = [], set()
    for d in range(devices.GetCount()):
        dev = devices.Item(d)
        did = dev.GetId()
        seen.add(did)
        dname = _device_name(dev, did, d)
        try:
            senum = _session_manager(dev, did).GetSessionEnumerator()
        except COMError:
            _mgrs.pop(did, None)
            continue
        for s in range(senum.GetCount()):
            try:
                ctl2 = senum.GetSession(s).QueryInterface(IAudioSessionControl2)
                pid = ctl2.GetProcessId()
                if not pid:
                    continue  # system sounds
                if ctl2.GetState() == 2:
                    continue  # expired: a dead stream left behind by an app restart / device switch
                exe, owner, app = resolve(pid)
                meter = ctl2.QueryInterface(IAudioMeterInformation)
                out.append(Sess(
                    dev=dname, exe=exe, owner=owner, app=app, kind=classify(exe, owner, app),
                    sid=ctl2.GetSessionInstanceIdentifier(), state=ctl2.GetState(),
                    peak=meter.GetPeakValue(),
                    vol=ctl2.QueryInterface(ISimpleAudioVolume).GetMasterVolume(),
                    ctl=ctl2, meter=meter,
                ))
            except (psutil.Error, COMError, OSError):
                continue
    for did in list(_mgrs):
        if did not in seen:
            del _mgrs[did]
    return out


class AudioReader:
    """Keep one complete snapshot. The control loop never waits on a COM read."""
    latest = (0, [], "Waiting for Windows audio")

    def run(self):
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        scan_at = next_log = 0
        meters = []
        while True:
            start = time.monotonic()
            if start >= scan_at:
                try:
                    rows = snapshot()
                    self.latest = (time.monotonic(), rows, None)
                    meters = [s.meter for s in rows if s.kind in ("media", "browser")] or [
                        s.meter for s in rows if s.kind == "other"]
                except Exception as e:
                    self.latest = (self.latest[0], self.latest[1], f"Audio scan: {e!r}")
                    meters = []
                scan_at = max(start + POLL_S, time.monotonic() + 0.03)
            if settings["visualizer"] and time.monotonic() - start < SLOW_LOOP_S:
                try:
                    peak = max((m.GetPeakValue() for m in meters), default=0)
                    _send({"k": "lv", "p": round(peak, 3)})
                except Exception:
                    meters = []
            elapsed = time.monotonic() - start
            if elapsed >= SLOW_LOOP_S and start >= next_log:
                next_log = start + 30
                log.warning("Audio reader delayed %.0f ms", elapsed * 1000)
            if elapsed >= SLOW_LOOP_S:
                time.sleep(POLL_S)
            else:
                interval = METER_S if settings["visualizer"] else POLL_S
                time.sleep(max(.01, min(interval, scan_at - time.monotonic())))


audio = AudioReader()


class VolumeWriter:
    """Applies volume changes on worker threads so a slow Windows audio service can't freeze the
    loop. Per session only the newest level matters: while one change is in flight, newer ones
    replace each other and the latest is applied next (a slow fade gets fewer, bigger steps, but
    always lands on its final level). One session's slow call doesn't hold up the others."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}      # sid -> (ctl, level, name) waiting to be written
        self._busy = set()      # sids with a write in flight
        self._jobs = None
        self.slow = deque(maxlen=20)

    def _worker(self):
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        while True:
            self._drain(self._jobs.get())

    def set(self, sid, ctl, level, name, verify=False):
        receipt = concurrent.futures.Future() if verify else None
        with self._lock:
            self._pending[sid] = (ctl, level, name, receipt)
            if sid in self._busy:
                return receipt
            self._busy.add(sid)
            if self._jobs is None:
                self._jobs = queue.SimpleQueue()
                for _ in range(VOLUME_WORKERS):
                    threading.Thread(target=self._worker, daemon=True, name="volume").start()
            self._jobs.put(sid)
        return receipt

    def _drain(self, sid):
        while True:
            with self._lock:
                job = self._pending.pop(sid, None)
                if job is None:
                    self._busy.discard(sid)
                    return
            ctl, level, name, receipt = job
            started = time.monotonic()
            ok = False
            try:
                vol = ctl.QueryInterface(ISimpleAudioVolume)
                vol.SetMasterVolume(level, None)
                if receipt:
                    ok = abs(vol.GetMasterVolume() - level) <= 0.002
            except Exception as e:
                log.debug("Volume change failed for %s: %r", name, e)
            if receipt:
                receipt.set_result(ok)
            elapsed = time.monotonic() - started
            if elapsed > SLOW_CALL_S:
                self.slow.append((name, elapsed, time.monotonic()))
                if elapsed > SLOW_FADE_S:
                    log.warning("Slow volume change on %s: %.0f ms", name, elapsed * 1000)

    def lagging(self, window=5.0):
        """Worst write time in the last `window` seconds (None when Windows audio is keeping up)."""
        now = time.monotonic()
        recent = [d for _, d, t in self.slow.copy() if now - t < window]
        return max(recent) if recent else None


writer = VolumeWriter()


def duck_targets(sessions, hosts):
    """Sessions to duck. `hosts` = browser exes that carry the call (never ducked)."""
    out = []
    for s in sessions:
        if s.kind in ("call", "exclude") or s.owner in hosts:
            continue
        if settings["targets"] == "media" and s.kind not in ("media", "browser"):
            continue
        out.append(s)
    return out


# ---------------- fades ----------------
def fade_value(v0, v1, p):
    if p >= 1.0:
        return v1
    p = p * p * (3 - 2 * p)
    a, b = max(v0, FADE_FLOOR), max(v1, FADE_FLOOR)
    return a * (b / a) ** p


def current_level(d, now):
    if d.fade:
        v0, v1, t0, dur = d.fade
        return fade_value(v0, v1, min(1.0, (now - t0) / dur))
    return d.last


def begin_fade(d, target, dur, now):
    # When Windows takes ~seconds per volume change (seen on some driver stacks), a fade is just a
    # few lurching steps that arrive late. Go straight to the target instead: one change per app.
    lag = writer.lagging(window=120.0)
    if lag and lag > SLOW_FADE_S:
        dur = 0
    v0 = current_level(d, now)
    d.receipt, d.attempts, d.retry_at = None, 0, 0
    d.target = target
    d.fade = (v0, target, now, dur) if dur > 0 and abs(v0 - target) > 0.002 else None
    if d.fade is None and d.ctl is not None:
        d.receipt = writer.set(d.sid, d.ctl, target, d.name, d.restoring)
        d.last = target


def step_fades(now):
    changed = False
    for sid, d in list(ducks.items()):
        if d.receipt and d.receipt.done():
            if d.receipt.result():
                log.info("Verified restore %s -> %.2f", d.name, d.orig)
                del ducks[sid]
                changed = True
                continue
            d.receipt = None
            d.attempts += 1
            d.retry_at = now + min(30, 2 ** min(d.attempts - 1, 5))
            log.warning("Restore retry for %s (attempt %d)", d.name, d.attempts)
        if d.ctl is None:
            continue
        if d.fade is None:
            if d.restoring and not d.receipt and now >= d.retry_at:
                d.receipt = writer.set(sid, d.ctl, d.orig, d.name, True)
            continue
        v0, v1, t0, dur = d.fade
        p = min(1.0, (now - t0) / dur)
        v = fade_value(v0, v1, p)
        d.receipt = writer.set(sid, d.ctl, v, d.name, d.restoring and p >= 1)
        d.last = v
        if p >= 1.0:
            d.fade = None
    if changed:
        save_state()


def sync(sessions, now):
    by_sid = {s.sid: s for s in sessions}
    changed = False
    for sid, d in list(ducks.items()):
        s = by_sid.get(sid)
        if s is None:
            d.ctl = None
            if d.missing is None:
                d.missing = now
            if now - d.missing >= MISSING_GRACE_S and not d.receipt:
                del ducks[sid]
                changed = True
            continue
        d.missing = None
        d.ctl = s.ctl
        if d.fade is None and not d.receipt:
            d.last = s.vol
    if changed:
        save_state()


def duck_all(targets, now):
    changed = False
    for s in targets:
        d = ducks.get(s.sid)
        if d is None:
            orig = s.vol
            d = ducks[s.sid] = Duck(sid=s.sid, name=s.label, orig=orig, last=s.vol, ctl=s.ctl)
            changed = True
        target = duck_level(d.orig)
        if d.restoring or d.target != target:
            d.restoring = False
            log.info("ducking %s %.2f -> %.2f over %.1fs", s.label, current_level(d, now), target, FADE_DOWN_S)
            begin_fade(d, target, FADE_DOWN_S, now)
    if changed:
        save_state()


def restore_all(now, keep=()):
    """Fade back everything ducked, except sids in `keep` (still targets of an ongoing call)."""
    for sid, d in ducks.items():
        if sid not in keep and not d.restoring and d.ctl is not None:
            d.restoring = True
            begin_fade(d, d.orig, FADE_UP_S, now)
            log.info("restoring %s -> %.2f over %.1fs", d.name, d.orig, FADE_UP_S)


def hard_restore():
    # Finish pending restores before Python shuts down worker threads.
    for d in ducks.values():
        if d.ctl is not None and not d.restoring:
            d.restoring = True
            begin_fade(d, d.orig, 0, time.monotonic())
    deadline = time.monotonic() + 1.5
    while (ducks or call.paused or call.pending) and time.monotonic() < deadline:
        step_fades(time.monotonic())
        media_reconcile(None)
        time.sleep(0.05)
    save_state()
    if media:
        media.close()


def _send(msg):
    try:
        _sock.sendto(json.dumps(msg, separators=(",", ":")).encode("utf-8"), STATUS_ADDR)
    except OSError:
        pass


def publish(started, phase, release_in, sessions, err, targets=()):
    tsids = {s.sid for s in targets}
    lag = writer.lagging()
    msg = {
        "v": 3, "app": APP_NAME, "t": time.time(), "started": started, "pid": os.getpid(), "phase": phase,
        "release_in": release_in, "mode": call.mode if call.active else settings["mode"],
        "amount": settings["amount"], "targets": settings["targets"], "visualizer": settings["visualizer"],
        "call_since": call.since, "call_sources": call.sources, "paused_by_us": bool(call.paused),
        "err": err or settings_err or apps_err or mic.err,
        "media": media.focus if media else None,
        "media_err": media.err if media else None,
        "sessions": [
            {"dev": s.dev, "name": s.label, "exe": s.exe, "kind": s.kind, "state": s.state,
             "peak": round(s.peak, 3), "target": s.sid in tsids or s.sid in ducks,
             "vol": round(ducks[s.sid].last if s.sid in ducks else s.vol, 3),
             "orig": ducks[s.sid].orig if s.sid in ducks else None}
            for s in sessions
        ],
        "audio_lag": round(lag, 1) if lag else None,
        "share": sharer.status() if sharer else None,
    }
    _send(msg)


# ---------------- diagnostics ----------------
def list_sessions():
    reload_apps()
    for s in snapshot():
        print(f"{s.dev[:30]:<31} {s.exe:<30} -> {s.label:<18} kind={s.kind:<8} "
              f"state={SESSION_STATES.get(s.state, '?'):<8} peak={s.peak:.3f} vol={s.vol:.2f}")


def measure_set_volume(rounds=3):
    """Time SetMasterVolume (to the value it already has - nothing audible) on every app session.
    -> (list of seconds, list of app names). Only sees the CURRENT user's audio sessions."""
    times, names = [], []
    devices = _get_enum().EnumAudioEndpoints(E_RENDER, DEVICE_STATE_ACTIVE)
    for d in range(devices.GetCount()):
        dev = devices.Item(d)
        senum = _session_manager(dev, dev.GetId()).GetSessionEnumerator()
        for i in range(senum.GetCount()):
            ctl2 = senum.GetSession(i).QueryInterface(IAudioSessionControl2)
            pid = ctl2.GetProcessId()
            if not pid or ctl2.GetState() == 2:
                continue
            vol = ctl2.QueryInterface(ISimpleAudioVolume)
            cur = vol.GetMasterVolume()
            for _ in range(rounds):
                t = time.perf_counter(); vol.SetMasterVolume(cur, None); times.append(time.perf_counter() - t)
            names.append(pretty_exe(resolve(pid)[0]))
    return times, names


def show_mic():
    reload_apps()
    users = MicMonitor().poll(time.monotonic())
    if not users:
        print("no app is using the microphone right now")
    for kind, v in sorted(users):
        a = apps.by_exe(v) if kind == "exe" else apps.by_pkg(v)
        print(f"{kind:4s} {v:<45} -> {a.name + ' (' + a.kind + ')' if a else 'not in the app list'}")


def show_media():
    reload_apps()
    m = Media()
    for _ in range(30):
        if m.items or m.err:
            break
        time.sleep(0.1)
    m.close()
    if not m.items:
        print(m.err or "no media sessions (nothing has registered media controls)")
    for it in m.items:
        a = apps.by_aumid(it["aumid"])
        print(f"{it['aumid']:<55} {it['status']:<8} {it['title'][:30]!r:<33} -> {a.name if a else 'not in the app list'}")


# ---------------- main loop ----------------
def pause_spec(hosts):
    if not call.active:
        return None
    # A new player fading down must not release those we already paused.
    all_media = ("all", call_app_prefixes())
    silent = all(d.target == 0 and not d.fade for d in ducks.values() if d.ctl)
    if call.mode == "pause" or (settings["amount"] == 1 and (call.spec == all_media or call.paused or silent)):
        return all_media
    inc = tuple(p for a in apps.apps if a.kind == "browser" and any(a.match_exe(e) for e in hosts)
                for p in a.aumid)
    return ("only", inc) if inc else None


def run_loop(started):
    active_since = quiet_since = stopping = None
    next_poll = last_scan = 0
    targets = []
    while True:
        now = time.monotonic()
        poll_commands()
        if now >= next_poll:
            next_poll = now + POLL_S
            reload_settings()
            reload_apps()
            if stopping is None and stop_requested():
                stopping = now
                log.info("stop requested")
            stamp, sessions, error = audio.latest
            fresh = stamp != last_scan and not error
            if fresh:
                sync(sessions, now)
                last_scan = stamp
            if not stamp or now - stamp > 1:
                error = error or "Windows audio slow"
            users = mic.poll(now)
            sources = detector.update(now, sessions if fresh else [], users) if stopping is None else {}
            # A delayed read is not evidence that a call ended.
            if error and stopping is None:
                quiet_since = None
            release_in = None
            if sources:
                quiet_since = None
                call.sources = sorted(sources)
                if active_since is None:
                    active_since = now
                if now - active_since >= MIN_ACTIVE_S:
                    if not call.active:
                        call.active, call.mode, call.since = True, settings["mode"], time.time()
                        if call.mode == "pause" and (not media or media.err):
                            call.mode = "duck"
                        call.retries = call.retry_at = 0
                        log.info("call started via %s (mode=%s)", ", ".join(call.sources), call.mode)
                        save_state()
                    hosts = {s.owner for s in sessions if s.kind == "browser" and s.label in sources}
                    hosts.update(e for a, _ in sources.values() if a.kind == "browser" for e in a.exe)
                    targets = duck_targets(sessions, hosts)
                    if call.mode == "duck" and fresh:
                        duck_all(targets, now)
                        restore_all(now, keep={s.sid for s in targets})
                    call.spec = pause_spec(hosts)
            elif stopping is not None or fresh:
                active_since = None
                if call.active:
                    if quiet_since is None:
                        quiet_since = now
                    release_in = max(0, RELEASE_S - (now - quiet_since))
                    if not release_in or stopping is not None:
                        log.info("call ended")
                        call.active, call.since, call.spec = False, None, None
                        call.sources, targets, quiet_since = [], [], None
                        save_state()
                else:
                    call.sources = []
            if not call.active or call.mode == "pause":
                restore_all(now)
            # A recovered paused session stays untouched through detection and release.
            if not call.active or call.spec or (sources and now - active_since >= MIN_ACTIVE_S):
                media_reconcile(call.spec)
            if stopping is not None:
                phase = "stopping"
            elif call.active:
                phase = ("releasing" if release_in is not None else "paused" if call.mode == "pause"
                         else "ducking" if any(d.fade for d in ducks.values()) else "ducked")
            elif any(d.ctl for d in ducks.values()) or call.pending:
                phase = "restoring"
            else:
                phase = "arming" if sources else "idle"
            if sharer:
                sharer.note_audio(call.active or bool(sources) or bool(error),
                                  max((s.peak for s in sessions if s.kind != "exclude"
                                       and sharer.app_match(s.label, s.exe, s.owner)), default=0.0))
                sharer.update(settings["share"] and stopping is None)
            if any(d.attempts for d in ducks.values()):
                error = "Volume restore pending"
            elif call.retries:
                error = "Playback restore pending"
            elif any(now - since >= MAX_CALL_S for since in detector.mic_since.values()):
                error = "Stuck microphone ignored"
            publish(started, phase, release_in, sessions, error, targets)
            if stopping is not None:
                if not (ducks or call.paused or call.pending) or now - stopping >= STOP_GRACE_S:
                    return
        step_fades(time.monotonic())
        time.sleep(FADE_STEP_S)


def share_provider():
    """For the now-playing share (runs on its handler threads): -> (items | None, updated, err)"""
    m = media
    if m is None:
        return None, 0.0, "media control unavailable"
    if m.err or not m.updated:
        return None, 0.0, m.err or "media starting"
    return list(m.items), m.updated, None


def share_info():
    cfg, err = call_duck_share.ensure_cfg(BASE_DIR / call_duck_share.PATH_NAME)
    if err:
        print(err)
        sys.exit(1)
    print(f"config : {BASE_DIR / call_duck_share.PATH_NAME}")
    print(f"url    : {call_duck_share.url_for(cfg)}")
    print(f"token  : {cfg['token']}")
    print(f"allow  : {', '.join(cfg['allow_ips'])}")
    print(f"apps   : {', '.join(cfg['apps'])}")
    print(f"sharing: {'ON' if settings['share'] else 'OFF'} (overlay menu -> Now-playing share -> Sharing on)")


def main():
    global media, sharer
    setup_logging()
    if DISABLED_PATH.exists():
        log.info("disabled by user (%s exists); exiting", DISABLED_PATH.name)
        return
    if not setup_kernel_objects():
        log.info("another instance is already running; exiting")
        return
    reload_apps()
    reload_settings()
    load_state()
    setup_command_socket()
    threading.Thread(target=audio.run, name="audio", daemon=True).start()
    media = Media()
    sharer = call_duck_share.ShareServer(BASE_DIR, share_provider, log)
    started = time.time()
    log.info("%s started (python %s, pid %d, media=%s, apps=%d)", APP_NAME, sys.version.split()[0],
             os.getpid(), "ok" if media else "unavailable", len(apps.apps))
    try:
        while True:
            try:
                run_loop(started)
                return
            except Exception:
                log.exception("loop crashed; restarting in %.0fs", RESTART_DELAY)
                time.sleep(RESTART_DELAY)
    finally:
        sharer.stop()
        hard_restore()


if __name__ == "__main__":
    if sys.argv[1:] == ["--list"]:
        list_sessions()
    elif sys.argv[1:] == ["--mic"]:
        show_mic()
    elif len(sys.argv) == 3 and sys.argv[1] == "--bench-json":           # used by find_audio_slowdown.ps1 (runs as the desk user)
        import getpass
        out = Path(sys.argv[2])
        try:
            times, names = measure_set_volume(rounds=1)
            res = {"user": getpass.getuser(), "n": len(times), "apps": names,
                   "avg_ms": round(sum(times) / len(times) * 1000) if times else None,
                   "max_ms": round(max(times) * 1000) if times else None}
        except Exception as e:
            res = {"error": repr(e)}
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(res), "utf-8")
        os.replace(tmp, out)
    elif sys.argv[1:] == ["--bench"]:
        times, names = measure_set_volume()
        if times:
            print(f"{len(names)} sessions, avg {sum(times)*1000/len(times):.0f} ms, max {max(times)*1000:.0f} ms")
        else:
            print("No audio sessions visible")
    elif sys.argv[1:] == ["--media"]:
        show_media()
    elif sys.argv[1:] == ["--share-info"]:
        reload_settings()
        share_info()
    elif sys.argv[1:] in (["--write-apps"], ["--write-apps", "--force"]):          # (re)create call_duck_apps.json from the built-in list
        if APPS_PATH.exists() and "--force" not in sys.argv:
            print(f"{APPS_PATH} exists; add --force to overwrite")
        else:
            APPS_PATH.write_text(json.dumps(DEFAULT_APPS, indent=2), "utf-8")
            print(f"wrote {APPS_PATH}")
    elif len(sys.argv) > 1:
        sys.exit("Unknown option. Use --list, --mic, --media, --bench, --share-info or --write-apps.")
    else:
        try:
            main()
        finally:
            log.info("exiting")
