"""Fixed 32 A car requests using the existing, authenticated Tesla Fleet entity.

This deliberately does not change the Number entity's dynamic max attribute or
any Wall Connector limit. The car and Wall Connector still enforce their own
electrical limits and power sharing. Scheduling/start/stop remains in Agile YAML.
"""
import asyncio

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.service import async_register_admin_service

DOMAIN = "agile_tesla_current"
VEHICLES = {
    "ev1": "number.ev1_charge_current",
    "ev2": "number.charge_current",
}
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)
SERVICE_SCHEMA = vol.Schema({
    vol.Required("vehicle"): vol.In(VEHICLES),
    vol.Optional("validate_only", default=False): cv.boolean,
})


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Expose one fixed-value action; no polling or commands at setup."""
    locks = {vehicle: asyncio.Lock() for vehicle in VEHICLES}

    async def request_32a(call: ServiceCall) -> dict | None:
        # Resolve the currently loaded entity on every call, so an integration
        # reload cannot leave us holding stale OAuth/coordinator objects.
        from homeassistant.components.tesla_fleet.number import (
            TeslaFleetVehicleNumberEntity,
        )

        vehicle = call.data["vehicle"]
        entity_id = VEHICLES[vehicle]
        async with locks[vehicle]:
            component = hass.data.get(DATA_INSTANCES, {}).get("number")
            entity = component.get_entity(entity_id) if component else None
            if (
                not isinstance(entity, TeslaFleetVehicleNumberEntity)
                or entity.entity_description.key != "charge_state_charge_current_request"
            ):
                raise ServiceValidationError(
                    f"{entity_id} is not the expected Tesla Fleet current control"
                )
            if not entity.available:
                raise ServiceValidationError(f"{entity_id} is unavailable")
            if not entity.scoped:
                raise ServiceValidationError("Tesla charging command permission is missing")

            result = {
                "vehicle": vehicle,
                "entity_id": entity_id,
                "requested_amps": 32,
                "reported_max_amps": entity.native_max_value,
                "previous_requested_amps": entity.native_value,
                "command_sent": False,
                "validate_only": call.data.get("validate_only", False),
            }
            if not result["validate_only"] and entity.native_value != 32:
                # This is the same Tesla Fleet implementation used by number
                # set_value: it checks scope, wakes if needed, signs the command,
                # handles Tesla failures and updates the HA state on success.
                # Only the generic Number dynamic-range check is omitted.
                entity.async_set_context(call.context)
                await entity.async_set_native_value(32)
                result["command_sent"] = True
            return result if call.return_response else None

    async_register_admin_service(
        hass, DOMAIN, "request_32a", request_32a,
        schema=SERVICE_SCHEMA, supports_response=SupportsResponse.OPTIONAL,
    )
    return True
