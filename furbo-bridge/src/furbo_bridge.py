#!/usr/bin/env python3
"""HTTP bridge in front of the Furbo P2P session, for Home Assistant.

Runs one long-lived TUTK session to a single camera on a worker thread and
exposes its state and controls over a small JSON API. The Home Assistant
integration on branch ``claude/furbo-integration`` talks to this API; it
never loads the TUTK library itself.

Video is served from that same session over ``GET /api/stream``. That matters:
the camera's ``P2PAccountKey`` is reissued by the cloud on every
``/v5/device/p2p_connection/get`` call, so a second process opening its own
session invalidates this one's credential and both then fail to authenticate
(``avClientStartEx`` times out). One session, one credential, no race.

    furbo_p2p.py serve --port 8791 --token <secret>

API (all JSON; ``Authorization: Bearer <token>`` required when --token is set):

    GET  /api/status
        -> 200 {"connected": bool, "updated_at": float | null,
                "last_error": str | null, "device": {"id", "name", "product"},
                "state": {"camera_on": bool, "volume": int, "muted": bool,
                          "night_mode": "auto"|"on"|"off",
                          "bark_sensitivity": "off"|"low"|"medium"|"high",
                          "auto_tracking": bool, "auto_zoom": bool,
                          "firmware": str | null}}
        Served from the cache the worker refreshes every --interval seconds;
        ``state`` keys are present only once the camera has reported them.
    POST /api/settings   body: any subset of camera_on, volume, night_mode,
                         bark_sensitivity, auto_tracking, auto_zoom
        -> 200 status document after reading the settings back
    POST /api/pan        body: {"direction": "left"|"right", "degrees": 1..180,
                                "seconds": 0.2..2.0 (optional)}
                         'degrees' is the field's name, not its meaning: the
                         camera moves by its own step, not by an angle.
                         'seconds' is when the stop follows the step (default
                         1); the MC0030 keeps its own timed pan and ignores it.
    POST /api/toss       body: {}      (dispenses a real treat)
    POST /api/treat-sound body: {}
        -> 200 {"ok": true}
    GET  /api/stream
        -> 200 a chunked H.264 elementary stream from the live session, read
           at the quality in the quality file. One viewer at a time; a second
           request gets 409. go2rtc consumes this via stream.sh.

Errors: 400 {"error": "bad_request", "detail": "..."}, 401 {"error":
"unauthorized"}, 503 {"error": "p2p_unavailable", "detail": "..."} when the
session cannot be (re)established. The detail is a short reason, never a
response body from the camera or the cloud.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hmac
import json
import logging
import os
from pathlib import Path
import signal
import struct
import sys
import threading
import time
from typing import Any

from aiohttp import web

import furbo_audio as fa
from furbo_cloud import configure_logging
import furbo_p2p as fp
import furbo_ts as ts

_LOGGER = logging.getLogger("furbo_bridge")

DEFAULT_PORT = 8791
DEFAULT_INTERVAL = 30.0
# Every settings value the camera holds is written through this bridge, so the
# only reason to re-read them all is to catch a change made in the Furbo app.
# A full sweep is 13 round trips, so do it rarely and keep the frequent poll to
# a single command that also proves the session is alive.
FULL_REFRESH_INTERVAL = 300.0
# A refresh slower than this means a degraded (usually relayed) session. Worth
# a log line, because it is the difference between working controls and not.
SLOW_REFRESH_SECONDS = 10.0
# Frames are handed to the HTTP writer through this queue. Bounded so a stalled
# viewer cannot grow the heap; overflow drops frames and ffmpeg resyncs.
STREAM_QUEUE_MAX = 512
FRAME_BUFFER_BYTES = 2 * 1024 * 1024
# Audio frames are tiny next to video; this is room to spare, not a target.
AUDIO_BUFFER_BYTES = 16 * 1024
# How long to hold the first frames while waiting for audio to turn up and say
# what it is. The tables that open a transport stream have to name every track
# it carries, so this is decided once, before anything is written. A camera
# with no microphone never answers, and the picture must not wait on it.
AUDIO_DECIDE_WAIT = 2.0
# How many audio frames to gather before asking a decoder what they are. A
# handful is enough for the decoder to be sure, and short enough that a viewer
# does not notice; the wait above is still the outer bound.
AUDIO_PROBE_FRAMES = 10
# How long to leave the question alone after a check that did not settle it.
# Neither of these is a remembered answer: 1.3.5 kept the first no for the life
# of the process, so one ffmpeg that would not start cost a camera its sound
# until somebody restarted the add-on. A check that could not run is likely to
# run next time, so it waits briefly. A decoder that looked at the bytes and
# said no is answering about the camera, so it waits much longer -- long enough
# not to make every viewer pay for the same answer, short enough that a camera
# whose first sample was merely unlucky gets another hearing.
AUDIO_RETRY_AFTER_ERROR = 60.0
AUDIO_RETRY_AFTER_NO = 600.0
# Cameras whose PAN value is a speed rather than a step, so the motor runs
# until it is told to stop or reaches its mechanical end. Measured on two
# MC0030 units and reported on #9, where without a stop packet the camera ran
# for 22, 27 and over 61 seconds and only ever halted at the end stop. Every
# other V3 camera gets its step and then a stop; see PAN_STEP_SETTLE.
PAN_NEEDS_STOP = frozenset({"MC0030"})
# The speed to ask for on those cameras. Their own report gives roughly
# value x 4.85 position units per second, symmetric in both directions, so
# this is about 97 units/s: fast enough that the hold is short, slow enough
# that an overshoot is small.
PAN_SPEED = 20
PAN_UNITS_PER_SPEED = 4.85
# How long to hold, at most. A step is normally well under a second; this is
# a guard on a silly argument, not a budget. The camera reports its position
# as an int32 spanning -668..+668, so the whole sweep is 1336 units and three
# seconds at the speed above covers less than a quarter of it.
PAN_MAX_HOLD = 3.0
# Every V3 camera but those above gets its step and then the stop packet, once
# a bounded step has finished: nothing to stop on a camera that stops by
# itself, and a limit on how far one that does not can go. It began as a list
# of models. Some FB0030 units take a bounded step and others, with the same
# firmware, library and feature sets, run to the end stop (#9); then the
# FBC0035 (#9) and the FB0035 (#32) were reported running to theirs, each found
# only by someone whose camera would not stop. A model nobody has tried now
# gets the behaviour that is safe either way. On the maintainer's FB0030, which
# stops by itself, its steps were the same size with the stop as without.
#
# How long after the step the stop is sent, counted from the step. Long enough
# for a bounded step to have finished; on a camera that keeps going it is how
# long it moves, about 100 of the 1336-unit sweep at the speed 60 gives.
PAN_STEP_SETTLE = 1.0
# The range a request may ask for instead (#32). Shorter gives a finer step on
# a camera that keeps turning, but can cut short one that takes a bounded
# step, which is why the default stays at a second.
PAN_STEP_MIN = 0.2
PAN_STEP_MAX = 2.0
# Whether to ask the camera for sound at all, from the add-on's audio option.
AUDIO_ENABLED = os.environ.get("FURBO_AUDIO", "").strip().lower() == "true"
# How long a reconnect waits for the frame reader to leave the SDK.
READER_EXIT_TIMEOUT = 3.0
# How long to wait for the first frame after asking the camera to start video.
# Without this the reader spins on "no data" for as long as the viewer waits,
# holding the single stream slot, so every retry gets a busy response and the
# failure looks like a hang rather than a refusal.
FIRST_FRAME_TIMEOUT = 8.0
# How long a stream that HAS been producing frames may go quiet before it is
# given up. Without this the only timeout was on the first frame, so a camera
# switched off mid-stream left the reader waiting on "no data" for ever, the
# slot it holds never came back, and every later request was refused as busy
# until the add-on was restarted.
IDLE_FRAME_TIMEOUT = 10.0
# How long, and how many frames, to keep waiting for one carrying the stream's
# parameter sets before giving up and sending whatever arrives. Waiting is what
# lets the decoder start immediately. Both bounds are needed: time alone lets a
# short stream end while the reader is still dropping every frame, so the
# viewer gets nothing, and a frame count alone would sit through a long quiet
# gap. A camera restarted by IPCAM_START sends its parameter set in the first
# frame or two, so neither bound is normally reached.
PARAMETER_SET_WAIT = 4.0
PARAMETER_SET_MAX_SKIP = 120
# A moment between telling the camera to stop video and asking it to start
# again, so it has released the old stream before the new request lands.
STREAM_RESTART_SETTLE = 0.3
# Backoff after the cloud refuses to log us in. Furbo rate-limits repeated
# attempts (80001, 80002), so retrying on the poll interval makes recovery
# slower rather than faster.
LOGIN_BACKOFF_START = 60.0
LOGIN_BACKOFF_MAX = 900.0
# Backoff after a camera cannot be reached or refuses the session. Every
# request for its stream used to try again at once, and a viewer such as
# Frigate asks several times a second, so a camera that kept refusing was
# connected to in a tight loop (#13). The cap keeps recovery prompt once the
# camera is back.
CONNECT_BACKOFF_START = 5.0
CONNECT_BACKOFF_MAX = 120.0
# How long avClientStartEx may take to open the video channel.
AV_START_TIMEOUT = 15
# How far past its own timeout a TUTK call may run before the bridge treats the
# library as stuck and restarts itself. See SdkWatchdog.
SDK_STUCK_GRACE = 30.0
# How long a camera that got the library stuck is left alone after the restart
# that cleared it, doubling each time the same camera does it again. Without
# it the new process went straight back to that camera, got stuck again, and
# took the healthy streams down with it on every cycle.
STUCK_HOLD_START = CONNECT_BACKOFF_MAX
STUCK_HOLD_MAX = 1800.0
# Carries those holds across the restart: exec keeps the environment. Each
# camera's entry has its hold length, to double, and the time it ends, so a
# restart caused by another camera does not start its wait over. The end is on
# time.monotonic(), which on Linux is the system-wide CLOCK_MONOTONIC: it runs
# on across exec and does not jump when the wall clock is set.
STUCK_HOLD_ENV = "FURBO_STUCK_HOLD"
_STUCK_HOLD_LOCK = threading.Lock()
NIGHT_MODES = ("auto", "on", "off")
BARK_LEVELS = ("off", "low", "medium", "high")
PAN_DIRECTIONS = ("left", "right")
TREAT_SIZES = ("large", "small")
SNACK_MODES = ("default", "custom", "mute")
VIDEO_QUALITIES = ("1080p", "720p", "360p")
# go2rtc's on-demand stream reads the chosen quality from this file when a
# viewer connects, so a change takes effect on the next view.
QUALITY_FILE = Path(os.environ.get("FURBO_QUALITY_FILE", "/data/quality"))


def _quality_file(device_id: str) -> Path:
    """Where one camera's chosen quality lives."""
    return QUALITY_FILE.with_name(f"{QUALITY_FILE.name}.{device_id}")


def read_quality(device_id: str) -> str:
    """Return the camera's stream quality, defaulting to 1080p.

    The unsuffixed file is read as a fallback so a bridge that served one
    camera before keeps the quality its user chose.
    """
    for path in (_quality_file(device_id), QUALITY_FILE):
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value in VIDEO_QUALITIES:
            return value
    return "1080p"


def write_quality(device_id: str, quality: str) -> None:
    """Persist one camera's stream quality for its next go2rtc stream start."""
    _quality_file(device_id).write_text(quality + "\n")


class StreamBusy(Exception):
    """Another viewer already holds the single video stream."""


class BridgeUnavailable(Exception):
    """The P2P session is not available; the reason is safe to show."""


class UnknownCamera(Exception):
    """The request named a camera this bridge does not serve."""


def normalise_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Flatten the decoder's state dict into the documented API shape."""
    out: dict[str, Any] = {}
    if "camera_on" in raw:
        out["camera_on"] = bool(raw["camera_on"])
    if isinstance(raw.get("volume"), int):
        out["volume"] = max(0, min(100, raw["volume"]))
    if "muted" in raw:
        out["muted"] = bool(raw["muted"])
    if raw.get("night_mode") in NIGHT_MODES:
        out["night_mode"] = raw["night_mode"]
    if raw.get("bark_sensitivity") in BARK_LEVELS:
        out["bark_sensitivity"] = raw["bark_sensitivity"]
    tracking = raw.get("auto_tracking")
    if isinstance(tracking, dict):
        out["auto_tracking"] = bool(tracking.get("live"))
    zoom = raw.get("auto_zoom")
    if isinstance(zoom, dict):
        out["auto_zoom"] = bool(zoom.get("live"))
    firmware = raw.get("firmware")
    if isinstance(firmware, dict) and firmware.get("current"):
        out["firmware"] = str(firmware["current"])
    if "voice_control" in raw:
        out["voice_control"] = bool(raw["voice_control"])
    if raw.get("treat_size") in TREAT_SIZES:
        out["treat_size"] = raw["treat_size"]
    if raw.get("snack_call") in SNACK_MODES:
        out["snack_call"] = raw["snack_call"]
    schedule = raw.get("schedule")
    if isinstance(schedule, dict) and isinstance(schedule.get("enable"), bool):
        out["schedule_enabled"] = schedule["enable"]
    calm = raw.get("auto_calm")
    if isinstance(calm, dict) and calm.get("enable") is not None:
        out["calm_enabled"] = bool(calm.get("enable"))
    pan = raw.get("pan")
    if isinstance(pan, dict) and isinstance(pan.get("position"), int):
        # The last position the camera reported. Unknown until it first
        # pans in a session, as it reports only when it moves.
        out["pan_position"] = pan["position"]
    return out


def carries_parameter_sets(frame: bytes) -> bool:
    """True when this frame contains an H.264 sequence parameter set.

    A decoder can do nothing with video until it has the SPS: it does not know
    the frame size, so it cannot even allocate. ffmpeg's answer is to read the
    stream until it finds one, and its default patience for that is five
    seconds of video, which over a live feed is five seconds of wall clock.

    The camera sends a parameter set with each keyframe, so opening the stream
    on one turns those five seconds into none. This scans Annex B start codes
    for NAL type 7 rather than trusting the SDK's is_keyframe flag, because the
    parameter set is what the decoder waits for and a keyframe is only usually
    where it lives.
    """
    index = frame.find(b"\x00\x00\x01")
    while index != -1:
        header = index + 3
        if header < len(frame) and frame[header] & 0x1F == 7:
            return True
        index = frame.find(b"\x00\x00\x01", header)
    return False


class SdkWatchdog:
    """Restart the bridge when a TUTK call runs far past its own timeout.

    Each camera has its own worker and threads, but they share one TUTK
    library, and a call into it that never returns can take every session in
    the process down with it. In #13 a connect to a camera that kept refusing
    the session hung well past its 10 second timeout, and at the same moment
    video stopped on every other camera and never came back, while the HTTP
    API kept answering. A thread stuck in C cannot be interrupted from Python,
    so the only way out is a new process: see restart_bridge.
    """

    def __init__(self, on_stuck: Any, poll: float = 1.0) -> None:
        self._on_stuck = on_stuck
        self._poll = poll
        self._lock = threading.Lock()
        self._calls: dict[int, tuple[str, float, float, str | None]] = {}
        self._next = 0
        self._thread: threading.Thread | None = None
        self.fired = False

    @contextlib.contextmanager
    def watch(self, what: str, limit: float, camera: str | None = None) -> Iterator[None]:
        """Treat the library as stuck if this block runs longer than limit.

        camera names the worker the call is for, so the restart can leave that
        camera alone for a while afterwards.
        """
        started = time.monotonic()
        with self._lock:
            token = self._next
            self._next += 1
            self._calls[token] = (what, started, started + limit, camera)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="furbo-sdk-watchdog", daemon=True
                )
                self._thread.start()
        try:
            yield
        finally:
            with self._lock:
                self._calls.pop(token, None)

    def check(self) -> bool:
        """Act on the longest overdue call, once. True if it acted."""
        if self.fired:
            return False
        now = time.monotonic()
        with self._lock:
            overdue = [
                (now - started, what, camera)
                for what, started, end, camera in self._calls.values()
                if now >= end
            ]
        if not overdue:
            return False
        self.fired = True
        elapsed, what, camera = max(overdue, key=lambda call: call[0])
        self._on_stuck(what, elapsed, camera)
        return True

    def _run(self) -> None:
        while not self.fired:
            time.sleep(self._poll)
            self.check()


def stuck_holds() -> dict[str, dict[str, float]]:
    """Each camera that got the library stuck: its hold and when that ends."""
    raw = os.environ.get(STUCK_HOLD_ENV, "")
    try:
        holds = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(holds, dict):
        return {}
    return {
        str(camera): {"hold": float(entry["hold"]), "until": float(entry["until"])}
        for camera, entry in holds.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("hold"), int | float)
        and isinstance(entry.get("until"), int | float)
    }


def _write_stuck_holds(holds: dict[str, dict[str, float]]) -> None:
    if holds:
        os.environ[STUCK_HOLD_ENV] = json.dumps(holds)
    else:
        os.environ.pop(STUCK_HOLD_ENV, None)


def hold_stuck_camera(camera: str) -> float:
    """Record a longer hold for this camera and return it."""
    with _STUCK_HOLD_LOCK:
        holds = stuck_holds()
        previous = holds.get(camera)
        hold = STUCK_HOLD_START if previous is None else min(previous["hold"] * 2, STUCK_HOLD_MAX)
        holds[camera] = {"hold": hold, "until": time.monotonic() + hold}
        _write_stuck_holds(holds)
    return hold


def forget_stuck_camera(camera: str) -> None:
    """This camera connected, so its next wedge starts from the shortest hold."""
    with _STUCK_HOLD_LOCK:
        holds = stuck_holds()
        if holds.pop(camera, None) is not None:
            _write_stuck_holds(holds)


def restart_bridge(what: str, elapsed: float, camera: str | None = None) -> None:
    """Replace this process with a fresh copy of itself.

    exec keeps the process id, so run.sh, which waits on it, carries on and
    go2rtc keeps running: only the bridge and its TUTK library start over.
    Supervisor would restart a stopped add-on only with its watchdog switched
    on, which is off unless the user turned it on. Descriptors other than
    stdin, stdout and stderr are closed first, so the old library's sockets and
    the HTTP port do not survive into the new process.
    """
    _LOGGER.error(
        "the P2P library has been stuck %s for %.0fs, past its own timeout;"
        " restarting the bridge to clear it",
        what,
        elapsed,
    )
    if camera is not None:
        hold = hold_stuck_camera(camera)
        _LOGGER.error("leaving that camera alone for %.0fs after the restart", hold)
    for handler in logging.getLogger().handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    os.execv(sys.executable, sys.orig_argv)


SDK_WATCHDOG = SdkWatchdog(restart_bridge)


class P2PWorker:
    """Owns one camera's P2P session. Every method runs on the worker thread.

    One per camera: a session, a lock and a single video slot each, so a camera
    that is slow, wedged or logged out cannot hold up the others.
    """

    def __init__(self, args: argparse.Namespace, device_id: str | None = None) -> None:
        self._args = args
        # None means "the account's only camera", which is what a bridge
        # serving a single camera has always passed to the cloud.
        self.device_id = device_id
        self._p2p: fp.FurboP2P | None = None
        self._lock = threading.Lock()
        # Set while a viewer is reading frames. The reader runs on its own
        # thread and does not take _lock: TUTK allows avRecvFrameData2 to run
        # alongside avSendIOCtrl on one channel, which is what lets the
        # controls keep working while video is streaming.
        self._streaming = False
        # Whether this stream asked the camera for sound as well as pictures.
        self._audio = False
        # What the microphone reported about itself, and what a decoder made of
        # it. A proved format is kept for the session rather than re-proved per
        # viewer: it belongs to the camera, and the first picture should not pay
        # for it twice. Anything short of proof is not kept, only held off, so
        # that a bad moment is not mistaken for a camera without sound.
        self.audio_shape: dict[str, Any] = {}
        self.audio_format: fa.Format | None = None
        self.audio_retry_at = 0.0
        self._stream_stop = threading.Event()
        # How many readers are inside the SDK right now. Closing the channel
        # under one would crash the process, so a reconnect waits for this to
        # reach zero. A count rather than a flag because video and audio are
        # read on separate threads: with a flag, whichever finished first
        # cleared it and the other was left running into a closing channel.
        self._readers = 0
        self._readers_lock = threading.Lock()
        self.device: dict[str, str] = {}
        self.state: dict[str, Any] = {}
        self.updated_at: float | None = None
        self.last_error: str | None = None
        self.last_full_refresh: float = 0.0
        # Set when the cloud wants a person: a verification code, or credentials
        # it will not accept. Retrying on the usual interval only burns rate
        # limit, so attempts back off until someone fixes the options.
        self.needs_login = False
        self._login_retry_at = 0.0
        self._login_backoff = LOGIN_BACKOFF_START
        self._connect_retry_at = 0.0
        self._connect_backoff = CONNECT_BACKOFF_START
        held = stuck_holds().get(self._hold_name)
        if held is not None and held["until"] > time.monotonic():
            # This camera got the library stuck in a process this one
            # replaced. Give the others time to come back before trying it.
            self._connect_retry_at = held["until"]
            self.last_error = "this camera got the P2P library stuck, so the bridge restarted"

    @property
    def _hold_name(self) -> str:
        """The name a stuck hold is kept under. The configured id, because the
        cloud's id is not known again until the camera connects."""
        return self.device_id or "default"

    @property
    def key(self) -> str:
        """A stable name for this camera's own files and go2rtc stream.

        The cloud device id once connected, the configured one before that, and
        "default" for a bridge that was never told which camera it serves.
        """
        return self.device.get("device_id") or self.device_id or "default"

    # -- session -----------------------------------------------------------

    def _ensure(self) -> fp.FurboP2P:
        if self._p2p is not None and self._p2p.alive():
            return self._p2p
        if self.needs_login and time.monotonic() < self._login_retry_at:
            raise BridgeUnavailable(self.last_error or "waiting for a new login")
        wait = self._connect_retry_at - time.monotonic()
        if wait > 0:
            raise BridgeUnavailable(f"{self.last_error} (next attempt in {wait:.0f}s)")
        self._drop()
        try:
            creds = asyncio.run(fp.fetch_p2p_credentials(self.device_id))
            p2p = fp.FurboP2P(
                self._args.lib, self._args.region, self._args.tutk_log, self._args.tcp_relay
            )
            p2p.initialize()
            try:
                p2p.proto = creds.get("proto", "v2")
                name = creds["name"]
                limit = self._args.timeout + SDK_STUCK_GRACE
                with SDK_WATCHDOG.watch(f"connecting to {name}", limit, self._hold_name):
                    p2p.connect(creds, self._args.timeout)
                limit = AV_START_TIMEOUT + SDK_STUCK_GRACE
                with SDK_WATCHDOG.watch(f"opening video on {name}", limit, self._hold_name):
                    p2p.start_av(creds, AV_START_TIMEOUT)
                p2p.register(creds)
            except SystemExit:
                p2p.close()
                raise
        except fp.LoginRequired as exc:
            # Nothing here can fix this one, so stop asking the cloud: it
            # answers a burst of refused logins by locking the account out.
            self.last_error = str(exc)
            self._hold_off_login()
            raise BridgeUnavailable(str(exc)) from None
        except SystemExit as exc:
            self.last_error = str(exc)
            if "log in" in str(exc) or "login" in str(exc):
                self._hold_off_login()
            else:
                self._hold_off_connect()
            raise BridgeUnavailable(str(exc)) from None
        self.device = {
            "id": creds["uid"],
            "device_id": creds["device_id"],
            "name": creds["name"],
            "product": creds["product"],
        }
        self._p2p = p2p
        if p2p.proto == "v3":
            # If a previous run died between starting a pan and stopping it,
            # this camera may still be turning. Nothing else would ever halt it,
            # so the first thing a new session does is say stop. A refusal is
            # logged rather than raised: the session itself is good.
            try:
                self._halt_pan(p2p)
            except Exception as exc:
                _LOGGER.warning(
                    "could not stop %s at the start of a session: %s", creds["name"], exc
                )
        self.last_error = None
        self.needs_login = False
        self._login_backoff = LOGIN_BACKOFF_START
        self._connect_retry_at = 0.0
        self._connect_backoff = CONNECT_BACKOFF_START
        forget_stuck_camera(self._hold_name)
        self.last_full_refresh = 0.0
        _LOGGER.info("P2P session established to %s over %s", creds["name"], p2p.mode or "unknown")
        if p2p.mode == "relay":
            _LOGGER.warning(
                "session is relayed, not local: commands will be slow and video may fail to start"
            )
        return p2p

    def _enter_reader(self) -> None:
        with self._readers_lock:
            self._readers += 1

    def _leave_reader(self) -> None:
        with self._readers_lock:
            self._readers -= 1

    @contextlib.contextmanager
    def _reading(self) -> Iterator[None]:
        """Count this thread as inside the SDK for as long as it is."""
        self._enter_reader()
        try:
            yield
        finally:
            self._leave_reader()

    @property
    def _reader_busy(self) -> bool:
        with self._readers_lock:
            return self._readers > 0

    def _drop(self) -> None:
        # Stop the frame reader and let it leave the SDK before the channel is
        # closed; tearing it down mid-call would take the process with it.
        self._stream_stop.set()
        was_streaming = self._streaming
        self._streaming = False
        self._audio = False
        deadline = time.monotonic() + READER_EXIT_TIMEOUT
        while self._reader_busy and time.monotonic() < deadline:
            time.sleep(0.02)
        if self._reader_busy:
            _LOGGER.warning("a frame reader did not stop in time; closing anyway")
        if self._p2p is not None:
            if was_streaming:
                # Tell the camera video is over before this client disappears.
                # Without it the camera holds the stream for a client that has
                # gone and refuses to start one for the next, silently, until
                # its own timeout expires.
                with contextlib.suppress(Exception):
                    self._p2p.send(fp.IPCAM_STOP, struct.pack("<i", 0))
            # Closing an already-dead session can raise from the SDK; ignore it.
            with contextlib.suppress(Exception):
                self._p2p.close()
            self._p2p = None
        # Settings outlive a session; the pan position does not. A new session
        # knows it only once the camera pans, and a light refresh merges over
        # this cache, so the old value would otherwise be served as current.
        self.state.pop("pan_position", None)

    @property
    def connected(self) -> bool:
        return self._p2p is not None

    @property
    def session_mode(self) -> str | None:
        """LAN, P2P or relay for the current session, None when not connected."""
        return self._p2p.mode if self._p2p is not None else None

    @property
    def streaming(self) -> bool:
        return self._streaming

    def close(self) -> None:
        with self._lock:
            self._drop()

    def _hold_off_login(self) -> None:
        """Stop retrying a login the cloud is refusing, and say so once."""
        if not self.needs_login:
            _LOGGER.error(
                "cloud login needed: %s (retrying in %.0fs)", self.last_error, self._login_backoff
            )
        self.needs_login = True
        self._login_retry_at = time.monotonic() + self._login_backoff
        self._login_backoff = min(self._login_backoff * 2, LOGIN_BACKOFF_MAX)

    def _hold_off_connect(self) -> None:
        """Wait before the next connect, longer each time it fails."""
        self._connect_retry_at = time.monotonic() + self._connect_backoff
        self._connect_backoff = min(self._connect_backoff * 2, CONNECT_BACKOFF_MAX)

    # -- operations ----------------------------------------------------------

    def _readback(self, p2p: fp.FurboP2P, wait: float) -> dict[str, Any]:
        p2p.state.pop("rejected", None)
        self.state = normalise_state(p2p.query_state(wait=wait))
        self.updated_at = time.time()
        return self.state

    def refresh(self) -> dict[str, Any]:
        """Poll the camera. Reads everything only when the full sweep is due.

        The frequent path is a single command, which is enough to prove the
        session is alive without holding the lock for a minute at a time on a
        slow link. Writes update the cache directly, so a full sweep only
        catches changes made outside Home Assistant.
        """
        with self._lock:
            started = time.monotonic()
            p2p = self._ensure()
            due = time.monotonic() - self.last_full_refresh >= FULL_REFRESH_INTERVAL
            if due or not self.state:
                state = self._readback(p2p, 2.0)
                self.last_full_refresh = time.monotonic()
            else:
                state = self._light_refresh(p2p)
            elapsed = time.monotonic() - started
            if elapsed > SLOW_REFRESH_SECONDS:
                _LOGGER.warning(
                    "camera poll took %.1fs over %s; controls may time out",
                    elapsed,
                    p2p.mode or "unknown",
                )
            return state

    def _light_refresh(self, p2p: fp.FurboP2P) -> dict[str, Any]:
        """One round trip that both refreshes power state and proves liveness."""
        key = "GET_CAMERA_ON" if p2p.proto == "v3" else "GET_FURBO_POWER"
        cmd = fp.CMD3 if p2p.proto == "v3" else fp.CMD
        p2p.send(cmd[key], b"\0\0\0\0")
        p2p.drain(1.0)
        merged = normalise_state(p2p.state)
        if merged:
            self.state = {**self.state, **merged}
        self.updated_at = time.time()
        return self.state

    def apply(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "quality" in settings:
                # Stream quality is a bridge/go2rtc concern, not a P2P command.
                write_quality(self.key, settings.pop("quality"))
            p2p = self._ensure()
            cmd = fp.CMD3 if p2p.proto == "v3" else fp.CMD
            # Setting name -> the opcode written for it, so a refusal can be
            # matched back to the setting it belongs to.
            sent: dict[str, int] = {}
            if settings.get("camera_on") is False:
                # There is no video from a camera that is off. Setting the
                # event (rather than calling close_stream, which wants the lock
                # this already holds) ends the reader on its next pass, and the
                # request handler releases the slot as it unwinds.
                self._stream_stop.set()
            if "camera_on" in settings:
                key = "SET_CAMERA_ON" if p2p.proto == "v3" else "SET_FURBO_POWER"
                sent["camera_on"] = cmd[key]
                p2p.send(cmd[key], bytes([1 if settings["camera_on"] else 0, 0, 0, 0]))
            if "volume" in settings:
                sent["volume"] = cmd["SET_VOLUME"]
                p2p.send(cmd["SET_VOLUME"], bytes([settings["volume"], 0, 0, 0]))
            if "night_mode" in settings:
                code = {v: k for k, v in fp.NIGHT_MODES.items()}[settings["night_mode"]]
                sent["night_mode"] = cmd["SET_NIGHT_VISION"]
                p2p.send(cmd["SET_NIGHT_VISION"], bytes([code, 0, 0, 0]))
            if "bark_sensitivity" in settings:
                level = settings["bark_sensitivity"]
                if p2p.proto == "v3":
                    code = fp.BARK_V3[level]
                else:
                    code = {v: k for k, v in fp.SENSITIVITY.items()}.get(level, 0)
                sent["bark_sensitivity"] = cmd["SET_BARKING"]
                p2p.send(cmd["SET_BARKING"], bytes([code, 0, 0, 0]))
            if p2p.proto == "v3" and "auto_tracking" in settings:
                on = 1 if settings["auto_tracking"] else 0
                sent["auto_tracking"] = fp.CMD3["SET_AUTO_TRACKING"]
                p2p.send(fp.CMD3["SET_AUTO_TRACKING"], bytes([on, on, on, 0]))
            if p2p.proto == "v3" and "auto_zoom" in settings:
                on = 1 if settings["auto_zoom"] else 0
                sent["auto_zoom"] = fp.CMD3["SET_AUTO_ZOOM"]
                p2p.send(fp.CMD3["SET_AUTO_ZOOM"], bytes([on, on, 0, 0]))
            if p2p.proto == "v3" and "voice_control" in settings:
                on = 1 if settings["voice_control"] else 0
                sent["voice_control"] = fp.CMD3["SET_VOICE_CONTROL"]
                p2p.send(fp.CMD3["SET_VOICE_CONTROL"], bytes([on, 0, 0, 0]))
            if p2p.proto == "v3" and "treat_size" in settings:
                code = fp.TREAT_SIZE[settings["treat_size"]]
                sent["treat_size"] = fp.CMD3["SET_TOSS_PROFILE"]
                p2p.send(fp.CMD3["SET_TOSS_PROFILE"], bytes([code, 0, 0, 0]))
            if p2p.proto == "v3" and ("schedule_enabled" in settings or "calm_enabled" in settings):
                sent.update(self._apply_json_toggles(p2p, settings))
            p2p.drain(2.0)
            return self._confirm(p2p, settings, sent)

    def _confirm(
        self, p2p: fp.FurboP2P, settings: dict[str, Any], sent: dict[str, int]
    ) -> dict[str, Any]:
        """Fold the values just written into the cache, without re-reading.

        Reading everything back costs one round trip per setting, which is over
        ten seconds on a relayed session - long enough for Home Assistant to
        give up on the write even though the camera applied it. The camera
        answers each SET with a status, so a refused write is dropped here
        instead, and the periodic full sweep still reconciles anything changed
        from the Furbo app.
        """
        refused = {
            entry.get("opcode")
            for entry in p2p.state.pop("rejected", None) or []
            if isinstance(entry, dict)
        }
        applied = {k: v for k, v in settings.items() if k in sent and sent[k] not in refused}
        for name in sorted(set(sent) - set(applied)):
            _LOGGER.warning("camera refused %s; the cached value is unchanged", name)
        self.state = {**self.state, **applied}
        self.updated_at = time.time()
        return self.state

    def _apply_json_toggles(self, p2p: fp.FurboP2P, settings: dict[str, Any]) -> dict[str, int]:
        """Flip the enable flag on the schedule or auto-calm config, keeping the
        rest of the config the camera already holds. Both are JSON payloads.

        Returns the opcode written per setting, empty for one the camera has
        not reported a usable config for.
        """
        sent: dict[str, int] = {}
        if "schedule" not in p2p.state or "auto_calm" not in p2p.state:
            p2p.send(fp.CMD3["GET_CAMERA_SCHEDULE"], b"\0\0\0\0")
            p2p.send(fp.CMD3["GET_AUTO_CALM"], b"\0\0\0\0")
            p2p.drain(1.5)
        if "schedule_enabled" in settings:
            sched = p2p.state.get("schedule")
            if isinstance(sched, dict) and "enabledDay" in sched and "schedule" in sched:
                body = {
                    "enable": bool(settings["schedule_enabled"]),
                    "enabledDay": sched["enabledDay"],
                    "schedule": sched["schedule"],
                }
                sent["schedule_enabled"] = fp.CMD3["SET_CAMERA_SCHEDULE"]
                p2p.send(fp.CMD3["SET_CAMERA_SCHEDULE"], json.dumps(body).encode() + b"\0")
        if "calm_enabled" in settings:
            calm = p2p.state.get("auto_calm")
            if isinstance(calm, dict):
                body = {
                    "enable": 1 if settings["calm_enabled"] else 0,
                    "startAudio": int(calm.get("startAudio", 0)),
                    "treatToss": int(calm.get("treatToss", 0)),
                }
                buf = bytearray(1024)
                payload = json.dumps(body).encode()
                buf[: len(payload)] = payload
                sent["calm_enabled"] = fp.CMD3["SET_AUTO_CALM"]
                p2p.send(fp.CMD3["SET_AUTO_CALM"], bytes(buf))
        return sent

    @staticmethod
    def _sent(p2p: Any, opcode: int, data: bytes, what: str) -> None:
        """Send a one-shot control and refuse to call a failed send a success.

        Nothing follows one of these to notice that it did not go: no state is
        read back and no stream starts, so a refused command was answered with
        200 and the camera simply never moved. Reported on #9.
        """
        ret = p2p.send(opcode, data)
        if ret < 0:
            raise BridgeUnavailable(f"the camera did not accept {what}: {fp.err(ret)}")
        p2p.drain(1.0)

    # What the second byte of a V3 PAN payload actually is. Not an angle, on any
    # camera measured so far, whatever the API field is called.
    #
    # On some FB0030 units, one press sends 60 and the view moves a few degrees:
    # small, repeatable, and the camera stops on its own. Others treat it as a
    # speed and run to the end stop; see PAN_STEP_SETTLE. Six presses, alternating
    # direction, returned to within a fraction of a step of where they started, so
    # the step is consistent and symmetric -- it is simply not sixty of anything.
    # The integration's own comment, "matching one press in the app", is the
    # honest description: it is whatever one press does.
    #
    # On an MC0030 it behaves differently again, and worse: 1 was reported to turn
    # more than 45 degrees and to keep creeping before stopping (#9). What the
    # value means there, and whether a same-direction zero stops it, is not
    # established, and nothing here guesses at it; it has its own timed pan,
    # _pan_until_stopped.
    #
    # ``degrees`` is the name this API has always used and is kept so an
    # integration and an add-on of different versions still speak.
    def pan(self, direction: str, degrees: int, seconds: float | None = None) -> None:
        """Rotate the camera by one step in a direction.

        ``seconds`` is how long after the step the stop is sent, in place of
        PAN_STEP_SETTLE.
        """
        settle_for = PAN_STEP_SETTLE if seconds is None else seconds
        with self._lock:
            p2p = self._ensure()
            if p2p.proto != "v3":
                raise BridgeUnavailable("pan is only available on V3 cameras")
            product = self.device.get("product")
            if product in PAN_NEEDS_STOP:
                self._pan_until_stopped(p2p, direction, degrees)
                return
            step = bytes([fp.PAN_DIR[direction], degrees, 0, 0, 0, 0])
            started = time.monotonic()
            ret = p2p.send(fp.CMD3["PAN"], step)
            if ret < 0:
                # Nothing moved, so there is nothing to stop.
                raise BridgeUnavailable(
                    f"the camera did not accept a pan {direction}: {fp.err(ret)}"
                )

            def settle() -> None:
                # The reply is read inside the wait, not before it: once the
                # step is accepted the stop is owed, even if reading fails.
                # Capped at what is left of the wait, counted from the step,
                # or a short one would last the whole second of the read.
                p2p.drain(min(1.0, max(0.0, settle_for - (time.monotonic() - started))))
                time.sleep(max(0.0, settle_for - (time.monotonic() - started)))

            self._wait_then_stop(p2p, settle)

    def _pan_until_stopped(self, p2p: Any, direction: str, units: int) -> None:
        """Start the motor, wait, and stop it, for a camera that will not.

        The number is treated as position units here, in the camera's own
        reporting scale, because on these models it cannot be an angle:
        nobody has tied a unit to a degree, and the value in the packet is a
        speed. One press of the integration's button is 60 of them, a little
        over four per cent of the sweep.

        The stop is the packet that matters. Without it this camera travels
        to its mechanical end stop every time, which is what pressing pan did
        on an MC0030 until now.
        """
        hold = min(units / (PAN_SPEED * PAN_UNITS_PER_SPEED), PAN_MAX_HOLD)
        moving = bytes([fp.PAN_DIR[direction], PAN_SPEED, 0, 0, 0, 0])
        ret = p2p.send(fp.CMD3["PAN"], moving)
        if ret < 0:
            # Nothing is moving, so there is nothing to stop.
            raise BridgeUnavailable(f"the camera did not accept a pan {direction}: {fp.err(ret)}")
        self._wait_then_stop(p2p, lambda: time.sleep(max(0.0, hold)))
        p2p.drain(1.0)

    def _wait_then_stop(self, p2p: Any, wait: Any) -> None:
        """Run ``wait``, then stop the motor, however the wait ends.

        The stop is owed as soon as a move has been accepted. If the wait
        fails, the stop is still sent and its own refusal is only logged, so
        the error that cut the wait short is the one the caller sees. If the
        wait ends normally, a refused stop is raised: the camera may still be
        turning, and a pan that reported success would hide that.
        """
        try:
            wait()
        except BaseException:
            try:
                self._halt_pan(p2p)
            except Exception as stop_exc:
                _LOGGER.warning("could not stop the camera after a failed pan: %s", stop_exc)
            raise
        self._halt_pan(p2p)

    @staticmethod
    def _halt_pan(p2p: Any) -> None:
        """Tell the motor to stop. Harmless on a camera that is already still.

        Raises BridgeUnavailable when the camera refuses it, which means it
        may still be turning.
        """
        ret = p2p.send(fp.CMD3["PAN"], bytes([fp.PAN_DIR["left"], 0, 0, 0, 0, 0]))
        if ret < 0:
            raise BridgeUnavailable(
                f"the camera did not accept the pan stop and may still be turning: {fp.err(ret)}"
            )

    def toss(self) -> None:
        with self._lock:
            p2p = self._ensure()
            cmd = fp.CMD3 if p2p.proto == "v3" else fp.CMD
            self._sent(p2p, cmd["TOSS"], b"\0\0\0\0", "a treat toss")

    def treat_sound(self) -> None:
        with self._lock:
            p2p = self._ensure()
            cmd = fp.CMD3 if p2p.proto == "v3" else fp.CMD
            self._sent(p2p, cmd["PLAY_TREAT_SOUND"], b"\0\0\0\0", "the treat sound")

    # -- video ---------------------------------------------------------------

    def open_stream(self, quality: str, audio: bool = False) -> None:
        """Ask the camera to start video on the session we already hold."""
        with self._lock:
            if self._streaming:
                raise StreamBusy("a viewer is already streaming")
            p2p = self._ensure()
            number = (fp.QUALITY_V3 if p2p.proto == "v3" else fp.QUALITY)[quality]
            if p2p.proto == "v3":
                # Clear any stream the camera still believes it is serving.
                # After an unclean exit it holds one for the client that went
                # away, and a start request arriving on top of that returns no
                # data at all. Found on a V3 camera. On a legacy one the same
                # stop just before the start delays the video instead: on an
                # MC0010 the first frame took a median 7.8 s with it, once past
                # the 8 s first-frame timeout, and about 2 s without (#29).
                p2p.send(fp.IPCAM_STOP, struct.pack("<i", 0))
                time.sleep(STREAM_RESTART_SETTLE)
            p2p.send(fp.IPCAM_START, struct.pack("<i", number))
            if audio:
                # Asked for separately from video; a camera that has nothing to
                # say simply never answers on the audio queue.
                p2p.send(fp.AUDIO_START, struct.pack("<i", 0))
            self._stream_stop.clear()
            self._streaming = True
            self._audio = audio
            _LOGGER.info(
                "video started at %s over %s%s",
                quality,
                p2p.mode or "unknown",
                ", with audio" if audio else "",
            )

    def iter_frames(self, timed: bool = False) -> Iterator[Any]:
        """Yield H.264 frames until the viewer leaves or the session drops.

        With ``timed`` each frame comes as ``(payload, milliseconds)``, the
        stamp the camera put on it. That stamp is the only clock video and
        audio share, so it is what makes muxing them together possible.

        Deliberately does not take _lock, so control commands keep working
        while video runs. Ends quietly on any SDK error; go2rtc reconnects.
        """
        p2p = self._p2p
        if p2p is None:
            return
        buf = fp.create_string_buffer(FRAME_BUFFER_BYTES)
        info = fp.FrameInfo()
        last_frame = time.monotonic()
        seen_frame = False
        # Frames before the first parameter set are dropped: a decoder cannot
        # use them, and handing them over is what made ffmpeg spend its default
        # five-second analysis window hunting for an SPS before any video
        # reached the viewer. Given up on once either bound above is reached, so
        # a camera that never sends one still streams, exactly as it used to.
        opened = False
        waiting_since = time.monotonic()
        skipped = 0
        # What the SDK kept telling us, so a stream that yields nothing can say
        # why instead of spinning in silence.
        outcomes: dict[int, int] = {}
        biggest_expected = 0
        self._enter_reader()
        try:
            while not self._stream_stop.is_set():
                ret, size, expected = p2p.recv_frame(buf, info)
                if ret >= 0 and size > 0:
                    seen_frame = True
                    last_frame = time.monotonic()
                    frame = buf.raw[:size]
                    if not opened:
                        if carries_parameter_sets(frame):
                            if skipped:
                                _LOGGER.debug(
                                    "opened the stream on a parameter set, %d frame(s) in",
                                    skipped,
                                )
                            opened = True
                        elif (
                            time.monotonic() - waiting_since < PARAMETER_SET_WAIT
                            and skipped < PARAMETER_SET_MAX_SKIP
                        ):
                            skipped += 1
                            continue
                        else:
                            _LOGGER.info(
                                "no parameter set in the first %d frame(s); "
                                "streaming anyway, which the viewer may take a "
                                "few seconds to start decoding",
                                skipped,
                            )
                            opened = True
                    yield (frame, info.timestamp_ms) if timed else frame
                    continue
                outcomes[ret] = outcomes.get(ret, 0) + 1
                biggest_expected = max(biggest_expected, expected)
                # The give-up covers every way of not getting a frame, not just
                # "no data": a camera whose frames all arrive lost or
                # incomplete never reaches that branch. It also covers a stream
                # that stops after running, which is what a camera being
                # switched off looks like -- the session stays up and the SDK
                # simply has nothing, for ever.
                quiet = time.monotonic() - last_frame
                limit = IDLE_FRAME_TIMEOUT if seen_frame else FIRST_FRAME_TIMEOUT
                if quiet > limit:
                    _LOGGER.warning(
                        "video %s %.0fs (%s, largest frame expected %d bytes, "
                        "buffer %d). Giving up so the slot is free for the "
                        "next attempt",
                        "stopped arriving after" if seen_frame else "never arrived within",
                        limit,
                        ", ".join(f"{fp.err(c)} x{n}" for c, n in sorted(outcomes.items())),
                        biggest_expected,
                        FRAME_BUFFER_BYTES,
                    )
                    return
                if ret >= 0 or ret in (fp.AV_ER_DATA_NOREADY, fp.AV_ER_LOSED_THIS_FRAME):
                    # Sleeping matters: without it this loop hammers the SDK on
                    # the same channel the controls use, and they crawl.
                    time.sleep(0.005)
                elif ret != fp.AV_ER_INCOMPLETE_FRAME:
                    _LOGGER.info("video ended: %s", fp.err(ret))
                    return
        finally:
            self._leave_reader()
            if outcomes and not seen_frame:
                _LOGGER.info(
                    "video produced no frames: %s",
                    ", ".join(f"{fp.err(c)} x{n}" for c, n in sorted(outcomes.items())),
                )

    def iter_audio(self, timed: bool = False) -> Iterator[Any]:
        """Yield audio frames until the viewer leaves or the stream ends.

        With ``timed`` each frame comes as ``(payload, milliseconds)``, from
        the camera's own header, on the same clock as the video's.

        A separate SDK queue from the video, read on its own thread. It stops
        when the video does rather than on a timeout of its own: a camera with
        nothing to say is normal, and a silent room must not end the stream.

        The first frame's format is logged, because nothing in the app or the
        SDK headers tells us what a given camera's microphone actually sends,
        and the camera answering for itself is worth more than a guess.
        """
        p2p = self._p2p
        if p2p is None or not self._audio:
            return
        buf = fp.create_string_buffer(AUDIO_BUFFER_BYTES)
        header = fp.create_string_buffer(fp.AUDIO_HEADER_BYTES)
        described = False
        # Counted like the video reader. Without this a reconnect waited only
        # for the picture and closed the channel while this thread was still
        # inside avRecvAudioData, which is a native crash, not an exception.
        self._enter_reader()
        try:
            while not self._stream_stop.is_set():
                ret, size, raw = p2p.recv_audio(buf, header)
                if ret >= 0 and size > 0:
                    frame = buf.raw[:size]
                    if not described:
                        described = True
                        shape = fp.audio_format(raw)
                        # Kept for the format probe, which has to build the
                        # header a raw frame is missing: this is where its
                        # sample rate and channel count come from.
                        self.audio_shape = shape
                        _LOGGER.info(
                            "audio: codec_id=%s %s Hz %s-bit %s channel(s), "
                            "first frame %d bytes, ADTS=%s",
                            shape.get("codec_id"),
                            shape.get("sample_rate"),
                            shape.get("bits"),
                            shape.get("channels"),
                            size,
                            fa.looks_like_adts(frame),
                        )
                    stamp = fp.audio_format(raw).get("timestamp", 0)
                    yield (frame, stamp) if timed else frame
                    continue
                if ret == fp.AV_ER_DATA_NOREADY:
                    time.sleep(0.005)
                    continue
                if ret != fp.AV_ER_LOSED_THIS_FRAME and ret != fp.AV_ER_INCOMPLETE_FRAME:
                    _LOGGER.debug("audio ended: %s", fp.err(ret))
                    return
        finally:
            self._leave_reader()
            if not described:
                _LOGGER.info("audio: the camera sent none")

    def close_stream(self) -> None:
        """Stop video, leaving the session up for the controls."""
        self._stream_stop.set()
        with self._lock:
            if not self._streaming:
                return
            self._streaming = False
            p2p = self._p2p
            if p2p is not None:
                with contextlib.suppress(Exception):
                    p2p.send(fp.IPCAM_STOP, struct.pack("<i", 0))
                if self._audio:
                    with contextlib.suppress(Exception):
                        p2p.send(fp.AUDIO_STOP, struct.pack("<i", 0))
            self._audio = False
            _LOGGER.info("video stopped")


class CameraRegistry:
    """The cameras this bridge serves, each with its own worker.

    The first camera is the primary: it answers the unscoped API paths that a
    bridge serving one camera has always exposed, so an integration that has
    not learned about the scoped paths keeps working.
    """

    def __init__(self, workers: list[P2PWorker]) -> None:
        if not workers:
            raise SystemExit("no cameras to serve")
        self._workers = {w.key: w for w in workers}
        self.primary = workers[0]

    def __iter__(self) -> Iterator[P2PWorker]:
        return iter(self._workers.values())

    def __len__(self) -> int:
        return len(self._workers)

    def get(self, device_id: str | None) -> P2PWorker:
        """The worker for a camera, or the primary when none is named."""
        if device_id is None:
            return self.primary
        worker = self._workers.get(device_id)
        if worker is None:
            raise UnknownCamera(device_id)
        return worker


def build_workers(args: argparse.Namespace) -> list[P2PWorker]:
    """One worker per camera this bridge should serve.

    With no --device the account's cameras are all served, which is what an
    unconfigured add-on now does instead of refusing to guess between them.
    """
    # --device stays a single string for the other subcommands; here it also
    # accepts a comma-separated list, so the add-on's device_id option can pin
    # a subset without a new option.
    wanted = [d.strip() for d in (args.device or "").split(",") if d.strip()]
    known = {d["device_id"]: d for d in fp.session_devices()}
    if wanted:
        missing = [d for d in wanted if d not in known]
        if missing:
            available = ", ".join(known) or "none"
            raise SystemExit(
                f"device_id not found on this account: {', '.join(missing)}; available: {available}"
            )
        chosen = wanted
    else:
        chosen = list(known)
    if not chosen:
        raise SystemExit("the account has no cameras")
    return [P2PWorker(args, device_id) for device_id in chosen]


# --- HTTP ------------------------------------------------------------------


def _bad_request(detail: str) -> web.Response:
    return web.json_response({"error": "bad_request", "detail": detail}, status=400)


def _parse_settings(body: Any) -> dict[str, Any]:
    """Validate a settings body. Returns the accepted subset or raises ValueError."""
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    out: dict[str, Any] = {}
    for key in (
        "camera_on",
        "auto_tracking",
        "auto_zoom",
        "voice_control",
        "schedule_enabled",
        "calm_enabled",
    ):
        if key in body:
            if not isinstance(body[key], bool):
                raise ValueError(f"{key} must be true or false")
            out[key] = body[key]
    if "volume" in body:
        volume = body["volume"]
        if isinstance(volume, bool) or not isinstance(volume, int) or not 0 <= volume <= 100:
            raise ValueError("volume must be an integer from 0 to 100")
        out["volume"] = volume
    if "night_mode" in body:
        if body["night_mode"] not in NIGHT_MODES:
            raise ValueError(f"night_mode must be one of {', '.join(NIGHT_MODES)}")
        out["night_mode"] = body["night_mode"]
    if "bark_sensitivity" in body:
        if body["bark_sensitivity"] not in BARK_LEVELS:
            raise ValueError(f"bark_sensitivity must be one of {', '.join(BARK_LEVELS)}")
        out["bark_sensitivity"] = body["bark_sensitivity"]
    if "treat_size" in body:
        if body["treat_size"] not in TREAT_SIZES:
            raise ValueError(f"treat_size must be one of {', '.join(TREAT_SIZES)}")
        out["treat_size"] = body["treat_size"]
    if "quality" in body:
        if body["quality"] not in VIDEO_QUALITIES:
            raise ValueError(f"quality must be one of {', '.join(VIDEO_QUALITIES)}")
        out["quality"] = body["quality"]
    unknown = set(body) - set(out)
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    if not out:
        raise ValueError("no settings given")
    return out


def create_app(
    cameras: CameraRegistry,
    token: str | None,
    executors: dict[str, ThreadPoolExecutor],
) -> web.Application:
    """Build the aiohttp application around the cameras this bridge serves.

    Every operation exists twice: under /api/cameras/{device_id}/... naming a
    camera, and unscoped at /api/... for the primary one. The unscoped paths
    are what a bridge serving a single camera has always exposed, so an
    integration that predates multiple cameras keeps working unchanged.
    """

    def status_document(worker: Any) -> dict[str, Any]:
        return {
            "connected": worker.connected,
            "updated_at": worker.updated_at,
            "last_error": worker.last_error,
            "device": worker.device,
            "session_mode": worker.session_mode,
            "streaming": worker.streaming,
            "needs_login": worker.needs_login,
            "state": {**worker.state, "quality": read_quality(worker.key)},
        }

    def target(request: web.Request) -> Any:
        """The camera this request is about: named in the path, or the primary."""
        return cameras.get(request.match_info.get("device_id"))

    async def run(worker: Any, fn: Any, *args: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(executors[worker.key], fn, *args)

    async def read_json(request: web.Request) -> Any:
        if request.content_length in (None, 0):
            return {}
        try:
            return await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("body is not valid JSON") from exc

    expected_header = f"Bearer {token}" if token else None

    @web.middleware
    async def auth_and_errors(request: web.Request, handler: Any) -> web.StreamResponse:
        if expected_header is not None:
            # Constant-time compare so a wrong token cannot be recovered by
            # timing. A missing header is rejected the same as a wrong one.
            presented = request.headers.get("Authorization", "")
            if not hmac.compare_digest(presented, expected_header):
                return web.json_response({"error": "unauthorized"}, status=401)
        try:
            return await handler(request)
        except ValueError as exc:
            return _bad_request(str(exc))
        except UnknownCamera as exc:
            return web.json_response(
                {"error": "unknown_camera", "detail": f"no camera {exc}"}, status=404
            )
        except StreamBusy as exc:
            return web.json_response({"error": "stream_busy", "detail": str(exc)}, status=409)
        except BridgeUnavailable as exc:
            return web.json_response({"error": "p2p_unavailable", "detail": str(exc)}, status=503)

    async def get_cloud_token(request: web.Request) -> web.Response:
        """Hand out the account's current cloud credentials.

        Behind the same bearer token as the controls, and never logged. The
        cloud's token is short lived with nothing to refresh it, so a client
        that cannot log in for itself would otherwise need a person to enter
        an emailed code every day. The token handed out has just been checked
        with the cloud, and renewed if it had died.
        """
        loop = asyncio.get_running_loop()
        try:
            # In a thread: this checks the token with the cloud and may log in
            # again, which takes a lock the camera threads hold across their
            # own logins.
            creds = await loop.run_in_executor(None, fp.refreshed_credentials)
        except fp.LoginRequired as exc:
            # Someone has to act, so say so plainly rather than as an outage a
            # client would sit and wait out.
            return web.json_response({"error": "login_required", "detail": str(exc)}, status=409)
        except SystemExit as exc:
            raise BridgeUnavailable(str(exc)) from None
        return web.json_response(creds)

    async def get_cameras(request: web.Request) -> web.Response:
        """Every camera this bridge serves, so a client can find the rest."""
        return web.json_response(
            {
                "primary": cameras.primary.key,
                "cameras": [
                    {
                        "device_id": w.key,
                        "name": w.device.get("name") or w.key,
                        "product": w.device.get("product") or "",
                        "stream": stream_name(w.key),
                        "connected": w.connected,
                    }
                    for w in cameras
                ],
            }
        )

    async def get_status(request: web.Request) -> web.Response:
        return web.json_response(status_document(target(request)))

    async def post_settings(request: web.Request) -> web.Response:
        worker = target(request)
        settings = _parse_settings(await read_json(request))
        await run(worker, worker.apply, settings)
        return web.json_response(status_document(worker))

    async def post_pan(request: web.Request) -> web.Response:
        worker = target(request)
        body = await read_json(request)
        if not isinstance(body, dict):
            raise ValueError("body must be an object")
        direction = body.get("direction")
        if direction not in PAN_DIRECTIONS:
            raise ValueError("direction must be left or right")
        degrees = body.get("degrees", 60)
        if isinstance(degrees, bool) or not isinstance(degrees, int) or not 1 <= degrees <= 180:
            raise ValueError("degrees must be an integer from 1 to 180")
        seconds = body.get("seconds")
        if seconds is not None and (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not PAN_STEP_MIN <= seconds <= PAN_STEP_MAX
        ):
            raise ValueError(f"seconds must be a number from {PAN_STEP_MIN:g} to {PAN_STEP_MAX:g}")
        await run(worker, worker.pan, direction, degrees, seconds)
        return web.json_response({"ok": True})

    async def post_toss(request: web.Request) -> web.Response:
        worker = target(request)
        await run(worker, worker.toss)
        return web.json_response({"ok": True})

    async def post_treat_sound(request: web.Request) -> web.Response:
        worker = target(request)
        await run(worker, worker.treat_sound)
        return web.json_response({"ok": True})

    async def get_stream(request: web.Request) -> web.StreamResponse:
        """Serve H.264 from the live session for as long as the viewer stays."""
        worker = target(request)
        quality = read_quality(worker.key)
        await run(worker, worker.open_stream, quality, AUDIO_ENABLED)
        response = web.StreamResponse(
            status=200, headers={"Content-Type": "video/H264", "Cache-Control": "no-store"}
        )
        try:
            await response.prepare(request)
        except BaseException:
            # The viewer hung up while the camera was starting. Nothing below
            # has run yet, so the slot has to be handed back here.
            await run(worker, worker.close_stream)
            raise

        loop = asyncio.get_running_loop()
        frames = FrameQueue()

        def pump() -> None:
            # Runs on its own thread so the single control executor stays free.
            try:
                for frame in worker.iter_frames():
                    loop.call_soon_threadsafe(frames.offer, frame)
            finally:
                loop.call_soon_threadsafe(frames.offer, None)

        reader = threading.Thread(target=pump, name=f"furbo-video-{worker.key}", daemon=True)
        reader.start()
        try:
            while True:
                frame = await frames.get()
                if frame is None:
                    break
                await response.write(frame)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            await run(worker, worker.close_stream)
            reader.join(timeout=5)
            if frames.dropped:
                _LOGGER.warning("dropped %d frames: the viewer could not keep up", frames.dropped)
        return response

    async def get_audio(request: web.Request) -> web.StreamResponse:
        """Serve the camera's microphone alongside the video stream.

        Deliberately does NOT start the stream: it attaches to the one the
        video request started, so the two come from a single P2P session and
        a viewer that wants no sound costs the camera nothing. A request that
        arrives before the video has nothing to read and ends straight away,
        which is what ffmpeg wants rather than a hang.
        """
        worker = target(request)
        response = web.StreamResponse(
            status=200, headers={"Content-Type": "audio/aac", "Cache-Control": "no-store"}
        )
        await response.prepare(request)

        loop = asyncio.get_running_loop()
        frames = FrameQueue()

        def pump() -> None:
            try:
                for frame in worker.iter_audio():
                    loop.call_soon_threadsafe(frames.offer, frame)
            finally:
                loop.call_soon_threadsafe(frames.offer, None)

        reader = threading.Thread(target=pump, name=f"furbo-audio-{worker.key}", daemon=True)
        reader.start()
        try:
            while True:
                frame = await frames.get()
                if frame is None:
                    break
                await response.write(frame)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            reader.join(timeout=5)
        return response

    async def get_av(request: web.Request) -> web.StreamResponse:
        """Serve video and audio together, as one transport stream.

        The two arrive as separate queues of bare frames. Passing them to
        ffmpeg as two pipes leaves the tracks seconds apart, because nothing
        in either says how they relate; the camera's own stamps do, and a
        transport stream has somewhere to carry them. So the muxing happens
        here, where both stamps are in hand, rather than downstream where
        neither is.
        """
        worker = target(request)
        quality = read_quality(worker.key)
        await run(worker, worker.open_stream, quality, True)
        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "video/MP2T", "Cache-Control": "no-store"},
        )
        try:
            await response.prepare(request)
        except BaseException:
            # The viewer hung up while the camera was starting. Nothing below
            # has run yet, so the slot has to be handed back here.
            await run(worker, worker.close_stream)
            raise

        loop = asyncio.get_running_loop()
        parts: FrameQueue = FrameQueue()
        done = object()

        def pump(kind: str, frames: Iterator[Any]) -> None:
            try:
                for payload, stamp in frames:
                    loop.call_soon_threadsafe(parts.offer, (kind, payload, stamp))
            finally:
                # final: this marker must outlive a full queue, or the
                # response below waits for a track that has already ended.
                loop.call_soon_threadsafe(parts.offer, (kind, done, 0), True)

        readers = [
            threading.Thread(
                target=pump,
                args=(kind, frames),
                name=f"furbo-{kind}-{worker.key}",
                daemon=True,
            )
            for kind, frames in (
                ("video", worker.iter_frames(timed=True)),
                ("audio", worker.iter_audio(timed=True)),
            )
        ]
        for reader in readers:
            reader.start()

        # The tables go out with the first packet and say what each track is,
        # so the audio format has to be settled before anything is written.
        # Frames that arrive first are held, not dropped: the first of them
        # carries the parameter set a decoder has to open on.
        mux: ts.TSMuxer | None = None
        audio: fa.Format | None = None
        held: list[tuple[str, bytes, int]] = []
        sample: list[bytes] = []
        origin: int | None = None
        finished = 0
        deadline = time.monotonic() + AUDIO_DECIDE_WAIT

        def hold_off(seconds: float) -> None:
            """Leave the format alone for a while, without calling it settled."""
            worker.audio_retry_at = time.monotonic() + seconds

        async def prove() -> fa.Format | None:
            """What the gathered frames are, asked of a decoder.

            Only a yes is kept, and then only so the next viewer does not wait
            for the same answer. Everything else leaves the question open and
            merely holds off asking again, because the reasons for a no are
            mostly not about this camera: no ffmpeg on PATH, a process that
            would not start, a sample that arrived with a frame missing. One of
            those, remembered as "this camera has no sound", costs the camera
            its sound until the add-on is restarted.

            The decoder runs off the event loop; it costs milliseconds, but
            they are somebody's picture.
            """
            shape = worker.audio_shape
            if not sample:
                # A camera with nothing to say. Normal, and not a format we
                # failed at, but worth holding off on so the next viewer's
                # picture does not wait on silence all over again.
                hold_off(AUDIO_RETRY_AFTER_NO)
                _LOGGER.info("the camera sent no audio, so this stream carries video only")
                return None
            try:
                carries = await asyncio.to_thread(
                    fa.identify, list(sample), shape.get("sample_rate"), shape.get("channels")
                )
            except fa.Undecided as err:
                hold_off(AUDIO_RETRY_AFTER_ERROR)
                _LOGGER.warning(
                    "could not check this camera's audio format (%s), so this stream "
                    "carries video only; the next viewer after %.0fs asks again",
                    err,
                    AUDIO_RETRY_AFTER_ERROR,
                )
                return None
            if carries is None:
                hold_off(AUDIO_RETRY_AFTER_NO)
                _LOGGER.warning(
                    "no decoder here recognises this camera's audio, so the stream "
                    "carries video only. codec_id=%s, %s Hz, %s-bit, %s channel(s), "
                    "frame sizes %s. Please report those with your camera model: "
                    "identifying the format is what carrying it needs.",
                    shape.get("codec_id"),
                    shape.get("sample_rate"),
                    shape.get("bits"),
                    shape.get("channels"),
                    [len(frame) for frame in sample],
                )
                for line in fa.dump(sample):
                    _LOGGER.debug("audio sample %s", line)
                return None
            worker.audio_format = carries
            return carries

        async def emit(kind: str, payload: bytes, stamp: int) -> None:
            """One frame out, on the camera's clock. Sound only when it is owed."""
            if mux is None:  # pragma: no cover - begin() always runs first
                return
            seconds = max(0.0, (stamp - (origin or 0)) / 1000.0)
            if kind == "video":
                packets = mux.video(payload, seconds)
            elif audio is None:
                return
            else:
                packets = mux.audio(audio.package(payload), seconds)
            for packet in packets:
                await response.write(packet)

        async def begin(carries: fa.Format | None) -> None:
            """Open the stream with these tables, then let go of what is held."""
            nonlocal mux, audio
            audio = carries
            _LOGGER.info(
                "streaming video %s",
                f"with {carries.name}" if carries else "only; audio not carried",
            )
            mux = ts.TSMuxer(carries.stream_type if carries else None)
            for held_kind, held_payload, held_stamp in held:
                await emit(held_kind, held_payload, held_stamp)
            held.clear()

        try:
            while finished < len(readers):
                kind, payload, stamp = await parts.get()
                if payload is done:
                    finished += 1
                    if kind == "video":
                        # No picture means the stream is over, so stop the
                        # audio reader too. Draining rather than breaking:
                        # frames already read are still owed to the viewer,
                        # and breaking here dropped whichever track happened
                        # to finish second.
                        await run(worker, worker.close_stream)
                    elif mux is None:
                        # The sound ended before there was enough of it to
                        # identify. Whatever turned up gets its one chance,
                        # and the held picture goes out either way.
                        await begin(await prove())
                    continue
                if origin is None:
                    origin = stamp
                if mux is None:
                    held.append((kind, payload, stamp))
                    if kind == "audio":
                        sample.append(payload)
                    if worker.audio_format is not None:
                        # Already proved on this session: no wait, no probe.
                        await begin(worker.audio_format)
                    elif time.monotonic() < worker.audio_retry_at:
                        # A check failed recently, for reasons that were mostly
                        # not about this camera. Do not make this viewer's
                        # picture wait on it again until that has aged out.
                        await begin(None)
                    elif len(sample) >= AUDIO_PROBE_FRAMES:
                        await begin(await prove())
                    elif time.monotonic() >= deadline:
                        # Out of time, with whatever turned up.
                        await begin(await prove())
                    continue
                await emit(kind, payload, stamp)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            await run(worker, worker.close_stream)
            for reader in readers:
                reader.join(timeout=5)
        return response

    app = web.Application(middlewares=[auth_and_errors])
    routes = [
        web.get("/api/cameras", get_cameras),
        web.get("/api/cloud-token", get_cloud_token),
    ]
    # Each operation twice: unscoped for the primary camera (what a
    # single-camera bridge has always served) and scoped by device id.
    for path, method, handler in (
        ("status", web.get, get_status),
        ("stream", web.get, get_stream),
        ("audio", web.get, get_audio),
        ("av", web.get, get_av),
        ("settings", web.post, post_settings),
        ("pan", web.post, post_pan),
        ("toss", web.post, post_toss),
        ("treat-sound", web.post, post_treat_sound),
    ):
        routes.append(method(f"/api/{path}", handler))
        routes.append(method(f"/api/cameras/{{device_id}}/{path}", handler))
    app.add_routes(routes)
    return app


class FrameQueue:
    """Frames on their way from the reader thread to one viewer's response.

    Drops frames when the viewer cannot keep up, and never drops an
    end-of-stream marker: losing one leaves the response waiting for a track
    that has already finished, holding the camera's single stream slot until
    the viewer disconnects. A viewer too slow to keep up is exactly when a
    reader gives up, so a queue under pressure is the case that has to
    deliver it.

    The limit therefore counts droppable frames, not everything queued. Two
    earlier attempts bounded the queue itself and lost a marker each way: by
    matching on ``None`` while the muxed stream's markers are tuples, and then
    by evicting the oldest item to make room, which is sometimes the other
    track's marker. With nothing to evict there is nothing to get wrong, and
    the bound still holds: a marker per reader is two items, not a leak.

    ``offer`` and ``get`` both run on the event loop, the readers reaching it
    through ``call_soon_threadsafe``, so the count needs no lock.
    """

    def __init__(self, maxsize: int = STREAM_QUEUE_MAX) -> None:
        self._queue: asyncio.Queue[tuple[bool, Any]] = asyncio.Queue()
        self._maxsize = maxsize
        self._frames = 0
        self.dropped = 0

    def offer(self, frame: Any, final: bool = False) -> None:
        """Add a frame, or an end-of-stream marker. Never raises.

        A marker is anything offered with ``final``, not only a bare ``None``:
        what makes it undroppable is what it means, not what shape it is.
        """
        marker = bool(final) or frame is None
        if not marker:
            if self._frames >= self._maxsize:
                self.dropped += 1
                return
            self._frames += 1
        self._queue.put_nowait((marker, frame))

    async def get(self) -> Any:
        marker, frame = await self._queue.get()
        if not marker:
            self._frames -= 1
        return frame


def stream_name(device_id: str) -> str:
    """The go2rtc stream for one camera."""
    return f"furbo_{device_id}"


# The primary camera also answers on the plain name a single-camera bridge has
# always published, so a stream URL already saved in someone's options keeps
# working after they gain a second camera.
LEGACY_STREAM = "furbo"


def render_go2rtc_config(template: str, device_ids: list[str]) -> str:
    """The go2rtc config for these cameras, built from the shipped template.

    The template holds everything that does not depend on which cameras exist
    (listeners, credentials, logging) and a `streams:` line to append to.

    No talkback stream is written. Talkback opened a P2P session of its own,
    competing with the one the bridge holds for video and controls, which is
    the failure this add-on exists to avoid. talk.sh stays in the image, ready
    to be wired back up once it reads from the shared session.
    """
    if not device_ids:
        raise SystemExit("no cameras to write a go2rtc config for")
    lines = [template.rstrip("\n"), ""]
    for index, device_id in enumerate(device_ids):
        names = [stream_name(device_id)]
        if index == 0:
            names.append(LEGACY_STREAM)
        for name in names:
            lines.append(f"  {name}:")
            lines.append(
                f'    - "exec:/app/stream.sh {{output}} {device_id}#killsignal=15#killtimeout=8"'
            )
    return "\n".join(lines) + "\n"


def write_go2rtc_config(args: argparse.Namespace) -> int:
    """Write the go2rtc config for the cameras this bridge will serve."""
    device_ids = [w.device_id or "default" for w in build_workers(args)]
    template = Path(args.template).read_text()
    Path(args.output).write_text(render_go2rtc_config(template, device_ids))
    _LOGGER.info("wrote %s for %d camera(s)", args.output, len(device_ids))
    return 0


async def _refresh_loop(worker: P2PWorker, executor: ThreadPoolExecutor, interval: float) -> None:
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(executor, worker.refresh)
        except BridgeUnavailable as exc:
            _LOGGER.warning("P2P unavailable: %s", exc)
        except Exception:
            _LOGGER.exception("state refresh failed")
        await asyncio.sleep(interval)


async def serve(args: argparse.Namespace) -> None:
    """Run the HTTP bridge until interrupted."""
    configure_logging()
    if not args.token:
        # The API exposes camera video and physical controls; never run it
        # unauthenticated on the network.
        raise SystemExit("a --token is required; refusing to serve without one")
    cameras = CameraRegistry(build_workers(args))
    # One thread per camera. The worker serialises its own session with a lock,
    # so a shared pool would only queue one camera's slow poll behind another's.
    executors = {
        w.key: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"p2p-{w.key}") for w in cameras
    }
    app = create_app(cameras, args.token, executors)
    refreshers = [
        asyncio.create_task(_refresh_loop(w, executors[w.key], args.interval)) for w in cameras
    ]
    _LOGGER.info("serving %d camera(s): %s", len(cameras), ", ".join(w.key for w in cameras))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    await site.start()
    _LOGGER.info("listening on http://%s:%s (bearer auth required)", args.host, args.port)

    # Supervisor stops the add-on with SIGTERM. Handle it so the P2P session is
    # closed on the camera instead of being left orphaned until it times out,
    # and so the container exits 0 rather than 143.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    try:
        await stop.wait()
        _LOGGER.info("stopping: closing %d P2P session(s)", len(cameras))
    finally:
        for task in refreshers:
            task.cancel()
        await runner.cleanup()
        loop = asyncio.get_running_loop()
        # Close every camera, even if one of them fails on the way out.
        await asyncio.gather(
            *(loop.run_in_executor(executors[w.key], w.close) for w in cameras),
            return_exceptions=True,
        )
        for executor in executors.values():
            executor.shutdown(wait=False)
        # Every session is closed; the SDK itself is process-wide, so it comes
        # down here rather than when any one camera closes.
        fp.deinitialize_sdk()


def add_arguments(sp: argparse.ArgumentParser) -> None:
    """Options for the serve subcommand (P2P options are added by the caller)."""
    sp.add_argument("--host", default="0.0.0.0", help="bind address, default all interfaces")
    sp.add_argument("--port", type=int, default=DEFAULT_PORT)
    sp.add_argument("--token", default=None, help="bearer token clients must send (required)")
    sp.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="seconds between state refreshes",
    )
