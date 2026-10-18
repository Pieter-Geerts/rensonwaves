"""Fan platform for Renson WAVES integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import RensonWavesCoordinator
from . import DOMAIN

_LOGGER = logging.getLogger(__name__)
CONF_FAN_ROOM = "fan_room"
FAN_ROOM_AUTO = "auto"
CONF_BOOST_TIMEOUT = "boost_timeout"
DEFAULT_BOOST_TIMEOUT = 900


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up fan entities."""
    coordinator: RensonWavesCoordinator = hass.data[DOMAIN][entry.entry_id]
    
    entities = []
    room_fans: dict[str, list[str]] = {}

    # Get actuator data from coordinator
    if coordinator.data:
        actuators = coordinator.data.get("actuator", {})

        for actuator_id, actuator_data in actuators.items():
            if not isinstance(actuator_data, dict):
                continue
            if actuator_data.get("type") == "ventilation fan":
                entities.append(
                    VentilationFan(coordinator, entry, actuator_id, actuator_data)
                )
                room = actuator_data.get("room", actuator_id)
                if isinstance(room, (list, tuple)):
                    room = room[0] if room else actuator_id
                room_fans.setdefault(str(room), []).append(str(actuator_id))

    for room, actuator_ids in room_fans.items():
        if len(actuator_ids) > 1:
            _LOGGER.warning(
                "WAVES device reports multiple fans (%s) for room %s; "
                "room boost cannot control them independently",
                ", ".join(actuator_ids),
                room,
            )

    async_add_entities(entities)


class VentilationFan(CoordinatorEntity, FanEntity):
    """Ventilation fan entity."""

    _attr_has_entity_name = True

    _attr_supported_features = FanEntityFeature.SET_SPEED

    def __init__(
        self,
        coordinator: RensonWavesCoordinator,
        entry: ConfigEntry,
        actuator_id: str,
        actuator_data: dict[str, Any],
    ) -> None:
        """Initialize fan."""
        super().__init__(coordinator)
        self._entry = entry
        self.actuator_id = actuator_id
        self.actuator_data = actuator_data
        serial = str(entry.data.get("serial", entry.entry_id))
        self._attr_unique_id = f"{serial}_fan_{actuator_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=entry.title,
            manufacturer="Renson",
            model="WAVES",
        )
        self._attr_name = actuator_data.get("name", f"fan_{actuator_id}")

    @property
    def is_on(self) -> bool:
        """Return true if fan is on."""
        actuators = self.coordinator.data.get("actuator", {})
        actuator = actuators.get(self.actuator_id, {})
        params = actuator.get("parameter", {})
        pwm = params.get("pwm", {}).get("value", 0)
        return pwm > 0

    @property
    def percentage(self) -> int | None:
        """Return current percentage.

        Device-reported pwm is a static config value, not the live duty cycle.
        The actual speed is derived from flow_rate / nominal (0-200% on device),
        then rescaled to HA's 0-100 range.
        """
        actuators = self.coordinator.data.get("actuator", {})
        actuator = actuators.get(self.actuator_id, {})
        params = actuator.get("parameter", {})
        flow_rate = params.get("flow_rate", {}).get("value")
        nominal = self.coordinator.data.get("decision_room", {}).get("nominal")

        if flow_rate is None or nominal in (None, 0):
            return None

        try:
            device_pct = float(flow_rate) / float(nominal) * 100.0
            ha_pct = device_pct / 2.0
        except (TypeError, ValueError, ZeroDivisionError):
            return None

        return max(0, min(100, int(round(ha_pct))))

    async def async_added_to_hass(self) -> None:
        """Log entity support on add for debugging."""
        await super().async_added_to_hass()
        _LOGGER.debug(
            "VentilationFan added: entity_id=%s supported_features=%s",
            self.entity_id,
            self.supported_features,
        )

    def _resolve_room_identifier(self) -> str:
        """Resolve room identifier used by room boost endpoint."""
        selected_room = self._entry.options.get(CONF_FAN_ROOM, FAN_ROOM_AUTO)
        if selected_room not in (None, "", FAN_ROOM_AUTO):
            return str(selected_room)

        room = None
        if isinstance(self.actuator_data, dict):
            room = self.actuator_data.get("room")
            if room is None:
                room = self.actuator_data.get("name")

        if room is None:
            room = self.actuator_id

        if isinstance(room, (list, tuple)):
            room = room[0] if room else self.actuator_id

        return str(room)

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Turn on fan.

        WAVES currently exposes room boost style control; non-zero percentage is
        accepted but mapped to boost enable with default payload.
        """
        if percentage == 0:
            await self.async_turn_off()
            return

        # If a percentage is provided, prefer setting percentage (speed)
        if percentage is not None:
            await self.async_set_percentage(percentage)
            return

        room = self._resolve_room_identifier()
        timeout = self._resolve_boost_timeout()
        result = await self.coordinator.async_set_room_boost(
            room=room,
            enable=True,
            timeout=timeout,
        )
        if not result:
            raise HomeAssistantError(f"Failed to turn on fan for room '{room}'")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off fan."""
        room = self._resolve_room_identifier()
        _LOGGER.debug("Turning off fan for room '%s'", room)
        result = await self.coordinator.async_set_room_boost(
            room=room,
            enable=False,
            level=0.0,
            timeout=0,
            remaining=0,
        )
        if not result:
            raise HomeAssistantError(f"Failed to turn off fan for room '{room}'")

    async def async_set_percentage(self, percentage: int) -> None:
        """Set fan speed percentage (0-100).

        The WAVES API expects a `level` value; map 0-100%% to the device scale.
        Observed API captures contain levels up to 200.0, so map percentage -> level by scaling to 200.
        """
        if percentage is None:
            return

        if percentage == 0:
            await self.async_turn_off()
            return

        pct = max(0, min(100, int(percentage)))
        # Map 0-100% to device level 0-200 (observed in API captures)
        level = float(pct) * 2.0

        room = self._resolve_room_identifier()
        timeout = self._resolve_boost_timeout()
        _LOGGER.debug(
            "Setting fan for room '%s' to %s%% -> level=%s timeout=%ss",
            room,
            pct,
            level,
            timeout,
        )
        result = await self.coordinator.async_set_room_boost(
            room=room, enable=True, level=level, timeout=timeout
        )
        if not result:
            raise HomeAssistantError(
                f"Failed to set fan percentage for room '{room}' to {pct}%"
            )

    def _resolve_boost_timeout(self) -> int:
        """Resolve the boost timeout (seconds) from the options."""
        try:
            return int(
                self._entry.options.get(CONF_BOOST_TIMEOUT, DEFAULT_BOOST_TIMEOUT)
            )
        except (TypeError, ValueError):
            return DEFAULT_BOOST_TIMEOUT
