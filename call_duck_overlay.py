"""
call_duck_overlay.py - Always-on-top status overlay + control panel for call_duck.py (Call Duck).

Pure tkinter + loopback UDP: status in on 127.0.0.1:47811, media-control commands out to
127.0.0.1:47812. It touches no audio APIs, so it can't affect ducking, and it keeps running
if the service dies (shows NO SIGNAL).

Controls
  Left-drag      move it (anywhere on any monitor); it remembers the nearest corner, so
                 when rows are added/removed it grows away from that corner
  Scroll wheel   change the duck amount (5% steps, 10-100%) with an on-screen readout
  Media buttons  previous / play-pause / next for whatever is playing (when shown)
  Right-click    menu:
                   Service        start / stop / restart the service
                   Call action    duck other audio, or pause media
                   Duck amount    presets (or scroll), 100% = silent + pause
                   Duck targets   all other apps, or media apps + browsers only
                   Detected apps  edit the call/media app list (call_duck_apps.json)
                   Now-playing share  turn the read-only network endpoint on/off; panel with
                                  URL, token, allowed IPs and a live log of every fetch
                   Show now playing, Show media controls, Visualizer
                   Show all apps  also list silent / idle audio sessions (normally only call
                                  apps + anything that made sound in the last 10 s)
                   Skin           Classic or any folder in skins/ (see call_duck_skins.py)
                   position, lock, transparency, size, opacity, exit

Overlay settings persist to call_duck_overlay.json; service settings (mode / amount /
targets / visualizer) to call_duck_settings.json, which the service re-reads live.
"Stop" also creates call_duck.disabled so the scheduled task doesn't relaunch it;
"Start" removes it.
Run: pythonw.exe call_duck_overlay.py
"""
import os
import sys
import json
import time
import socket
import ctypes
import threading
import subprocess
import tkinter as tk
from collections import deque
from ctypes import wintypes
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox

import call_duck_skins as skins
import call_duck_share as share
import call_duck_spotify as spotify_mod

LISTEN        = ("127.0.0.1", 47811)
CMD_ADDR      = ("127.0.0.1", 47812)
BASE_DIR      = Path(__file__).resolve().parent
CFG_PATH      = BASE_DIR / "call_duck_overlay.json"
SVC_SETTINGS  = BASE_DIR / "call_duck_settings.json"
APPS_PATH     = BASE_DIR / "call_duck_apps.json"
DISABLED_PATH = BASE_DIR / "call_duck.disabled"
DUCK_SCRIPT   = BASE_DIR / "call_duck.py"
SHARE_PATH    = BASE_DIR / share.PATH_NAME
SHARE_LOG     = BASE_DIR / share.LOG_NAME
TASK_NAME     = "CallDuck"
MUTEX_NAME    = "Local\\CallDuck"
STOP_EVENT    = "Local\\CallDuckStop"

DEFAULTS = {
    "anchor": "ne", "x": None, "y": None, "locked": False, "show_all": False,
    "transparent": False, "size": 10, "alpha": 0.85, "show_track": False, "skin": "classic",
    "show_controls": False,
}
SVC_DEFAULTS = share.SERVICE_DEFAULTS
SHARE_FLASH_S = 3.0     # header SHARE tag lights up this long after a successful fetch
WHEEL_STEP   = 0.05     # duck amount per scroll notch
WHEEL_UP_MORE = True    # scroll up = duck harder (set False to flip)
TOAST_S      = 1.4
HEARD_HOLD_S = 10.0   # non-call apps stay listed this long after their last sound
HEARD_PEAK   = 0.005
AMOUNTS = ((0.5, "50%"), (0.7, "70%"), (0.8, "80%"), (0.9, "90%"), (1.0, "100%  (silent + pause)"))

STALE_S  = 3.0        # no datagram for this long = service presumed dead (status arrives 4x/s)
MARGIN   = 12         # px inset when snapping to a corner
KEY      = "#010101"  # chroma key for transparent mode / framed skins (never use it in skin art)
NAME_CH, DEV_CH, METER_CH, VOL_CH = 12, 14, 8, 11

# Visualizer = blend of two views of the media's peak level:
#   absolute  how loud it really is (so loud music never *looks* quiet)
#   relative  where it sits in the last ~2 s, between two percentiles (so beats/dynamics show
#             instead of a pegged wall). Percentiles, not min/max, so one big hit doesn't squash
#             everything after it.
VIS_WINDOW     = 60     # samples of history (~2 s at 30/s)
VIS_ABS_WEIGHT = 0.45   # share of the bar driven by real loudness (0 = pure auto-range, 1 = raw level)
VIS_ABS_CURVE  = 0.6    # <1 lifts quiet passages in the absolute part
VIS_LOW_PCT    = 0.05   # relative floor percentile
VIS_HIGH_PCT   = 0.90   # relative ceiling percentile (ignores the top 10% of spikes)
VIS_MIN_RANGE  = 0.20   # never stretch the relative range narrower than 20% of the ceiling
VIS_SILENCE    = 0.01   # below this the trace is flat

# process creation flags (numeric so this module imports anywhere)
DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP = 0x00000008, 0x00000200
CREATE_BREAKAWAY_FROM_JOB, CREATE_NO_WINDOW = 0x01000000, 0x08000000


# ---------------- Win32 helpers ----------------
def set_dpi_aware():
    """Physical-pixel coordinates so Tk and GetMonitorInfo agree on multi-monitor/scaled setups."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


_u32 = ctypes.windll.user32
_u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
_u32.MonitorFromPoint.restype = wintypes.HMONITOR
_u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
_u32.GetMonitorInfoW.restype = wintypes.BOOL
MONITOR_DEFAULTTONULL, MONITOR_DEFAULTTONEAREST = 0, 2


def work_area(x, y, nearest=True):
    """(left, top, right, bottom) of the work area (excludes taskbar) of the monitor at x,y."""
    hmon = _u32.MonitorFromPoint(wintypes.POINT(int(x), int(y)),
                                 MONITOR_DEFAULTTONEAREST if nearest else MONITOR_DEFAULTTONULL)
    if not hmon:
        return None
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not _u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    r = mi.rcWork
    return r.left, r.top, r.right, r.bottom


# ---------------- service control ----------------
class ServiceCtl:
    """Start/stop/restart call_duck.py without admin rights. Work runs on a background
    thread; `busy` / `note` are read by the render loop."""
    SYNCHRONIZE, EVENT_MODIFY_STATE = 0x00100000, 0x0002
    PROCESS_TERMINATE, PROCESS_QUERY_LIMITED = 0x0001, 0x1000

    def __init__(self):
        self.busy = None          # label key ('starting'/'stopping'/'restarting') while an action runs
        self.note = None          # (text, monotonic time) result message
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        for fn in (k.OpenMutexW, k.OpenEventW):
            fn.restype = ctypes.c_void_p
            fn.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.SetEvent.argtypes = [ctypes.c_void_p]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                                 wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.k = k

    def running(self):
        h = self.k.OpenMutexW(self.SYNCHRONIZE, False, MUTEX_NAME)
        if h:
            self.k.CloseHandle(h)
            return True
        return False

    def run(self, action, pid=None):
        if self.busy:
            return
        self.busy = {"start": "starting", "stop": "stopping", "restart": "restarting"}[action]  # skin label keys
        threading.Thread(target=self._do, args=(action, pid), daemon=True).start()

    def _do(self, action, pid):
        try:
            if action in ("stop", "restart"):
                self._stop(pid)
            if action in ("start", "restart"):
                self._start()
        except Exception as e:
            self.note = (f"{action} failed: {e!r}", time.monotonic())
        finally:
            self.busy = None

    def _wait(self, want_running, timeout):
        end = time.monotonic() + timeout
        while self.running() != want_running and time.monotonic() < end:
            time.sleep(0.2)
        return self.running() == want_running

    def _stop(self, pid):
        DISABLED_PATH.touch()                     # keep the scheduled task from relaunching it
        if not self.running():
            return
        h = self.k.OpenEventW(self.EVENT_MODIFY_STATE, False, STOP_EVENT)
        if h:
            self.k.SetEvent(h)                    # graceful: fades back up / resumes, then exits
            self.k.CloseHandle(h)
        if self._wait(False, 10):
            return
        if pid and self._kill(pid):               # hung: the state file lets the next start restore volumes
            self._wait(False, 3)
            self.note = ("service didn't stop in time; terminated it", time.monotonic())
        else:
            self.note = ("service didn't stop - end pythonw.exe in Task Manager", time.monotonic())

    def _kill(self, pid):
        h = self.k.OpenProcess(self.PROCESS_TERMINATE | self.PROCESS_QUERY_LIMITED, False, int(pid))
        if not h:
            return False
        try:
            buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            if not self.k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return False
            if Path(buf.value).name.lower() not in ("python.exe", "pythonw.exe"):
                return False                      # pid got reused by something else - leave it alone
            return bool(self.k.TerminateProcess(h, 1))
        finally:
            self.k.CloseHandle(h)

    def _start(self):
        try:
            DISABLED_PATH.unlink()
        except FileNotFoundError:
            pass
        if self.running():
            return
        # Prefer the scheduled task so the service runs under Task Scheduler as usual.
        try:
            r = subprocess.run(["schtasks", "/run", "/tn", TASK_NAME], capture_output=True,
                               timeout=10, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0 and self._wait(True, 5):
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Fallback: launch it directly with this interpreter (the venv's pythonw).
        exe = Path(sys.executable)
        if exe.with_name("pythonw.exe").exists():
            exe = exe.with_name("pythonw.exe")
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen([str(exe), str(DUCK_SCRIPT)], cwd=str(BASE_DIR), creationflags=flags, close_fds=True)
        except OSError:  # job doesn't allow breakaway
            subprocess.Popen([str(exe), str(DUCK_SCRIPT)], cwd=str(BASE_DIR),
                             creationflags=flags & ~CREATE_BREAKAWAY_FROM_JOB, close_fds=True)
        if not self._wait(True, 5):
            self.note = ("service did not start - check call_duck.log", time.monotonic())


# ---------------- formatting ----------------
def trunc(s, n):
    n = max(1, int(n))
    return s if len(s) <= n else s[: n - 1] + "…"




def short_dev(d):
    # "Speakers (Realtek(R) Audio)" -> "Realtek Audio"; "Headset (2- USB Audio)" -> "USB Audio"
    for tm in ("(R)", "(TM)", "®", "™"):
        d = d.replace(tm, "")
    if "(" in d and d.endswith(")"):
        d = d[d.index("(") + 1 : -1]
    d = d.lstrip("0123456789").lstrip("- ") if d[:1].isdigit() else d
    return " ".join(d.split())


def merge_rows(sessions):
    """One row per app per device. Apps can hold several audio sessions on one device (Spotify
    after a device switch or update, browsers per profile): show the loudest/active one, with
    the highest meter and 'ducked' if any of them is."""
    rows = {}
    for s in sessions:
        key = (s["name"], s["dev"])
        r = rows.get(key)
        if r is None:
            rows[key] = dict(s)
            continue
        better = (s["state"] == 1, s.get("peak", 0)) > (r["state"] == 1, r.get("peak", 0))
        merged = dict(s) if better else r
        merged["peak"] = max(s.get("peak", 0), r.get("peak", 0))
        merged["state"] = 1 if 1 in (s["state"], r["state"]) else merged["state"]
        merged["target"] = bool(s.get("target") or r.get("target"))
        if merged.get("orig") is None:
            merged["orig"] = s.get("orig") if s.get("orig") is not None else r.get("orig")
        rows[key] = merged
    return list(rows.values())


def fmt_up(sec):
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    return f"up {h}h{rem // 60:02d}m" if h else f"up {rem // 60}m"


def fmt_clock(sec):
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    return f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60}:{rem % 60:02d}"


def load_json(path, defaults, previous=None):
    try:
        data = json.loads(path.read_text("utf-8-sig"))
        if path == SVC_SETTINGS:
            return share.service_settings(data)
        if isinstance(data, dict):
            d = dict(defaults)
            for k in d:
                v = data.get(k)
                if k in ("x", "y", "size"):
                    if type(v) is int and (k != "size" or 6 <= v <= 40):
                        d[k] = v
                elif k == "anchor":
                    if v in ("nw", "ne", "sw", "se"):
                        d[k] = v
                elif k == "alpha":
                    if type(v) in (float, int) and 0.1 <= v <= 1:
                        d[k] = v
                elif isinstance(v, type(d[k])):
                    d[k] = v
            return d
    except (OSError, ValueError):
        pass
    return dict(previous or defaults)


def save_json(path, data):
    """Atomic write; retries briefly in case the service has the file open at that instant."""
    text = json.dumps(data, indent=2)
    tmp = path.with_suffix(".tmp")
    for _ in range(10):
        try:
            tmp.write_text(text, "utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.02)
    return False


# ---------------- overlay ----------------
class Overlay:
    def __init__(self, sock):
        self.sock = sock
        self.cfg = load_json(CFG_PATH, DEFAULTS)
        self.svc_cfg = load_json(SVC_SETTINGS, SVC_DEFAULTS)
        self.svc = ServiceCtl()
        self.msg = None          # last status datagram
        self.rx_at = None        # monotonic time it arrived
        self.levels = {}         # smoothed meter values
        self.last_heard = {}     # (app, device) -> monotonic time it last made sound
        self.vis = deque([0.0] * 160, maxlen=160)   # visualizer history (normalized 0..1), newest last
        self.vis_raw = deque(maxlen=VIS_WINDOW)     # raw peaks for auto-ranging
        self.vis_rx = 0.0
        self.size = (0, 0)
        self.drag = None
        self.skin = None
        self.menu_open = False
        self.btn_down = None      # media button being pressed
        self._btn_rects = {}      # media button hit boxes (canvas coords)
        self.toast = None         # scroll readout visible until this monotonic time
        self._save_job = None
        self._cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.share_win = None     # SharePanel while open

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)          # no title bar, no taskbar entry
        self.root.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bd=0)
        self.canvas.pack()

        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_motion)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Button-3>", self.on_menu)
        self.canvas.bind("<MouseWheel>", self.on_wheel)          # Windows
        self.canvas.bind("<Button-4>", self.on_wheel)            # X11 (dev/testing)
        self.canvas.bind("<Button-5>", self.on_wheel)

        self.build_menu()
        self.ensure_on_screen()
        self.apply_style()
        self.root.deiconify()
        self.root.after(0, self.tick)
        self.root.after(2000, self.keep_on_top)

    # ----- menu / settings -----
    def build_menu(self):
        r = self.root
        self.v_locked = tk.BooleanVar(r, self.cfg["locked"])
        self.v_all = tk.BooleanVar(r, self.cfg["show_all"])
        self.v_tr = tk.BooleanVar(r, self.cfg["transparent"])
        self.v_size = tk.IntVar(r, self.cfg["size"])
        self.v_alpha = tk.DoubleVar(r, self.cfg["alpha"])
        self.v_track = tk.BooleanVar(r, self.cfg["show_track"])
        self.v_mode = tk.StringVar(r, self.svc_cfg["mode"])
        self.v_amount = tk.DoubleVar(r, self.svc_cfg["amount"])
        self.v_vis = tk.BooleanVar(r, self.svc_cfg["visualizer"])
        self.v_targets = tk.StringVar(r, self.svc_cfg["targets"])
        self.v_controls = tk.BooleanVar(r, self.cfg["show_controls"])
        self.v_share = tk.BooleanVar(r, self.svc_cfg["share"] is True)

        m = tk.Menu(r, tearoff=0, postcommand=self.refresh_menu)

        svc = tk.Menu(m, tearoff=0, postcommand=self.refresh_menu)
        svc.add_command(label="Service: …", state="disabled")
        svc.add_separator()
        svc.add_command(label="Start", command=lambda: self.svc.run("start"))
        svc.add_command(label="Stop", command=lambda: self.svc.run("stop", self.svc_pid()))
        svc.add_command(label="Restart", command=lambda: self.svc.run("restart", self.svc_pid()))
        m.add_cascade(label="Service", menu=svc)
        self.svc_menu = svc

        mode = tk.Menu(m, tearoff=0)
        mode.add_radiobutton(label="Duck volume", value="duck", variable=self.v_mode, command=self.on_svc_setting)
        mode.add_radiobutton(label="Pause music", value="pause", variable=self.v_mode, command=self.on_svc_setting)
        m.add_cascade(label="Call action", menu=mode)
        amt = tk.Menu(m, tearoff=0)
        for v, label in AMOUNTS:
            amt.add_radiobutton(label=label, value=v, variable=self.v_amount, command=self.on_svc_setting)
        m.add_cascade(label="Duck amount", menu=amt)
        self.amount_index = m.index("end")
        tg = tk.Menu(m, tearoff=0)
        tg.add_radiobutton(label="All other apps", value="all", variable=self.v_targets, command=self.on_svc_setting)
        tg.add_radiobutton(label="Media apps + browsers only", value="media", variable=self.v_targets, command=self.on_svc_setting)
        m.add_cascade(label="Duck targets", menu=tg)
        da = tk.Menu(m, tearoff=0)
        da.add_command(label="Edit app list\u2026", command=self.edit_apps)
        da.add_command(label="Open Call Duck folder", command=lambda: self.open_path(BASE_DIR))
        m.add_cascade(label="Detected apps", menu=da)
        sh = tk.Menu(m, tearoff=0)
        sh.add_checkbutton(label="Sharing on", variable=self.v_share, command=self.on_svc_setting)
        sh.add_command(label="Share panel & fetch log\u2026", command=self.open_share_panel)
        sh.add_separator()
        sh.add_command(label="Copy URL", command=lambda: self.copy_share("url"))
        sh.add_command(label="Copy token", command=lambda: self.copy_share("token"))
        m.add_cascade(label="Now-playing share", menu=sh)
        m.add_separator()
        m.add_checkbutton(label="Show now playing", variable=self.v_track, command=self.on_setting)
        m.add_checkbutton(label="Show media controls", variable=self.v_controls, command=self.on_setting)
        m.add_checkbutton(label="Visualizer", variable=self.v_vis, command=self.on_svc_setting)
        m.add_checkbutton(label="Show all apps", variable=self.v_all, command=self.on_setting)
        m.add_separator()

        snap = tk.Menu(m, tearoff=0)
        for label, a in (("Top left", "nw"), ("Top right", "ne"),
                         ("Bottom left", "sw"), ("Bottom right", "se")):
            snap.add_command(label=label, command=lambda a=a: self.snap(a))
        m.add_cascade(label="Snap to corner", menu=snap)
        m.add_checkbutton(label="Lock position", variable=self.v_locked, command=self.on_setting)
        self.v_skin = tk.StringVar(r, self.cfg["skin"])
        sk = tk.Menu(m, tearoff=0, postcommand=self.refresh_skin_menu)
        m.add_cascade(label="Skin", menu=sk)
        self.skin_menu = sk
        m.add_checkbutton(label="Transparent background", variable=self.v_tr, command=self.on_setting)
        size = tk.Menu(m, tearoff=0)
        for label, v in (("Small", 8), ("Medium", 10), ("Large", 12), ("X-Large", 14)):
            size.add_radiobutton(label=label, value=v, variable=self.v_size, command=self.on_setting)
        m.add_cascade(label="Size", menu=size)
        op = tk.Menu(m, tearoff=0)
        for v in (1.0, 0.85, 0.7, 0.5):
            op.add_radiobutton(label=f"{v:.0%}", value=v, variable=self.v_alpha, command=self.on_setting)
        m.add_cascade(label="Opacity", menu=op)
        m.add_separator()
        m.add_command(label="Reset position", command=lambda: self.snap("ne", primary=True))
        m.add_command(label="Exit overlay", command=self.root.destroy)
        self.menu = m

    def svc_pid(self):
        m = self.msg
        if m and self.rx_at and time.monotonic() - self.rx_at < STALE_S:
            return m.get("pid")
        return None

    def refresh_menu(self):
        """Runs right before the menu opens: sync with the settings file and service state."""
        if self._save_job:
            self.root.after_cancel(self._save_job)
            self._save_svc()
        self.svc_cfg = load_json(SVC_SETTINGS, SVC_DEFAULTS, self.svc_cfg)
        self.v_mode.set(self.svc_cfg["mode"])
        self.v_amount.set(self.svc_cfg["amount"])
        self.v_vis.set(self.svc_cfg["visualizer"])
        self.v_targets.set(self.svc_cfg["targets"])
        self.v_share.set(self.svc_cfg["share"] is True)
        running = self.svc.running()
        if self.svc.busy:
            label = f"Service: {self.svc.busy.lower()}"
        elif running:
            pid = self.svc_pid()
            label = f"Service: running (pid {pid})" if pid else "Service: running"
        elif DISABLED_PATH.exists():
            label = "Service: stopped (by you)"
        else:
            label = "Service: not running"
        idle = self.svc.busy is None
        sm = self.svc_menu
        sm.entryconfigure(0, label=label)
        sm.entryconfigure(2, state="normal" if idle and not running else "disabled")
        sm.entryconfigure(3, state="normal" if idle and running else "disabled")
        sm.entryconfigure(4, state="normal" if idle else "disabled")
        amt = f"Duck amount  ({self.svc_cfg['amount']:.0%})"
        self.menu.entryconfigure(self.amount_index, label=amt if self.v_mode.get() == "duck" else amt + "  - duck mode only")

    def refresh_skin_menu(self):
        """Rebuilt on every post so new skin folders show up without a restart."""
        sm = self.skin_menu
        sm.delete(0, "end")
        for sid, name in skins.list_skins():
            sm.add_radiobutton(label=name, value=sid, variable=self.v_skin, command=self.on_skin)
        sm.add_separator()
        sm.add_command(label="Reload skin", command=lambda: self.apply_style(reload_skin=True))
        sm.add_command(label="Open skins folder", command=self.open_skins_folder)

    def on_skin(self):
        self.cfg["skin"] = self.v_skin.get()
        save_json(CFG_PATH, self.cfg)
        self.apply_style(reload_skin=True)

    def open_skins_folder(self):
        try:
            skins.SKINS_DIR.mkdir(exist_ok=True)
        except OSError:
            pass
        self.open_path(skins.SKINS_DIR)

    def open_path(self, path):
        try:
            os.startfile(path)
        except (OSError, AttributeError) as e:
            self.svc.note = (f"could not open {path}: {e}", time.monotonic())

    def edit_apps(self):
        """Open the app list in Notepad; the service picks up saved changes within a second."""
        if not APPS_PATH.exists():   # recreate it from the service's built-in list
            try:
                subprocess.run([sys.executable, str(DUCK_SCRIPT), "--write-apps"], cwd=str(BASE_DIR),
                               timeout=20, creationflags=CREATE_NO_WINDOW, capture_output=True)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            subprocess.Popen(["notepad.exe", str(APPS_PATH)], creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            self.svc.note = (f"could not open app list: {e}", time.monotonic())

    # ----- now-playing share -----
    def open_share_panel(self):
        if self.share_win and self.share_win.alive():
            self.share_win.lift()
        else:
            self.share_win = SharePanel(self)

    def copy_share(self, what):
        cfg, err = share.ensure_cfg(SHARE_PATH)
        if err:
            self.svc.note = (err, time.monotonic())
            return
        shr = (self.msg or {}).get("share") or {}
        text = cfg["token"] if what == "token" else (shr.get("url") or share.url_for(cfg))
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.svc.note = (f"share {what} copied to clipboard", time.monotonic())

    # ----- scroll wheel / media buttons -----
    def on_wheel(self, e):
        up = (getattr(e, "delta", 0) > 0) or getattr(e, "num", None) == 4
        step = WHEEL_STEP if up == WHEEL_UP_MORE else -WHEEL_STEP
        amt = round(min(1.0, max(0.1, self.svc_cfg["amount"] + step)), 2)
        self.svc_cfg["amount"] = amt
        self.v_amount.set(amt)
        self.toast = time.monotonic() + TOAST_S
        if self._save_job:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(350, self._save_svc)   # one write per burst of notches
        self.render()

    def _save_svc(self):
        self._save_job = None
        if not save_json(SVC_SETTINGS, self.svc_cfg):
            self.svc.note = ("could not save settings", time.monotonic())

    def _button_at(self, x, y):
        for name, (x0, y0, x1, y1) in self._btn_rects.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return name
        return None

    def send_cmd(self, action):
        try:
            self._cmd_sock.sendto(json.dumps({"cmd": "media", "action": action}).encode(), CMD_ADDR)
        except OSError:
            pass

    def on_menu(self, e):
        # The overlay is topmost and re-asserts it every 2 s; while the menu is up, step out of the
        # topmost band so the popup always draws above it, then take topmost back afterwards.
        self.menu_open = True
        self.root.attributes("-topmost", False)
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()
            self.root.after(100, self.menu_closed)

    def menu_closed(self):
        self.menu_open = False
        self.root.attributes("-topmost", True)

    def on_setting(self):
        self.cfg.update(locked=self.v_locked.get(), show_all=self.v_all.get(),
                        transparent=self.v_tr.get(), size=self.v_size.get(),
                        alpha=self.v_alpha.get(), show_track=self.v_track.get(),
                        show_controls=self.v_controls.get())
        save_json(CFG_PATH, self.cfg)
        self.apply_style()

    def on_svc_setting(self):
        self.svc_cfg.update(mode=self.v_mode.get(), amount=round(self.v_amount.get(), 2),
                            targets=self.v_targets.get(), visualizer=self.v_vis.get(),
                            share=self.v_share.get())
        if not save_json(SVC_SETTINGS, self.svc_cfg):
            self.svc.note = ("could not save settings", time.monotonic())
        self.size = (0, 0)
        self.render()

    def apply_style(self, reload_skin=False):
        if reload_skin or self.skin is None:
            self.skin, err = skins.load(self.root, self.cfg["skin"])
            if err:
                self.svc.note = (err, time.monotonic())   # cfg["skin"] kept, so "Reload skin" retries it
            self.v_skin.set(self.skin.id)
        S = self.skin
        sz, fam = self.cfg["size"], S.family()
        self.font = tkfont.Font(root=self.root, family=fam, size=sz)
        self.bold = tkfont.Font(root=self.root, family=fam, size=sz, weight="bold")
        self.small = tkfont.Font(root=self.root, family=fam, size=max(7, sz - 2))
        self.title_font = self.bold if S.title_bold else self.font
        self.toast_font = tkfont.Font(root=self.root, family=fam, size=int(sz * 1.5), weight="bold")
        self.lh = self.font.metrics("linespace")
        self.cw = self.font.measure("0")
        tr = self.cfg["transparent"]
        S.set_zoom(self.lh)
        S.set_mode(tr)
        keyed = tr or S.frame is not None      # framed skins: pixels outside the art are see-through
        bg = KEY if keyed else S.colors["panel"]
        self.root.configure(bg=bg)
        self.canvas.configure(bg=bg)
        try:
            self.root.attributes("-transparentcolor", KEY if keyed else "")
        except tk.TclError:
            self.root.attributes("-transparentcolor", KEY if keyed else "#FF00FE")
        self.root.attributes("-alpha", self.cfg["alpha"])
        self.size = (0, 0)  # force re-layout
        self.render()

    # ----- positioning -----
    def ensure_on_screen(self):
        x, y = self.cfg["x"], self.cfg["y"]
        if x is None or y is None or work_area(x, y, nearest=False) is None:
            self.snap("ne", primary=True, place=False)  # monitor unplugged / first run

    def snap(self, anchor, primary=False, place=True):
        if primary:
            l, t, r, b = work_area(0, 0)  # primary monitor always contains (0,0)
        else:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            l, t, r, b = work_area(x + self.size[0] / 2, y + self.size[1] / 2)
        self.cfg["anchor"] = anchor
        self.cfg["x"] = r - MARGIN if anchor[1] == "e" else l + MARGIN
        self.cfg["y"] = b - MARGIN if anchor[0] == "s" else t + MARGIN
        save_json(CFG_PATH, self.cfg)
        if place:
            self.place()

    def place(self):
        w, h = self.size
        a, ax, ay = self.cfg["anchor"], self.cfg["x"], self.cfg["y"]
        x = ax - w if a[1] == "e" else ax
        y = ay - h if a[0] == "s" else ay
        self.root.geometry(f"{w}x{h}+{int(x)}+{int(y)}")

    def on_press(self, e):
        b = self._button_at(e.x, e.y)
        if b:
            self.btn_down, self.drag = b, None
            self.render()
            return
        if self.cfg["locked"]:
            self.drag = None
            return
        self.drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def on_motion(self, e):
        if self.drag:
            self.root.geometry(f"+{e.x_root - self.drag[0]}+{e.y_root - self.drag[1]}")

    def on_release(self, e):
        if self.btn_down:
            b, self.btn_down = self.btn_down, None
            if self._button_at(e.x, e.y) == b:
                self.send_cmd(b)
            self.render()
            return
        if not self.drag:
            return
        self.drag = None
        x, y = self.root.winfo_x(), self.root.winfo_y()
        w, h = self.size
        l, t, r, b = work_area(x + w / 2, y + h / 2)
        # Anchor to the nearest corner of whichever monitor it was dropped on.
        a = ("s" if y + h / 2 > (t + b) / 2 else "n") + ("e" if x + w / 2 > (l + r) / 2 else "w")
        self.cfg.update(anchor=a,
                        x=x + w if a[1] == "e" else x,
                        y=y + h if a[0] == "s" else y)
        save_json(CFG_PATH, self.cfg)

    def keep_on_top(self):
        if not self.menu_open:
            self.root.attributes("-topmost", True)  # some apps/fullscreen transitions knock it down
        self.root.after(2000, self.keep_on_top)

    # ----- data -----
    def tick(self):
        now = time.monotonic()
        try:
            while True:  # drain the socket
                data, _ = self.sock.recvfrom(65535)
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("k") == "lv":
                    self.vis_push(float(obj.get("p", 0.0)))
                    self.vis_rx = now
                elif "t" in obj and "phase" in obj:
                    self.msg = obj
                    self.rx_at = now
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass
        vis_on = self.v_vis.get()
        if vis_on and now - self.vis_rx > 0.3:
            self.vis_push(0.0)  # feed stopped: let the trace fall flat instead of freezing
        self.render()
        self.root.after(33 if vis_on else 100, self.tick)

    def vis_push(self, p):
        """Normalize a raw peak against recent history and append it to the trace."""
        self.vis_raw.append(p)
        if p < VIS_SILENCE:
            self.vis.append(0.0)
            return
        srt = sorted(self.vis_raw)
        last = len(srt) - 1
        lo, hi = srt[int(last * VIS_LOW_PCT)], srt[int(last * VIS_HIGH_PCT)]
        rng = max(hi - lo, hi * VIS_MIN_RANGE, 1e-6)
        rel = min(1.0, max(0.0, (p - lo) / rng))
        absl = min(1.0, p) ** VIS_ABS_CURVE
        self.vis.append(VIS_ABS_WEIGHT * absl + (1 - VIS_ABS_WEIGHT) * rel)

    # ----- drawing -----
    def text(self, x, y, s, color, font, anchor="nw"):
        if self.cfg["transparent"]:  # drop shadow keeps it readable on any wallpaper
            self.canvas.create_text(x + 1, y + 1, text=s, fill=self.skin.colors["shadow"], font=font, anchor=anchor)
        self.canvas.create_text(x, y, text=s, fill=color, font=font, anchor=anchor)

    def dot(self, x, y, d, color, filled):
        fill, shape = (color if filled else ""), self.skin.glyphs["dot"]
        if shape == "square":
            self.canvas.create_rectangle(x, y, x + d, y + d, fill=fill, outline=color)
        elif shape == "diamond":
            h = d / 2
            self.canvas.create_polygon(x + h, y, x + d, y + h, x + h, y + d, x, y + h, fill=fill, outline=color)
        else:
            self.canvas.create_oval(x, y, x + d, y + d, fill=fill, outline=color, width=1)

    def header_status(self, m, stale, now):
        """-> (text, palette token, badge state)"""
        S = self.skin
        if self.svc.busy:
            return S.label(self.svc.busy), "info", "restore"
        if m is None or stale:
            if DISABLED_PATH.exists():
                return S.label("stopped"), "dim", "off"
            if m is None:
                return S.label("waiting"), "dim", "off"
            return S.label("no_signal", secs=f"{now - self.rx_at:.0f}"), "err", "off"
        ph, amount, paused = m.get("phase"), m.get("amount", 0.8), m.get("paused_by_us")
        if ph == "ducked":
            if amount >= 1.0:
                return S.label("muted_paused" if paused else "muted"), "warn", "call"
            return S.label("ducked", pct=f"{amount:.0%}"), "warn", "call"
        if ph == "paused":
            return S.label("paused_for_call" if paused else "on_call"), "warn", "call"
        if ph == "releasing":
            return S.label("releasing", secs=f"{m.get('release_in') or 0:.1f}"), "info", "call"
        key, tok, badge = {
            "idle": ("idle", "ok", "idle"), "arming": ("arming", "info", "idle"),
            "ducking": ("ducking", "warn", "call"), "restoring": ("restoring", "info", "restore"),
            "stopping": ("stopping", "info", "restore"), "error": ("error", "err", "off"),
        }.get(ph, (None, "fg", "idle"))
        return (S.label(key) if key else str(ph).upper()), tok, badge

    def draw_button(self, name, x, y, w, h, enabled, playing=False):
        """Media button drawn from shapes (font-independent, skin-coloured). Hit box recorded."""
        S, C, c = self.skin, self.skin.colors, self.canvas
        pressed = self.btn_down == name
        c.create_rectangle(x, y, x + w, y + h, fill=C["info"] if pressed else C["track"], width=0)
        fg = C["fg"] if enabled else C["dim"]
        cx, cy, r = x + w / 2, y + h / 2, h * 0.28
        bar = max(2.0, r * 0.35)
        if name == "playpause":
            if playing:
                c.create_rectangle(cx - r * 0.75, cy - r, cx - r * 0.75 + bar, cy + r, fill=fg, width=0)
                c.create_rectangle(cx + r * 0.75 - bar, cy - r, cx + r * 0.75, cy + r, fill=fg, width=0)
            else:
                c.create_polygon(cx - r * 0.7, cy - r, cx + r, cy, cx - r * 0.7, cy + r, fill=fg, outline=fg)
        elif name == "prev":
            c.create_rectangle(cx - r, cy - r, cx - r + bar, cy + r, fill=fg, width=0)
            c.create_polygon(cx + r, cy - r, cx - r + bar, cy, cx + r, cy + r, fill=fg, outline=fg)
        else:
            c.create_polygon(cx - r, cy - r, cx + r - bar, cy, cx - r, cy + r, fill=fg, outline=fg)
            c.create_rectangle(cx + r - bar, cy - r, cx + r, cy + r, fill=fg, width=0)
        if enabled:
            self._btn_rects[name] = (x, y, x + w, y + h)

    def render(self):
        if self.skin is None:
            return
        S, C = self.skin, self.skin.colors
        c, lh, cw = self.canvas, self.lh, self.cw
        c.delete("all")
        self._btn_rects = {}
        pad = max(4, cw)
        now = time.monotonic()
        m = self.msg
        stale = m is None or now - self.rx_at > STALE_S
        status, stok, badge_state = self.header_status(m, stale, now)
        on_call = bool(m) and not stale and m.get("phase") in ("ducking", "ducked", "paused", "releasing")

        # rows: call apps always; anything else only while it's making sound (+HEARD_HOLD_S so rows
        # don't flicker between songs). "Show all apps" lists every session, silent ones included.
        shown = []
        if m:
            order = {"call": 0, "media": 1, "browser": 2, "other": 3, "exclude": 5}
            for s in merge_rows(m.get("sessions", [])):
                key = (s["name"], s["dev"])
                if s.get("peak", 0) > HEARD_PEAK and not stale:
                    self.last_heard[key] = now
                heard = now - self.last_heard.get(key, -1e9) < HEARD_HOLD_S
                if self.cfg["show_all"] or s.get("kind") == "call" or (heard and s.get("kind") != "exclude"):
                    shown.append(s)
            shown.sort(key=lambda s: (order.get(s.get("kind"), 4), s["name"].lower(), s["dev"]))
        err = m.get("err") if m else None
        err_tok = "err"
        if self.svc.note and now - self.svc.note[1] < 10:
            err = self.svc.note[0]
        elif not err and m and not stale:
            if m.get("media_err"):
                err, err_tok = m["media_err"], "warn"
            elif m.get("audio_lag"):
                err, err_tok = f"Windows audio is slow ({m['audio_lag']:.1f}s per volume change)", "warn"
            elif (m.get("share") or {}).get("err"):
                err = m["share"]["err"]

        # layout (unchanged by skins: columns in character widths)
        dot = int(lh * 0.45)
        x_dot = pad
        x_name = x_dot + dot + cw
        x_dev = x_name + (NAME_CH + 1) * cw
        x_met = x_dev + (DEV_CH + 1) * cw
        met_w = METER_CH * cw
        x_vol = x_met + met_w + cw
        W = x_vol + VOL_CH * cw + pad
        inner = W - 2 * pad
        show_vis = self.v_vis.get()
        show_track = self.cfg["show_track"]
        show_ctl = self.cfg["show_controls"]
        vis_h = int(lh * S.vis["height"])
        n_rows = len(shown) + (1 if err else 0)
        H = pad * 2 + lh + pad // 2
        H += (vis_h + pad // 2) if show_vis else 0
        H += (lh + 4 + pad // 2) if show_track else 0
        H += (lh + pad // 2) if show_ctl else 0
        H += lh * n_rows

        # header
        self.text(pad, pad, S.title, C["title"], self.title_font)
        x_status = pad + max(12 * cw, self.title_font.measure(S.title) + cw)
        self.text(x_status, pad, status, C.get(stok, C["fg"]), self.bold)
        if m:
            if on_call and m.get("call_since"):
                src = ", ".join(m.get("call_sources") or [])
                right = (trunc(src, 12) + "  " if src else "") + fmt_clock(time.time() - m["call_since"])
                self.text(W - pad, pad, right, C["warn"], self.bold, anchor="ne")
            else:
                up = (time.time() if not stale else m["t"]) - m.get("started", m["t"])
                up_s = fmt_up(up)
                self.text(W - pad, pad + 1, up_s, C["dim"], self.small, anchor="ne")
                shr = None if stale else m.get("share")
                if shr and shr.get("on"):   # "SHARE" tag: lit briefly after each successful fetch
                    last = shr.get("last") or {}
                    fresh = last.get("code") == 200 and time.time() - last.get("t", 0) < SHARE_FLASH_S
                    self.text(W - pad - self.small.measure(up_s) - cw, pad + 1, S.label("share"),
                              C["ok"] if fresh else C["info"], self.small, anchor="ne")
        y = pad + lh + pad // 2

        # visualizer: scrolling peak trace of the media that would be ducked
        if show_vis:
            V = S.vis
            bw, gap = max(2, int(cw * V["bar"])), max(1, int(cw * V["gap"]))
            n = max(1, (inner + gap) // (bw + gap))
            vals = list(self.vis)[-n:]
            mid, bot = y + vis_h / 2, y + vis_h
            vstate = "off" if stale else ("call" if on_call else "idle")
            cols, lows = S.vis_colors[vstate], S.vis_lower[vstate]
            if V["style"] == "mirror" and S.centerline:
                c.create_line(pad, mid, pad + inner, mid, fill=S.centerline)
            x0 = pad + inner - len(vals) * (bw + gap) + gap
            for i, v in enumerate(vals):
                x = x0 + i * (bw + gap)
                k = min(len(cols) - 1, int(v * len(cols)))
                if V["style"] == "mirror":
                    hh = max(1.0, v * (vis_h / 2 - 1))
                    if lows:
                        c.create_rectangle(x, mid - hh, x + bw, mid, fill=cols[k], width=0)
                        c.create_rectangle(x, mid, x + bw, mid + hh, fill=lows[k], width=0)
                    else:
                        c.create_rectangle(x, mid - hh, x + bw, mid + hh, fill=cols[k], width=0)
                elif V["style"] == "bars":
                    h = max(1.0, v * (vis_h - 1))
                    c.create_rectangle(x, bot - h, x + bw, bot, fill=cols[k], width=0)
                else:  # blocks
                    seg = V["segments"]
                    pitch = vis_h / seg
                    for j in range(max(1, round(v * seg)) if v > 0 else 0):
                        c.create_rectangle(x, bot - (j + 1) * pitch + 1, x + bw, bot - j * pitch,
                                           fill=cols[k], width=0)
            y += vis_h + pad // 2

        info = m.get("media") if (m and not stale) else None
        has_track = bool(info and (info.get("title") or info.get("artist")))

        # now playing
        if show_track:
            if has_track:
                st = info.get("status")
                icon, icol = {"playing": (S.glyphs["playing"], C["ok"]),
                              "paused": (S.glyphs["paused"], C["warn"])}.get(st, (S.glyphs["stopped"], C["dim"]))
                pos, dur = info.get("pos") or 0.0, info.get("dur") or 0.0
                if st == "playing":
                    pos += max(0.0, time.time() - info.get("t", time.time()))
                pos = min(pos, dur) if dur else pos
                clock = f"{fmt_clock(pos)}/{fmt_clock(dur)}" if dur else ""
                if not show_ctl and info.get("app"):
                    clock = f"{info['app']}  {clock}".strip()
                avail = (inner - 2 * cw - len(clock) * self.small.measure("0")) // cw - 1
                line = f"{info.get('title', '')} — {info.get('artist', '')}".strip(" —")
                self.text(pad, y, icon, icol, self.font)
                self.text(pad + 2 * cw, y, trunc(line, avail), C["fg"], self.font)
                if clock:
                    self.text(W - pad, y + 1, clock, C["dim"], self.small, anchor="ne")
                by = y + lh + 1
                c.create_rectangle(pad, by, pad + inner, by + 2, fill=C["track"], width=0)
                if dur:
                    c.create_rectangle(pad, by, pad + int(inner * min(1.0, pos / dur)), by + 2, fill=icol, width=0)
            else:
                why = (m.get("media_err") if m else None) or S.label("nothing_playing")
                self.text(pad, y, S.glyphs["note"], C["dim"], self.font)
                self.text(pad + 2 * cw, y, trunc(why, inner // cw - 3), C["dim"], self.font)
            y += lh + 4 + pad // 2

        # media controls
        if show_ctl:
            bwid, bh = int(lh * 1.7), lh - 2
            playing = bool(info and info.get("status") == "playing")
            x = pad
            for name, ok in (("prev", bool(info and info.get("can_prev", True))), ("playpause", bool(info)),
                             ("next", bool(info and info.get("can_next", True)))):
                self.draw_button(name, x, y + 1, bwid, bh, ok, playing)
                x += bwid + cw // 2
            if info:
                label = info.get("app") or ""
                if not show_track and has_track:
                    label = f"{info.get('title', '')} — {label}".strip(" —")
                self.text(W - pad, y + 1, trunc(label, (W - pad - x) // cw - 1), C["dim"], self.small, anchor="ne")
            else:
                self.text(x + cw, y, trunc(S.label("nothing_playing"), (W - pad - x) // cw - 2), C["dim"], self.small)
            y += lh + pad // 2

        # app rows
        mh = max(3, int(lh * S.meter["height"]))
        for s in shown:
            ducked = s.get("orig") is not None
            active = s["state"] == 1
            is_call = s.get("kind") == "call"
            key = (s["name"], s["dev"])
            lvl = max(s["peak"], self.levels.get(key, 0) * 0.75)  # fast attack, smooth fall
            self.levels[key] = lvl
            if stale:
                dcol = ncol = vcol = mcol = C["dim"]
            else:
                dcol = C["warn"] if ducked else C["info"] if (is_call and active) else C["ok"] if active else C["dim"]
                ncol = C["fg"]
                vcol = C["warn"] if ducked else C["fg"]
                mcol = C["warn"] if ducked else C["info"] if is_call else C["ok"]
            self.dot(x_dot, y + (lh - dot) // 2, dot, dcol, active)
            self.text(x_name, y, trunc(s["name"], NAME_CH), ncol, self.font)
            self.text(x_dev, y, trunc(short_dev(s["dev"]), DEV_CH), C["dim"], self.font)
            my = y + (lh - mh) // 2
            if S.meter["style"] == "segments":
                sw, sg = S.meter["segment"] * S.zoom, S.meter["gap"] * S.zoom
                nseg = max(1, (met_w + sg) // (sw + sg))
                lit = int(nseg * min(1.0, lvl)) if lvl > 0.002 else 0
                for j in range(nseg):
                    sx = x_met + j * (sw + sg)
                    c.create_rectangle(sx, my, sx + sw, my + mh, fill=mcol if j < lit else C["track"], width=0)
            else:
                c.create_rectangle(x_met, my, x_met + met_w, my + mh, fill=C["track"], width=0)
                if lvl > 0.002:
                    c.create_rectangle(x_met, my, x_met + int(met_w * min(1.0, lvl)), my + mh,
                                       fill=mcol, width=0)
            vol = f"{s['vol']:.0%}" + (f" {S.glyphs['restore']}{s['orig']:.0%}" if ducked else "")
            self.text(x_vol, y, vol, vcol, self.font)
            y += lh
        if err:
            self.text(pad, y, trunc(err, inner // cw), C[err_tok], self.small)

        # scroll-wheel readout
        if self.toast and now < self.toast:
            amt = self.svc_cfg["amount"]
            big = self.toast_font
            msg = S.label("toast_mute") if amt >= 1.0 else S.label("toast_amount", pct=f"{amt:.0%}")
            sub = S.label("toast_pause_mode") if self.svc_cfg.get("mode") == "pause" else None
            tw = max(big.measure(msg), self.small.measure(sub) if sub else 0, 16 * cw) + 4 * pad
            th = big.metrics("linespace") + 8 + 3 * pad + (self.small.metrics("linespace") if sub else 0)
            tw, th = min(tw, W - 2), min(th, H - 2)
            tx, ty = (W - tw) / 2, (H - th) / 2
            c.create_rectangle(tx, ty, tx + tw, ty + th, fill=C["panel"], outline=C["warn"], width=2)
            c.create_text(W / 2, ty + pad, text=msg, fill=C["warn"], font=big, anchor="n")
            byy = ty + pad + big.metrics("linespace") + 4
            c.create_rectangle(tx + 2 * pad, byy, tx + tw - 2 * pad, byy + 4, fill=C["track"], width=0)
            c.create_rectangle(tx + 2 * pad, byy, tx + 2 * pad + (tw - 4 * pad) * amt, byy + 4, fill=C["warn"], width=0)
            if sub:
                c.create_text(W / 2, byy + 8, text=sub, fill=C["dim"], font=self.small, anchor="n")
        elif self.toast:
            self.toast = None

        # frame + badge: content was drawn at the usual coordinates, now shift it into the frame
        fr = S.frame if not self.cfg["transparent"] else None   # transparent mode: no frame, no badge
        il, it, ir, ib = fr["inset_px"] if fr else (0, 0, 0, 0)
        FW, FH = W + il + ir, H + it + ib
        bd = S.badge(badge_state, now, FW, FH) if fr else None  # (img, bx, by) relative to frame box
        ux0 = uy0 = 0
        ux1, uy1 = FW, FH
        if bd:
            img, bx, by = bd
            ux0, uy0 = min(0, bx), min(0, by)
            ux1, uy1 = max(FW, bx + img.width()), max(FH, by + img.height())
        fx, fy = -ux0, -uy0
        dx, dy = fx + il, fy + it
        if dx or dy:
            c.move("all", dx, dy)
            self._btn_rects = {k: (a + dx, b + dy, e + dx, f + dy) for k, (a, b, e, f) in self._btn_rects.items()}
        if fr:
            c.tag_lower(c.create_image(fx, fy, image=S.frame_image(FW, FH), anchor="nw"))
        if bd:
            bid = c.create_image(fx + bx, fy + by, image=img, anchor="nw")
            if S.badge_layer == "below":
                c.tag_lower(bid)
        W, H = ux1 - ux0, uy1 - uy0

        if (W, H) != self.size:
            self.size = (W, H)
            c.configure(width=W, height=H)
            if self.drag:
                self.root.geometry(f"{W}x{H}")
            else:
                self.place()


# ---------------- now-playing share panel ----------------
class SharePanel:
    """On/off, URL, token, allowed IPs and a live tail of call_duck_share.log.
    Reads the service's status (Overlay.msg["share"]) and the config file; writes the on/off
    flag through the overlay's normal settings path and the token via call_duck_share.save_cfg."""
    LOG_TAIL_BYTES = 64_000
    LOG_LINES = 400
    COLORS = {"bg": "#16181d", "fg": "#d8dde6", "dim": "#8a93a3", "ok": "#5fd38a", "warn": "#f0b45a",
              "err": "#ff6b6b", "field": "#0f1115", "btn": "#262a33"}

    def __init__(self, ov):
        self.ov = ov
        r, K = ov.root, self.COLORS
        w = self.win = tk.Toplevel(r)
        w.title("Call Duck — now-playing share")
        w.configure(bg=K["bg"], padx=12, pady=10)
        w.attributes("-topmost", True)
        w.protocol("WM_DELETE_WINDOW", self.close)
        ui = skins.pick_family(r, ["Segoe UI", "DejaVu Sans"])
        mono = skins.pick_family(r, ["Consolas", "DejaVu Sans Mono"])
        f, fb, fm = (ui, 10), (ui, 10, "bold"), (mono, 9)
        self._clear_at = 0          # "Clear view": only show log bytes after this offset
        self._log_sig = None

        def lab(row, col, text="", **kw):
            o = tk.Label(w, text=text, bg=K["bg"], fg=kw.pop("fg", K["fg"]), font=kw.pop("font", f),
                         anchor="w", justify="left", **kw)
            o.grid(row=row, column=col, sticky="w", padx=(0, 10), pady=2)
            return o

        def btn(parent, text, cmd):
            return tk.Button(parent, text=text, command=cmd, bg=K["btn"], fg=K["fg"], activebackground=K["field"],
                             activeforeground=K["fg"], relief="flat", font=f, padx=8, pady=1, cursor="hand2")

        tk.Checkbutton(w, text="Share now playing", variable=ov.v_share, command=ov.on_svc_setting,
                       bg=K["bg"], fg=K["fg"], selectcolor=K["field"], activebackground=K["bg"],
                       activeforeground=K["fg"], font=fb, anchor="w").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.status = lab(0, 1, font=fb)
        self.status.grid(columnspan=2, pady=(0, 6))

        rows = (("URL", "url"), ("Token", "token"), ("Allowed IPs", "allow"), ("Apps shared", "apps"),
                ("Fetches", "stats"), ("Spotify link", "spotify"))
        self.val = {}
        for i, (name, key) in enumerate(rows, start=1):
            lab(i, 0, name, fg=K["dim"])
            self.val[key] = lab(i, 1, font=fm if key in ("url", "token") else f, wraplength=620)
        acts = {1: (("Copy", lambda: ov.copy_share("url")),),
                2: (("Copy", lambda: ov.copy_share("token")), ("Regenerate…", self.regenerate)),
                3: (("Edit settings…", self.edit_cfg),),
                6: (("Link Spotify…", self.link_spotify),)}
        for row, items in acts.items():
            box = tk.Frame(w, bg=K["bg"])
            box.grid(row=row, column=2, sticky="e")
            for text, cmd in items:
                btn(box, text, cmd).pack(side="left", padx=(6, 0))

        lab(7, 0, "Fetch log", fg=K["dim"]).grid(pady=(10, 2))
        lab(7, 1, "newest at the bottom · every request, allowed or refused", fg=K["dim"]).grid(pady=(10, 2))
        box = tk.Frame(w, bg=K["bg"])
        box.grid(row=8, column=0, columnspan=3, sticky="nsew")
        self.log = tk.Text(box, width=96, height=16, bg=K["field"], fg=K["fg"], font=fm, relief="flat",
                           wrap="none", padx=6, pady=4, insertbackground=K["fg"])
        sb = tk.Scrollbar(box, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for tag in ("ok", "warn", "err", "dim"):
            self.log.tag_configure(tag, foreground=K[tag])
        self.log.configure(state="disabled")
        w.grid_rowconfigure(8, weight=1)
        w.grid_columnconfigure(1, weight=1)

        bar = tk.Frame(w, bg=K["bg"])
        bar.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        btn(bar, "Close", self.close).pack(side="right")
        btn(bar, "Open log file", lambda: ov.open_path(SHARE_LOG)).pack(side="right", padx=6)
        btn(bar, "Clear view", self.clear_view).pack(side="right")

        w.update_idletasks()
        x = max(0, (w.winfo_screenwidth() - w.winfo_reqwidth()) // 2)
        y = max(0, (w.winfo_screenheight() - w.winfo_reqheight()) // 3)
        w.geometry(f"+{x}+{y}")
        self.refresh()

    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def lift(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()

    def close(self):
        self.win.destroy()
        self.ov.share_win = None

    def regenerate(self):
        if not messagebox.askyesno("Regenerate token",
                                   "Make a new share token?\n\nThe old one stops working within a second; "
                                   "clients will need the new token.", parent=self.win):
            return
        cfg, err = share.ensure_cfg(SHARE_PATH)
        if not err:
            cfg["token"] = share.new_token()
            err = None if share.save_cfg(SHARE_PATH, cfg) else f"could not write {SHARE_PATH.name}"
        self.ov.svc.note = (err or "new share token saved (Copy to send it)", time.monotonic())
        self.refresh(reschedule=False)

    def edit_cfg(self):
        share.ensure_cfg(SHARE_PATH)
        try:
            subprocess.Popen(["notepad.exe", str(SHARE_PATH)], creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            self.ov.svc.note = (f"could not open {SHARE_PATH.name}: {e}", time.monotonic())

    def link_spotify(self):
        """Run `call_duck_spotify.py login` in its own console (it asks for the Client ID once)."""
        py = Path(sys.executable).with_name("python.exe")
        if not py.exists():
            py = Path(sys.executable)
        try:
            subprocess.Popen([str(py), str(BASE_DIR / "call_duck_spotify.py"), "login", "--pause"],
                             cwd=str(BASE_DIR), creationflags=0x00000010)   # CREATE_NEW_CONSOLE
        except (OSError, ValueError) as e:
            self.ov.svc.note = (f"could not start Spotify login: {e}", time.monotonic())

    def clear_view(self):
        try:
            self._clear_at = SHARE_LOG.stat().st_size
        except OSError:
            self._clear_at = 0
        self._log_sig = None

    # ----- periodic refresh -----
    def refresh(self, reschedule=True):
        if not self.alive():
            return
        K, ov, now = self.COLORS, self.ov, time.monotonic()
        cfg, err = share.load_cfg(SHARE_PATH)
        cfg = cfg or share._norm({})
        m = ov.msg
        alive = m is not None and ov.rx_at is not None and now - ov.rx_at < STALE_S
        shr = (m or {}).get("share") if alive else None
        want = ov.v_share.get()
        if not alive:
            text, col = "No service signal — sharing status unknown", K["dim"]
        elif shr is None:
            text, col = "service is an older version without sharing — restart it", K["warn"]
        elif shr.get("err"):
            text, col = shr["err"], K["err"]
        elif shr.get("on"):
            text, col = f"ON — listening on {shr.get('listen')}", K["ok"]
        elif want:
            text, col = "starting…", K["warn"]
        else:
            text, col = "OFF — port closed", K["dim"]
        self.status.configure(text=text, fg=col)

        tok = cfg["token"]
        self.val["url"].configure(text=(shr or {}).get("url") or share.url_for(cfg))
        self.val["token"].configure(text=("•" * 12 + tok[-4:]) if tok else "(created when the service starts)")
        self.val["allow"].configure(text=", ".join(cfg["allow_ips"]) or "(none — everyone refused)",
                                    fg=K["warn"] if cfg["allow_ips"] == ["127.0.0.1"] else K["fg"])
        self.val["apps"].configure(text=", ".join(cfg["apps"]) + (f"   ·  {err}" if err else ""),
                                   fg=K["err"] if err else K["fg"])
        if shr:
            last = shr.get("last")
            s = f"{shr.get('ok', 0)} served, {shr.get('denied', 0)} refused since the service started"
            if last:
                s += (f"   ·  last {time.strftime('%H:%M:%S', time.localtime(last['t']))} "
                      f"from {last['ip']} → {last['code']}")
            self.val["stats"].configure(text=s)
        else:
            self.val["stats"].configure(text="—")
        sp = (shr or {}).get("spotify")
        if sp is None:
            sp = {"linked": bool(spotify_mod.load_link(BASE_DIR).get("refresh_token")), "err": None}
        if sp.get("err"):
            self.val["spotify"].configure(text=sp["err"], fg=K["err"])
        elif sp.get("linked"):
            self.val["spotify"].configure(text="linked — exact track links + album art", fg=K["ok"])
        else:
            self.val["spotify"].configure(text="not linked — Spotify search links only, no album art", fg=K["dim"])
        self._refresh_log()
        if reschedule:
            self.win.after(1000, self.refresh)

    def _refresh_log(self):
        try:
            st = SHARE_LOG.stat()
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            st, sig = None, None
        if sig == self._log_sig:
            return
        self._log_sig = sig
        lines = []
        if st:
            if st.st_size < self._clear_at:     # log rotated
                self._clear_at = 0
            start = max(self._clear_at, st.st_size - self.LOG_TAIL_BYTES)
            try:
                with open(SHARE_LOG, "rb") as fh:
                    fh.seek(start)
                    data = fh.read().decode("utf-8", "replace")
                lines = data.splitlines()
                if start > self._clear_at and lines:
                    lines = lines[1:]           # first line is probably cut in half
            except OSError as e:
                lines = [f"(could not read {SHARE_LOG.name}: {e})"]
        lines = lines[-self.LOG_LINES:] or ["(no fetches yet)"]
        at_bottom = self.log.yview()[1] >= 0.999
        L = self.log
        L.configure(state="normal")
        L.delete("1.0", "end")
        for ln in lines:
            parts = ln.split()
            code = parts[3] if len(parts) > 3 else ""
            tag = ("ok" if code == "200" else "err" if code in ("401", "403") else
                   "dim" if "--" in parts[2:3] or "---" in parts[3:4] or code in ("", "404", "405") else "warn")
            if "---" in parts[3:4]:
                tag = "err"
            L.insert("end", ln + "\n", tag)
        L.configure(state="disabled")
        if at_bottom:
            L.see("end")


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(LISTEN)
    except OSError:
        return  # port taken = another overlay is already running
    sock.setblocking(False)
    set_dpi_aware()
    Overlay(sock).root.mainloop()


if __name__ == "__main__":
    main()
