"""
call_duck_viz.py - real-audio spectrum feed for the now-playing share (GET /viz).

Captures what this PC is actually playing (WASAPI loopback on the default output device),
boils it down to N log-spaced frequency bands + a level + a beat flag, ~30 times a second.
Only numbers leave the machine - never audio. Clients use these values to draw the visualizer.

Runs only while at least one /viz stream is connected; the capture is released a few seconds
after the last one disconnects. The share server decides when frames may carry data (gate):
nothing during a call, nothing unless the shared app (Spotify) is the thing playing.

Needs numpy (pip install numpy). Everything else is comtypes/pycaw, already installed.

Local test (no share/token needed, ungated, Ctrl+C to quit):
    .\\.venv\\Scripts\\python.exe call_duck_viz.py
"""
import ctypes
import json
import logging
import math
import sys
import threading
import time
from collections import deque

try:
    import numpy as np
except ImportError:          # reported by Analyzer.available / the /viz route
    np = None

FPS_DEFAULT = 30
BANDS_DEFAULT = 32
FFT_N = 2048                 # ~43 ms at 48 kHz; 23 Hz bins
F_LO, F_HI = 40.0, 16000.0
DB_FLOOR, DB_CEIL = -66.0, -6.0    # band dB -> 0..255
TILT_DB_PER_OCT = 3.0              # lifts highs so music doesn't look bass-only (pivot 1 kHz)
IDLE_HEARTBEAT_S = 1.0             # gated / silent: one empty frame a second
LINGER_S = 5.0                     # keep capturing this long after the last subscriber leaves
REOPEN_S = 2.0                     # device lost -> retry after
DEVICE_CHECK_S = 3.0               # default output device changed -> reopen


# ---------------- capture (Windows WASAPI loopback) ----------------
class WasapiLoopback:
    """Shared-mode loopback on the default render device (eMultimedia), mixed to mono float32."""

    def __init__(self):
        import comtypes
        from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
        from ctypes import HRESULT, POINTER, c_uint32, c_uint64, c_byte
        from ctypes.wintypes import DWORD
        from pycaw.pycaw import IMMDeviceEnumerator
        from pycaw.api.audioclient import IAudioClient

        class IAudioCaptureClient(IUnknown):
            _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
            _methods_ = (
                COMMETHOD([], HRESULT, "GetBuffer",
                          (["out"], POINTER(POINTER(c_byte)), "ppData"),
                          (["out"], POINTER(c_uint32), "pNumFramesToRead"),
                          (["out"], POINTER(DWORD), "pdwFlags"),
                          (["out"], POINTER(c_uint64), "pu64DevicePosition"),
                          (["out"], POINTER(c_uint64), "pu64QPCPosition")),
                COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
                COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "pNumFrames")),
            )

        self._comtypes, self._IAudioClient, self._ICapture = comtypes, IAudioClient, IAudioCaptureClient
        self._CLSCTX_ALL = CLSCTX_ALL
        self._enum = comtypes.CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
                                               IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        self.client = self.cap = None
        self.device_id = None
        self.rate = 48000
        self._open()

    def default_id(self):
        return self._enum.GetDefaultAudioEndpoint(0, 1).GetId()      # eRender, eMultimedia

    def _open(self):
        dev = self._enum.GetDefaultAudioEndpoint(0, 1)
        self.device_id = dev.GetId()
        client = dev.Activate(self._IAudioClient._iid_, self._CLSCTX_ALL, None).QueryInterface(self._IAudioClient)
        pfmt = client.GetMixFormat()
        fmt = pfmt.contents
        self.rate, self.channels, self.block = fmt.nSamplesPerSec, fmt.nChannels, fmt.nBlockAlign
        bits, tag = fmt.wBitsPerSample, fmt.wFormatTag
        if tag == 0xFFFE:                                          # WAVE_FORMAT_EXTENSIBLE
            raw = ctypes.string_at(ctypes.addressof(fmt), 40)
            tag = int.from_bytes(raw[24:26], "little")             # SubFormat.Data1 low word
        if tag == 3 and bits == 32:
            self.dtype = np.float32
        elif tag == 1 and bits == 16:
            self.dtype = np.int16
        elif tag == 1 and bits == 32:
            self.dtype = np.int32
        else:
            raise RuntimeError(f"unsupported mix format tag={tag} bits={bits}")
        # shared mode, LOOPBACK, 200 ms buffer
        client.Initialize(0, 0x00020000, 2_000_000, 0, pfmt, None)
        ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(pfmt, ctypes.c_void_p))   # GetMixFormat allocated it
        cap = client.GetService(self._ICapture._iid_).QueryInterface(self._ICapture)
        client.Start()
        self.client, self.cap = client, cap

    def read(self):
        """-> mono float32 array of everything captured since the last call (may be empty)."""
        out = []
        n = self.cap.GetNextPacketSize()
        while n:
            data, frames, flags, _, _ = self.cap.GetBuffer()
            if frames:
                if flags & 0x2 or not data:                         # AUDCLNT_BUFFERFLAGS_SILENT
                    out.append(np.zeros(frames, np.float32))
                else:
                    addr = ctypes.cast(data, ctypes.c_void_p).value
                    a = np.frombuffer(ctypes.string_at(addr, frames * self.block), self.dtype)
                    a = a.reshape(-1, self.channels).astype(np.float32).mean(axis=1)
                    if self.dtype is np.int16:
                        a /= 32768.0
                    elif self.dtype is np.int32:
                        a /= 2147483648.0
                    out.append(a)
            self.cap.ReleaseBuffer(frames)
            n = self.cap.GetNextPacketSize()
        return np.concatenate(out) if out else np.zeros(0, np.float32)

    def close(self):
        try:
            if self.client is not None:
                self.client.Stop()
        except Exception:
            pass
        self.client = self.cap = None


# ---------------- analysis ----------------
class Spectrum:
    """Mono samples in, {bands, level, beat} out. Pure numpy, no state beyond a ring + beat history."""

    def __init__(self, rate, n_bands, fps):
        self.rate, self.n = rate, n_bands
        self.ring = np.zeros(FFT_N, np.float32)
        self.win = np.hanning(FFT_N).astype(np.float32)
        freqs = np.fft.rfftfreq(FFT_N, 1.0 / rate)
        hi = min(F_HI, rate / 2 * 0.95)
        edges = np.geomspace(F_LO, hi, n_bands + 1)
        self.edges = [round(float(e), 1) for e in edges]
        self.slices = []
        for lo, up in zip(edges[:-1], edges[1:]):
            idx = np.nonzero((freqs >= lo) & (freqs < up))[0]
            if not len(idx):                                          # narrow low band: nearest bin
                idx = np.array([int(np.argmin(np.abs(freqs - math.sqrt(lo * up))))])
            self.slices.append((int(idx[0]), int(idx[-1]) + 1))
        centers = np.sqrt(edges[:-1] * edges[1:])
        self.tilt = (TILT_DB_PER_OCT * np.log2(centers / 1000.0)).astype(np.float32)
        self.norm = (FFT_N * float(self.win.mean()) / 2) ** 2          # full-scale sine -> 0 dB
        self.prev = None
        self.flux = deque(maxlen=max(10, int(fps * 1.5)))
        self.last_beat = 0.0
        self.low = max(1, sum(1 for e in edges[1:] if e <= 250))       # bass bands for beat detection

    def push(self, mono):
        if len(mono) >= FFT_N:
            self.ring[:] = mono[-FFT_N:]
        elif len(mono):
            self.ring = np.roll(self.ring, -len(mono))
            self.ring[-len(mono):] = mono

    def reset(self):
        self.ring[:] = 0
        self.prev = None
        self.flux.clear()

    def frame(self, now):
        x = self.ring
        rms = float(np.sqrt(np.mean(x * x)))
        p = (np.abs(np.fft.rfft(x * self.win)) ** 2) / self.norm
        db = np.array([10 * math.log10(float(p[a:b].mean()) + 1e-12) for a, b in self.slices], np.float32)
        db += self.tilt
        bands = np.clip((db - DB_FLOOR) / (DB_CEIL - DB_FLOOR) * 255, 0, 255).astype(np.uint8)
        # beat: bass spectral flux above its recent mean + 1.5 sd, at most every 250 ms
        beat = False
        cur = db[:self.low]
        if self.prev is not None:
            f = float(np.maximum(cur - self.prev, 0).sum())
            if len(self.flux) >= 8:
                m = sum(self.flux) / len(self.flux)
                sd = math.sqrt(sum((v - m) ** 2 for v in self.flux) / len(self.flux))
                if f > m + 1.5 * sd and f > 3.0 and now - self.last_beat > 0.25:
                    beat, self.last_beat = True, now
            self.flux.append(f)
        self.prev = cur
        level = 0.0 if rms <= 1e-6 else max(0.0, min(1.0, (20 * math.log10(rms) + 60) / 60))
        return bands.tolist(), round(level, 3), beat


# ---------------- the shared analyzer (one capture, many streams) ----------------
class Analyzer:
    """subscribe() / unsubscribe() around a stream; wait(seq) blocks for the next frame.
    gate() -> None (send data) or a short reason string (send an empty heartbeat instead).
    Frames are pre-encoded SSE bytes so N streams cost one json.dumps."""

    def __init__(self, gate, log=None, source_factory=None):
        self.gate = gate
        self.log = log or logging.getLogger("call_duck")
        self.source_factory = source_factory or WasapiLoopback
        self.fps, self.n_bands = FPS_DEFAULT, BANDS_DEFAULT
        self._cv = threading.Condition()
        self._subs = 0
        self._thread = None
        self._frame = (-1, b"", None)
        self._seq = 0
        self.meta = None
        self.err = None

    @property
    def available(self):
        return np is not None

    def configure(self, fps, n_bands):
        self.fps = max(10, min(60, int(fps)))
        self.n_bands = max(8, min(64, int(n_bands)))

    def subscribe(self):
        with self._cv:
            self._subs += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="viz", daemon=True)
                self._thread.start()

    def unsubscribe(self):
        with self._cv:
            self._subs = max(0, self._subs - 1)

    @property
    def subscribers(self):
        return self._subs

    def current_seq(self):
        with self._cv:
            return self._frame[0]

    def wait(self, last_seq, timeout):
        """-> (seq, payload bytes, metadata) newer than last_seq, or None on timeout."""
        with self._cv:
            if self._frame[0] <= last_seq:
                self._cv.wait(timeout)
            return self._frame if self._frame[0] > last_seq else None

    def _emit(self, body):
        self._seq += 1
        body["seq"] = self._seq
        payload = ("data: " + json.dumps(body, separators=(",", ":")) + "\n\n").encode()
        with self._cv:
            self._frame = (self._seq, payload, self.meta)
            self._cv.notify_all()

    def _run(self):
        try:                                   # own COM apartment (MTA) for the capture thread
            import comtypes
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except Exception:
            pass
        src = spec = None
        idle_since = None
        next_frame = next_dev_check = next_open = next_heartbeat = 0.0
        try:
            while True:
                now = time.monotonic()
                with self._cv:
                    if self._subs:
                        idle_since = None
                    else:
                        idle_since = idle_since or now
                        if now - idle_since > LINGER_S:
                            self._thread = None        # decided under the lock: a new subscriber starts a new thread
                            return
                if src is None and now >= next_open:
                    try:
                        src = self.source_factory()
                        spec = Spectrum(src.rate, self.n_bands, self.fps)
                        self.meta = {"fps": self.fps, "bands": self.n_bands, "rate": src.rate,
                                     "edges_hz": spec.edges, "scale_db": [DB_FLOOR, DB_CEIL],
                                     "tilt_db_per_oct": TILT_DB_PER_OCT}
                        self.err = None
                        self.log.info("viz: capturing %s Hz, %d bands @ %d fps", src.rate, self.n_bands, self.fps)
                    except Exception as e:
                        src, self.err = None, f"capture failed: {e!r}"
                        next_open = now + REOPEN_S
                        self.log.warning("viz: %s", self.err)
                if src is not None and hasattr(src, "default_id") and now >= next_dev_check:
                    next_dev_check = now + DEVICE_CHECK_S
                    try:
                        if src.default_id() != src.device_id:
                            self.log.info("viz: default output device changed, reopening")
                            src.close()
                            src = None
                            continue
                    except Exception:
                        pass
                if src is not None:
                    try:
                        mono = src.read()
                    except Exception as e:                       # device unplugged / invalidated
                        self.log.warning("viz: capture lost (%r), reopening", e)
                        src.close()
                        self.meta = None
                        src, next_open = None, now + REOPEN_S
                        continue
                    why = self._gate()
                    if why:
                        spec.reset()                             # captured audio is dropped unread
                    else:
                        spec.push(mono)
                    if now >= next_frame:
                        next_frame = max(now, next_frame + 1.0 / self.fps)
                        if why:
                            if now >= next_heartbeat:
                                next_heartbeat = now + IDLE_HEARTBEAT_S
                                self._emit({"v": 1, "live": False, "why": why})
                        else:
                            bands, level, beat = spec.frame(now)
                            self._emit({"v": 1, "live": True, "t": round(time.time(), 3),
                                        "level": level, "beat": beat, "bands": bands})
                            next_heartbeat = 0.0
                elif now >= next_heartbeat:
                    next_heartbeat = now + IDLE_HEARTBEAT_S
                    self._emit({"v": 1, "live": False, "why": "capture unavailable"})
                time.sleep(0.005 if src is not None else 0.1)
        except Exception:
            self.log.exception("viz thread crashed")
            with self._cv:
                self._thread = None
        finally:
            if src is not None:
                src.close()
            src = spec = None          # COM refs are released by GC (MTA: any thread may release them)
            self.log.info("viz: capture stopped")

    def _gate(self):
        try:
            return self.gate()
        except Exception as e:
            return f"gate error: {e!r}"


# ---------------- local test ----------------
def _console_test(seconds=60):
    if np is None:
        print("numpy is not installed:  .\\.venv\\Scripts\\python.exe -m pip install numpy")
        return
    sys.coinit_flags = 0
    a = Analyzer(gate=lambda: None, log=logging.getLogger("viz-test"))
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    a.subscribe()
    seq, end = -1, time.monotonic() + seconds
    blocks = " .:-=+*#%@"
    print("play something; Ctrl+C to stop")
    try:
        while time.monotonic() < end:
            f = a.wait(seq, 1.0)
            if not f:
                continue
            seq = f[0]
            body = json.loads(f[1][6:].decode())
            if body.get("live"):
                bars = "".join(blocks[min(9, b * 10 // 256)] for b in body["bands"])
                print(f"\r{bars} lvl={body['level']:.2f} {'BEAT' if body['beat'] else '    '}", end="", flush=True)
            else:
                print(f"\r[{body.get('why')}]" + " " * 60, end="", flush=True)
    except KeyboardInterrupt:
        pass
    print()


if __name__ == "__main__":
    _console_test()
