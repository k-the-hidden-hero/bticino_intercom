"""Base entity for BTicino devices."""

from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from pybticino.exceptions import PyBticinoException

from .const import DOMAIN
from .coordinator import BticinoIntercomCoordinator


class BticinoEntity(CoordinatorEntity[BticinoIntercomCoordinator]):
    """Base entity for BTicino devices."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the base entity."""
        super().__init__(coordinator)
        self._module_id = module_id
        self._module_data = coordinator.data.get("modules", {}).get(module_id, {})
        self._bridge_id = self._module_data.get("bridge")

    async def _async_send_command(self, state: dict[str, Any]) -> None:
        """Send a command to the module, and raise if it did not get through.

        Whoever opens a door has to know when it stayed closed, so callers
        change the entity's state only after this returns.
        """
        if not self._bridge_id:
            raise HomeAssistantError(f"Cannot control module {self._module_id}: its bridge is unknown")
        try:
            await self.coordinator.account.async_set_module_state(
                home_id=self.coordinator.home_id,
                module_id=self._module_id,
                bridge_id=self._bridge_id,
                state=state,
                timezone=self.hass.config.time_zone,
            )
        except (PyBticinoException, ValueError) as err:
            raise HomeAssistantError(f"The command did not reach the intercom: {err}") from err

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main bridge device."""
        device_name = (
            f"BTicino Intercom - {self.coordinator.home_name}" if self.coordinator.home_name else "BTicino Intercom"
        )
        bridge_module_data = self.coordinator.data.get("modules", {}).get(self.coordinator.main_device_id)
        model = bridge_module_data.get("type") if bridge_module_data else None

        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.main_device_id)},
            name=device_name,
            manufacturer="BTicino",
            model=model,
        )
