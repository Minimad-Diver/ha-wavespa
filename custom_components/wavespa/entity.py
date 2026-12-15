"""Home Assistant entity descriptions."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import WavespaConfigEntry, WavespaUpdateCoordinator, device_info_for
from .wavespa.model import WavespaDevice, WavespaDeviceStatus


@callback
def async_add_device_entities(
    config_entry: WavespaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build: Callable[[str, WavespaDevice], Iterable[Entity]],
) -> None:
    """Add a platform's entities for every spa, including ones bound later.

    Each platform supplies `build`, which returns the entities for one spa.
    It runs now for the spas already known, and again whenever a coordinator
    update brings a newly bound spa, so adding a spa to the account no longer
    needs the integration to be reloaded.
    """
    coordinator = config_entry.runtime_data
    known: set[str] = set()

    @callback
    def _async_add_new_devices() -> None:
        devices = coordinator.api.devices
        new_ids = [device_id for device_id in devices if device_id not in known]
        if not new_ids:
            return

        known.update(new_ids)
        entities = [
            entity
            for device_id in new_ids
            for entity in build(device_id, devices[device_id])
        ]
        if entities:
            async_add_entities(entities)

    _async_add_new_devices()
    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_new_devices))


class WavespaEntity(CoordinatorEntity[WavespaUpdateCoordinator]):
    """Wavespa base entity type."""

    # Entity names are relative to the device, so Home Assistant composes the
    # displayed name as "<spa alias> <entity name>". This also keeps entity IDs
    # distinct when more than one spa is set up.
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WavespaUpdateCoordinator,
        config_entry: ConfigEntry,
        device_id: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.config_entry = config_entry
        self.device_id = device_id
        # Home Assistant reads device info once, when the entity is added, so
        # it is set here rather than computed on access. The coordinator keeps
        # names and firmware versions current in the registry afterwards.
        self._attr_device_info = device_info_for(
            device_id, coordinator.api.devices.get(device_id)
        )

    @property
    def wavespa_device(self) -> WavespaDevice | None:
        """Get status data for the spa providing this entity."""
        device: WavespaDevice | None = self.coordinator.api.devices.get(self.device_id)
        return device

    @property
    def status(self) -> WavespaDeviceStatus | None:
        """Get status data for the spa providing this entity."""
        status: WavespaDeviceStatus | None = self.coordinator.data.devices.get(
            self.device_id
        )
        return status

    @property
    def available(self) -> bool:
        """Return True if entity is available.

        is_online is trusted. It was previously ignored here, because on the
        polling-only integration it frequently read false for a spa that was
        working and controllable from the app - the API kept serving state
        regardless, so honouring the flag made entities vanish for no reason.

        With the WebSocket connected the flag is reported directly by the
        server as it changes, rather than inferred from whatever a bindings
        poll happened to catch, and it is reliable. Reporting unavailable is
        also the honest answer: when the spa is off the network the cached
        attributes are stale, and showing them as live state is worse than
        showing nothing.

        A failed cloud poll on its own is not enough to blank an entity. If a
        push transport is connected we are still in touch with the spa, and
        its state is as current as it ever is - a LAN session proves that
        directly, since it pings every few seconds and the device hangs up if
        we stop. Without this, an internet outage made every entity vanish
        while the integration sat on the same network as the spa receiving
        perfectly good state from it.

        The connectivity binary sensor deliberately overrides this - it has to
        stay available in order to report that the spa is offline.
        """
        device = self.wavespa_device
        in_touch = self.coordinator.last_update_success or (
            self.coordinator.has_live_push(self.device_id)
        )
        return in_touch and device is not None and device.is_online
