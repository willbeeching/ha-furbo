"""Tests for the Furbo Bridge HTTP API.

The focus is the security boundary: without a valid bearer token, no status,
control, or settings request may reach the camera. These run the real aiohttp
app against a fake P2P worker, so no TUTK library or network is needed.

The tests drive aiohttp with ``asyncio.run`` directly rather than a pytest
plugin, so the suite needs only pytest + aiohttp.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import time
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

import furbo_bridge as fb
import furbo_ts as ts

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# Stand-ins for what furbo_audio.identify returns once a decoder has agreed:
# audio that carries its own header, and audio that needs one built for it.
FRAMED_AAC = fb.fa.Format("AAC in ADTS framing", ts.STREAM_TYPE_AAC_ADTS, 0, 0, True)
RAW_AAC = fb.fa.Format("raw AAC", ts.STREAM_TYPE_AAC_ADTS, 16000, 1, False)


class FakeWorker:
    """A stand-in P2P worker that records control calls instead of acting."""

    def __init__(self, device_id: str = "12345") -> None:
        self.key = device_id
        self.connected = True
        self.updated_at = 123.0
        self.last_error: str | None = None
        self.device = {
            "id": "UID",
            "device_id": device_id,
            "name": "Furbo",
            "product": "FB0030",
        }
        self.state: dict[str, Any] = {"camera_on": True, "volume": 50}
        self.session_mode: str | None = "LAN"
        self.streaming = False
        self.needs_login = False
        self.frames: list[bytes] = []
        self.busy = False
        self.audio = False
        self.audio_shape: dict[str, Any] = {"codec_id": 135, "sample_rate": 16000, "channels": 1}
        self.audio_format: Any = None
        self.audio_retry_at = 0.0
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    # -- video ---------------------------------------------------------------

    def open_stream(self, quality: str, audio: bool = False) -> None:
        if self.busy:
            raise fb.StreamBusy("a viewer is already streaming")
        self.calls.append(("open_stream", (quality,)))
        self.streaming = True
        self.audio = audio

    def iter_frames(self, timed: bool = False):
        for index, frame in enumerate(self.frames):
            yield (frame, index * 100) if timed else frame
        self.streaming = False

    def iter_audio(self, timed: bool = False):
        for index, frame in enumerate(getattr(self, "audio_frames", ())):
            yield (frame, index * 20) if timed else frame

    def close_stream(self) -> None:
        self.calls.append(("close_stream", ()))
        self.streaming = False

    def apply(self, settings: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("apply", (settings,)))
        return self.state

    def pan(self, direction: str, degrees: int, seconds: float | None = None) -> None:
        self.calls.append(("pan", (direction, degrees, seconds)))

    def toss(self) -> None:
        self.calls.append(("toss", ()))

    def treat_sound(self) -> None:
        self.calls.append(("treat_sound", ()))


@asynccontextmanager
async def _client(token: str | None = TOKEN, extra: list[str] | None = None):
    """Yield a TestClient wrapping the real app around FakeWorkers.

    The first worker is the primary, which answers the unscoped paths.
    """
    workers = [FakeWorker()] + [FakeWorker(device_id) for device_id in extra or []]
    executors = {w.key: ThreadPoolExecutor(max_workers=1) for w in workers}
    app = fb.create_app(fb.CameraRegistry(workers), token, executors)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client, workers[0] if not extra else workers
    finally:
        await client.close()
        for executor in executors.values():
            executor.shutdown(wait=False)


def _run(
    coro_fn: Callable[[Any, Any], Awaitable[None]],
    token: str | None = TOKEN,
    extra: list[str] | None = None,
) -> None:
    async def inner() -> None:
        async with _client(token, extra) as (client, worker):
            await coro_fn(client, worker)

    asyncio.run(inner())


# --- authentication: the security boundary ---------------------------------

ENDPOINTS = [
    ("get", "/api/status"),
    ("post", "/api/settings"),
    ("post", "/api/pan"),
    ("post", "/api/toss"),
    ("post", "/api/treat-sound"),
]


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_no_token_is_rejected(method: str, path: str) -> None:
    """Every endpoint returns 401 with no Authorization header."""

    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.request(method.upper(), path)
        assert resp.status == 401
        assert (await resp.json())["error"] == "unauthorized"
        # Nothing reached the camera.
        assert worker.calls == []

    _run(check)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_wrong_token_is_rejected(method: str, path: str) -> None:
    """A wrong bearer token returns 401 and never reaches the worker."""

    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.request(method.upper(), path, headers={"Authorization": "Bearer nope"})
        assert resp.status == 401
        assert worker.calls == []

    _run(check)


def test_malformed_auth_header_is_rejected() -> None:
    """A non-bearer Authorization value is rejected like a missing one."""

    async def check(client: TestClient, worker: FakeWorker) -> None:
        for value in ("", "Basic abc", TOKEN, f"bearer {TOKEN}"):
            resp = await client.get("/api/status", headers={"Authorization": value})
            assert resp.status == 401
        assert worker.calls == []

    _run(check)


# --- authorized happy paths -------------------------------------------------


def test_status_with_token() -> None:
    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.get("/api/status", headers=AUTH)
        assert resp.status == 200
        body = await resp.json()
        assert body["connected"] is True
        assert body["device"]["product"] == "FB0030"
        assert body["device"]["device_id"] == "12345"
        assert body["state"]["camera_on"] is True
        assert "quality" in body["state"]

    _run(check)


def test_toss_with_token_reaches_worker() -> None:
    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.post("/api/toss", headers=AUTH)
        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        assert ("toss", ()) in worker.calls

    _run(check)


def test_settings_with_token_validates_and_applies() -> None:
    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.post(
            "/api/settings", headers=AUTH, json={"volume": 30, "night_mode": "on"}
        )
        assert resp.status == 200
        assert worker.calls == [("apply", ({"volume": 30, "night_mode": "on"},))]

    _run(check)


def test_settings_bad_body_is_400() -> None:
    async def check(client: TestClient, worker: FakeWorker) -> None:
        resp = await client.post("/api/settings", headers=AUTH, json={"volume": 999})
        assert resp.status == 400
        assert (await resp.json())["error"] == "bad_request"
        assert worker.calls == []

    _run(check)


def test_pan_validates_direction() -> None:
    async def check(client: TestClient, worker: FakeWorker) -> None:
        bad = await client.post("/api/pan", headers=AUTH, json={"direction": "up"})
        assert bad.status == 400
        ok = await client.post("/api/pan", headers=AUTH, json={"direction": "left", "degrees": 45})
        assert ok.status == 200
        assert ("pan", ("left", 45, None)) in worker.calls

    _run(check)


def test_pan_takes_a_time_before_the_stop() -> None:
    """#32: a shorter wait gives a finer step on a camera that keeps turning."""

    async def check(client: TestClient, worker: FakeWorker) -> None:
        body = {"direction": "right", "degrees": 60, "seconds": 0.5}
        assert (await client.post("/api/pan", headers=AUTH, json=body)).status == 200
        assert ("pan", ("right", 60, 0.5)) in worker.calls
        for bad in (0.1, 2.5, "0.5", True):
            body = {"direction": "right", "seconds": bad}
            resp = await client.post("/api/pan", headers=AUTH, json=body)
            assert resp.status == 400, bad
        assert len([c for c in worker.calls if c[0] == "pan"]) == 1

    _run(check)


def test_unavailable_worker_is_503() -> None:
    """A worker that cannot reach the camera surfaces as 503, not 500."""

    async def check(client: TestClient, worker: FakeWorker) -> None:
        def boom() -> None:
            raise fb.BridgeUnavailable("camera offline")

        worker.toss = boom  # type: ignore[method-assign]
        resp = await client.post("/api/toss", headers=AUTH)
        assert resp.status == 503
        assert (await resp.json())["error"] == "p2p_unavailable"

    _run(check)


# --- serve() refuses to run without a token --------------------------------


def test_serve_refuses_without_token() -> None:
    """serve() exits rather than exposing an unauthenticated API."""
    args = argparse.Namespace(token=None, host="0.0.0.0", port=8791, interval=30.0)
    with pytest.raises(SystemExit):
        asyncio.run(fb.serve(args))


def test_serve_refuses_empty_token() -> None:
    args = argparse.Namespace(token="", host="0.0.0.0", port=8791, interval=30.0)
    with pytest.raises(SystemExit):
        asyncio.run(fb.serve(args))


# --- video ------------------------------------------------------------------


def test_stream_serves_frames_from_the_single_session() -> None:
    """The endpoint starts video on the live session and streams the frames."""
    frames = [b"\x00\x00\x00\x01frame-one", b"\x00\x00\x00\x01frame-two"]
    seen: dict[str, Any] = {}

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = list(frames)
        resp = await client.get("/api/stream", headers=AUTH)
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "video/H264"
        seen["body"] = await resp.read()
        seen["calls"] = [name for name, _ in worker.calls]

    _run(scenario)
    assert seen["body"] == b"".join(frames)
    assert "open_stream" in seen["calls"]
    # The session is always released, so the controls keep working after.
    assert seen["calls"][-1] == "close_stream"


def test_stream_uses_the_configured_quality() -> None:
    """Video starts at whatever the quality file currently holds."""
    fb.write_quality("12345", "720p")
    try:
        calls: dict[str, Any] = {}

        async def scenario(client: Any, worker: Any) -> None:
            worker.frames = [b"x"]
            await (await client.get("/api/stream", headers=AUTH)).read()
            calls["all"] = worker.calls

        _run(scenario)
        assert ("open_stream", ("720p",)) in calls["all"]
    finally:
        fb.write_quality("12345", "1080p")


def test_stream_requires_the_token() -> None:
    """Video is behind the same bearer token as the controls."""

    async def scenario(client: Any, worker: Any) -> None:
        assert (await client.get("/api/stream")).status == 401
        assert not worker.calls

    _run(scenario)


def test_second_viewer_is_refused() -> None:
    """One viewer at a time; a second gets 409 rather than a broken session."""

    async def scenario(client: Any, worker: Any) -> None:
        worker.busy = True
        resp = await client.get("/api/stream", headers=AUTH)
        assert resp.status == 409
        assert (await resp.json())["error"] == "stream_busy"

    _run(scenario)


def test_status_reports_the_session_path() -> None:
    """The status document exposes the path, so a relayed session is visible."""

    async def scenario(client: Any, worker: Any) -> None:
        worker.session_mode = "relay"
        body = await (await client.get("/api/status", headers=AUTH)).json()
        assert body["session_mode"] == "relay"
        assert body["streaming"] is False
        assert body["needs_login"] is False

    _run(scenario)


# --- more than one camera ----------------------------------------------------


def test_cameras_are_listed() -> None:
    """A client discovers the rest of the account's cameras from the bridge."""

    async def scenario(client: Any, workers: Any) -> None:
        body = await (await client.get("/api/cameras", headers=AUTH)).json()
        assert body["primary"] == "12345"
        assert [c["device_id"] for c in body["cameras"]] == ["12345", "67890"]
        assert body["cameras"][1]["stream"] == "furbo_67890"

    _run(scenario, extra=["67890"])


def test_unscoped_paths_answer_for_the_primary() -> None:
    """An integration that predates multiple cameras keeps working unchanged."""

    async def scenario(client: Any, workers: Any) -> None:
        body = await (await client.get("/api/status", headers=AUTH)).json()
        assert body["device"]["device_id"] == "12345"
        await client.post("/api/toss", headers=AUTH, json={})
        assert ("toss", ()) in workers[0].calls
        assert workers[1].calls == []

    _run(scenario, extra=["67890"])


def test_commands_reach_the_camera_they_name() -> None:
    """A scoped request acts on that camera and no other."""

    async def scenario(client: Any, workers: Any) -> None:
        await client.post("/api/cameras/67890/toss", headers=AUTH, json={})
        await client.post(
            "/api/cameras/67890/pan", headers=AUTH, json={"direction": "left", "degrees": 30}
        )
        assert ("toss", ()) in workers[1].calls
        assert ("pan", ("left", 30, None)) in workers[1].calls
        assert workers[0].calls == []

    _run(scenario, extra=["67890"])


def test_an_unknown_camera_is_a_404() -> None:
    """Naming a camera the bridge does not serve is not a server error."""

    async def scenario(client: Any, workers: Any) -> None:
        resp = await client.get("/api/cameras/nope/status", headers=AUTH)
        assert resp.status == 404
        assert (await resp.json())["error"] == "unknown_camera"

    _run(scenario, extra=["67890"])


def test_one_camera_streaming_does_not_block_another() -> None:
    """The single video slot is per camera, not per bridge."""

    async def scenario(client: Any, workers: Any) -> None:
        workers[0].busy = True  # the primary is already being watched
        workers[1].frames = [b"frame"]
        first = await client.get("/api/stream", headers=AUTH)
        assert first.status == 409
        second = await client.get("/api/cameras/67890/stream", headers=AUTH)
        assert second.status == 200
        assert await second.read() == b"frame"

    _run(scenario, extra=["67890"])


def with_session(session: dict[str, Any], scenario: Any) -> None:
    """Run a scenario with the bridge's cloud credentials stubbed."""

    def credentials() -> dict[str, str]:
        if not session.get("account_id") or not session.get("cognito_token"):
            raise SystemExit("no cloud session yet")
        return {
            "account_id": session["account_id"],
            "cognito_token": session["cognito_token"],
        }

    original = fb.fp.refreshed_credentials
    fb.fp.refreshed_credentials = credentials  # type: ignore[assignment]
    try:
        _run(scenario)
    finally:
        fb.fp.refreshed_credentials = original  # type: ignore[assignment]


def test_cloud_token_is_served_behind_the_token() -> None:
    """The integration can take a current cloud session from the bridge.

    The cloud's token is short lived and has nothing to refresh it, and the
    integration deliberately does not store the account password, so without
    this it needs a person to enter an emailed code roughly daily.
    """

    async def scenario(client: Any, worker: Any) -> None:
        resp = await client.get("/api/cloud-token", headers=AUTH)
        assert resp.status == 200
        assert await resp.json() == {"account_id": "A1", "cognito_token": "T1"}
        # And it is not readable without the bearer token.
        assert (await client.get("/api/cloud-token")).status == 401

    with_session({"account_id": "A1", "cognito_token": "T1"}, scenario)


def test_cloud_token_before_a_login_is_unavailable() -> None:
    """With no session yet there is nothing to hand over."""

    async def scenario(client: Any, worker: Any) -> None:
        resp = await client.get("/api/cloud-token", headers=AUTH)
        assert resp.status == 503

    with_session({}, scenario)


def with_credentials(fail: Exception, scenario: Any) -> None:
    """Run a scenario where asking for cloud credentials raises ``fail``."""

    def credentials() -> dict[str, str]:
        raise fail

    original = fb.fp.refreshed_credentials
    fb.fp.refreshed_credentials = credentials  # type: ignore[assignment]
    try:
        _run(scenario)
    finally:
        fb.fp.refreshed_credentials = original  # type: ignore[assignment]


def test_a_cloud_outage_during_renewal_is_retryable() -> None:
    """A renewal that could not reach the cloud says come back, not sign in.

    503 is what the integration waits out. Anything else it reads as a
    definite refusal and answers by prompting someone to sign in, which is
    the wrong answer to a cloud that was briefly unreachable.
    """

    async def scenario(client: Any, worker: Any) -> None:
        resp = await client.get("/api/cloud-token", headers=AUTH)
        assert resp.status == 503

    with_credentials(SystemExit("Cloud call failed: cannot connect"), scenario)


def test_a_renewal_needing_a_person_says_so() -> None:
    """A code or a wrong password is not an outage to wait out."""

    async def scenario(client: Any, worker: Any) -> None:
        resp = await client.get("/api/cloud-token", headers=AUTH)
        assert resp.status == 409
        assert (await resp.json())["error"] == "login_required"

    with_credentials(fb.fp.LoginRequired("set a fresh mfa_code"), scenario)


def test_av_serves_one_transport_stream_carrying_both_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The combined endpoint is what keeps sound and picture together.

    Video and audio reach the bridge as two queues of bare frames. Served
    separately they arrive at ffmpeg with no way to relate them and land
    seconds apart, so they are muxed here instead, on the camera's own clock.

    Whether a given camera's audio is really AAC is settled by a decoder, and
    that is furbo_audio's business, tested there against frames ffmpeg made.
    Here it is stubbed, so this stays a test of the wiring.
    """
    seen: dict[str, Any] = {}
    monkeypatch.setattr(fb.fa, "identify", lambda *_args: FRAMED_AAC)

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
        worker.audio_frames = [b"\xff\xf1" + b"\xbb" * 30]
        resp = await client.get("/api/av", headers=AUTH)
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "video/MP2T"
        seen["body"] = await resp.read()
        seen["audio"] = worker.audio

    _run(scenario)
    body = seen["body"]
    assert body and len(body) % ts.PACKET_SIZE == 0, "not whole transport packets"
    packets = [body[i : i + ts.PACKET_SIZE] for i in range(0, len(body), ts.PACKET_SIZE)]
    assert all(p[0] == ts.SYNC_BYTE for p in packets)
    pids = {((p[1] & 0x1F) << 8) | p[2] for p in packets}
    # Both tracks, and the tables a viewer needs before either is any use.
    assert {ts.PAT_PID, ts.PMT_PID, ts.VIDEO_PID, ts.AUDIO_PID} <= pids
    # Audio was asked for, which a video-only request must not do.
    assert seen["audio"] is True


def test_audio_the_bridge_cannot_name_does_not_cost_you_the_picture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression that reached a real camera, as a test.

    The muxer declared the audio AAC because the phone app decodes AAC. A real
    FB0030 sends something else, so ffmpeg could not parse the track, the RTSP
    header failed with it, and the live view died every four seconds. Audio no
    decoder accepts is now simply not carried, and the picture is unaffected.
    """
    seen: dict[str, Any] = {}
    monkeypatch.setattr(fb.fa, "identify", lambda *_args: None)

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
        # Not ADTS: what the camera really sends.
        worker.audio_frames = [b"\x01\x02\x03" + b"\xbb" * 40]
        resp = await client.get("/api/av", headers=AUTH)
        assert resp.status == 200
        seen["body"] = await resp.read()

    _run(scenario)
    body = seen["body"]
    assert body and len(body) % ts.PACKET_SIZE == 0
    packets = [body[i : i + ts.PACKET_SIZE] for i in range(0, len(body), ts.PACKET_SIZE)]
    pids = {((p[1] & 0x1F) << 8) | p[2] for p in packets}
    assert ts.VIDEO_PID in pids, "unknown audio took the video with it again"
    assert b"\x00\x00\x00\x01\x65" + b"\xaa" * 60 in body, "the held picture was dropped"
    assert ts.AUDIO_PID not in pids


def audio_payloads(body: bytes) -> list[bytes]:
    """What each audio PES in this transport stream actually carries.

    Past the 4 byte transport header, any adaptation field, and a PES header
    that is 3 start code + 1 stream id + 2 length + 3 flags + 5 PTS bytes long.
    """
    out = []
    for at in range(0, len(body), ts.PACKET_SIZE):
        packet = body[at : at + ts.PACKET_SIZE]
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        if pid != ts.AUDIO_PID or not packet[1] & 0x40:
            continue
        payload = packet[4:]
        if packet[3] & 0x20:
            payload = payload[1 + payload[0] :]
        out.append(payload[14:])
    return out


def test_raw_audio_goes_out_with_the_header_the_camera_left_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A camera sending bare AAC frames is the case worth carrying properly.

    The SDK already marks frame boundaries, so a camera has no reason to send
    ADTS, and a bare frame is undecodable on its own. The header built for it
    has to reach the viewer ahead of the payload, unaltered.
    """
    seen: dict[str, Any] = {}
    monkeypatch.setattr(fb.fa, "identify", lambda *_args: RAW_AAC)
    frame = b"\x21" + b"\xbb" * 40

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
        worker.audio_frames = [frame]
        resp = await client.get("/api/av", headers=AUTH)
        seen["body"] = await resp.read()

    _run(scenario)
    carried = audio_payloads(seen["body"])
    assert carried, "the audio track never reached the viewer"
    expected = fb.fa.adts_header(len(frame), 16000, 1) + frame
    assert carried[0][: len(expected)] == expected


def test_the_format_is_proved_once_not_once_per_viewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asking a decoder costs a fraction of a second of somebody's picture.

    The format belongs to the camera, so the answer is kept: the second viewer
    after a restart must not wait for it again.
    """
    asked: list[int] = []

    def identify(frames: Any, *_args: Any) -> Any:
        asked.append(len(frames))
        return FRAMED_AAC

    monkeypatch.setattr(fb.fa, "identify", identify)

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
        worker.audio_frames = [b"\xff\xf1" + b"\xbb" * 30]
        for _ in range(2):
            resp = await client.get("/api/av", headers=AUTH)
            assert resp.status == 200
            body = await resp.read()
            pids = {
                ((body[at + 1] & 0x1F) << 8) | body[at + 2]
                for at in range(0, len(body), ts.PACKET_SIZE)
            }
            assert ts.AUDIO_PID in pids, "the remembered format was not carried"

    _run(scenario)
    assert len(asked) == 1, f"the decoder was asked {len(asked)} times"


def av_twice(client: Any, worker: Any) -> Any:
    """Two viewers in turn, as two separate streams on one session."""

    async def run() -> list[set[int]]:
        seen = []
        for _ in range(2):
            worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
            worker.audio_frames = [b"\xff\xf1" + b"\xbb" * 30]
            resp = await client.get("/api/av", headers=AUTH)
            assert resp.status == 200
            body = await resp.read()
            seen.append(
                {
                    ((body[at + 1] & 0x1F) << 8) | body[at + 2]
                    for at in range(0, len(body), ts.PACKET_SIZE)
                }
            )
        return seen

    return run


def test_a_check_that_could_not_run_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blocked decoder says nothing about the camera, so it is not kept.

    1.3.5 kept it anyway: one ffmpeg that timed out left the camera silent for
    every later viewer until the add-on was restarted. The audio was fine, and
    nothing would ask again.
    """
    tries: list[str] = []

    def identify(*_args: Any) -> Any:
        tries.append("asked")
        if len(tries) == 1:
            raise fb.fa.Undecided("ffmpeg did not finish within 3s")
        return FRAMED_AAC

    monkeypatch.setattr(fb.fa, "identify", identify)
    monkeypatch.setattr(fb, "AUDIO_RETRY_AFTER_ERROR", 0.0)
    seen: dict[str, Any] = {}

    async def scenario(client: Any, worker: Any) -> None:
        seen["pids"] = await av_twice(client, worker)()

    _run(scenario)
    first, second = seen["pids"]
    assert ts.VIDEO_PID in first and ts.AUDIO_PID not in first, "a failed check must not guess"
    assert ts.AUDIO_PID in second, "the camera stayed silent after a transient failure"
    assert len(tries) == 2, f"the decoder was asked {len(tries)} times, not twice"


def test_a_no_does_not_keep_forever_either(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sample can arrive with a frame missing. That is a bad moment, not a
    camera without sound, and the difference is only visible later."""
    tries: list[str] = []

    def identify(*_args: Any) -> Any:
        tries.append("asked")
        return None if len(tries) == 1 else FRAMED_AAC

    monkeypatch.setattr(fb.fa, "identify", identify)
    monkeypatch.setattr(fb, "AUDIO_RETRY_AFTER_NO", 0.0)
    seen: dict[str, Any] = {}

    async def scenario(client: Any, worker: Any) -> None:
        seen["pids"] = await av_twice(client, worker)()

    _run(scenario)
    assert ts.AUDIO_PID not in seen["pids"][0]
    assert ts.AUDIO_PID in seen["pids"][1]


def test_a_picture_does_not_wait_on_a_check_that_just_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying must not mean retrying on every single viewer: the check costs
    a held picture, and a decoder that just failed will mostly fail again."""
    tries: list[str] = []

    def identify(*_args: Any) -> Any:
        tries.append("asked")
        raise fb.fa.Undecided("no ffmpeg on PATH")

    monkeypatch.setattr(fb.fa, "identify", identify)
    seen: dict[str, Any] = {}

    async def scenario(client: Any, worker: Any) -> None:
        seen["pids"] = await av_twice(client, worker)()

    _run(scenario)
    assert all(ts.AUDIO_PID not in pids for pids in seen["pids"])
    assert all(ts.VIDEO_PID in pids for pids in seen["pids"]), "the picture was the price"
    assert len(tries) == 1, "the hold-off did not hold"


def test_a_camera_with_no_microphone_is_not_asked_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence is not a format we failed at, but it still must not be paid for
    on every stream: waiting out the decision took two seconds of first
    picture, every single time, on a camera that was never going to answer."""
    asked: list[str] = []
    monkeypatch.setattr(fb.fa, "identify", lambda *_a: asked.append("asked"))
    monkeypatch.setattr(fb, "AUDIO_DECIDE_WAIT", 0.05)
    waits: list[float] = []

    async def scenario(client: Any, worker: Any) -> None:
        for _ in range(2):
            worker.frames = [b"\x00\x00\x00\x01\x65" + b"\xaa" * 60]
            worker.audio_frames = []
            started = time.monotonic()
            resp = await client.get("/api/av", headers=AUTH)
            assert resp.status == 200
            assert await resp.read()
            waits.append(time.monotonic() - started)

    _run(scenario)
    assert not asked, "there was nothing to ask a decoder about"
    assert waits[1] < 0.05, f"the second viewer waited out the decision again ({waits[1]:.3f}s)"


def test_the_plain_stream_endpoint_asks_for_no_audio() -> None:
    """Sound is opt-in, so the video path must not turn the microphone on."""
    seen: dict[str, Any] = {}

    async def scenario(client: Any, worker: Any) -> None:
        worker.frames = [b"abc"]
        await client.get("/api/stream", headers=AUTH)
        seen["audio"] = worker.audio

    _run(scenario)
    assert seen["audio"] is False


def test_a_refused_pan_stop_is_not_answered_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of 1.3.17: the camera refused the stop and the API said ok.

    A real worker behind the real app, with a camera that accepts the move
    and refuses the stop. A camera that may still be turning is a 503.
    """

    class Camera:
        proto = "v3"
        mode = "LAN"

        def alive(self) -> bool:
            return True

        def send(self, _opcode: int, payload: bytes = b"") -> int:
            return -20015 if payload[1] == 0 else 0

        def drain(self, _timeout: float) -> None:
            pass

    args = argparse.Namespace(
        device=None, lib=None, region="us", tutk_log=False, tcp_relay=False, timeout=10
    )
    worker = fb.P2PWorker(args, "1")
    worker.device = {"id": "UID", "device_id": "1", "name": "cam", "product": "FB0030"}
    camera = Camera()
    monkeypatch.setattr(worker, "_ensure", lambda: camera)
    monkeypatch.setattr(fb.time, "sleep", lambda _s: None)

    async def inner() -> None:
        executor = ThreadPoolExecutor(max_workers=1)
        app = fb.create_app(fb.CameraRegistry([worker]), TOKEN, {worker.key: executor})
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/pan", headers=AUTH, json={"direction": "left"})
            assert resp.status == 503
            assert "may still be turning" in (await resp.json())["detail"]
        finally:
            await client.close()
            executor.shutdown(wait=False)

    asyncio.run(inner())


@pytest.mark.parametrize("path", ["/api/av", "/api/stream"])
def test_viewer_gone_before_the_response_starts_frees_the_slot(path: str) -> None:
    """A viewer that hangs up while the camera is starting must not keep its slot.

    Served by a plain AppRunner, as the bridge is: aiohttp's TestServer cancels
    the handler when the client leaves, and the real server does not.
    """

    async def inner() -> None:
        worker = FakeWorker()
        opened = worker.open_stream

        def slow_open(quality: str, audio: bool = False) -> None:
            opened(quality, audio)
            time.sleep(0.4)

        worker.open_stream = slow_open  # type: ignore[method-assign]
        executor = ThreadPoolExecutor(max_workers=1)
        app = fb.create_app(fb.CameraRegistry([worker]), TOKEN, {worker.key: executor})
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = runner.addresses[0][1]
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            request = f"GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n\r\n"
            writer.write(request.encode())
            await writer.drain()
            await asyncio.sleep(0.1)
            writer.close()
            await asyncio.sleep(0.8)
            assert worker.calls[0][0] == "open_stream"
            assert ("close_stream", ()) in worker.calls
            assert not worker.streaming
        finally:
            await runner.cleanup()
            executor.shutdown(wait=False)

    asyncio.run(inner())
