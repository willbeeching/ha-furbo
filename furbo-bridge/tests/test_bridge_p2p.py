"""Tests for the pure decoding/lifecycle logic in furbo_p2p.

These do not load the TUTK library: they exercise the module-level helpers and
the V3 reply decoder (which only touches ``self.state``), so the protocol
parsing that turns camera replies into state is covered without hardware.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

import furbo_p2p as fp


def _decoder(proto: str = "v3") -> fp.FurboP2P:
    """A FurboP2P with just the attributes decode() needs (no SDK loaded)."""
    obj = fp.FurboP2P.__new__(fp.FurboP2P)
    obj.proto = proto
    obj.state = {}
    return obj


# --- module helpers ---------------------------------------------------------


def test_proto_by_product() -> None:
    assert fp.PROTO_BY_PRODUCT["FB0030"] == "v3"
    assert fp.PROTO_BY_PRODUCT["FB001"] == "v2"


def test_err_formats_known_and_unknown() -> None:
    assert fp.err(0).startswith("0")
    assert "20012" in fp.err(fp.AV_ER_DATA_NOREADY)


def test_cloud_fail_maps_token_error() -> None:
    token = fp._cloud_fail(fp.FurboError("boom", 12002))
    other = fp._cloud_fail(fp.FurboError("boom", 55))
    assert isinstance(token, SystemExit) and "login" in str(token)
    assert isinstance(other, SystemExit) and "failed" in str(other)


def test_ascii_fields_splits_padded_versions() -> None:
    data = b"1.2.3\x00\x00\x004.5.6\x00\x00\x00"
    assert fp._ascii_fields(data, 2) == ["1.2.3", "4.5.6"]
    assert fp._ascii_fields(b"", 3) == ["", "", ""]


def test_json_helper_parses_or_passes_through() -> None:
    assert fp._json(b'{"enable": true}\x00') == {"enable": True}
    assert fp._json(b"not json\x00") == "not json"


def test_decode_hex_ascii_recovers_ssid() -> None:
    # "Garden" -> ascii-hex "47617264656e" -> the struct hex-encodes that again.
    inner = b"Garden".hex()  # "47617264656e"
    doubled = inner.encode().hex()  # hex of the ascii of the hex
    assert fp._decode_hex_ascii(doubled.encode()) == "Garden"


# --- V3 reply decoding ------------------------------------------------------


def _reply(get_key: str) -> int:
    """The reply opcode for a GET command is the request opcode + 1."""
    return fp.CMD3[get_key] + 1


def test_decode_volume_and_mute() -> None:
    d = _decoder()
    d.decode(_reply("GET_VOLUME"), bytes([0, 55, 1]))
    assert d.state["volume"] == 55
    assert d.state["muted"] is True


def test_decode_camera_on_and_night_mode() -> None:
    d = _decoder()
    d.decode(_reply("GET_CAMERA_ON"), bytes([0, 1]))
    d.decode(_reply("GET_NIGHT_VISION"), bytes([0, 2]))
    assert d.state["camera_on"] is True
    assert d.state["night_mode"] == "off"


def test_decode_bark_tracking_treat() -> None:
    d = _decoder()
    d.decode(_reply("GET_BARKING"), bytes([0, 3]))
    d.decode(_reply("GET_AUTO_TRACKING"), bytes([0, 1, 1, 0]))
    d.decode(_reply("GET_TOSS_PROFILE"), bytes([0, 1]))
    assert d.state["bark_sensitivity"] == "high"
    assert d.state["auto_tracking"] == {"cruise": True, "live": True}
    assert d.state["treat_size"] == "small"


def test_decode_zoom_voice_snackcall() -> None:
    d = _decoder()
    d.decode(_reply("GET_AUTO_ZOOM"), bytes([0, 0, 1]))
    d.decode(_reply("GET_VOICE_CONTROL"), bytes([0, 1]))
    d.decode(_reply("GET_SNACKCALL"), bytes([0, 2]))
    assert d.state["auto_zoom"] == {"cruise": False, "live": True}
    assert d.state["voice_control"] is True
    assert d.state["snack_call"] == "mute"


def test_decode_device_info_struct() -> None:
    d = _decoder()
    # [0]=status, [1]=CAM on, [5]=VOL, then four nul-padded ascii version fields.
    head = bytes([0, 1, 0, 0, 0, 65]) + bytes(3)
    versions = b"1.0\x00" + b"2.0\x00" + b"libA\x00" + b"libB\x00"
    d.decode(_reply("GET_DEVICE_INFO"), head + versions)
    assert d.state["camera_on"] is True
    assert d.state["volume"] == 65
    assert d.state["firmware"]["current"] == "1.0"


def test_decode_auto_calm_and_upgrade() -> None:
    d = _decoder()
    d.decode(_reply("GET_AUTO_CALM"), b'\x00{"enable": 1}')
    d.decode(
        _reply("GET_UPGRADE_INFO"),
        bytes([0, 0]) + b"9.9\x00" + b"1.0\x00" + b"nl\x00\x00" + b"ol\x00\x00",
    )
    assert d.state["auto_calm"] == {"enable": 1}
    assert d.state["firmware"]["new"] == "9.9"


def test_decode_schedule_json() -> None:
    d = _decoder()
    d.decode(_reply("GET_CAMERA_SCHEDULE"), b'\x00{"enable": true}')
    assert d.state["schedule"] == {"enable": True}


def test_decode_rejection_is_recorded() -> None:
    d = _decoder()
    opcode = fp.CMD3["SET_VOLUME"]
    payload = bytes([5, opcode & 0xFF, (opcode >> 8) & 0xFF])
    d.decode(fp.CMD_REJECTED, payload)
    # The reject payload carries only the low 16 bits of the request opcode.
    assert d.state["rejected"] == [{"opcode": opcode & 0xFFFF, "status": 5}]


def test_decode_ignores_short_payload() -> None:
    d = _decoder()
    # A truncated GET_VOLUME reply (status only) leaves state untouched.
    d.decode(_reply("GET_VOLUME"), bytes([0]))
    assert "volume" not in d.state


@pytest.mark.parametrize("proto", ["v2", "v3"])
def test_decode_dispatches_by_proto(proto: str, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _decoder(proto)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(d, "decode_v3", lambda o, x: seen.setdefault("v3", True))
    monkeypatch.setattr(d, "decode_v2", lambda o, x: seen.setdefault("v2", True))
    d.decode(1, b"\x00")
    assert seen == {proto: True}


# --- waiting for replies ----------------------------------------------------


def _waiter(replies: list[tuple[int, bytes] | None]) -> fp.FurboP2P:
    """A FurboP2P whose poll() serves a canned sequence, then None forever."""
    obj = _decoder()
    queue = list(replies)

    def poll(_timeout_ms: int = 10) -> tuple[int, bytes] | None:
        return queue.pop(0) if queue else None

    obj.poll = poll  # type: ignore[method-assign]
    return obj


def test_await_reply_returns_as_soon_as_the_reply_lands() -> None:
    """The wait ends on the reply, not on the timeout."""
    op = fp.CMD3["GET_VOLUME"]
    p2p = _waiter([None, (_reply("GET_VOLUME"), bytes([0, 40]))])
    start = time.monotonic()
    assert p2p.await_reply(op, 5.0) is True
    assert time.monotonic() - start < 1.0


def test_await_reply_accepts_a_refusal() -> None:
    """A refusal answers the command; the sweep should not sit out the ceiling."""
    op = fp.CMD3["GET_VOLUME"]
    payload = bytes([5, op & 0xFF, (op >> 8) & 0xFF])
    p2p = _waiter([(fp.CMD_REJECTED, payload)])
    assert p2p.await_reply(op, 5.0) is True


def test_await_reply_ignores_another_commands_reply() -> None:
    """Someone else's reply does not end this wait, and does not confuse it."""
    op = fp.CMD3["GET_VOLUME"]
    other = bytes([9, 0xFF, 0xFF])  # a refusal for a different opcode
    p2p = _waiter([(_reply("GET_BARKING"), bytes([0, 2])), (fp.CMD_REJECTED, other)])
    assert p2p.await_reply(op, 0.3) is False


def test_await_reply_gives_up_at_the_ceiling() -> None:
    """A command the camera never answers costs the ceiling and no more."""
    p2p = _waiter([])
    start = time.monotonic()
    assert p2p.await_reply(fp.CMD3["GET_VOLUME"], 0.2) is False
    assert 0.2 <= time.monotonic() - start < 1.0


def test_query_state_v3_waits_per_reply_not_per_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each get is awaited individually; no fixed sleep between commands."""
    p2p = _decoder()
    sent: list[int] = []
    awaited: list[tuple[int, float]] = []
    drains: list[float] = []
    monkeypatch.setattr(p2p, "send", lambda op, data=b"": sent.append(op))
    monkeypatch.setattr(p2p, "await_reply", lambda op, t: (awaited.append((op, t)), True)[1])
    monkeypatch.setattr(p2p, "drain", lambda s: drains.append(s))
    p2p.query_state(wait=3.0)
    assert sent == [op for op, _ in awaited]
    assert len(sent) == 13
    assert {t for _, t in awaited} == {fp.REPLY_TIMEOUT}
    # One short catch-all at the end, not the caller's wait.
    assert drains == [fp.TRAILING_DRAIN]


def test_await_reply_accepts_the_request_opcode_as_the_reply() -> None:
    """Some V3 replies come back on the request opcode, not the request + 1.

    decode() has always looked the name up both ways; matching only the +1
    form made every one of those commands sit out the full ceiling.
    """
    op = fp.CMD3["GET_TOSS_PROFILE"]
    p2p = _waiter([(op, bytes([0, 0]))])
    assert p2p.await_reply(op, 5.0) is True


# --- device identity --------------------------------------------------------


def test_login_reuses_the_stored_device_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """A second login keeps the MobileId the first one used.

    Furbo identifies a client by MobileId, so minting a new one per login makes
    every login look like a new phone and earns a verification code every time.
    """
    session = tmp_path / "furbo_session.json"
    session.write_text('{"account_id": "A", "cognito_token": "T", "mobile_id": "keep-me"}')
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    assert fp._stored_mobile_id() == "keep-me"


def test_stored_device_id_absent_or_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """No session, or a corrupt one, means a fresh id rather than a crash."""
    missing = tmp_path / "none.json"
    monkeypatch.setattr(fp, "SESSION_FILE", missing)
    assert fp._stored_mobile_id() is None
    missing.write_text("{not json")
    assert fp._stored_mobile_id() is None


def test_device_id_survives_a_session_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Clearing the session must not change who the bridge claims to be.

    'reset_session' deletes the session file, so an id kept only in there is
    lost and the next login registers as a new phone, which earns a code.
    """
    session = tmp_path / "furbo_session.json"
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    fp._remember_mobile_id("stable-id")
    session.write_text('{"account_id": "A", "cognito_token": "T"}')
    session.unlink()  # what reset_session does
    assert fp._stored_mobile_id() == "stable-id"


def test_device_id_falls_back_to_an_older_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A bridge that stored the id in the session keeps the id it has."""
    session = tmp_path / "furbo_session.json"
    session.write_text('{"mobile_id": "from-session"}')
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    assert not fp._device_file().exists()
    assert fp._stored_mobile_id() == "from-session"


def test_reply_ceiling_is_no_worse_than_the_wait_it_replaced() -> None:
    """An unmatched reply must not cost more than the old fixed sleep."""
    assert fp.REPLY_TIMEOUT <= 0.4


def test_send_drains_before_transmitting() -> None:
    """The queue is cleared before the command goes out, never after.

    avSendIOCtrl blocks long enough for the camera to answer, so a drain after
    it swallows this command's own reply: the reply reaches state, but whoever
    is waiting for it waits out the whole timeout.
    """
    order: list[str] = []
    p2p = _decoder()
    p2p.av_chan = 0

    class Lib:
        def avSendIOCtrl(self, *_args: Any) -> int:
            order.append("send")
            return 0

    p2p.lib = Lib()
    # One stale message is queued; draining it must happen before the send.
    queued: list[tuple[int, bytes]] = [(0x10001, b"\x00")]

    def poll(_timeout_ms: int = 10) -> tuple[int, bytes] | None:
        order.append("poll")
        return queued.pop(0) if queued else None

    p2p.poll = poll  # type: ignore[method-assign]
    p2p.send(fp.CMD3["GET_VOLUME"], b"\0\0\0\0")
    # Drained until empty, then transmitted, and nothing polled afterwards.
    assert order == ["poll", "poll", "send"], order


@pytest.mark.parametrize("code", [0, 1, -20015, -20011])
def test_send_hands_back_what_the_sdk_said(code: int) -> None:
    """The caller cannot tell a refused command from a sent one otherwise.

    A one-shot control has nothing after it that would notice: no state read
    back, no stream started. Reported on #9, where a refused pan was answered
    with 200 and the camera simply never moved.
    """
    p2p = _decoder()
    p2p.av_chan = 0
    p2p.poll = lambda _timeout_ms=10: None  # type: ignore[method-assign]

    class Lib:
        def avSendIOCtrl(self, *_args: Any) -> int:
            return code

    p2p.lib = Lib()
    assert p2p.send(fp.CMD3["PAN"], b"\x01\x3c\0\0\0\0") == code


def test_video_opcodes_are_named() -> None:
    """A bare '0x1ff' in the log hides whether the camera answered the start."""
    p2p = _decoder()
    assert p2p._name(fp.IPCAM_START) == "IPCAM_START"
    assert p2p._name(fp.IPCAM_STOP) == "IPCAM_STOP"
    assert p2p._name(fp.CMD3["GET_VOLUME"]) == "GET_VOLUME"
    assert p2p._name(0xDEAD) == "0xdead"


@pytest.mark.parametrize(
    ("payload", "moving", "position"),
    [
        # From the #32 log: an FB0035 starting from its centre, then settled
        # at its right and left end stops.
        (bytes.fromhex("01a2ffffff"), True, -94),
        (bytes.fromhex("0224040000"), False, 1060),
        (bytes.fromhex("02dcfbffff"), False, -1060),
    ],
)
def test_the_cameras_pan_report_is_decoded(payload: bytes, moving: bool, position: int) -> None:
    d = _decoder()
    d.decode(fp.CMD3["NOTIFY_PAN"], payload)
    assert d.state["pan"] == {"moving": moving, "position": position}


def test_a_short_pan_report_is_ignored() -> None:
    d = _decoder()
    d.decode(fp.CMD3["NOTIFY_PAN"], b"\x02\x24")
    assert "pan" not in d.state


def test_av_status_notification_is_kept_whole() -> None:
    """The camera's video status is the only word on why it sends nothing.

    The generic log truncates payloads at 48 bytes, which cut off the status
    field itself.
    """
    d = _decoder()
    payload = b'{"session": 0, "channel": 0, "stream": 0, "status": -1}\x00'
    d.decode(fp.CMD3["NOTIFY_AV_STATUS"], payload)
    assert d.state["av_status"] == {
        "session": 0,
        "channel": 0,
        "stream": 0,
        "status": -1,
    }


def test_session_devices_lists_the_account_cameras(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The bridge decides which cameras to serve without calling the cloud."""
    session = tmp_path / "furbo_session.json"
    session.write_text(
        '{"devices": [{"Id": 1, "DeviceName": "Hallway", "ProductId": "FB0030"},'
        ' {"Id": 2, "DeviceName": "Kitchen"}, {"DeviceName": "no id"}]}'
    )
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    assert fp.session_devices() == [
        {"device_id": "1", "name": "Hallway", "product": "FB0030"},
        {"device_id": "2", "name": "Kitchen", "product": ""},
    ]


# --- the SDK is process-wide, not per session --------------------------------


class FakeSDK:
    """A stand-in TUTK library with the vendor's global-state behaviour.

    Initialising twice fails, and deinitialising affects every session, which
    is exactly what breaks when each camera owns the library.
    """

    def __init__(self) -> None:
        self.initialized = False
        self.calls: list[str] = []

    def IOTC_Get_Version_String(self) -> bytes:
        return b"4.2.1"

    def TUTK_SDK_Set_License_Key(self, _key: Any) -> int:
        return 0

    def IOTC_Initialize2(self, _port: Any) -> int:
        self.calls.append("IOTC_Initialize2")
        if self.initialized:
            return -3  # IOTC_ER_ALREADY_INITIALIZED
        self.initialized = True
        return 0

    def avInitialize(self, _n: Any) -> int:
        self.calls.append("avInitialize")
        return 0

    def avDeInitialize(self) -> int:
        self.calls.append("avDeInitialize")
        self.initialized = False
        return 0

    def IOTC_DeInitialize(self) -> int:
        self.calls.append("IOTC_DeInitialize")
        return 0

    def avSendIOCtrlExit(self, _c: Any) -> int:
        return 0

    def avClientStop(self, _c: Any) -> int:
        return 0

    def IOTC_Connect_Stop_BySID(self, _s: Any) -> int:
        return 0

    def IOTC_Session_Close(self, _s: Any) -> int:
        return 0


def _session(lib: FakeSDK) -> fp.FurboP2P:
    """A FurboP2P bound to a fake library, with no real .so loaded."""
    obj = fp.FurboP2P.__new__(fp.FurboP2P)
    obj.lib = lib
    obj.region = None
    obj.log_path = None
    obj.tcp_relay = False
    obj.session_id = 1
    obj.av_chan = 1
    obj.talk_av = -1
    obj.talk_channel = -1
    obj.state = {}
    return obj


@pytest.fixture(autouse=False)
def _fresh_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fp, "_sdk_ready", False)
    monkeypatch.setattr(fp, "_sdk_lib", None)


def test_a_second_camera_does_not_initialise_the_sdk_again(
    _fresh_sdk: None,
) -> None:
    """Two cameras share one process, and the SDK is global to it.

    Initialising per session made the second camera fail outright with the
    library's "already initialized" error.
    """
    lib = FakeSDK()
    first, second = _session(lib), _session(lib)
    first.initialize()
    second.initialize()  # must not raise
    assert lib.calls.count("IOTC_Initialize2") == 1
    assert lib.calls.count("avInitialize") == 1


def test_closing_one_camera_leaves_the_sdk_up_for_the_others(
    _fresh_sdk: None,
) -> None:
    """One camera reconnecting must not tear down another camera's SDK."""
    lib = FakeSDK()
    first, second = _session(lib), _session(lib)
    first.initialize()
    second.initialize()
    first.close()
    assert "avDeInitialize" not in lib.calls
    assert "IOTC_DeInitialize" not in lib.calls
    assert lib.initialized is True
    # The reconnecting camera can start a session again without reinitialising.
    first.initialize()
    assert lib.calls.count("IOTC_Initialize2") == 1


def test_the_sdk_comes_down_once_at_shutdown(_fresh_sdk: None) -> None:
    """Deinitialising is the process's job, and only needs doing once."""
    lib = FakeSDK()
    session = _session(lib)
    session.initialize()
    fp.deinitialize_sdk()
    assert lib.calls.count("avDeInitialize") == 1
    assert lib.calls.count("IOTC_DeInitialize") == 1
    fp.deinitialize_sdk()  # idempotent
    assert lib.calls.count("IOTC_DeInitialize") == 1


# --- legacy (FB002) authentication ------------------------------------------


class _FakeLib:
    """Records SDK calls so the two auth paths can be told apart."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> int:
            self.calls.append((name, args))
            if name == "IOTC_Get_SessionID":
                return 1
            if name in ("IOTC_Connect_ByUIDEx", "IOTC_Connect_ByUID_Parallel"):
                return 3
            if name == "avClientStartEx":
                return 7
            if name == "IOTC_Session_Check_Ex":
                return -1  # skip the session-mode logging
            return 0

        return call

    def named(self, name: str) -> tuple[Any, ...] | None:
        for called, args in self.calls:
            if called == name:
                return args
        return None


def _p2p(lib: _FakeLib) -> fp.FurboP2P:
    obj = fp.FurboP2P.__new__(fp.FurboP2P)
    obj.lib = lib
    obj.session_id = 3
    return obj


MODERN = {
    "name": "cam",
    "uid": "UID123",
    "auth_key": "ABCD1234",
    "account": "p2p-account",
    "password": "p2p-key",
    "legacy": False,
}
LEGACY = {
    "name": "cam",
    "uid": "UID123",
    "auth_key": "",
    "account": "ACC0000000001",
    "password": "p2p-access-token",
    "legacy": True,
}


def test_legacy_connects_without_an_auth_key() -> None:
    """With no AuthKey there is nothing to present, so the parallel connect."""
    lib = _FakeLib()
    _p2p(lib).connect(LEGACY, timeout=5)
    assert lib.named("IOTC_Connect_ByUID_Parallel") is not None
    assert lib.named("IOTC_Connect_ByUIDEx") is None


def test_a_modern_camera_still_connects_with_its_auth_key() -> None:
    """The FB002 path must not change what a camera with credentials does."""
    lib = _FakeLib()
    _p2p(lib).connect(MODERN, timeout=5)
    assert lib.named("IOTC_Connect_ByUIDEx") is not None
    assert lib.named("IOTC_Connect_ByUID_Parallel") is None


@pytest.mark.parametrize(
    ("creds", "security_mode", "auth_type", "identity", "secret"),
    [
        # Verified against FB002 hardware in #3: the account id and the
        # device's P2PAccessToken, in the clear. auth_type is 0 here as it is
        # everywhere -- 1 authenticated but the stream stalled, and the A/B on
        # that hardware picked 0, which is what the app sends for every camera.
        (LEGACY, 0, 0, b"ACC0000000001", b"p2p-access-token"),
        # Unchanged: DTLS with the cloud's per-session P2P credentials.
        (MODERN, 1, 0, b"p2p-account", b"p2p-key"),
    ],
)
def test_av_settings_per_auth_path(
    creds: dict[str, Any],
    security_mode: int,
    auth_type: int,
    identity: bytes,
    secret: bytes,
) -> None:
    """These four fields decide whether authentication succeeds at all."""
    lib = _FakeLib()
    _p2p(lib).start_av(creds)
    args = lib.named("avClientStartEx")
    assert args is not None
    cin = args[0]._obj
    assert cin.security_mode == security_mode
    assert cin.auth_type == auth_type
    assert cin.account_or_identity == identity
    assert cin.password_or_token == secret
    assert cin.resend == 1
    assert cin.sync_recv_data == 0


def test_p2p_auth_picks_the_modern_credentials_when_there_are_any() -> None:
    """A camera the cloud issues credentials for is untouched by the fallback."""
    p2p = {"AuthKey": "ABCD1234", "P2PAccountId": "acct", "P2PAccountKey": "key"}
    device = {"DeviceName": "cam", "P2PAccessToken": "ignored"}
    assert fp.p2p_auth(device, p2p, "ACC1") == ("ABCD1234", "acct", "key", False)


def test_p2p_auth_falls_back_to_the_device_record() -> None:
    """All three null means the account id and the device's own token."""
    p2p = {"AuthKey": None, "P2PAccountId": None, "P2PAccountKey": None}
    device = {"DeviceName": "cam", "P2PAccessToken": "tok"}
    assert fp.p2p_auth(device, p2p, "ACC1") == ("", "ACC1", "tok", True)


def test_p2p_auth_says_so_when_there_is_nothing_to_use() -> None:
    """No modern credentials and no P2PAccessToken is a dead end, said plainly."""
    with pytest.raises(SystemExit, match="P2PAccessToken"):
        fp.p2p_auth({"DeviceName": "cam"}, {"AuthKey": None}, "ACC1")


@pytest.mark.parametrize(
    ("p2p", "absent"),
    [
        # A null where a credential should be: pressing on turned it into the
        # literal string "None" and failed to authenticate for no visible reason.
        ({"AuthKey": "a", "P2PAccountId": "x", "P2PAccountKey": None}, "P2PAccountKey"),
        # Absent entirely: the cloud parser no longer requires it, so this used
        # to reach the caller as a bare KeyError.
        ({"AuthKey": "a", "P2PAccountId": "x"}, "P2PAccountKey"),
        # The dangerous one. Half a modern response is not a legacy camera, and
        # taking the fallback would move a camera that should be using DTLS
        # onto the unencrypted path.
        ({"AuthKey": None, "P2PAccountId": "x", "P2PAccountKey": "k"}, "AuthKey"),
    ],
)
def test_p2p_auth_refuses_half_a_modern_response(p2p: dict, absent: str) -> None:
    """Two shapes are supported; anything between them is refused, not guessed."""
    device = {"DeviceName": "cam", "P2PAccessToken": "tok"}
    with pytest.raises(SystemExit, match=absent):
        fp.p2p_auth(device, p2p, "ACC1")


def test_p2p_auth_treats_an_empty_string_as_absent() -> None:
    """The cloud sending "" is no more a credential than sending null."""
    p2p = {"AuthKey": "", "P2PAccountId": "", "P2PAccountKey": ""}
    device = {"DeviceName": "cam", "P2PAccessToken": "tok"}
    assert fp.p2p_auth(device, p2p, "ACC1") == ("", "ACC1", "tok", True)


def test_the_verification_proof_is_read_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Kept from the last login so the next one is not challenged."""
    session = tmp_path / "furbo_session.json"
    session.write_text('{"account_id": "A", "cognito_token": "T", "mfa_auth_code": "p1"}')
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    assert fp._stored_mfa_auth_code() == "p1"


def test_no_proof_when_there_is_no_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """A missing, corrupt or proof-less session is None, never a crash."""
    missing = tmp_path / "none.json"
    monkeypatch.setattr(fp, "SESSION_FILE", missing)
    assert fp._stored_mfa_auth_code() is None
    missing.write_text("{not json")
    assert fp._stored_mfa_auth_code() is None
    missing.write_text('{"account_id": "A"}')
    assert fp._stored_mfa_auth_code() is None
    missing.write_text('{"mfa_auth_code": ""}')
    assert fp._stored_mfa_auth_code() is None


def test_the_proof_is_cleared_by_a_session_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Unlike the device id, this one goes when the session does.

    A reset is what someone does when the account has changed under them, and
    a proof earned against the old one is worth nothing.
    """
    session = tmp_path / "furbo_session.json"
    session.write_text('{"account_id": "A", "mfa_auth_code": "p1"}')
    monkeypatch.setattr(fp, "SESSION_FILE", session)
    assert fp._stored_mfa_auth_code() == "p1"
    session.unlink()  # what reset_session does
    assert fp._stored_mfa_auth_code() is None


def test_frame_trace_is_quiet_at_the_default_level(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A camera answers about fifteen commands per status poll.

    Printing each one at info filled the add-on's log with hex faster than
    anyone could read it: the window held four minutes, so a login failure
    from the night before was already gone by morning.
    """
    monkeypatch.setenv("GO2RTC_LOG", "info")
    fp.trace("recv GET_CAMERA_ON [0x1000a] (2 bytes) 0001")
    assert capsys.readouterr().err == ""


def test_frame_trace_prints_when_the_option_asks_for_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Somebody chasing the protocol turns log_level up and still gets frames."""
    monkeypatch.setenv("GO2RTC_LOG", "debug")
    fp.trace("recv GET_CAMERA_ON [0x1000a] (2 bytes) 0001")
    assert "recv GET_CAMERA_ON [0x1000a] (2 bytes) 0001" in capsys.readouterr().err


# --- review of 1.3.23: waits must not follow the wall clock -------------------


class _Clocks:
    """A monotonic clock that ticks on, and a wall clock set back 10 s."""

    def __init__(self) -> None:
        self.mono = 100.0
        self.wall = 1000.0

    def monotonic(self) -> float:
        self.mono += 0.05
        return self.mono

    def time(self) -> float:
        # Each read is ten seconds earlier than the last, as if the clock
        # kept being set back. A wait on it would never end.
        self.wall -= 10.0
        return self.wall


def _quiet_session(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _Clocks]:
    clocks = _Clocks()
    monkeypatch.setattr(fp.time, "monotonic", clocks.monotonic)
    monkeypatch.setattr(fp.time, "time", clocks.time)
    monkeypatch.setattr(fp.time, "sleep", lambda _s: None)
    session = object.__new__(fp.FurboP2P)
    polls: list[int] = []

    def silent(_timeout_ms: int = 10) -> None:
        polls.append(1)
        assert len(polls) < 1000, "the wait did not end"

    session.poll = silent
    return session, clocks


def test_drain_ends_on_time_when_the_clock_is_set_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pan stop waits on drain(). With the wall clock set back it ran ten
    seconds long, enough for a camera to reach its end stop (#32 review)."""
    session, clocks = _quiet_session(monkeypatch)
    started = clocks.mono
    session.drain(1.0)
    assert clocks.mono - started == pytest.approx(1.0, abs=0.2)


def test_a_reply_wait_ends_on_time_when_the_clock_is_set_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, clocks = _quiet_session(monkeypatch)
    started = clocks.mono
    assert session.await_reply(0x1234, 1.0) is False
    assert clocks.mono - started == pytest.approx(1.0, abs=0.2)


# --- review of 1.3.24: a wait ends at its deadline, not a poll later ----------


@pytest.mark.parametrize("seconds", [0.2, 0.4, 0.5, 0.6, 1.0])
def test_drain_keeps_to_its_deadline(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """A silent camera makes each poll wait its full timeout. Polls and pauses
    that ignored the deadline ran 0.5 s to 0.6 s, so two settings a tenth
    apart moved the camera the same (#32 review)."""
    now = [100.0]
    monkeypatch.setattr(fp.time, "monotonic", lambda: now[0])

    def pause(s: float) -> None:
        now[0] += s

    monkeypatch.setattr(fp.time, "sleep", pause)
    session = object.__new__(fp.FurboP2P)

    def silent(timeout_ms: int = 10) -> None:
        now[0] += timeout_ms / 1000

    session.poll = silent
    session.drain(seconds)
    assert now[0] - 100.0 == pytest.approx(seconds, abs=0.002)
