"""Tests for P2PWorker: how API settings map to P2P commands.

A fake FurboP2P records the opcodes and payloads the worker sends, so the
command-building logic is exercised without the TUTK library or a camera.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
import contextlib
import struct
import threading
from typing import Any, ClassVar

import pytest

import furbo_bridge as fb
import furbo_p2p as fp


class FakeP2P:
    """Records send()/drain() calls and answers query_state from a fixture."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.proto = "v3"
        self.mode = "LAN"
        self.state: dict[str, Any] = state or {}
        self.sends: list[tuple[int, bytes]] = []
        # What avSendIOCtrl answers; negative is a refusal. send_script, when
        # set, answers the next sends in order before send_result applies.
        self.send_result = 0
        self.send_script: list[int] = []
        self.closed = False
        self.frames: list[bytes] = []
        self.query_calls = 0

    def recv_frame(self, buf: Any, _info: Any) -> tuple[int, int, int]:
        if self.frames:
            data = self.frames.pop(0)
            buf[0 : len(data)] = data
            return len(data), len(data), 0
        # Nothing left: report the session going away so the loop ends.
        return -20015, 0, 0

    def alive(self) -> bool:
        return True

    def send(self, opcode: int, payload: bytes = b"") -> int:
        self.sends.append((opcode, payload))
        # The SDK answers with a code, and a one-shot control now reads it.
        if self.send_script:
            return self.send_script.pop(0)
        return self.send_result

    def drain(self, _timeout: float) -> None:
        pass

    def query_state(self, wait: float = 0.0) -> dict[str, Any]:
        self.query_calls += 1
        return dict(self.state)

    def close(self) -> None:
        self.closed = True


def _worker_with(monkeypatch: pytest.MonkeyPatch, fake: FakeP2P) -> fb.P2PWorker:
    """Build a worker whose session is the given fake, bypassing the cloud."""
    args = argparse.Namespace(
        device=None,
        lib=None,
        region="us",
        tutk_log=False,
        tcp_relay=False,
        timeout=10,
    )
    worker = fb.P2PWorker(args)
    monkeypatch.setattr(worker, "_ensure", lambda: fake)
    return worker


def _opcodes(fake: FakeP2P) -> list[int]:
    return [op for op, _ in fake.sends]


def test_apply_volume_and_night_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.apply({"volume": 42, "night_mode": "on"})
    sends = dict(fake.sends)
    assert sends[fp.CMD3["SET_VOLUME"]] == bytes([42, 0, 0, 0])
    # night_mode "on" is code 1 in NIGHT_MODES.
    assert sends[fp.CMD3["SET_NIGHT_VISION"]] == bytes([1, 0, 0, 0])


def test_apply_camera_on_and_bark(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.apply({"camera_on": True, "bark_sensitivity": "high"})
    sends = dict(fake.sends)
    assert sends[fp.CMD3["SET_CAMERA_ON"]] == bytes([1, 0, 0, 0])
    assert sends[fp.CMD3["SET_BARKING"]] == bytes([fp.BARK_V3["high"], 0, 0, 0])


def test_apply_tracking_zoom_voice_treat(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.apply(
        {
            "auto_tracking": True,
            "auto_zoom": False,
            "voice_control": True,
            "treat_size": "small",
        }
    )
    ops = _opcodes(fake)
    assert fp.CMD3["SET_AUTO_TRACKING"] in ops
    assert fp.CMD3["SET_AUTO_ZOOM"] in ops
    assert fp.CMD3["SET_VOICE_CONTROL"] in ops
    assert dict(fake.sends)[fp.CMD3["SET_TOSS_PROFILE"]] == bytes([fp.TREAT_SIZE["small"], 0, 0, 0])


def test_apply_quality_is_not_a_p2p_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(fb, "QUALITY_FILE", tmp_path / "quality")
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.apply({"quality": "720p"})
    # Quality is written to this camera's own file, no opcode is sent for it.
    assert fb.read_quality(worker.key) == "720p"
    assert fake.sends == []


def test_apply_schedule_toggle_reuses_existing_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeP2P(
        state={
            "schedule": {"enable": False, "enabledDay": [1], "schedule": [[0, 1]]},
            "auto_calm": {"enable": 0, "startAudio": 0, "treatToss": 0},
        }
    )
    worker = _worker_with(monkeypatch, fake)
    worker.apply({"schedule_enabled": True})
    # The SET_CAMERA_SCHEDULE payload keeps the days/schedule the camera holds.
    payloads = dict(fake.sends)
    assert fp.CMD3["SET_CAMERA_SCHEDULE"] in payloads
    assert b'"enable": true' in payloads[fp.CMD3["SET_CAMERA_SCHEDULE"]]


def test_pan_requires_v3(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    fake.proto = "v2"
    worker = _worker_with(monkeypatch, fake)
    with pytest.raises(fb.BridgeUnavailable):
        worker.pan("left", 45)


def test_pan_toss_treat_sound(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.pan("right", 30)
    worker.toss()
    worker.treat_sound()
    ops = _opcodes(fake)
    assert fp.CMD3["PAN"] in ops
    assert fp.CMD3["TOSS"] in ops
    assert fp.CMD3["PLAY_TREAT_SOUND"] in ops


# --- a refused command is not a success -------------------------------------
#
# Reported on #9. Nothing follows a one-shot control to notice that it did not
# go: no state is read back and no stream starts. So avSendIOCtrl returning a
# failure was logged and then answered with 200, and the camera simply never
# moved.


@pytest.mark.parametrize(
    ("call", "names"),
    [
        pytest.param(lambda w: w.pan("right", 30), "a pan right", id="pan"),
        pytest.param(lambda w: w.toss(), "a treat toss", id="toss"),
        pytest.param(lambda w: w.treat_sound(), "the treat sound", id="treat-sound"),
    ],
)
def test_a_command_the_camera_refuses_is_reported(
    monkeypatch: pytest.MonkeyPatch, call: Any, names: str
) -> None:
    fake = FakeP2P()
    fake.send_result = -20015  # whatever the SDK's complaint, it is not success
    worker = _worker_with(monkeypatch, fake)
    with pytest.raises(fb.BridgeUnavailable) as excinfo:
        call(worker)
    assert names in str(excinfo.value), "the error has to say which control failed"


def test_a_command_the_camera_accepts_stays_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a refusal is an error. A zero is the SDK saying it went."""
    monkeypatch.setattr(fb.time, "sleep", lambda _s: None)
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.pan("left", 60)
    worker.toss()
    worker.treat_sound()
    # The pan is two packets, the step and the stop after it.
    assert len(fake.sends) == 4


# --- a camera that does not stop by itself ----------------------------------
#
# Measured on two MC0030 units and reported on #9: the PAN value is a speed,
# not a step, and with no stop packet the motor runs to the mechanical end. At
# the 60 the integration's button sends that is a full sweep in about four and
# a half seconds, every press. Other cameras differ even within a model: some
# FB0030 units take a bounded step and some run on, and the FBC0035 and FB0035
# run on too. So every other V3 camera keeps its step and gets a stop once a
# step would have finished.


def _panner(monkeypatch: pytest.MonkeyPatch, product: str) -> tuple[Any, Any]:
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.device = {"id": "UID", "device_id": "1", "name": "cam", "product": product}
    monkeypatch.setattr(fb.time, "sleep", lambda _s: None)
    return fake, worker


def _pans(fake: Any) -> list[bytes]:
    return [payload for opcode, payload in fake.sends if opcode == fp.CMD3["PAN"]]


def test_a_camera_that_runs_on_is_told_to_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, worker = _panner(monkeypatch, "MC0030")
    worker.pan("right", 60)
    pans = _pans(fake)
    assert len(pans) == 2, f"expected a start and a stop, got {pans}"
    assert pans[0][0] == fp.PAN_DIR["right"], "the move goes the way it was asked"
    assert pans[0][1] == fb.PAN_SPEED, "the value is a speed on this camera"
    assert pans[1][1] == 0, "the second packet is what halts the motor"


def test_the_stop_goes_even_if_the_wait_is_cut_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A camera left turning is the worst outcome here, so the stop is owed
    whatever happens in between."""
    fake, worker = _panner(monkeypatch, "MC0030")

    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(fb.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        worker.pan("left", 60)
    pans = _pans(fake)
    assert pans[-1][1] == 0, "the motor was left running"


def test_a_refused_start_does_not_pretend_to_have_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, worker = _panner(monkeypatch, "MC0030")
    fake.send_result = -20015
    with pytest.raises(fb.BridgeUnavailable):
        worker.pan("right", 60)


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        pytest.param(60, 60 / (fb.PAN_SPEED * fb.PAN_UNITS_PER_SPEED), id="one-press"),
        pytest.param(180, 180 / (fb.PAN_SPEED * fb.PAN_UNITS_PER_SPEED), id="the-api-maximum"),
        pytest.param(100000, fb.PAN_MAX_HOLD, id="capped-against-a-silly-argument"),
    ],
)
def test_the_hold_follows_the_distance_asked_for(
    monkeypatch: pytest.MonkeyPatch, units: int, expected: float
) -> None:
    _fake, worker = _panner(monkeypatch, "MC0030")
    waited: list[float] = []
    monkeypatch.setattr(fb.time, "sleep", waited.append)
    worker.pan("right", units)
    assert waited == [pytest.approx(expected)]
    assert waited[0] <= fb.PAN_MAX_HOLD


@pytest.mark.parametrize("product", ["FB0030", "FBC0035", "FB0035", "FB0099"])
def test_an_fb0030_keeps_its_step_and_is_stopped_after_it(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    """The step a bounded FB0030 has always had, then a stop that is a no-op
    for it and keeps one that runs on from reaching its end stop (#9). The
    FBC0035 cat camera runs on as well and gets the same."""
    fake, worker = _panner(monkeypatch, product)
    waited: list[float] = []
    monkeypatch.setattr(fb.time, "sleep", waited.append)
    worker.pan("right", 60)
    pans = _pans(fake)
    assert pans[0] == bytes([fp.PAN_DIR["right"], 60, 0, 0, 0, 0]), "the step is unchanged"
    assert pans[1][1] == 0, "followed by the stop"
    assert len(pans) == 2
    # Counted from the step, so at most the settle time.
    assert len(waited) == 1
    assert 0.0 <= waited[0] <= fb.PAN_STEP_SETTLE


def test_a_shorter_time_brings_the_stop_sooner(monkeypatch: pytest.MonkeyPatch) -> None:
    """#32: the stop follows at the time asked for. Reading the camera's
    reply is capped at it too, or a half-second wait would last a second."""
    fake, worker = _panner(monkeypatch, "FB0035")
    drained: list[float] = []
    waited: list[float] = []
    monkeypatch.setattr(fake, "drain", drained.append)
    monkeypatch.setattr(fb.time, "sleep", waited.append)
    worker.pan("left", 60, 0.5)
    assert [p[1] for p in _pans(fake)] == [60, 0], "the step, then the stop"
    # What is left of the half second once the step is sent.
    assert len(drained) == 1
    assert 0.0 <= drained[0] <= 0.5
    assert drained[0] == pytest.approx(0.5, abs=0.05)
    assert len(waited) == 1
    assert 0.0 <= waited[0] <= 0.5


def test_an_fb0030_is_stopped_even_if_the_wait_is_cut_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, worker = _panner(monkeypatch, "FB0030")

    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(fb.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        worker.pan("left", 60)
    assert _pans(fake)[-1][1] == 0, "the motor may have been left running"


def test_a_refused_fb0030_step_is_not_followed_by_a_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, worker = _panner(monkeypatch, "FB0030")
    fake.send_result = -20015
    with pytest.raises(fb.BridgeUnavailable):
        worker.pan("right", 60)
    assert len(_pans(fake)) == 1, "nothing moved, so nothing to stop"


def test_a_camera_nobody_has_measured_gets_the_stop_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop is the default, not a list of models: a model nobody has tried
    gets the behaviour that is safe whether it stops by itself or not (#32)."""
    fake, worker = _panner(monkeypatch, "FB0099")
    worker.pan("right", 60)
    pans = _pans(fake)
    assert pans == [
        bytes([fp.PAN_DIR["right"], 60, 0, 0, 0, 0]),
        bytes([fp.PAN_DIR["left"], 0, 0, 0, 0, 0]),
    ]


def test_refresh_normalises_state(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P(state={"camera_on": 1, "volume": 30})
    worker = _worker_with(monkeypatch, fake)
    state = worker.refresh()
    assert state["camera_on"] is True
    assert state["volume"] == 30
    assert worker.updated_at is not None


def test_apply_calm_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P(
        state={
            "schedule": {"enable": False, "enabledDay": [1], "schedule": [[0, 1]]},
            "auto_calm": {"enable": 0, "startAudio": 1, "treatToss": 1},
        }
    )
    worker = _worker_with(monkeypatch, fake)
    worker.apply({"calm_enabled": True})
    payloads = dict(fake.sends)
    assert fp.CMD3["SET_AUTO_CALM"] in payloads
    assert b'"enable": 1' in payloads[fp.CMD3["SET_AUTO_CALM"]]


def test_ensure_failure_becomes_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cloud/connect failure surfaces as BridgeUnavailable, not a raw exit."""

    async def boom(_device: Any) -> dict[str, Any]:
        raise SystemExit("login expired")

    monkeypatch.setattr(fp, "fetch_p2p_credentials", boom)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args)
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker.last_error == "login expired"


def test_a_refused_login_holds_off_instead_of_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A login only a person can fix stops the worker asking the cloud again.

    It used to escape as a raw exception: a server error with a traceback, no
    needs_login on the status, and a fresh login attempt on the next frame
    request, which is how a burst of refusals gets an account locked out.
    """

    async def boom(_device: Any) -> dict[str, Any]:
        raise fp.LoginRequired("the cloud refused the stored credentials")

    monkeypatch.setattr(fp, "fetch_p2p_credentials", boom)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args)
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker.needs_login is True

    # And the next caller is turned away without touching the cloud at all.
    async def never(_device: Any) -> dict[str, Any]:
        raise AssertionError("asked the cloud again while holding off")

    monkeypatch.setattr(fp, "fetch_p2p_credentials", never)
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()


def test_add_arguments_defaults() -> None:
    parser = argparse.ArgumentParser()
    fb.add_arguments(parser)
    ns = parser.parse_args([])
    assert ns.host == "0.0.0.0"
    assert ns.port == fb.DEFAULT_PORT
    assert ns.token is None


def test_connected_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeP2P()
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args)
    assert worker.connected is False
    worker._p2p = fake  # type: ignore[attr-defined]
    assert worker.connected is True
    worker.close()
    assert fake.closed is True
    assert worker.connected is False


# --- polling cadence ---------------------------------------------------------


def test_refresh_sweeps_once_then_polls_lightly(monkeypatch: pytest.MonkeyPatch) -> None:
    """The full 13-command sweep is rare; the frequent poll is one command."""
    fake = FakeP2P({"camera_on": True})
    worker = _worker_with(monkeypatch, fake)

    worker.refresh()
    assert fake.query_calls == 1, "first refresh reads everything"

    fake.sends.clear()
    worker.refresh()
    assert fake.query_calls == 1, "second refresh must not sweep again"
    assert _opcodes(fake) == [fp.CMD3["GET_CAMERA_ON"]]


def test_full_sweep_returns_when_due(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once the full interval passes, everything is re-read to catch app changes."""
    fake = FakeP2P({"camera_on": True})
    worker = _worker_with(monkeypatch, fake)
    worker.refresh()
    worker.last_full_refresh -= fb.FULL_REFRESH_INTERVAL + 1
    worker.refresh()
    assert fake.query_calls == 2


# --- video on the shared session ---------------------------------------------


def test_open_stream_starts_video_at_the_requested_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Video starts on the session already held, with no second connection.

    A stop goes first: after an unclean exit the camera is still serving the
    stream to a client that has gone, and a start on top of that returns no
    data at all.
    """
    monkeypatch.setattr(fb, "STREAM_RESTART_SETTLE", 0)
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.open_stream("720p")
    assert fake.sends == [
        (fp.IPCAM_STOP, struct.pack("<i", 0)),
        (fp.IPCAM_START, struct.pack("<i", fp.QUALITY_V3["720p"])),
    ]
    assert worker.streaming is True


def test_a_legacy_camera_gets_its_start_without_a_stop_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On an MC0010 the stop just before the start delayed the video by
    several seconds (#29), so a legacy camera is sent the start alone."""
    slept: list[float] = []
    monkeypatch.setattr(fb.time, "sleep", slept.append)
    fake = FakeP2P()
    fake.proto = "v2"
    worker = _worker_with(monkeypatch, fake)
    worker.open_stream("1080p")
    assert fake.sends == [(fp.IPCAM_START, struct.pack("<i", fp.QUALITY["1080p"]))]
    assert slept == [], "no settle is owed without a stop to settle after"
    assert worker.streaming is True


# Annex B frames, because the reader now opens a stream on the parameter set
# that tells a decoder the frame size. "abcd" was never valid H.264, so tests
# carrying it were quietly asserting that undecodable bytes reach the viewer.
# Both are four bytes, so the SDK-reply tuples below are unchanged.
SPS_FRAME = b"\x00\x00\x01\x67"  # NAL type 7: a sequence parameter set
P_FRAME = b"\x00\x00\x01\x41"  # NAL type 1: an ordinary following frame


def test_second_stream_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """One viewer at a time: the camera serves a single video channel."""
    worker = _worker_with(monkeypatch, FakeP2P())
    worker.open_stream("1080p")
    with pytest.raises(fb.StreamBusy):
        worker.open_stream("1080p")


def test_iter_frames_yields_then_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Frames come through, and an SDK error ends the stream quietly."""
    fake = FakeP2P()
    fake.frames = [SPS_FRAME, P_FRAME]
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == [SPS_FRAME, P_FRAME]


def test_close_stream_stops_video_but_keeps_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping video must not drop the session the controls are using."""
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    fake.sends.clear()
    worker.close_stream()
    assert fake.sends == [(fp.IPCAM_STOP, struct.pack("<i", 0))]
    assert worker.streaming is False
    assert fake.closed is False


def test_dropping_the_session_stops_the_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reconnect must not leave a reader on a channel that has gone away."""
    fake = FakeP2P()
    fake.frames = [b"a"] * 100
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    worker._drop()
    assert worker.streaming is False
    assert list(worker.iter_frames()) == []


def test_session_mode_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """The path is visible in status, so a relayed session can be spotted."""
    fake = FakeP2P()
    fake.mode = "relay"
    worker = _worker_with(monkeypatch, fake)
    assert worker.session_mode is None
    worker._p2p = fake
    assert worker.session_mode == "relay"


def test_reconnect_waits_for_the_reader_to_leave_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the channel while the reader is inside it would crash the SDK."""
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    worker._enter_reader()  # pretend a reader is mid-call

    monkeypatch.setattr(fb, "READER_EXIT_TIMEOUT", 0.1)
    worker._drop()
    # It gives up rather than hanging, but only after waiting.
    assert fake.closed is True

    # With no reader inside the SDK, the session closes without the wait.
    fake2 = FakeP2P()
    worker._p2p = fake2
    worker._leave_reader()
    worker._drop()
    assert fake2.closed is True


def test_apply_does_not_read_everything_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write updates the cache from what it wrote, not from a full sweep.

    The full sweep is one round trip per setting, which on a relayed session
    takes longer than Home Assistant waits for the write.
    """
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.state = {"volume": 10, "camera_on": False}
    state = worker.apply({"volume": 42})
    assert fake.query_calls == 0
    # The written value lands, and the rest of the cache is left alone.
    assert state == {"volume": 42, "camera_on": False}
    assert worker.updated_at > 0


def test_apply_drops_a_refused_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A setting the camera refuses is not reported as applied."""
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker.state = {"volume": 10, "night_mode": "off"}

    def send(opcode: int, payload: bytes = b"") -> int:
        fake.sends.append((opcode, payload))
        if opcode == fp.CMD3["SET_VOLUME"]:
            fake.state.setdefault("rejected", []).append({"opcode": opcode, "status": 5})
        return 0

    monkeypatch.setattr(fake, "send", send)
    state = worker.apply({"volume": 42, "night_mode": "on"})
    assert state == {"volume": 10, "night_mode": "on"}
    # The rejection is consumed, so it cannot leak into the next write.
    assert "rejected" not in fake.state


def test_apply_skips_settings_the_camera_cannot_take(monkeypatch: pytest.MonkeyPatch) -> None:
    """A V3-only setting sent to a V2 camera is not cached as applied."""
    fake = FakeP2P()
    fake.proto = "v2"
    worker = _worker_with(monkeypatch, fake)
    state = worker.apply({"auto_zoom": True, "volume": 20})
    assert state == {"volume": 20}


def test_apply_caches_the_json_toggles(monkeypatch: pytest.MonkeyPatch) -> None:
    """The schedule and calm toggles report back through the same path."""
    fake = FakeP2P(
        state={
            "schedule": {"enable": False, "enabledDay": [1], "schedule": [[0, 1]]},
            "auto_calm": {"enable": 0, "startAudio": 0, "treatToss": 0},
        }
    )
    worker = _worker_with(monkeypatch, fake)
    state = worker.apply({"schedule_enabled": True, "calm_enabled": True})
    assert state == {"schedule_enabled": True, "calm_enabled": True}


def test_apply_ignores_a_toggle_with_no_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no schedule config to amend, nothing is written and nothing cached."""
    fake = FakeP2P(state={"schedule": "not-a-config", "auto_calm": "not-a-config"})
    worker = _worker_with(monkeypatch, fake)
    assert worker.apply({"schedule_enabled": True}) == {}


# --- cloud login recovery ---------------------------------------------------


def _unavailable_worker(monkeypatch: pytest.MonkeyPatch, message: str) -> fb.P2PWorker:
    """A worker whose session cannot be built, for the given reason."""
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args)

    def boom(_device: Any) -> dict[str, Any]:
        raise SystemExit(message)

    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", boom)
    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    return worker


def test_login_failure_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused login is not retried on the poll interval."""
    worker = _unavailable_worker(monkeypatch, "Cloud rejected the token. Run: login")
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker.needs_login is True
    first_deadline = worker._login_retry_at
    assert first_deadline > 0

    # The next poll is refused locally: the cloud is not asked again.
    calls: list[int] = []
    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", lambda _d: calls.append(1) or {})
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert calls == []
    # And the wait doubles rather than staying put.
    assert worker._login_backoff > fb.LOGIN_BACKOFF_START


def test_other_failures_do_not_set_needs_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection problem is not a login problem, and keeps retrying."""
    worker = _unavailable_worker(monkeypatch, "IOTC_Connect_ByUIDEx failed: -13")
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker.needs_login is False
    assert worker._login_retry_at == 0.0


def test_reader_gives_up_when_no_first_frame_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A camera that accepts the start command and sends nothing is a failure.

    Spinning on 'no data' holds the single stream slot, so every retry gets a
    busy response and it reads as a hang rather than a refusal.
    """
    monkeypatch.setattr(fb, "FIRST_FRAME_TIMEOUT", 0.05)
    fake = FakeP2P()
    # Always "no data": the camera never sends a frame.
    monkeypatch.setattr(fake, "recv_frame", lambda _buf, _info: (fb.fp.AV_ER_DATA_NOREADY, 0, 0))
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == []
    # The slot is released, so the next viewer is not turned away.
    worker.close_stream()
    assert worker.streaming is False


def test_reader_keeps_waiting_once_frames_are_flowing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The give-up only applies before the first frame, not to a gap after it."""
    monkeypatch.setattr(fb, "FIRST_FRAME_TIMEOUT", 0.05)
    fake = FakeP2P()
    replies = [(4, 4, 0), (fb.fp.AV_ER_DATA_NOREADY, 0, 0), (4, 4, 0), (-20015, 0, 0)]

    def recv(buf: Any, _info: Any) -> tuple[int, int, int]:
        ret = replies.pop(0)
        if ret[0] > 0:
            buf[0:4] = SPS_FRAME
        return ret

    monkeypatch.setattr(fake, "recv_frame", recv)
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    # Both frames arrive; the pause in the middle does not end the stream.
    assert list(worker.iter_frames()) == [SPS_FRAME, SPS_FRAME]


def test_reader_gives_up_on_frames_that_never_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frames that all arrive lost or incomplete are a failure too.

    beta.8 only gave up on 'no data', so a camera sending nothing but
    incomplete frames spun in that branch forever, silently.
    """
    monkeypatch.setattr(fb, "FIRST_FRAME_TIMEOUT", 0.05)
    fake = FakeP2P()
    monkeypatch.setattr(
        fake, "recv_frame", lambda _buf, _info: (fb.fp.AV_ER_INCOMPLETE_FRAME, 0, 4_000_000)
    )
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == []


def test_reader_reports_a_lost_frame_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream of lost frames ends rather than running until the viewer leaves."""
    monkeypatch.setattr(fb, "FIRST_FRAME_TIMEOUT", 0.05)
    fake = FakeP2P()
    monkeypatch.setattr(
        fake, "recv_frame", lambda _buf, _info: (fb.fp.AV_ER_LOSED_THIS_FRAME, 0, 0)
    )
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == []


def test_frame_size_comes_from_the_sdk_not_the_return_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that returns 0 on success still yields the whole frame.

    Slicing by the return value gave empty frames: the reader counted them as
    real, so the give-up never fired and the viewer got a stream carrying no
    bytes with nothing logged.
    """
    fake = FakeP2P()
    replies = [(0, 4, 0), (-20015, 0, 0)]

    def recv(buf: Any, _info: Any) -> tuple[int, int, int]:
        entry = replies.pop(0)
        if entry[1]:
            buf[0:4] = SPS_FRAME
        return entry

    monkeypatch.setattr(fake, "recv_frame", recv)
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == [SPS_FRAME]


def test_a_successful_read_of_nothing_is_not_a_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-length reads must not suppress the give-up."""
    monkeypatch.setattr(fb, "FIRST_FRAME_TIMEOUT", 0.05)
    fake = FakeP2P()
    monkeypatch.setattr(fake, "recv_frame", lambda _buf, _info: (0, 0, 0))
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    assert list(worker.iter_frames()) == []


def test_dropping_a_streaming_session_tells_the_camera_to_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutting down mid-stream must not leave the camera serving a ghost.

    _drop closes the session without going through close_stream, so without
    this the camera holds the video for a client that has gone and refuses the
    next one until its own timeout expires.
    """
    monkeypatch.setattr(fb, "STREAM_RESTART_SETTLE", 0)
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")
    fake.sends.clear()
    worker.close()
    assert fake.sends == [(fp.IPCAM_STOP, struct.pack("<i", 0))]
    assert fake.closed is True


def test_dropping_an_idle_session_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No stream, no stop: a session that was not streaming is just closed."""
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.close()
    assert fake.sends == []
    assert fake.closed is True


# --- choosing which cameras to serve -----------------------------------------


def _args() -> argparse.Namespace:
    return argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )


def test_every_camera_is_served_when_none_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unconfigured bridge serves the whole account.

    It used to refuse to guess between them, which left a two-camera account
    with nothing at all.
    """
    monkeypatch.setattr(
        fb.fp,
        "session_devices",
        lambda: [{"device_id": "1", "name": "Hallway"}, {"device_id": "2", "name": "Kitchen"}],
    )
    workers = fb.build_workers(_args())
    assert [w.device_id for w in workers] == ["1", "2"]


def test_a_named_subset_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    """device_id still pins the bridge, and takes a list."""
    monkeypatch.setattr(
        fb.fp,
        "session_devices",
        lambda: [{"device_id": "1"}, {"device_id": "2"}, {"device_id": "3"}],
    )
    args = _args()
    args.device = "3, 1"
    assert [w.device_id for w in fb.build_workers(args)] == ["3", "1"]


def test_an_unknown_device_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo names the cameras that do exist rather than serving the wrong one."""
    monkeypatch.setattr(fb.fp, "session_devices", lambda: [{"device_id": "1"}])
    args = _args()
    args.device = "9"
    with pytest.raises(SystemExit) as err:
        fb.build_workers(args)
    assert "9" in str(err.value)
    assert "available: 1" in str(err.value)


def test_the_registry_routes_by_device_id() -> None:
    """The primary answers for no name; a stranger is an UnknownCamera."""
    args = _args()
    first, second = fb.P2PWorker(args, "1"), fb.P2PWorker(args, "2")
    registry = fb.CameraRegistry([first, second])
    assert registry.get(None) is first
    assert registry.get("2") is second
    assert len(registry) == 2
    with pytest.raises(fb.UnknownCamera):
        registry.get("3")


def test_a_stream_that_goes_quiet_gives_the_slot_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Video that stops after running ends, instead of waiting for ever.

    Only the first frame was ever on a timer. A camera switched off mid-stream
    keeps its session up and the SDK simply reports no data, so the reader span
    on indefinitely, the video slot was never released, and every later request
    was refused as busy until the add-on restarted.
    """
    monkeypatch.setattr(fb, "IDLE_FRAME_TIMEOUT", 0.05)

    class _GoesQuiet(FakeP2P):
        def recv_frame(self, buf: Any, _info: Any) -> tuple[int, int, int]:
            if self.frames:
                data = self.frames.pop(0)
                buf[0 : len(data)] = data
                return len(data), len(data), 0
            # The session is alive and has nothing to say, for ever.
            return fp.AV_ER_DATA_NOREADY, 0, 0

    fake = _GoesQuiet()
    fake.frames = [SPS_FRAME, P_FRAME]
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")

    assert list(worker.iter_frames()) == [SPS_FRAME, P_FRAME]
    # And the slot is free: the next viewer is served rather than refused.
    worker.close_stream()
    worker.open_stream("1080p")


def test_switching_the_camera_off_ends_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No video comes from a camera that is off, so do not wait it out."""

    class _Endless(FakeP2P):
        def recv_frame(self, buf: Any, _info: Any) -> tuple[int, int, int]:
            buf[0:3] = b"aaa"
            return 3, 3, 0

    fake = _Endless()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")

    frames = worker.iter_frames()
    assert next(frames) == b"aaa"
    worker.apply({"camera_on": False})
    # The reader stops on its next pass rather than streaming a dark camera.
    assert list(frames) == []


def test_the_stream_opens_on_a_parameter_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Frames before the first parameter set are not sent.

    A decoder cannot use them: without the SPS it does not know the frame size.
    ffmpeg's answer is to read up to five seconds of video hunting for one,
    which over a live feed is five seconds before anything reaches the viewer.
    Home Assistant's card waits that out; HomeKit gives up and reconnects,
    which is one frame every ten seconds rather than a stream. Refs #7.
    """
    fake = FakeP2P()
    fake.frames = [P_FRAME, P_FRAME, SPS_FRAME, P_FRAME]
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")

    assert list(worker.iter_frames()) == [SPS_FRAME, P_FRAME]


def test_a_stream_with_no_parameter_set_is_still_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Waiting for a parameter set must not become a way to serve nothing.

    A camera that never sends one would otherwise stream for ever into a
    reader that drops every frame. After the wait, whatever arrives is sent,
    which is exactly what happened before this gate existed.
    """
    # Both bounds, because either alone leaves a hole: the stream below ends
    # in milliseconds, far inside any sane wait.
    monkeypatch.setattr(fb, "PARAMETER_SET_WAIT", 30.0)
    monkeypatch.setattr(fb, "PARAMETER_SET_MAX_SKIP", 10)

    class _NeverSendsOne(FakeP2P):
        def recv_frame(self, buf: Any, _info: Any) -> tuple[int, int, int]:
            if self.frames:
                data = self.frames.pop(0)
                buf[0 : len(data)] = data
                return len(data), len(data), 0
            return -20015, 0, 0

    fake = _NeverSendsOne()
    fake.frames = [P_FRAME] * 40
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p")

    served = list(worker.iter_frames())
    assert served, "a camera that sends no parameter set must still stream"
    assert set(served) == {P_FRAME}
    # Ten dropped while waiting, the other thirty served.
    assert len(served) == 30


def test_a_parameter_set_is_found_anywhere_in_the_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SPS is not always the first NAL in the frame.

    Cameras commonly send SPS, PPS and the picture itself as one access unit,
    and some put a delimiter or SEI in front, so matching only on the opening
    bytes would miss the very frame the decoder is waiting for.
    """
    # Access unit delimiter, then the parameter set, then the picture.
    access_unit = b"\x00\x00\x01\x09\x10" + SPS_FRAME + b"\x00\x00\x01\x65\xff"
    assert fb.carries_parameter_sets(access_unit)
    assert not fb.carries_parameter_sets(b"\x00\x00\x01\x09\x10" + P_FRAME)
    # Three-byte and four-byte start codes are both legal.
    assert fb.carries_parameter_sets(b"\x00\x00\x00\x01\x67\x42")
    # Nothing that merely contains the byte 0x67 counts.
    assert not fb.carries_parameter_sets(b"\x67\x67\x67\x67")


def test_a_full_queue_still_delivers_a_tagged_end_marker() -> None:
    """The marker must survive a full queue whatever shape it is.

    The muxed stream tags each item with its track, so its end markers are
    tuples rather than a bare None. A queue that recognised only None dropped
    them exactly when the viewer was too slow, which is the moment the reader
    gives up, leaving the response waiting for a track that had already
    finished and holding the camera's single stream slot.
    """
    queue = fb.FrameQueue(maxsize=2)
    for _ in range(5):
        queue.offer(b"frame")
    assert queue.dropped, "the queue should be full by now"

    marker = ("video", object(), 0)
    queue.offer(marker, True)
    assert marker in _drain(queue), "a full queue swallowed the end marker"


def _drain(queue: fb.FrameQueue) -> list:
    """Everything currently queued, markers unwrapped as get() would."""
    out = []
    while True:
        try:
            _marker, value = queue._queue.get_nowait()
        except Exception:
            return out
        out.append(value)


@pytest.mark.parametrize("maxsize", [2, fb.STREAM_QUEUE_MAX])
def test_one_track_ending_does_not_evict_the_other_track_s_marker(maxsize: int) -> None:
    """Two tracks means two markers, and neither may displace the other.

    Bounding the queue itself meant making room for a marker by evicting the
    oldest item, which is sometimes the marker the other track already left.
    The response then waits for a track that finished long ago. Checked at the
    size the add-on actually runs as well as a small one, because the bug
    survives either.
    """
    queue = fb.FrameQueue(maxsize=maxsize)
    video_done = ("video", object(), 0)
    audio_done = ("audio", object(), 0)

    queue.offer(video_done, True)
    for _ in range(maxsize + 10):
        queue.offer(("audio", b"frame", 0))
    queue.offer(audio_done, True)

    queued = _drain(queue)
    assert video_done in queued, "the audio track's end evicted the video track's"
    assert audio_done in queued


def test_the_frame_limit_still_holds_with_markers_queued() -> None:
    """Markers must not become a way round the bound they are exempt from."""
    queue = fb.FrameQueue(maxsize=4)
    queue.offer(("video", object(), 0), True)
    for _ in range(50):
        queue.offer(("video", b"frame", 0))

    queued = _drain(queue)
    frames = [item for item in queued if item[1] == b"frame"]
    assert len(frames) == 4, "the frame bound stopped being enforced"
    assert queue.dropped == 46


def test_both_readers_are_waited_for_before_the_channel_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the channel under a reader is a native crash, not an exception.

    Audio is read on its own thread, so waiting only for the video reader left
    the other one inside the SDK while the session was torn down. A flag could
    not express this: whichever reader finished first cleared it.
    """
    worker = _worker_with(monkeypatch, FakeP2P())

    worker._enter_reader()  # stands in for the video reader
    worker._enter_reader()  # and the audio reader
    assert worker._reader_busy

    worker._leave_reader()
    assert worker._reader_busy, "one reader left, so the channel is still in use"

    worker._leave_reader()
    assert not worker._reader_busy


def test_the_audio_reader_counts_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count is only worth having if the audio path actually joins it."""
    fake = FakeP2P()
    worker = _worker_with(monkeypatch, fake)
    worker._p2p = fake
    worker.open_stream("1080p", audio=True)

    busy_during_read = []

    def recv_audio(_buf: Any, header: Any) -> tuple[int, int, bytes]:
        busy_during_read.append(worker._reader_busy)
        return -20015, 0, bytes(fp.AUDIO_HEADER_BYTES)

    monkeypatch.setattr(fake, "recv_audio", recv_audio, raising=False)
    list(worker.iter_audio())

    assert busy_during_read == [True], "the audio reader did not count itself"
    assert not worker._reader_busy, "and it must let go when it finishes"


# --- connect backoff and the TUTK watchdog (#13) ------------------------------


@pytest.fixture(autouse=True)
def _no_stuck_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test inherits a stuck hold from the environment, or leaves one."""
    monkeypatch.delenv(fb.STUCK_HOLD_ENV, raising=False)


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_refused_connect_is_not_retried_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A camera that refuses the session is tried again later, not per request."""
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    worker = _unavailable_worker(
        monkeypatch, "IOTC_Connect_ByUIDEx failed: -90 IOTC_ER_DEVICE_REJECT_BY_WRONG_AUTH_KEY"
    )
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()

    calls: list[int] = []

    def counted(_device: Any) -> dict[str, Any]:
        calls.append(1)
        raise SystemExit("IOTC_Connect_ByUIDEx failed: -90")

    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", counted)
    with pytest.raises(fb.BridgeUnavailable, match="next attempt in 5s"):
        worker.open_stream("1080p")
    assert calls == []

    # Once the wait is over it tries again, and waits twice as long after.
    clock.now += fb.CONNECT_BACKOFF_START
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert calls == [1]
    assert worker._connect_retry_at == clock.now + 2 * fb.CONNECT_BACKOFF_START


def test_the_connect_backoff_stops_growing(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    worker = _unavailable_worker(monkeypatch, "IOTC_Connect_ByUIDEx failed: -90")
    for _ in range(12):
        clock.now = max(clock.now, worker._connect_retry_at)
        with pytest.raises(fb.BridgeUnavailable):
            worker.refresh()
    assert worker._connect_retry_at - clock.now == fb.CONNECT_BACKOFF_MAX


def test_a_refused_login_does_not_also_start_the_connect_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _unavailable_worker(monkeypatch, "Cloud rejected the token. Run: login")
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker.needs_login is True
    assert worker._connect_retry_at == 0.0


class _ConnectingP2P(FakeP2P):
    """Stands in for FurboP2P through the connect sequence."""

    seen: ClassVar[list[tuple[str, Any]]] = []

    def __init__(self, *_args: Any) -> None:
        super().__init__()
        self.mode = "LAN"

    def initialize(self) -> None:
        pass

    def connect(self, _creds: dict[str, Any], timeout: int) -> None:
        self.seen.append(("connect", timeout))

    def start_av(self, _creds: dict[str, Any], timeout: int) -> None:
        self.seen.append(("start_av", timeout))

    def register(self, _creds: dict[str, Any]) -> None:
        pass


_CREDS = {"uid": "UID", "device_id": "DEV", "name": "Kitchen", "product": "FB0030"}


def test_a_connect_that_works_resets_the_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    worker = _unavailable_worker(monkeypatch, "IOTC_Connect_ByUIDEx failed: -90")
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    clock.now = worker._connect_retry_at
    with pytest.raises(fb.BridgeUnavailable):
        worker.refresh()
    assert worker._connect_backoff > fb.CONNECT_BACKOFF_START

    clock.now = worker._connect_retry_at
    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", lambda _d: dict(_CREDS))
    monkeypatch.setattr(fb.fp, "FurboP2P", _ConnectingP2P)
    assert isinstance(worker._ensure(), _ConnectingP2P)
    assert worker._connect_retry_at == 0.0
    assert worker._connect_backoff == fb.CONNECT_BACKOFF_START


def test_the_watchdog_covers_connect_and_video_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both blocking TUTK calls in a connect are watched, with room past their timeout."""
    watched: list[tuple[str, float]] = []

    class Recorder:
        @contextlib.contextmanager
        def watch(self, what: str, limit: float, camera: str | None = None) -> Iterator[None]:
            watched.append((what, limit, camera))
            yield

    monkeypatch.setattr(fb, "SDK_WATCHDOG", Recorder())
    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", lambda _d: dict(_CREDS))
    monkeypatch.setattr(fb.fp, "FurboP2P", _ConnectingP2P)
    _ConnectingP2P.seen = []
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    fb.P2PWorker(args, "DEV")._ensure()
    assert _ConnectingP2P.seen == [("connect", 10), ("start_av", fb.AV_START_TIMEOUT)]
    assert watched == [
        ("connecting to Kitchen", 10 + fb.SDK_STUCK_GRACE, "DEV"),
        ("opening video on Kitchen", fb.AV_START_TIMEOUT + fb.SDK_STUCK_GRACE, "DEV"),
    ]


def test_the_watchdog_acts_on_a_call_that_overruns(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    stuck: list[tuple[str, float, str | None]] = []
    dog = fb.SdkWatchdog(lambda *call: stuck.append(call), poll=3600)
    with (
        dog.watch("connecting to Living Room", 40, "LIVING"),
        dog.watch("opening video on Kitchen", 45, "KITCHEN"),
    ):
        clock.now += 39
        assert dog.check() is False
        clock.now += 1
        assert dog.check() is True
        # Only once: a restart is on its way.
        clock.now += 60
        assert dog.check() is False
    assert stuck == [("connecting to Living Room", 40.0, "LIVING")]


def test_the_watchdog_ignores_calls_that_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    stuck: list[str] = []
    dog = fb.SdkWatchdog(lambda what, *_: stuck.append(what), poll=3600)
    with dog.watch("connecting to Kitchen", 40):
        clock.now += 5
    clock.now += 600
    assert dog.check() is False
    assert stuck == []


def test_the_watchdog_thread_fires_on_its_own() -> None:
    fired = threading.Event()
    dog = fb.SdkWatchdog(lambda *_: fired.set(), poll=0.01)
    with dog.watch("connecting to Kitchen", 0.0):
        assert fired.wait(2)


def test_a_restart_runs_the_same_command_in_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(fb.os, "closerange", lambda lo, hi: calls.append(("closerange", lo)))
    monkeypatch.setattr(fb.os, "execv", lambda path, argv: calls.append(("execv", (path, argv))))
    monkeypatch.setattr(fb.sys, "orig_argv", ["python3", "/app/furbo_p2p.py", "serve"])
    fb.restart_bridge("connecting to Living Room", 40.0)
    assert calls == [
        ("closerange", 3),
        ("execv", (fb.sys.executable, ["python3", "/app/furbo_p2p.py", "serve"])),
    ]


def _no_exec(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Let restart_bridge run without replacing the test process."""
    execs: list[str] = []
    monkeypatch.setattr(fb.os, "closerange", lambda *_: None)
    monkeypatch.setattr(fb.os, "execv", lambda path, _argv: execs.append(path))
    return execs


def test_a_restart_leaves_the_stuck_camera_alone_longer_each_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    _no_exec(monkeypatch)
    fb.restart_bridge("connecting to Living Room", 40.0, "LIVING")
    start = fb.STUCK_HOLD_START
    assert fb.stuck_holds() == {"LIVING": {"hold": start, "until": clock.now + start}}
    fb.restart_bridge("connecting to Living Room", 40.0, "LIVING")
    assert fb.stuck_holds()["LIVING"]["hold"] == 2 * start
    for _ in range(10):
        fb.restart_bridge("connecting to Living Room", 40.0, "LIVING")
    assert fb.stuck_holds()["LIVING"]["hold"] == fb.STUCK_HOLD_MAX


def test_a_stuck_camera_waits_while_the_others_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review's case: one camera that wedges the library, one that is fine.

    After the restart the healthy camera connects straight away and the stuck
    one is not tried, so the next restart cannot come from it right away.
    """
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    execs = _no_exec(monkeypatch)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    fb.restart_bridge("connecting to Living Room", 40.0, "LIVING")
    assert execs == [fb.sys.executable]

    # What the new process does: build its workers and connect them.
    asked: list[str | None] = []

    def creds_for(device: str | None) -> dict[str, Any]:
        asked.append(device)
        return dict(_CREDS, device_id=device or "DEV")

    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", creds_for)
    monkeypatch.setattr(fb.fp, "FurboP2P", _ConnectingP2P)
    living, kitchen = fb.P2PWorker(args, "LIVING"), fb.P2PWorker(args, "KITCHEN")
    with pytest.raises(fb.BridgeUnavailable, match="got the P2P library stuck"):
        living.open_stream("1080p")
    kitchen.open_stream("1080p")
    assert asked == ["KITCHEN"]

    # Once the hold is over the stuck camera is tried again, and a connect
    # that works means its next wedge starts from the shortest hold.
    clock.now += fb.STUCK_HOLD_START
    living.open_stream("1080p")
    assert asked == ["KITCHEN", "LIVING"]
    assert fb.stuck_holds() == {}


def test_a_garbled_hold_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw in ("not json", "[1, 2]", '{"LIVING": "soon"}', '{"LIVING": {"hold": 120}}'):
        monkeypatch.setenv(fb.STUCK_HOLD_ENV, raw)
        assert fb.stuck_holds() == {}


def test_another_camera_s_restart_keeps_the_time_already_waited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Camera A is 90 s into a 120 s hold when camera B wedges the library.

    The restart B causes must leave A with the 30 s it has left, not a new
    120 s: the review found the wait starting over on every unrelated restart.
    """
    clock = _Clock()
    monkeypatch.setattr(fb.time, "monotonic", clock)
    _no_exec(monkeypatch)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    fb.restart_bridge("connecting to A", 40.0, "A")
    clock.now += 90
    fb.restart_bridge("connecting to B", 40.0, "B")

    a, b = fb.P2PWorker(args, "A"), fb.P2PWorker(args, "B")
    assert a._connect_retry_at - clock.now == fb.STUCK_HOLD_START - 90
    assert b._connect_retry_at - clock.now == fb.STUCK_HOLD_START
    # And a hold that has already run out holds nothing.
    clock.now += fb.STUCK_HOLD_START
    assert fb.P2PWorker(args, "A")._connect_retry_at == 0.0


@pytest.mark.parametrize(
    ("product", "proto", "stopped"),
    [
        ("MC0030", "v3", True),
        ("FB0030", "v3", True),
        ("FB0035", "v3", True),
        ("FB0099", "v3", True),
        ("FB002", "v2", False),
    ],
)
def test_a_new_session_stops_a_camera_that_may_still_be_turning(
    monkeypatch: pytest.MonkeyPatch, product: str, proto: str, stopped: bool
) -> None:
    """A run that died between a pan and its stop leaves the motor going.

    So the first thing a new session sends a V3 camera is the stop. A legacy
    camera has no V3 pan to stop and is sent nothing.
    """
    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    monkeypatch.setattr(
        fb.fp, "fetch_p2p_credentials", lambda _d: dict(_CREDS, product=product, proto=proto)
    )
    monkeypatch.setattr(fb.fp, "FurboP2P", _ConnectingP2P)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    p2p = fb.P2PWorker(args, "DEV")._ensure()
    stops = [p for op, p in p2p.sends if op == fp.CMD3["PAN"] and p[1] == 0]
    assert bool(stops) is stopped


# --- review of 1.3.17: the stop is owed once a move is accepted ---------------


def test_an_fb0030_is_stopped_even_if_reading_the_reply_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reply used to be read before the wait that owes the stop, so a
    failure reading it left the camera turning."""
    fake, worker = _panner(monkeypatch, "FB0030")

    def broken(_timeout: float) -> None:
        raise RuntimeError("the reply could not be read")

    monkeypatch.setattr(fake, "drain", broken)
    with pytest.raises(RuntimeError, match="could not be read"):
        worker.pan("left", 60)
    pans = _pans(fake)
    assert len(pans) == 2
    assert pans[-1][1] == 0, "the motor was left running"


@pytest.mark.parametrize("product", ["FB0030", "MC0030"])
def test_a_refused_stop_is_not_reported_as_success(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    """A camera that refused the stop may still be turning; saying the pan
    worked would hide that."""
    fake, worker = _panner(monkeypatch, product)
    fake.send_script = [0, -20015]  # the move is accepted, the stop refused
    with pytest.raises(fb.BridgeUnavailable, match="may still be turning"):
        worker.pan("right", 60)


@pytest.mark.parametrize("product", ["FB0030", "MC0030"])
def test_the_first_error_wins_when_the_stop_is_refused_too(
    monkeypatch: pytest.MonkeyPatch, product: str, caplog: pytest.LogCaptureFixture
) -> None:
    """When the wait fails and the stop is refused as well, the caller sees
    what cut the wait short, and the refused stop is logged."""
    fake, worker = _panner(monkeypatch, product)
    fake.send_script = [0, -20015]

    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(fb.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        worker.pan("left", 60)
    assert "could not stop the camera after a failed pan" in caplog.text


def test_a_refused_stop_at_the_start_of_a_session_is_logged_not_fatal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Refusing(_ConnectingP2P):
        def send(self, opcode: int, payload: bytes = b"") -> int:
            super().send(opcode, payload)
            return -20015

    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", lambda _d: dict(_CREDS, proto="v3"))
    monkeypatch.setattr(fb.fp, "FurboP2P", Refusing)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    assert isinstance(fb.P2PWorker(args, "DEV")._ensure(), Refusing)
    assert "could not stop Kitchen at the start of a session" in caplog.text


# --- review of 1.3.24: the pan position belongs to its session ---------------


def test_a_reconnect_for_video_forgets_the_old_pan_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening video on a dead session reconnects. The new session has not
    reported a position, so the old one must not be served as current; the
    camera's settings are kept."""
    monkeypatch.setattr(fb.asyncio, "run", lambda coro: coro)
    monkeypatch.setattr(fb.fp, "fetch_p2p_credentials", lambda _d: dict(_CREDS, proto="v3"))
    monkeypatch.setattr(fb.fp, "FurboP2P", _ConnectingP2P)
    monkeypatch.setattr(fb.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fb, "STREAM_RESTART_SETTLE", 0)
    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args, "DEV")
    old = FakeP2P()
    old.alive = lambda: False  # type: ignore[method-assign]
    worker._p2p = old
    worker.state = {"camera_on": True, "pan_position": 1060}
    worker.last_full_refresh = fb.time.monotonic()

    worker.open_stream("720p")
    assert worker._p2p is not old
    assert worker.state == {"camera_on": True}

    # A reconnect makes the next poll a full sweep, which replaces the cache.
    # A light poll merges over it instead, so check that path too: it is the
    # one that would bring an old position back.
    new = worker._p2p
    worker.last_full_refresh = fb.time.monotonic()
    worker.refresh()
    assert new.query_calls == 0, "this must be the light poll"
    assert "pan_position" not in worker.state
