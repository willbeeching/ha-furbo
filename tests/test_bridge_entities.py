"""Entities backed by the HTTP bridge: switches, volume, selects, buttons."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import async_get_stream_source
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.furbo.bridge import BridgeState, FurboBridgeUnavailable
from custom_components.furbo.const import (
    BRIDGE_SCAN_INTERVAL,
    CONF_BRIDGE_TOKEN,
    CONF_BRIDGE_URL,
    CONF_BRIDGES,
    DOMAIN,
)
from custom_components.furbo.discovery import DiscoveredBridge, rtsp_password

from . import const as c
from .conftest import BRIDGE_STATE, setup_integration

BRIDGE_OPTIONS = {
    CONF_BRIDGES: {
        c.DEVICE_ID: {
            CONF_BRIDGE_URL: "http://bridge.local:8791",
            CONF_BRIDGE_TOKEN: "tok",
        }
    }
}

ENTITIES = (
    "switch.test_camera_camera",
    "switch.test_camera_auto_pet_tracking",
    "switch.test_camera_auto_zoom",
    "number.test_camera_speaker_volume",
    "number.test_camera_pan_step_time",
    "select.test_camera_night_vision",
    "select.test_camera_barking_sensitivity",
    "button.test_camera_pan_left",
    "button.test_camera_pan_right",
    "button.test_camera_toss_treat",
    "button.test_camera_play_treat_sound",
    "switch.test_camera_voice_control",
    "switch.test_camera_on_off_schedule",
    "switch.test_camera_calm_my_pet",
    "select.test_camera_treat_size",
    "select.test_camera_video_quality",
    "sensor.test_camera_treat_toss_sound",
    "sensor.test_camera_pan_position",
)


async def test_no_bridge_entities_without_bridge(
    hass: HomeAssistant, mock_client: AsyncMock, mock_config_entry: MockConfigEntry
) -> None:
    """Without a bridge URL none of the bridge entities exist."""
    await setup_integration(hass, mock_config_entry)
    for entity_id in ENTITIES:
        assert hass.states.get(entity_id) is None


async def test_bridge_for_unknown_device_is_skipped(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A bridge configured for a camera no longer on the account is ignored."""
    await setup_integration(
        hass,
        mock_config_entry,
        {CONF_BRIDGES: {"GONE": {CONF_BRIDGE_URL: "http://x"}}},
    )
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not mock_config_entry.runtime_data.bridges
    mock_bridge.async_get_status.assert_not_awaited()


async def test_bridge_entities_reflect_state(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The bridge state shows up on the right entities, on the camera device."""
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    assert hass.states.get("switch.test_camera_camera").state == "on"
    assert hass.states.get("switch.test_camera_auto_pet_tracking").state == "off"
    assert hass.states.get("switch.test_camera_auto_zoom").state == "on"
    assert hass.states.get("number.test_camera_speaker_volume").state == "40"
    assert hass.states.get("select.test_camera_night_vision").state == "auto"
    assert hass.states.get("select.test_camera_barking_sensitivity").state == "medium"
    assert hass.states.get("switch.test_camera_voice_control").state == "on"
    assert hass.states.get("switch.test_camera_on_off_schedule").state == "off"
    assert hass.states.get("switch.test_camera_calm_my_pet").state == "on"
    assert hass.states.get("select.test_camera_treat_size").state == "large"
    assert hass.states.get("select.test_camera_video_quality").state == "1080p"
    assert hass.states.get("sensor.test_camera_treat_toss_sound").state == "default"
    assert hass.states.get("sensor.test_camera_pan_position").state == "-94"
    for entity_id in ENTITIES:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state != "unavailable", entity_id
    # Same friendly-name prefix as the cloud entities: one device.
    assert (
        hass.states.get("button.test_camera_toss_treat").attributes["friendly_name"]
        == "Test Camera Toss treat"
    )


async def test_unreported_fields_are_unknown(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Fields the camera has not reported yet read as unknown, not as off."""
    mock_bridge.async_get_status.return_value = BridgeState(connected=True)
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    assert hass.states.get("switch.test_camera_camera").state == "unknown"
    assert hass.states.get("number.test_camera_speaker_volume").state == "unknown"
    assert hass.states.get("select.test_camera_night_vision").state == "unknown"


async def test_writes_go_through_bridge(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each control posts the matching setting and applies the state read back."""
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    mock_bridge.async_set.return_value = replace(
        BRIDGE_STATE, camera_on=False, volume=70, night_mode="off", auto_zoom=False
    )

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.test_camera_camera"}, blocking=True
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.test_camera_speaker_volume", "value": 70.4},
        blocking=True,
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.test_camera_night_vision", "option": "off"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.test_camera_auto_pet_tracking"},
        blocking=True,
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.test_camera_treat_size", "option": "small"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": "switch.test_camera_voice_control"},
        blocking=True,
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.test_camera_video_quality", "option": "720p"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": "switch.test_camera_on_off_schedule"},
        blocking=True,
    )
    assert [call.kwargs for call in mock_bridge.async_set.await_args_list] == [
        {"camera_on": False},
        {"volume": 70},
        {"night_mode": "off"},
        {"auto_tracking": True},
        {"treat_size": "small"},
        {"voice_control": False},
        {"quality": "720p"},
        {"schedule_enabled": False},
    ]
    assert hass.states.get("switch.test_camera_camera").state == "off"
    assert hass.states.get("number.test_camera_speaker_volume").state == "70"
    assert hass.states.get("select.test_camera_night_vision").state == "off"
    assert hass.states.get("switch.test_camera_auto_zoom").state == "off"


async def test_buttons(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Buttons call the bridge actions with the app's default pan angle."""
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    for key in ("pan_left", "pan_right", "toss_treat", "play_treat_sound"):
        await hass.services.async_call(
            "button", "press", {"entity_id": f"button.test_camera_{key}"}, blocking=True
        )
    assert [call.args for call in mock_bridge.async_pan.await_args_list] == [
        ("left", 60, 1.0),
        ("right", 60, 1.0),
    ]
    mock_bridge.async_toss.assert_awaited_once()
    mock_bridge.async_treat_sound.assert_awaited_once()


async def test_write_failure_is_translated(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A bridge error during a write or an action becomes a HomeAssistantError."""
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    mock_bridge.async_set.side_effect = FurboBridgeUnavailable("Bridge returned 503")
    mock_bridge.async_toss.side_effect = FurboBridgeUnavailable("Bridge returned 503")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": "switch.test_camera_camera"},
            blocking=True,
        )
    assert err.value.translation_key == "bridge_command_failed"
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.test_camera_toss_treat"},
            blocking=True,
        )
    assert err.value.translation_key == "bridge_command_failed"
    # The failed write did not touch the state.
    assert hass.states.get("switch.test_camera_camera").state == "on"


async def test_bridge_down_at_startup_does_not_block_setup(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An unreachable bridge loads the entry with unavailable bridge entities."""
    mock_bridge.async_get_status.side_effect = FurboBridgeUnavailable("down")
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_camera_subscription_days_left").state == "24"
    assert hass.states.get("switch.test_camera_camera").state == "unavailable"

    # It recovers on the next poll.
    mock_bridge.async_get_status.side_effect = None
    freezer.tick(BRIDGE_SCAN_INTERVAL + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("switch.test_camera_camera").state == "on"


async def test_bridge_without_p2p_session_is_unavailable(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A reachable bridge with no P2P session leaves the entities unavailable."""
    mock_bridge.async_get_status.return_value = replace(BRIDGE_STATE, connected=False)
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    for entity_id in ENTITIES:
        assert hass.states.get(entity_id).state == "unavailable", entity_id


async def test_bridge_serving_wrong_camera_is_unavailable(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A bridge reporting a different cloud device id is rejected, not trusted."""
    mock_bridge.async_get_status.return_value = replace(
        BRIDGE_STATE, device_id="9999999999999999"
    )
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    for entity_id in ENTITIES:
        assert hass.states.get(entity_id).state == "unavailable", entity_id


async def test_bridge_matching_device_id_is_trusted(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A bridge reporting the right device id drives the entities normally."""
    mock_bridge.async_get_status.return_value = replace(
        BRIDGE_STATE, device_id=c.DEVICE_ID
    )
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    assert hass.states.get("switch.test_camera_camera").state == "on"


async def test_discovered_addon_auto_creates_entities(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running Furbo Bridge add-on auto-creates the camera and its controls."""
    monkeypatch.setattr(
        "custom_components.furbo.async_discover_bridge",
        AsyncMock(
            return_value=DiscoveredBridge(
                slug="abc_furbo_bridge", host="abc-furbo-bridge", token="tok"
            )
        ),
    )

    # No options at all — everything comes from the discovered add-on.
    await setup_integration(hass, mock_config_entry)

    # The camera is created and streams from the add-on's RTSP URL, with the
    # derived RTSP password (not the raw token).
    assert hass.states.get("camera.test_camera") is not None
    source = await async_get_stream_source(hass, "camera.test_camera")
    assert source == f"rtsp://furbo:{rtsp_password('tok')}@abc-furbo-bridge:8554/furbo"
    # The bridge-backed controls are created too.
    assert hass.states.get("button.test_camera_toss_treat") is not None
    assert hass.states.get("switch.test_camera_camera").state == "on"
    assert hass.states.get("number.test_camera_speaker_volume").state == "40"


async def test_discovered_addon_not_auto_bound_with_multiple_cameras(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An add-on that cannot say which camera is which binds to neither.

    It publishes one stream under the plain name. With two cameras on the
    account there is no telling whose it is, and handing it to both shows the
    first camera's video under the other.
    """
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    second["DeviceName"] = "Second Camera"
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]
    monkeypatch.setattr(
        "custom_components.furbo.async_discover_bridge",
        AsyncMock(
            return_value=DiscoveredBridge(
                slug="abc_furbo_bridge", host="abc-furbo-bridge", token="tok"
            )
        ),
    )

    await setup_integration(hass, mock_config_entry)

    # Nothing was auto-bound: no bridge coordinators, no stream URLs, no
    # bridge-backed entities, and a warning tells the user why.
    runtime = mock_config_entry.runtime_data
    assert runtime.bridges == {}
    assert runtime.stream_urls == {}
    assert hass.states.get("button.test_camera_toss_treat") is None
    # No stream URL was bound, so no camera entity is created.
    assert hass.states.get("camera.test_camera") is None
    assert "2 cameras" in caplog.text


async def test_a_bridge_that_names_its_cameras_binds_all_of_them(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every camera gets its own stream from one add-on, with no configuring.

    This is what the multi-camera release was for, and what it did not do:
    the guard predated the add-on serving more than one camera, so an account
    with several got nothing bound at all and had to be set up by hand.
    """
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    second["DeviceName"] = "Second Camera"
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]
    monkeypatch.setattr(
        "custom_components.furbo.async_discover_bridge",
        AsyncMock(
            return_value=DiscoveredBridge(
                slug="abc_furbo_bridge",
                host="abc-furbo-bridge",
                token="tok",
                streams={
                    c.DEVICE_ID: f"furbo_{c.DEVICE_ID}",
                    "1788515097680000": "furbo_1788515097680000",
                },
            )
        ),
    )

    await setup_integration(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    assert set(runtime.bridges) == {c.DEVICE_ID, "1788515097680000"}
    auth = f"furbo:{rtsp_password('tok')}@abc-furbo-bridge:8554"
    # Each camera on its own stream: the whole point, and the thing that was
    # reported broken with three cameras all playing the first one's video.
    assert runtime.stream_urls == {
        c.DEVICE_ID: f"rtsp://{auth}/furbo_{c.DEVICE_ID}",
        "1788515097680000": f"rtsp://{auth}/furbo_1788515097680000",
    }
    assert len(set(runtime.stream_urls.values())) == 2


async def test_a_camera_the_bridge_does_not_serve_gets_no_stream(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A camera the add-on skips is left without video, and said so in the log.

    The add-on's device_id option can pin it to some of the account's cameras.
    The rest have no stream of their own, and the plain one is not theirs.
    """
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    second["DeviceName"] = "Second Camera"
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]
    monkeypatch.setattr(
        "custom_components.furbo.async_discover_bridge",
        AsyncMock(
            return_value=DiscoveredBridge(
                slug="abc_furbo_bridge",
                host="abc-furbo-bridge",
                token="tok",
                streams={c.DEVICE_ID: f"furbo_{c.DEVICE_ID}"},
            )
        ),
    )

    await setup_integration(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    assert set(runtime.stream_urls) == {c.DEVICE_ID}
    assert "1788515097680000" in caplog.text


async def test_explicit_bridge_still_binds_with_multiple_cameras(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit per-camera config is honoured even with multiple cameras."""
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    second["DeviceName"] = "Second Camera"
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]
    monkeypatch.setattr(
        "custom_components.furbo.async_discover_bridge",
        AsyncMock(
            return_value=DiscoveredBridge(
                slug="abc_furbo_bridge", host="abc-furbo-bridge", token="tok"
            )
        ),
    )

    # The first camera is mapped explicitly; the second is not.
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)

    runtime = mock_config_entry.runtime_data
    assert set(runtime.bridges) == {c.DEVICE_ID}
    assert hass.states.get("switch.test_camera_camera") is not None


async def test_a_bridge_that_answers_later_is_picked_up(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An add-on still starting up does not cost the cameras their video.

    Refusing to guess which camera is which is right, but on its own it left a
    multi-camera account with no video at all, for as long as it took someone
    to notice and reload the integration by hand. The add-on is usually just
    booting alongside Home Assistant.
    """
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    second["DeviceName"] = "Second Camera"
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]

    naming = DiscoveredBridge(
        slug="abc_furbo_bridge",
        host="abc-furbo-bridge",
        token="tok",
        streams={
            c.DEVICE_ID: f"furbo_{c.DEVICE_ID}",
            "1788515097680000": "furbo_1788515097680000",
        },
    )
    starting = DiscoveredBridge(
        slug="abc_furbo_bridge",
        host="abc-furbo-bridge",
        token="tok",
        camera_list_unavailable=True,
    )
    asked = 0

    async def _discover(_hass: HomeAssistant) -> DiscoveredBridge:
        nonlocal asked
        asked += 1
        return starting if asked == 1 else naming

    monkeypatch.setattr("custom_components.furbo.async_discover_bridge", _discover)

    await setup_integration(hass, mock_config_entry)

    # Nothing bound yet, and no guessed stream -- but the cloud side is fine.
    assert mock_config_entry.runtime_data.stream_urls == {}
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_camera_subscription_days_left").state == "24"

    # The add-on finishes starting and the next ask succeeds.
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    runtime = mock_config_entry.runtime_data
    auth = f"furbo:{rtsp_password('tok')}@abc-furbo-bridge:8554"
    assert runtime.stream_urls == {
        c.DEVICE_ID: f"rtsp://{auth}/furbo_{c.DEVICE_ID}",
        "1788515097680000": f"rtsp://{auth}/furbo_1788515097680000",
    }
    assert set(runtime.bridges) == {c.DEVICE_ID, "1788515097680000"}


async def test_an_older_bridge_is_not_asked_again(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 404 is a settled answer, so nothing keeps polling for a better one."""
    second = dict(c.DEVICE)
    second["Id"] = 1788515097680000
    mock_client.get_devices.return_value = [dict(c.DEVICE), second]
    asked = 0

    async def _discover(_hass: HomeAssistant) -> DiscoveredBridge:
        nonlocal asked
        asked += 1
        return DiscoveredBridge(
            slug="abc_furbo_bridge", host="abc-furbo-bridge", token="tok"
        )

    monkeypatch.setattr("custom_components.furbo.async_discover_bridge", _discover)
    await setup_integration(hass, mock_config_entry)
    assert asked == 1

    freezer.tick(timedelta(minutes=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert asked == 1


async def test_pan_step_time_is_sent_with_each_press(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """#32: a shorter time gives a finer step; it is kept here, per camera."""
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    entity_id = "number.test_camera_pan_step_time"
    assert hass.states.get(entity_id).state == "1.0"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 0.5}, blocking=True
    )
    assert hass.states.get(entity_id).state == "0.5"
    mock_bridge.async_set.assert_not_awaited()
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.test_camera_pan_left"}, blocking=True
    )
    assert mock_bridge.async_pan.await_args.args == ("left", 60, 0.5)


@pytest.mark.parametrize(("stored", "expected"), [(0.4, "0.4"), (5.0, "1.0")])
async def test_pan_step_time_survives_a_restart(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    stored: float,
    expected: str,
) -> None:
    """The last time set comes back; one out of range falls back to 1 s."""
    entity_id = "number.test_camera_pan_step_time"
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(entity_id, str(stored)),
                {
                    "native_value": stored,
                    "native_unit_of_measurement": "s",
                    "native_min_value": 0.2,
                    "native_max_value": 2.0,
                    "native_step": 0.1,
                },
            ),
        ),
    )
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    assert hass.states.get(entity_id).state == expected


@pytest.mark.parametrize(
    ("product", "position", "pan_time"),
    [
        ("FB0035", True, True),
        # The bridge times the Mini Cat's pan itself; its position still counts.
        ("MC0030", True, False),
        # Legacy cameras: the bridge refuses to pan them at all.
        ("FB001", False, False),
        ("FB002", False, False),
        ("FB0025", False, False),
        ("MC0010", False, False),
        # A product the bridge does not know, which it also treats as legacy.
        ("ZZ0099", False, False),
    ],
)
async def test_pan_entities_only_where_the_camera_can_pan(
    hass: HomeAssistant,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    product: str,
    position: bool,
    pan_time: bool,
) -> None:
    """A setting or reading that cannot do anything on a camera is not offered.

    The other bridge entities stay either way.
    """
    mock_client.get_devices.return_value = [dict(c.DEVICE, ProductId=product)]
    await setup_integration(hass, mock_config_entry, BRIDGE_OPTIONS)
    has = hass.states.get
    assert (has("sensor.test_camera_pan_position") is not None) is position
    assert (has("number.test_camera_pan_step_time") is not None) is pan_time
    assert has("number.test_camera_speaker_volume") is not None
    assert has("sensor.test_camera_treat_toss_sound") is not None


@pytest.mark.parametrize("product", ["FB001", "FB002", "FB0025", "MC0010", "ZZ0099"])
async def test_no_pan_buttons_on_a_camera_that_cannot_pan(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: AsyncMock,
    mock_bridge: AsyncMock,
    mock_config_entry: MockConfigEntry,
    product: str,
) -> None:
    """A camera the bridge will not pan gets no pan buttons.

    The entries an older version made are removed, not left unavailable.
    """
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, options=BRIDGE_OPTIONS)
    device_id = str(c.DEVICE["Id"])
    for key in ("pan_left", "pan_right"):
        entity_registry.async_get_or_create(
            "button",
            DOMAIN,
            f"{device_id}_{key}",
            config_entry=mock_config_entry,
            suggested_object_id=f"test_camera_{key}",
        )
    mock_client.get_devices.return_value = [dict(c.DEVICE, ProductId=product)]
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    for key in ("pan_left", "pan_right"):
        assert hass.states.get(f"button.test_camera_{key}") is None
        assert (
            entity_registry.async_get_entity_id("button", DOMAIN, f"{device_id}_{key}")
            is None
        )
    assert hass.states.get("button.test_camera_toss_treat") is not None
    assert hass.states.get("button.test_camera_play_treat_sound") is not None
