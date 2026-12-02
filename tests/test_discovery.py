"""Supervisor add-on discovery for the Furbo Bridge."""

from __future__ import annotations

import dataclasses
import hashlib

from aiohasupervisor import SupervisorConnectionError, SupervisorNotFoundError
from aiohasupervisor.models import InstalledAddon, InstalledAddonComplete
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.furbo.discovery import (
    DiscoveredBridge,
    async_discover_bridge,
    async_manual_bridge,
    rtsp_password,
)

from .conftest import FakeSupervisor

CAMERAS_URL = "http://abc123-furbo-bridge:8791/api/cameras"


def test_discovery_reads_fields_the_supervisor_client_has() -> None:
    """The fields discovery reads exist on the installed client's models.

    The other tests use a stand-in client, so this is what catches a field
    being renamed between aiohasupervisor releases; it runs on both lanes.
    """
    listed = {f.name for f in dataclasses.fields(InstalledAddon)}
    detailed = {f.name for f in dataclasses.fields(InstalledAddonComplete)}
    assert {"slug", "state"} <= listed
    assert {"hostname", "options"} <= detailed


async def test_without_the_supervisor_discovery_does_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Container or Core there is no Supervisor, so nothing is asked.

    A SUPERVISOR_TOKEN in the environment no longer counts: the hassio
    integration being loaded does.
    """
    monkeypatch.setenv("SUPERVISOR_TOKEN", "t")

    def no_client(_hass: HomeAssistant) -> None:
        raise AssertionError("asked for a Supervisor client off the Supervisor")

    monkeypatch.setattr(
        "homeassistant.components.hassio.get_supervisor_client", no_client
    )
    assert await async_discover_bridge(hass) is None


async def test_discovers_started_addon_with_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """A started add-on yields its host, URLs and configured token."""
    supervisor.add("other_addon")
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s3cret"},
    )
    aioclient_mock.get(CAMERAS_URL, json={"primary": "1", "cameras": []})

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.slug == "abc123_furbo_bridge"
    assert found.host == "abc123-furbo-bridge"
    assert found.token == "s3cret"
    assert found.bridge_url == "http://abc123-furbo-bridge:8791"
    # The RTSP password is derived from the token (not the token itself), so the
    # raw token never appears in the stream URL.
    expected = f"rtsp://furbo:{rtsp_password('s3cret')}@abc123-furbo-bridge:8554/furbo"
    assert found.stream_url == expected
    assert "s3cret" not in found.stream_url
    # Only the bridge itself was called over HTTP: the Supervisor went through
    # Home Assistant's client.
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [CAMERAS_URL]


async def test_prefers_started_over_stopped(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """A started add-on is chosen ahead of a stopped one; missing token is None."""
    supervisor.add("zzz_furbo_bridge", "stopped", hostname="z")
    supervisor.add("abc123_furbo_bridge", hostname="h", options={})

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.slug == "abc123_furbo_bridge"
    assert found.token is None
    # With no token the stream URL carries no credentials.
    assert found.stream_url == "rtsp://h:8554/furbo"


async def test_a_stopped_addon_is_still_offered(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """With nothing started, an installed add-on still fills in the URLs."""
    supervisor.add("abc123_furbo_bridge", "stopped", hostname="h")
    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.slug == "abc123_furbo_bridge"


def test_rtsp_password_is_derived_not_the_token() -> None:
    """The RTSP password is a hash of the token, matching run.sh's algorithm."""
    token = "a/b@c:d"  # a test value, not a real secret
    expected = hashlib.sha256(f"furbo-rtsp:{token}".encode()).hexdigest()[:32]
    assert rtsp_password(token) == expected
    # 32 hex chars: safe to drop straight into a URL, and one-way from the token.
    assert len(expected) == 32
    assert token not in DiscoveredBridge(slug="s", host="h", token=token).stream_url


async def test_no_matching_addon_returns_none(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """No Furbo Bridge add-on installed means no discovery."""
    supervisor.add("mosquitto")
    assert await async_discover_bridge(hass) is None


async def test_falls_back_to_slug_host_when_info_missing(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """When the details cannot be read, the host is derived from the slug."""
    supervisor.add("abc123_furbo_bridge")
    supervisor.info_error = SupervisorNotFoundError("gone")

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.host == "abc123-furbo-bridge"
    assert found.token is None


async def test_supervisor_error_returns_none(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """A Supervisor error is swallowed and discovery returns None."""
    supervisor.list_error = SupervisorConnectionError("unreachable")
    assert await async_discover_bridge(hass) is None


async def test_each_camera_gets_its_own_stream(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """With several cameras the add-on names a stream for each."""
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s3cret"},
    )
    aioclient_mock.get(
        CAMERAS_URL,
        json={
            "primary": "111",
            "cameras": [
                {"device_id": "111", "stream": "furbo_111"},
                {"device_id": "222", "stream": "furbo_222"},
            ],
        },
    )

    found = await async_discover_bridge(hass)
    assert found is not None
    auth = f"furbo:{rtsp_password('s3cret')}@abc123-furbo-bridge:8554"
    assert found.stream_url_for("111") == f"rtsp://{auth}/furbo_111"
    assert found.stream_url_for("222") == f"rtsp://{auth}/furbo_222"
    # A camera this bridge does not serve gets no URL at all. The plain stream
    # would resolve and play camera 111, which looks exactly like it working.
    assert found.stream_url_for("999") is None
    assert found.stream_url_for("999", sole_camera=True) is None


async def test_older_addon_without_a_camera_list(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """An add-on that predates multiple cameras has no such endpoint.

    Its single stream is the right one for a single-camera account, so
    updating the integration ahead of the add-on keeps that setup working. It
    is not the right one for any camera of an account that has several.
    """
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s"},
    )
    aioclient_mock.get(CAMERAS_URL, status=404)

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.streams == {}
    assert found.names_cameras is False
    # A settled answer: this add-on has no such endpoint, so asking again
    # would only ever get the same 404.
    assert found.camera_list_unavailable is False
    sole = found.stream_url_for("111", sole_camera=True)
    assert sole is not None
    assert sole.endswith("/furbo")
    # With more than one camera on the account, that stream belongs to
    # whichever the add-on serves, and naming it here would cross the feeds.
    assert found.stream_url_for("111") is None


async def test_unreachable_camera_list_falls_back(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """A bridge that cannot be reached still yields usable URLs.

    Discovery only fills in suggestions, so a stopped or slow add-on must not
    stop the options flow from offering something sensible.
    """
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s"},
    )
    aioclient_mock.get(CAMERAS_URL, exc=TimeoutError())

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.streams == {}
    # This is what issue #1 hit: the camera list was unreadable at setup, so
    # every camera was offered the same plain stream and all played the first.
    assert found.stream_url_for("111") is None
    assert found.stream_url_for("222") is None
    # And it is worth asking again: the add-on may simply have been starting.
    assert found.camera_list_unavailable is True


async def test_a_malformed_camera_list_is_ignored(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """Entries without a device id or stream name are dropped, not guessed at."""
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s"},
    )
    aioclient_mock.get(
        CAMERAS_URL,
        json={
            "cameras": [
                {"device_id": "1", "stream": "furbo_1"},
                {"stream": "no device id"},
                "junk",
            ]
        },
    )

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.streams == {"1": "furbo_1"}


async def test_camera_list_that_is_not_a_document(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """A body that is not a camera list yields no streams rather than raising."""
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s"},
    )
    aioclient_mock.get(CAMERAS_URL, json=["not", "a", "document"])

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.streams == {}


async def test_a_failing_camera_list_is_worth_asking_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    supervisor: FakeSupervisor,
) -> None:
    """A server error from the add-on is not the same as it being too old."""
    supervisor.add(
        "abc123_furbo_bridge",
        hostname="abc123-furbo-bridge",
        options={"api_token": "s"},
    )
    aioclient_mock.get(CAMERAS_URL, status=503)

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.streams == {}
    assert found.camera_list_unavailable is True


async def test_a_bridge_typed_in_by_hand_names_its_stream(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Issue #10: no Supervisor, so the user typed the bridge URL and token.

    The stream URL needs a password derived from the token, which nobody
    should have to compute by hand. The bridge is asked on the port the user
    gave, not the add-on's default, since a container can publish it anywhere.
    """
    aioclient_mock.get(
        "http://192.168.1.20:9000/api/cameras",
        json={"cameras": [{"device_id": "cam-1", "stream": "furbo_cam-1"}]},
    )
    bridge = await async_manual_bridge(hass, "http://192.168.1.20:9000/", "s3cret")
    assert bridge is not None
    assert bridge.stream_url_for("cam-1") == (
        f"rtsp://furbo:{rtsp_password('s3cret')}@192.168.1.20:8554/furbo_cam-1"
    )
    _method, url, _data, headers = aioclient_mock.mock_calls[0]
    # The mocker matches on host and path only, so the port is checked here.
    assert url.port == 9000
    assert headers == {"Authorization": "Bearer s3cret"}


async def test_a_bridge_typed_in_by_hand_that_does_not_answer_offers_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Unreachable is not evidence of which camera the plain stream shows."""
    aioclient_mock.get("http://bridge.local:8791/api/cameras", exc=TimeoutError())
    assert await async_manual_bridge(hass, "http://bridge.local:8791", "s3cret") is None


@pytest.mark.parametrize("url", ["not a url", "http://", "http://[::1"])
async def test_a_bridge_url_with_no_host_offers_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, url: str
) -> None:
    assert await async_manual_bridge(hass, url, "s3cret") is None
    assert aioclient_mock.call_count == 0


async def test_an_ipv6_bridge_keeps_its_brackets(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(
        "http://[fd00::20]:8791/api/cameras",
        json={"cameras": [{"device_id": "cam-1", "stream": "furbo_cam-1"}]},
    )
    bridge = await async_manual_bridge(hass, "http://[fd00::20]:8791", "s3cret")
    assert bridge is not None
    url = bridge.stream_url_for("cam-1")
    assert url is not None
    assert url.endswith("@[fd00::20]:8554/furbo_cam-1")


ADDONS_URL = "http://supervisor/addons"
INFO_URL = "http://supervisor/addons/abc123_furbo_bridge/info"
# The client refuses a response without this before decoding it, which would
# make a malformed body fail the way any refused request does.
JSON = {"Content-Type": "application/json"}


def _listed(**entry: object) -> dict[str, object]:
    """Build an add-on list entry as the Supervisor sends it, with every field."""
    return {
        "advanced": False,
        "available": True,
        "build": False,
        "description": "Furbo P2P bridge",
        "detached": False,
        "homeassistant": None,
        "icon": False,
        "logo": False,
        "name": "Furbo Bridge",
        "repository": "abc123",
        "slug": "abc123_furbo_bridge",
        "stage": "stable",
        "state": "started",
        "update_available": False,
        "url": None,
        "version": "1.3.14",
        "version_latest": "1.3.14",
        **entry,
    }


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("<<not json>>", id="malformed JSON"),
        pytest.param(
            '{"result": "ok", "data": {"addons": [{"slug": "abc123_furbo_bridge"}]}}',
            id="entry missing fields",
        ),
    ],
)
async def test_an_add_on_list_the_client_cannot_read_finds_nothing(
    hass: HomeAssistant, real_supervisor: AiohttpClientMocker, body: str
) -> None:
    """The real client raises these as decoding errors, not SupervisorError.

    They escaped discovery, which runs on every setup, and Furbo failed to
    load because of a suggestion it did not need.
    """
    real_supervisor.get(ADDONS_URL, text=body, headers=JSON)
    assert await async_discover_bridge(hass) is None


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("{", id="malformed JSON"),
        pytest.param(
            '{"result": "ok", "data": {"hostname": "h", "options": {}}}',
            id="details missing fields",
        ),
    ],
)
async def test_add_on_details_the_client_cannot_read_fall_back(
    hass: HomeAssistant, real_supervisor: AiohttpClientMocker, body: str
) -> None:
    """Unreadable details still leave the add-on found by its slug."""
    real_supervisor.get(
        ADDONS_URL,
        json={"result": "ok", "data": {"addons": [_listed()]}},
        headers=JSON,
    )
    real_supervisor.get(INFO_URL, text=body, headers=JSON)
    real_supervisor.get(CAMERAS_URL, status=404)

    found = await async_discover_bridge(hass)
    assert found is not None
    assert found.host == "abc123-furbo-bridge"
    assert found.token is None
