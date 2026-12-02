"""Locate the Furbo Bridge add-on through the Supervisor.

When Home Assistant runs under the Supervisor (Home Assistant OS or
Supervised) and the Furbo Bridge add-on is installed, the integration can read
the add-on's hostname and its configured API token straight from the
Supervisor, so the options flow can offer the bridge and stream URLs already
filled in instead of asking the user to type them.

Everything here fails soft: with no Supervisor, no add-on, or any error, it
returns ``None`` and the flow falls back to manual entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import logging
from urllib.parse import urlsplit

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.hassio import is_hassio

_LOGGER = logging.getLogger(__name__)

# The add-on's slug is "<repository>_furbo_bridge" (e.g. "local_furbo_bridge"
# or "abc12345_furbo_bridge"), so match on the suffix.
ADDON_SLUG_SUFFIX = "furbo_bridge"
BRIDGE_PORT = 8791
RTSP_PORT = 8554
# The add-on protects RTSP with a username and a password DERIVED from the
# api_token (never the token itself), so a leaked stream URL cannot drive the
# control API. Keep this derivation in step with furbo-bridge/run.sh.
RTSP_USERNAME = "furbo"
# The stream a bridge publishes for its first (or only) camera. Cameras beyond
# the first have a stream of their own, which the add-on names in /api/cameras.
LEGACY_STREAM = "furbo"
_RTSP_SECRET_PREFIX = "furbo-rtsp:"
_TIMEOUT = aiohttp.ClientTimeout(total=10)


def rtsp_password(token: str) -> str:
    """Derive the RTSP password from the API token (must match run.sh)."""
    digest = hashlib.sha256(f"{_RTSP_SECRET_PREFIX}{token}".encode()).hexdigest()
    return digest[:32]


@dataclass(slots=True, frozen=True)
class DiscoveredBridge:
    """A Furbo Bridge add-on found through the Supervisor."""

    slug: str
    host: str
    token: str | None
    # Cloud device id -> go2rtc stream name, as the add-on reports it. Empty
    # for an add-on that predates multiple cameras: the only stream we can
    # name is then the single one it publishes.
    streams: Mapping[str, str] = field(default_factory=dict)
    # True when the list could not be read at all, rather than read and found
    # to be absent. The bridge may well name its cameras once it is up, so a
    # caller that needed the names should ask again instead of giving up.
    camera_list_unavailable: bool = False

    @property
    def bridge_url(self) -> str:
        """The add-on's HTTP API base URL."""
        return f"http://{self.host}:{BRIDGE_PORT}"

    def _rtsp_url(self, name: str) -> str:
        """Build one go2rtc stream URL, with credentials when the token is set."""
        auth = f"{RTSP_USERNAME}:{rtsp_password(self.token)}@" if self.token else ""
        return f"rtsp://{auth}{self.host}:{RTSP_PORT}/{name}"

    def stream_url_for(
        self, device_id: str | None = None, *, sole_camera: bool = False
    ) -> str | None:
        """One camera's go2rtc RTSP URL, or None when it cannot be named.

        The add-on requires RTSP authentication for non-loopback clients, so a
        credential derived from the token (not the token itself) is carried as
        the RTSP password.

        A bridge that lists its cameras settles this outright. One that does
        not (too old for `/api/cameras`, or unreachable when we asked)
        publishes a single stream under the plain name, which is this camera's
        only when it is the account's only camera -- hence ``sole_camera``.
        Guessing otherwise is how three cameras end up sharing one feed:
        the name resolves, the URL works, and every camera plays the first.
        """
        name = self.streams.get(device_id) if device_id else None
        if name is None:
            if self.streams or not sole_camera:
                return None
            name = LEGACY_STREAM
        return self._rtsp_url(name)

    @property
    def names_cameras(self) -> bool:
        """Whether this bridge told us which stream belongs to which camera."""
        return bool(self.streams)

    @property
    def stream_url(self) -> str:
        """The plain stream every bridge publishes for its first camera."""
        return self._rtsp_url(LEGACY_STREAM)


async def _stream_names(
    session: aiohttp.ClientSession, base_url: str, token: str | None
) -> dict[str, str] | None:
    """Ask the add-on which stream belongs to which camera.

    Returns None when the question could not be put -- the add-on was starting,
    slow, or briefly unreachable -- which is worth asking again later. An
    add-on too old to have the endpoint answers 404, which is a settled answer
    and returns an empty mapping: it publishes the one stream and no more.

    The two used to be indistinguishable, so a moment's unavailability during
    setup looked permanent and left a multi-camera account with no video at
    all until someone reloaded the integration by hand.
    """
    if not token:
        return {}
    try:
        async with session.get(
            f"{base_url}/api/cameras",
            headers={"Authorization": f"Bearer {token}"},
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status in (404, 405):
                return {}
            if resp.status != 200:
                _LOGGER.debug("Furbo Bridge camera list: HTTP %s", resp.status)
                return None
            body = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Furbo Bridge camera list unavailable: %s", err)
        return None
    cameras = body.get("cameras") if isinstance(body, dict) else None
    if not isinstance(cameras, list):
        return {}
    return {
        str(c["device_id"]): str(c["stream"])
        for c in cameras
        if isinstance(c, dict) and c.get("device_id") and c.get("stream")
    }


async def async_discover_bridge(hass: HomeAssistant) -> DiscoveredBridge | None:
    """Return the Furbo Bridge add-on's connection details, or None.

    Prefers a started add-on; falls back to an installed-but-stopped one so the
    URLs can still be offered.

    Asks through Home Assistant's own Supervisor client. Calling the Supervisor
    directly with SUPERVISOR_TOKEN raised a repair in Home Assistant, and that
    route stops working in 2027.6.
    """
    if not is_hassio(hass):
        return None
    # Imported here so an install without the Supervisor never loads it.
    from aiohasupervisor import SupervisorError  # noqa: PLC0415
    from aiohasupervisor.models import AddonState  # noqa: PLC0415
    from homeassistant.components.hassio import get_supervisor_client  # noqa: PLC0415

    # The client reports a failed request as SupervisorError, but a response it
    # cannot decode escapes as something else: ValueError for malformed JSON or
    # a malformed entry, LookupError for a missing field. Discovery only fills
    # in suggestions and runs on every setup, so none of them may stop Furbo
    # from loading.
    unanswered = (SupervisorError, ValueError, LookupError)
    client = get_supervisor_client(hass)
    try:
        addons = await client.addons.list()
    except unanswered as err:
        _LOGGER.debug("Furbo Bridge add-on discovery failed: %s", err)
        return None
    candidates = [a for a in addons if a.slug.endswith(ADDON_SLUG_SUFFIX)]
    if not candidates:
        return None
    chosen = next(
        (a for a in candidates if a.state == AddonState.STARTED), candidates[0]
    )
    slug = chosen.slug
    # The add-on is reachable on the Supervisor network by its hostname. If
    # its details cannot be read, the slug-derived name still finds it; only
    # the token is lost, and the user can type that.
    host = slug.replace("_", "-")
    api_token: str | None = None
    try:
        info = await client.addons.addon_info(slug)
    except unanswered as err:
        _LOGGER.debug("Furbo Bridge add-on details unavailable: %s", err)
    else:
        host = info.hostname or host
        value = (info.options or {}).get("api_token")
        api_token = value if isinstance(value, str) and value else None
    session = async_get_clientsession(hass)
    streams = await _stream_names(session, f"http://{host}:{BRIDGE_PORT}", api_token)
    return DiscoveredBridge(
        slug=slug,
        host=host,
        token=api_token,
        streams=streams or {},
        camera_list_unavailable=streams is None,
    )


async def async_manual_bridge(
    hass: HomeAssistant, bridge_url: str, token: str
) -> DiscoveredBridge | None:
    """Describe a bridge the user typed in, the way discovery describes one.

    For Home Assistant Container or Core, where there is no Supervisor to ask
    (issue #10). The stream URL needs the RTSP password, which is derived from
    the token and so is not something anyone should have to work out by hand.

    Only a bridge that answers is described. One that does not would fall
    back to the plain stream name, and a hand-typed URL that cannot be reached
    is no evidence of which camera that stream shows. The RTSP host is taken
    to be the bridge's own host on the add-on's port: this fills in a form
    field the user can still change, so a bridge behind some other mapping
    costs an edit, not a wrong camera.
    """
    try:
        host = urlsplit(bridge_url).hostname
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    session = async_get_clientsession(hass)
    streams = await _stream_names(session, bridge_url.rstrip("/"), token)
    if streams is None:
        return None
    return DiscoveredBridge(slug="", host=host, token=token, streams=streams)
