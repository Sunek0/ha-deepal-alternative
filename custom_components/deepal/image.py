"""Image platform for the Changan Deepal integration.

The API image is fetched inside the entity with a timeout shorter than the
Home Assistant image proxy deadline, so the bundled per-model asset can always
be served before the proxy gives up.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from homeassistant.components.image import (
    ImageContentTypeError,
    ImageEntity,
    infer_image_type,
    valid_image_content_type,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import DeepalDataUpdateCoordinator
from .entity import DeepalEntity
from .runtime_data import DeepalConfigEntry
from .model_assets import VehicleModelAssetManager

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).parent / "assets"
GENERIC_ASSET = ASSETS_DIR / "vehicle_generic.svg"
SVG_CONTENT_TYPE = "image/svg+xml"

# The Home Assistant image proxy cancels the fetch after 10 seconds
# (homeassistant.components.image.IMAGE_TIMEOUT). The base ImageEntity fetches
# a URL with the same 10 seconds, so a slow API image loses the race and the
# proxy answers "Unable to get image" before any fallback can run. The entity
# owns the fetch with a shorter budget instead; keep this below IMAGE_TIMEOUT.
API_IMAGE_TIMEOUT = 5.0

# Match the longest codes first so no model code is a prefix of another.
_MODEL_CODES = ("SL03", "S07", "L07", "S05")


def _normalize(value: str | None) -> str:
    """Upper-case alphanumerics of a vehicle name, for containment checks."""
    return "".join(
        character for character in (value or "").upper() if character.isalnum()
    )


def vehicle_image_asset(
    series_name: str | None = None,
    car_name: str | None = None,
    model_name: str | None = None,
) -> Path:
    """Return the bundled fallback asset for a vehicle model.

    The S05 Pro and Max share the same official render; per-trim art can be
    reintroduced here when available (the capability trim hint stays exposed in
    the diagnostics for that purpose). Unknown models fall back to the generic
    Deepal image, and models without a bundled render use a text placeholder.
    """
    normalized = " ".join(
        filter(
            None,
            (
                _normalize(series_name),
                _normalize(model_name),
                _normalize(car_name),
            ),
        )
    )

    model = next(
        (code for code in _MODEL_CODES if code in normalized),
        None,
    )
    if model is not None:
        return ASSETS_DIR / f"vehicle_{model.lower()}.svg"
    return GENERIC_ASSET


def _is_internal_address(value: str) -> bool:
    """Return whether an IP literal is not globally routable."""
    try:
        return not ip_address(value).is_global
    except ValueError:
        return False


def _is_local_hostname(host: str) -> bool:
    """Return whether a hostname names the local machine or network."""
    normalized = host.lower().rstrip(".")
    return (
        not normalized
        or normalized == "localhost"
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
    )


async def _async_host_is_public(
    hass: HomeAssistant,
    host: str,
    resolver: Any = None,
) -> bool:
    """Return whether a hostname is safe to fetch from this Home Assistant."""
    if not host:
        return False
    if _is_internal_address(host):
        return False
    if _is_local_hostname(host):
        return False
    try:
        if resolver is None:
            infos = await hass.async_add_executor_job(
                socket.getaddrinfo, host, 443, 0, socket.SOCK_STREAM
            )
        else:
            infos = await resolver(host)
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(
        not _is_internal_address(address) for address in addresses
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DeepalConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one vehicle image entity per configured vehicle."""
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data.coordinator

    if not coordinator.vehicles:
        _LOGGER.debug("Deepal vehicle image setup: no vehicles to add")
        return

    _LOGGER.debug(
        "Deepal vehicle image setup: adding %s entities", len(coordinator.vehicles)
    )
    async_add_entities(
        DeepalVehicleImage(coordinator, vehicle) for vehicle in coordinator.vehicles
    )


class DeepalVehicleImage(DeepalEntity, ImageEntity):
    """Vehicle photo with a bundled per-model fallback.

    The image URL returned by the API wins when it loads; otherwise the entity
    serves a bundled SVG selected from the model, so the picture on the device
    page always exists and the image proxy never ends in "Unable to get image".
    """

    _attr_has_entity_name = True
    _attr_translation_key = "vehicle_image"
    _unrecorded_attributes = frozenset({"model_assets_base"})

    def __init__(
        self, coordinator: DeepalDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the vehicle image entity."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"deepal_{vehicle.car_id}_vehicle_image"
        ImageEntity.__init__(self, coordinator.hass, verify_ssl=True)
        self._asset_cache: dict[Path, bytes] = {}
        self._api_image: bytes | None = None
        self._model_assets: VehicleModelAssetManager | None = getattr(
            coordinator, "model_assets", None
        )
        if self._model_assets is not None:
            self._model_assets.add_listener(self._model_assets_updated)
        self._api_fetch_done = not bool(vehicle.thumbnail_url)
        # Concurrent image requests share one fetch: a waiter finds it done.
        self._api_fetch_lock = asyncio.Lock()
        self._api_fetch_url = vehicle.thumbnail_url
        # The state must never be None: the bundled asset (or a successful API
        # fetch) always has a known "last updated" time.
        self._attr_image_last_updated = datetime.now(UTC)
        if self._api_fetch_done:
            self._attr_content_type = SVG_CONTENT_TYPE

    @property
    def available(self) -> bool:
        """Return True: the bundled asset is always available."""
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the official layered pack so the card can discover it."""
        manager = self._model_assets
        status = manager.status(self._car_id) if manager is not None else None
        if status is None:
            return {}
        return {
            "model_assets_base": status.base_url,
            "model_assets_categories": list(status.categories),
            "model_assets_md5": status.md5,
        }

    def _model_assets_updated(self) -> None:
        """Repaint the entity when the background pack download finishes."""
        if getattr(self, "hass", None) is not None and getattr(self, "entity_id", None):
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Stop listening to the model-asset manager."""
        if self._model_assets is not None:
            self._model_assets.remove_listener(self._model_assets_updated)
            self._model_assets = None
        await super().async_will_remove_from_hass()

    @property
    def image_url(self) -> str | None:
        """Return the API image URL, when the vehicle list provides one."""
        return self.current_vehicle.thumbnail_url

    @property
    def image_last_updated(self) -> datetime | None:
        """Return the report time used to refresh the image cache."""
        condition = self.coordinator.data.get(self._car_id)
        if condition is not None and condition.last_updated_timestamp is not None:
            return datetime.fromtimestamp(
                condition.last_updated_timestamp, tz=UTC
            )
        return self._attr_image_last_updated

    def _asset_path(self) -> Path:
        """Return the bundled asset for this vehicle."""
        vehicle = self.current_vehicle
        return vehicle_image_asset(
            vehicle.series_name,
            vehicle.car_name,
            model_name=vehicle.model_name,
        )

    async def _async_fetch_api_image(self, url: str | None) -> None:
        """Fetch the API image once, with a shorter timeout than the proxy's.

        Only `https` URLs are fetched and redirects are not followed, so the
        account payload cannot point the shared Home Assistant client at a
        local or plain-http address. Any failure is non-fatal: the bundled
        asset covers it and the fetch is not retried for this entity, so a
        slow or dead URL never costs every image request the whole timeout.
        """
        self._api_fetch_done = True
        if not url:
            return
        parsed = urlsplit(url)
        if parsed.scheme != "https":
            _LOGGER.debug(
                "Deepal vehicle image URL for %s is not https; using the "
                "bundled asset",
                self._car_id,
            )
            return
        if not await _async_host_is_public(self.hass, parsed.hostname or ""):
            _LOGGER.debug(
                "Deepal vehicle image URL for %s points to a local or internal "
                "host; using the bundled asset",
                self._car_id,
            )
            return

        try:
            response = await self._client.get(
                url,
                timeout=API_IMAGE_TIMEOUT,
                follow_redirects=False,
            )
            response.raise_for_status()
            content_type = valid_image_content_type(
                response.headers.get("content-type")
                or infer_image_type(response.content)
            )
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            ImageContentTypeError,
            ValueError,
        ) as err:
            _LOGGER.debug(
                "Deepal vehicle image fetch failed for %s: %s", self._car_id, err
            )
            return

        # Trust the declared type only when the body really is a known image:
        # an HTML error page with an image content type would otherwise be
        # served as a picture and show as a broken image in the frontend. The
        # type exposed is the one detected from the magic bytes, so parameters
        # such as ";charset=utf-8" (which Changan's CDN sends and aiohttp
        # rejects in web.Response) never reach the image proxy.
        detected_type = infer_image_type(response.content)
        if detected_type is None:
            _LOGGER.debug(
                "Deepal vehicle image for %s is not a recognised image (%s bytes, "
                "declared %s); using the bundled asset",
                self._car_id,
                len(response.content),
                content_type,
            )
            return

        self._api_image = response.content
        self._attr_content_type = detected_type
        _LOGGER.debug(
            "Deepal vehicle image loaded from the API for %s", self._car_id
        )

    async def _asset_bytes(self, path: Path) -> bytes | None:
        """Return the bundled asset bytes, reading them once per entity.

        Falls back to the generic asset when the model render is missing, and
        logs a clear error when the assets were not deployed at all.
        """
        for candidate in dict.fromkeys((path, GENERIC_ASSET)):
            if candidate not in self._asset_cache:
                if not await self.hass.async_add_executor_job(candidate.is_file):
                    continue
                self._asset_cache[candidate] = (
                    await self.hass.async_add_executor_job(candidate.read_bytes)
                )
            return self._asset_cache[candidate]

        _LOGGER.error(
            "Deepal vehicle image assets are missing (%s); reinstall the "
            "integration so the assets directory is deployed",
            path,
        )
        return None

    async def async_image(self) -> bytes | None:
        """Return the API image bytes, or the bundled fallback.

        A missing, slow, unreachable or non-image API response must never leave
        the entity without a picture, because the Home Assistant image proxy
        cancels the request when the entity takes too long.
        """
        async with self._api_fetch_lock:
            url = self.image_url
            if url != self._api_fetch_url:
                # The account reported a new picture: fetch it again.
                self._api_fetch_url = url
                self._api_image = None
                self._api_fetch_done = not bool(url)
            if not self._api_fetch_done:
                await self._async_fetch_api_image(url)

        if self._api_image is not None:
            return self._api_image

        self._attr_content_type = SVG_CONTENT_TYPE
        asset = self._asset_path()
        _LOGGER.debug(
            "Deepal vehicle image for %s served from the bundled asset (%s)",
            self._car_id,
            asset.name,
        )
        return await self._asset_bytes(asset)
