"""
fNIRS BLE Backend
-----------------
Run with:  uvicorn backend:app --reload
Then open: http://localhost:8000
"""

import asyncio
import struct
import json
import csv
import os
import math
from collections import deque
from datetime import datetime
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from bleak import BleakScanner, BleakClient

# ── Config ────────────────────────────────────────────────────────────────────
DEVICE_NAME = "XIAO_DATA"
CHAR_UUID   = "19B10001-E8F2-537E-4F6C-D104768A1214"
CONTROL_CHAR_UUID = "19B10002-E8F2-537E-4F6C-D104768A1214"
DATA_DIR    = "sessions"
os.makedirs(DATA_DIR, exist_ok=True)

# Live-display filtering only -- CSV always gets raw values, so nothing here is lossy for your data.
FILTER_CUTOFF_HZ = 0.2   # lower cutoff -> smoother trace, more lag. 0.2 keeps the hemodynamic
                         # response (<~0.15 Hz) while cutting cardiac (~1 Hz) and respiration (~0.25 Hz)
FILTER_ORDER     = 2     # cascaded single-pole stages. 2 -> -12 dB/oct rolloff (was -6 at order 1)
SPIKE_WINDOW     = 5     # samples used for Hampel outlier detection (odd number)
SPIKE_K          = 3.0   # deviation threshold in scaled-MADs; higher = only reject bigger spikes
DT_MIN           = 1e-3  # floor on dt (guards clock rollover / duplicate timestamps)
DT_MAX           = 1.0   # cap on dt so a long gap can't push a raw sample straight through

# ── Cardiac (heartbeat) rejection ─────────────────────────────────────────────
# The low-pass alone only gives ~-28 dB at 1 Hz, and pushing its cutoff lower to
# fix that would also chew into the hemodynamic response (0.01-0.15 Hz). Instead
# we track the heart rate live and null ONLY that frequency plus its 2nd harmonic
# with an adaptive (LMS) canceller. Effective notch is a few tens of mHz wide, so
# the task response is left alone.
CARDIAC_ENABLED     = True
CARDIAC_TRACK_SRC   = "v2"   # "v2" (850 nm raw), "v1" (760 nm raw), or "hbo".
                             # Raw optical channels carry the strongest pulsatile
                             # AC, so they lock faster. Switch to "hbo" if your
                             # firmware pre-conditions v1/v2 in some way.
CARDIAC_FMIN_HZ     = 0.7    # 42 bpm -- lower bound of the search band
CARDIAC_FMAX_HZ     = 3.0    # 180 bpm -- upper bound
CARDIAC_WINDOW_SEC  = 6.0    # analysis window. Longer = finer freq resolution, slower to follow HR
CARDIAC_UPDATE_SEC  = 0.5    # how often the periodogram is recomputed
CARDIAC_FSTEP_HZ    = 0.05   # coarse search grid; parabolic interp refines below this
CARDIAC_SNR_LOCK    = 8.0    # peak / in-band median power required to declare lock.
                             # Don't drop this much below 8: a pure-noise periodogram
                             # over ~50 bins hits a ratio of 5-6 purely by chance.
CARDIAC_AGREE_HZ    = 0.15   # 3 consecutive estimates must land within this to lock
CARDIAC_JUMP_HZ     = 0.4    # while locked, ignore estimates further away than this
CARDIAC_HARMONICS   = 2      # 1 = fundamental only, 2 = fundamental + 2nd harmonic
CARDIAC_MU          = 0.2    # NLMS step size. Bigger = tracks HR wander faster but
                             # widens the notch and starts nibbling real signal.
                             # Bench-tested: 0.2 gives ~-19 dB extra cardiac
                             # rejection on a steady HR and ~-13 dB with +-5 bpm
                             # wander, while the 0.03-0.08 Hz task band moves
                             # by +0.3 dB (i.e. untouched).
CARDIAC_BASE_TAU    = 8.0    # sec. Slow baseline split so the LMS only sees the AC part.

# ── State ─────────────────────────────────────────────────────────────────────
connected_websockets: list[WebSocket] = []
ble_status = {"state": "disconnected"}   # "scanning" | "connected" | "disconnected"
current_session: dict = {"file": None, "writer": None, "fh": None, "name": None}
active_client: BleakClient | None = None   # set while ble_loop holds an open connection
main_loop: asyncio.AbstractEventLoop | None = None  # captured at startup for threadsafe callbacks


# ── DSP helpers ───────────────────────────────────────────────────────────────
def _goertzel_power(samples, fs, f):
    """Single-bin DFT power at an arbitrary (non-bin-centred) frequency.
    Recursive, so it costs 2 trig calls total instead of 2 per sample."""
    coeff = 2.0 * math.cos(2.0 * math.pi * f / fs)
    s1 = s2 = 0.0
    for x in samples:
        s0 = x + coeff * s1 - s2
        s2 = s1
        s1 = s0
    return s1 * s1 + s2 * s2 - coeff * s1 * s2


def _resample_uniform(ts, xs, fs_u, max_n=600):
    """Linear-interp the jittery BLE stream onto a uniform grid so Goertzel is valid."""
    t0, t1 = ts[0], ts[-1]
    span = t1 - t0
    if span <= 0:
        return []
    n = min(int(span * fs_u) + 1, max_n)
    if n < 8:
        return []
    step = span / (n - 1)
    out = []
    j = 0
    last = len(ts) - 2
    for i in range(n):
        tt = t0 + i * step
        while j < last and ts[j + 1] < tt:
            j += 1
        seg = ts[j + 1] - ts[j]
        frac = 0.0 if seg <= 0 else (tt - ts[j]) / seg
        frac = 0.0 if frac < 0.0 else (1.0 if frac > 1.0 else frac)
        out.append(xs[j] + frac * (xs[j + 1] - xs[j]))
    return out


def _detrend_and_window(y):
    """Remove mean + linear ramp (kills the hemodynamic drift that would otherwise
    dominate the periodogram), then apply a Hann window to cut spectral leakage."""
    n = len(y)
    mx = (n - 1) / 2.0
    my = sum(y) / n
    sxy = sum((i - mx) * (y[i] - my) for i in range(n))
    sxx = sum((i - mx) ** 2 for i in range(n))
    slope = sxy / sxx if sxx > 0 else 0.0
    out = []
    for i in range(n):
        w = 0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1))
        out.append((y[i] - my - slope * (i - mx)) * w)
    return out


class CardiacTracker:
    """
    Estimates the subject's heart-rate frequency from the live stream and runs a
    single shared reference oscillator phase-locked to it.

    One tracker for the whole device, not one per channel: the heart rate is a
    property of the subject, so sharing the estimate gives a more stable lock and
    costs less CPU. Each channel keeps its OWN canceller weights, because the
    cardiac amplitude and phase differ between HbO/HbR.

    Method: prune to a rolling window -> resample onto a uniform grid -> detrend
    + Hann -> Goertzel sweep across the HR band -> parabolic peak refine -> lock
    if peak/median SNR clears threshold.
    """

    def __init__(self, fmin, fmax, window_sec, update_sec, fstep, snr_lock):
        self.fmin = fmin
        self.fmax = fmax
        self.window_sec = window_sec
        self.update_sec = update_sec
        self.fstep = fstep
        self.snr_lock = snr_lock

        self.ts: deque[float] = deque()
        self.xs: deque[float] = deque()
        self.freq = 0.0          # smoothed HR estimate, Hz
        self.snr = 0.0
        self.fs = 0.0            # measured sample rate, Hz
        self.locked = False
        self.phase = 0.0         # shared oscillator phase, rad
        self.aliasing = False    # True if fs is too low to even see the cardiac band

        self._last_t = None
        self._last_est_t = None
        self._hist: deque[float] = deque(maxlen=3)
        self._miss = 0
        self._warned = False

    def reset(self):
        self.ts.clear()
        self.xs.clear()
        self._last_t = None
        self._last_est_t = None
        self._hist.clear()
        self._miss = 0
        # freq/lock deliberately preserved: a baseline recal doesn't change the
        # subject's heart rate, and re-locking from scratch costs ~8 s.

    def push(self, x, t):
        """Advance the oscillator and feed the analysis buffer. Call this once per
        packet, BEFORE the per-channel filters run."""
        if self._last_t is None:
            self._last_t = t
        else:
            dt = min(max(t - self._last_t, DT_MIN), DT_MAX)
            self._last_t = t
            if self.freq > 0.0:
                # Integrate phase rather than using 2*pi*f*t directly. If f changes,
                # the direct form jumps phase and the LMS weights have to re-converge.
                self.phase = (self.phase + 2.0 * math.pi * self.freq * dt) % (2.0 * math.pi)

        self.ts.append(t)
        self.xs.append(x)
        while self.ts and (t - self.ts[0]) > self.window_sec:
            self.ts.popleft()
            self.xs.popleft()

        if self._last_est_t is None or (t - self._last_est_t) >= self.update_sec:
            self._last_est_t = t
            self._estimate()

    def _estimate(self):
        n = len(self.ts)
        if n < 32:
            return
        span = self.ts[-1] - self.ts[0]
        if span < 0.6 * self.window_sec:
            return

        self.fs = (n - 1) / span

        # Nyquist reality check. Below ~2*fmax the cardiac peak folds back into the
        # hemodynamic band and NO filter can recover it -- that's an acquisition-rate
        # problem, not a DSP one.
        fmax_eff = min(self.fmax, 0.45 * self.fs)
        if fmax_eff <= self.fmin:
            self.aliasing = True
            self.locked = False
            if not self._warned:
                self._warned = True
                print(f"[cardiac] fs={self.fs:.1f} Hz is too low to resolve the "
                      f"cardiac band -- heartbeat is aliasing. Raise the firmware "
                      f"sample rate to >= {2.5 * self.fmax:.0f} Hz.")
            return
        self.aliasing = False

        y = _resample_uniform(list(self.ts), list(self.xs), self.fs)
        if len(y) < 32:
            return
        y = _detrend_and_window(y)

        freqs, powers = [], []
        f = self.fmin
        while f <= fmax_eff + 1e-9:
            freqs.append(f)
            powers.append(_goertzel_power(y, self.fs, f))
            f += self.fstep
        if len(powers) < 3:
            return

        k = max(range(len(powers)), key=lambda i: powers[i])
        peak = powers[k]
        med = sorted(powers)[len(powers) // 2]
        self.snr = peak / med if med > 0 else 0.0

        # Parabolic interpolation on the 3 bins around the peak -> sub-grid resolution
        f_est = freqs[k]
        if 0 < k < len(powers) - 1:
            a, b, c = powers[k - 1], powers[k], powers[k + 1]
            denom = a - 2.0 * b + c
            if abs(denom) > 1e-20:
                delta = 0.5 * (a - c) / denom
                if -1.0 < delta < 1.0:
                    f_est = freqs[k] + delta * self.fstep

        # Reject an implausible jump while locked -- a single bad window shouldn't
        # drag the oscillator across the band.
        if self.locked and abs(f_est - self.freq) > CARDIAC_JUMP_HZ:
            self._miss += 1
            if self._miss >= 3:
                self.locked = False
                self._hist.clear()
            return

        if self.snr >= self.snr_lock:
            self._miss = 0
            self._hist.append(f_est)
            target = sorted(self._hist)[len(self._hist) // 2]   # median of last 3, jump-resistant
            if not self.locked:
                # SNR alone isn't enough: on a pure-noise periodogram the peak/median
                # ratio over ~50 bins is routinely >5 by chance. Real cardiac content
                # also lands in the SAME place window after window, so require three
                # consecutive estimates to agree before declaring lock.
                if len(self._hist) == self._hist.maxlen and \
                        (max(self._hist) - min(self._hist)) <= CARDIAC_AGREE_HZ:
                    self.freq = target
                    self.locked = True
            else:
                self.freq += 0.3 * (target - self.freq)         # EMA once locked
        else:
            self._miss += 1
            if self._miss >= 3:      # hysteresis: don't drop lock on one bad window
                self.locked = False
                self._hist.clear()

    @property
    def bpm(self):
        return self.freq * 60.0 if self.freq > 0 else 0.0

    def state(self):
        return {"locked": self.locked, "bpm": round(self.bpm, 1),
                "freq_hz": round(self.freq, 4), "snr": round(self.snr, 2),
                "fs_hz": round(self.fs, 2), "aliasing": self.aliasing}


class CardiacCanceller:
    """
    Per-channel NLMS adaptive noise canceller driven by the shared oscillator.

    Builds sin/cos references at the tracked HR and its harmonics, adaptively fits
    them to the incoming signal, and subtracts. The error signal IS the output --
    that's the standard ANC arrangement, and it behaves as a very narrow notch
    that follows the heart rate around.

    The signal is split into a slow baseline (EMA) and an AC part first. The LMS
    only ever sees the AC part, so the large slow-drift component can't inject
    gradient noise into the weights. Baseline is added straight back afterwards.
    """

    def __init__(self, n_harm, mu, base_tau):
        self.n_harm = n_harm
        self.mu = mu
        self.base_tau = base_tau
        self.w = [0.0] * (2 * n_harm)
        self.base = None

    def reset(self, keep_weights=True):
        self.base = None
        if not keep_weights:
            self.w = [0.0] * (2 * self.n_harm)

    def update(self, x, dt, phase, active):
        if self.base is None:
            self.base = x
            return x

        a = dt / (self.base_tau + dt)
        self.base += a * (x - self.base)

        if not active:
            return x    # unlocked: hold weights, pass through rather than subtract garbage

        ac = x - self.base

        refs = []
        for h in range(1, self.n_harm + 1):
            p = h * phase
            refs.append(math.cos(p))
            refs.append(math.sin(p))

        yhat = 0.0
        for wi, ri in zip(self.w, refs):
            yhat += wi * ri

        e = ac - yhat                                   # cleaned AC == LMS error
        norm = sum(r * r for r in refs) + 1e-6
        g = self.mu * e / norm
        for i, ri in enumerate(refs):
            self.w[i] += g * ri

        return self.base + e


class ChannelFilter:
    """
    Three-stage cleanup for one channel, dt-aware so packet-timing jitter doesn't
    move the effective cutoff:

      1. Hampel spike rejector -- replaces a sample with the local median ONLY if
         it deviates by more than SPIKE_K scaled-MADs. Kills impulsive motion/read
         artifacts without blurring genuine signal (a plain low-pass just smears
         those spikes into bumps).
      2. Adaptive cardiac notch -- nulls the tracked heart rate and its harmonics.
         Sits AFTER despiking (so a motion spike can't corrupt the LMS weights)
         and BEFORE the low-pass (so the low-pass mops up whatever the narrow
         notch leaves behind).
      3. Cascaded single-pole IIR low-pass -- FILTER_ORDER stages give an
         -6*order dB/oct rolloff. alpha = dt/(RC+dt), RC = 1/(2*pi*fc).

    Kept separate from current_session since it should persist across session
    start/stop, not just while recording.
    """

    def __init__(self, cutoff_hz, order, spike_window, spike_k, tracker=None):
        self.cutoff_hz = cutoff_hz
        self.order = order
        self.spike_k = spike_k
        self.buf = deque(maxlen=spike_window)  # recent RAW inputs for outlier detection
        self.stages = [None] * order           # previous OUTPUT of each cascade stage
        self.last_t = None
        self.tracker = tracker
        self.notch = CardiacCanceller(CARDIAC_HARMONICS, CARDIAC_MU, CARDIAC_BASE_TAU)

    def reset(self):
        """Wipe all state -- used after a recal so the filter doesn't ease away
        from a value computed against the old baseline. Cardiac WEIGHTS survive:
        the pulsatile amplitude doesn't change just because the DC baseline did,
        and re-converging costs a few seconds of leaked heartbeat."""
        self.buf.clear()
        self.stages = [None] * self.order
        self.last_t = None
        self.notch.reset(keep_weights=True)

    def _despike(self, x):
        self.buf.append(x)
        if len(self.buf) < self.buf.maxlen:      # not enough history yet
            return x
        vals = sorted(self.buf)
        n = len(vals)
        med = vals[n // 2]                        # window is odd, so exact middle
        mad = sorted(abs(v - med) for v in self.buf)[n // 2]
        sigma = 1.4826 * mad                      # scale MAD -> sigma for gaussian noise
        if sigma > 0 and abs(x - med) > self.spike_k * sigma:
            return med                            # outlier: swap in the local median
        return x

    def update(self, x, t):
        # First sample: prime every stage so the trace starts at the true value
        # instead of ramping up from zero.
        if self.last_t is None:
            self.buf.clear()
            self.buf.append(x)
            self.stages = [x] * self.order
            self.last_t = t
            self.notch.base = x
            return x

        dt = min(max(t - self.last_t, DT_MIN), DT_MAX)
        self.last_t = t

        x = self._despike(x)

        if CARDIAC_ENABLED and self.tracker is not None:
            x = self.notch.update(x, dt, self.tracker.phase, self.tracker.locked)

        rc = 1.0 / (2 * math.pi * self.cutoff_hz)
        alpha = dt / (rc + dt)

        y = x
        for i in range(self.order):
            y = alpha * y + (1 - alpha) * self.stages[i]
            self.stages[i] = y
        return y


cardiac = CardiacTracker(CARDIAC_FMIN_HZ, CARDIAC_FMAX_HZ, CARDIAC_WINDOW_SEC,
                         CARDIAC_UPDATE_SEC, CARDIAC_FSTEP_HZ, CARDIAC_SNR_LOCK)
hbo_filter = ChannelFilter(FILTER_CUTOFF_HZ, FILTER_ORDER, SPIKE_WINDOW, SPIKE_K, cardiac)
hbr_filter = ChannelFilter(FILTER_CUTOFF_HZ, FILTER_ORDER, SPIKE_WINDOW, SPIKE_K, cardiac)


# ── BLE ───────────────────────────────────────────────────────────────────────
async def broadcast(payload: dict):
    """Send a dict to all connected browser clients."""
    msg = json.dumps(payload)
    dead = []
    for ws in connected_websockets:
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        connected_websockets.remove(ws)


def notification_handler(sender, data: bytearray):
    """Called by bleak on each BLE notify packet."""
    if len(data) != 20:
        return
    t, hbo, hbr, v1, v2 = struct.unpack('fffff', bytes(data))

    # Write RAW values to CSV -- filtering is for live display only, never stored
    if current_session["writer"]:
        current_session["writer"].writerow([f"{t:.4f}", f"{hbo:.4f}", f"{hbr:.4f}",
                                            f"{v1:.4f}", f"{v2:.4f}"])
        current_session["fh"].flush()

    # Heart-rate tracking runs once per packet on a single source channel and
    # advances the shared oscillator. Must happen BEFORE the channel filters,
    # since they read tracker.phase. Deliberately NOT gated on CARDIAC_ENABLED:
    # with the notch toggled off for an A/B comparison you still want the BPM
    # readout live, and you want the oscillator already locked when it comes back
    # on. CARDIAC_ENABLED only gates the subtraction, inside ChannelFilter.
    src = {"v1": v1, "v2": v2, "hbo": hbo}.get(CARDIAC_TRACK_SRC, v2)
    cardiac.push(src, t)

    # Filter for live display (raw already written to CSV above)
    hbo_filt = hbo_filter.update(hbo, t)
    hbr_filt = hbr_filter.update(hbr, t)

    # Push to browser. Use the loop captured at startup rather than
    # get_event_loop() -- the bleak callback isn't guaranteed to run on the
    # loop thread on every backend.
    if main_loop is not None:
        main_loop.call_soon_threadsafe(
            asyncio.ensure_future,
            broadcast({"type": "sample", "t": round(t, 3),
                       "hbo": round(hbo_filt, 3), "hbr": round(hbr_filt, 3),
                       "v1": round(v1, 4), "v2": round(v2, 4),
                       "hr": round(cardiac.bpm, 1) if cardiac.locked else None,
                       "hr_lock": cardiac.locked})
        )


async def ble_loop():
    global active_client
    while True:
        ble_status["state"] = "scanning"
        await broadcast({"type": "status", "state": "scanning"})

        device = await BleakScanner.find_device_by_name(DEVICE_NAME, timeout=15)
        if not device:
            ble_status["state"] = "disconnected"
            await broadcast({"type": "status", "state": "disconnected",
                             "msg": "Device not found. Retrying in 5s..."})
            await asyncio.sleep(5)
            continue

        try:
            async with BleakClient(device) as client:
                ble_status["state"] = "connected"
                active_client = client
                await broadcast({"type": "status", "state": "connected"})
                await client.start_notify(CHAR_UUID, notification_handler)
                await asyncio.sleep(99999)
        except Exception as e:
            ble_status["state"] = "disconnected"
            active_client = None
            await broadcast({"type": "status", "state": "disconnected",
                             "msg": f"Lost connection: {e}. Retrying..."})
            await asyncio.sleep(2)


# ── App lifecycle ─────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    task = asyncio.create_task(ble_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── HTTP routes ───────────────────────────────────────────────────────────────
@app.get("/")
async def index():
    return FileResponse("static/index.html")


@app.post("/session/start")
async def session_start(body: dict):
    """Open a new CSV file for this recording session."""
    label = body.get("label", "session").strip().replace(" ", "_")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = os.path.join(DATA_DIR, f"{ts}_{label}.csv")
    fh = open(filename, "w", newline="")
    writer = csv.writer(fh)
    writer.writerow(["time_s", "HbO_uM", "HbR_uM", "V_760", "V_850"])
    current_session.update({"file": filename, "writer": writer,
                            "fh": fh, "name": f"{ts}_{label}.csv"})
    return {"ok": True, "filename": current_session["name"]}


@app.post("/session/stop")
async def session_stop():
    """Close the current CSV file."""
    if current_session["fh"]:
        current_session["fh"].close()
    current_session.update({"file": None, "writer": None, "fh": None, "name": None})
    return {"ok": True}


@app.post("/recalibrate")
async def recalibrate(body: dict):
    """
    Trigger a baseline recalibration on the device and set how long it runs.
    Body: {"duration_sec": float}

    Packs a 5-byte packet matching the firmware's control_write_callback:
      byte 0     : 0x01 (recalibrate command)
      bytes 1..4 : float32 duration in seconds, little-endian
    """
    if active_client is None or not active_client.is_connected:
        return {"ok": False, "error": "Device not connected"}

    duration_sec = float(body.get("duration_sec", 20.0))
    # mirror the firmware's own clamp so the UI can't request something it'll ignore
    duration_sec = max(1.0, min(120.0, duration_sec))

    packet = struct.pack("<Bf", 0x01, duration_sec)
    try:
        await active_client.write_gatt_char(CONTROL_CHAR_UUID, packet, response=True)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    # Recalibration means whatever the filter was tracking is now stale --
    # reset it so the filtered display doesn't slowly ease toward a value
    # based on the OLD baseline
    hbo_filter.reset()
    hbr_filter.reset()
    # Drop the tracker's analysis buffer too: it now straddles two different
    # baselines and the step would show up as broadband junk in the periodogram.
    # The frequency estimate itself is kept -- the subject's HR didn't change.
    cardiac.reset()

    # Tell the browser to wipe its chart buffers -- old pre-recal points are on
    # a different baseline now and would otherwise distort the y-axis scale
    await broadcast({"type": "recalibrated", "duration_sec": duration_sec})

    await broadcast({"type": "status", "state": ble_status["state"],
                     "msg": f"Recalibrating baseline over {duration_sec:.1f}s..."})
    return {"ok": True, "duration_sec": duration_sec}


@app.get("/cardiac")
async def cardiac_state():
    """Current heart-rate lock, measured sample rate, and notch settings.
    Handy for sanity-checking that the tracker found a plausible HR."""
    st = cardiac.state()
    st.update({"enabled": CARDIAC_ENABLED, "source": CARDIAC_TRACK_SRC,
               "harmonics": CARDIAC_HARMONICS, "mu": CARDIAC_MU})
    return st


@app.post("/cardiac")
async def cardiac_config(body: dict):
    """Toggle the notch or retune it live: {"enabled": bool, "mu": float}."""
    global CARDIAC_ENABLED
    if "enabled" in body:
        CARDIAC_ENABLED = bool(body["enabled"])
    if "mu" in body:
        mu = max(1e-4, min(0.5, float(body["mu"])))
        hbo_filter.notch.mu = mu
        hbr_filter.notch.mu = mu
    return await cardiac_state()


@app.get("/sessions")
async def list_sessions():
    files = sorted(os.listdir(DATA_DIR), reverse=True)
    return {"files": files}


# ── WebSocket ─────────────────────────────────────────────────────────────────
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    connected_websockets.append(ws)
    # Immediately tell new client what the BLE state is
    await ws.send_text(json.dumps({"type": "status", "state": ble_status["state"]}))
    try:
        while True:
            await ws.receive_text()   # keep connection alive
    except WebSocketDisconnect:
        connected_websockets.remove(ws)
