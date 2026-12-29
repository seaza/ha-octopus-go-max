"""One-time Tesla charge schedules through the existing, already-signed Tesla Fleet entity (EV plan Phase 3).

Same pattern as agile_tesla_current: no polling, no commands and no new login at setup; the loaded tesla_fleet
Number entity is resolved on every call, so its signed VehicleSigned api (tesla-fleet-api 1.19.0, the key HA
already uses) sends the command. Admin-only services, optional response, validate_only checks without waking.

Each car gets a FIXED schedule id (EVPLAN_IDS), so the plan can remove exactly its own schedule without reading the
car's schedule list; batch_remove_charge_schedules(home) is the fallback.
"""
from __future__ import annotations

import asyncio
from datetime import datetime

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

DOMAIN = "evplan_tesla_schedule"
VEHICLES = {
    "ev1": {"entity_id": "number.ev1_charge_current", "vin": "YOUR_EV1_VIN"},
    "ev2": {"entity_id": "number.charge_current", "vin": "YOUR_EV2_VIN"},
}
EVPLAN_IDS = {"ev1": 2611001, "ev2": 2611002}
DAY_BITS = [2, 4, 8, 16, 32, 64, 1]      # Mon..Sun (tesla-fleet-api / proto bitmask)
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)


def _minutes(value) -> int:
    """'HH:MM', 'HH:MM:SS' or minutes after midnight -> minutes after midnight."""
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
        m = int(value)
    else:
        parts = str(value).strip().split(":")
        if len(parts) < 2:
            raise vol.Invalid(f"time {value!r} is not HH:MM")
        m = int(parts[0]) * 60 + int(parts[1])
    if not 0 <= m < 1440:
        raise vol.Invalid(f"time {value!r} outside 00:00-23:59")
    return m


TIME = vol.All(vol.Any(int, str), _minutes)
BASE = {vol.Required("vehicle"): vol.In(VEHICLES), vol.Optional("validate_only", default=False): cv.boolean}
ADD_SCHEMA = vol.Schema({
    **BASE,
    vol.Required("start_time"): TIME,
    vol.Required("end_time"): TIME,
    vol.Optional("one_time", default=True): cv.boolean,
    vol.Optional("schedule_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    vol.Optional("days_of_week"): vol.Any(vol.All(vol.Coerce(int), vol.Range(min=1, max=127)), cv.string),
    vol.Optional("name", default="EV plan backstop"): cv.string,
})
REMOVE_SCHEMA = vol.Schema({**BASE, vol.Optional("schedule_id"): vol.All(vol.Coerce(int), vol.Range(min=1))})
BATCH_SCHEMA = vol.Schema({**BASE, vol.Optional("home", default=True): cv.boolean,
                           vol.Optional("work", default=False): cv.boolean, vol.Optional("other", default=False): cv.boolean})


def _resolve(hass: HomeAssistant, vehicle: str):
    """The loaded tesla_fleet charge-current Number entity for this car (signed api, scope, VIN checked)."""
    from homeassistant.components.tesla_fleet.number import TeslaFleetVehicleNumberEntity

    cfg = VEHICLES[vehicle]
    component = hass.data.get(DATA_INSTANCES, {}).get("number")
    entity = component.get_entity(cfg["entity_id"]) if component else None
    if (not isinstance(entity, TeslaFleetVehicleNumberEntity)
            or entity.entity_description.key != "charge_state_charge_current_request"):
        raise ServiceValidationError(f"{cfg['entity_id']} is not the expected Tesla Fleet vehicle entity")
    if getattr(entity.api, "vin", None) != cfg["vin"]:
        raise ServiceValidationError(f"{cfg['entity_id']} is not VIN {cfg['vin']}")
    if not entity.available:
        raise ServiceValidationError(f"{cfg['entity_id']} is unavailable")
    if not entity.scoped:
        raise ServiceValidationError("Tesla charging command permission is missing")
    if not hasattr(entity.api, "add_charge_schedule"):
        raise ServiceValidationError("tesla-fleet-api has no add_charge_schedule (needs 1.19.0+)")
    return entity


def _home(hass: HomeAssistant) -> tuple[float, float]:
    z = hass.states.get("zone.home")
    lat = z.attributes.get("latitude") if z else None
    lon = z.attributes.get("longitude") if z else None
    if lat is None or lon is None:
        lat, lon = hass.config.latitude, hass.config.longitude
    if lat is None or lon is None:
        raise ServiceValidationError("zone.home has no latitude/longitude")
    return float(lat), float(lon)


async def _send(entity, coro_factory):
    from homeassistant.components.tesla_fleet.helpers import handle_vehicle_command

    await entity.wake_up_if_asleep()
    return await handle_vehicle_command(coro_factory())


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register three admin services; nothing is polled or sent at setup."""
    locks = {v: asyncio.Lock() for v in VEHICLES}

    async def add_charge_schedule(call: ServiceCall) -> dict | None:
        vehicle = call.data["vehicle"]
        async with locks[vehicle]:
            entity = _resolve(hass, vehicle)
            lat, lon = _home(hass)
            start, end = call.data["start_time"], call.data["end_time"]
            if start == end:
                raise ServiceValidationError("start_time and end_time are the same")
            sid = call.data.get("schedule_id", EVPLAN_IDS[vehicle])
            days = call.data.get("days_of_week", DAY_BITS[dt_util.now().weekday()])
            res = {"vehicle": vehicle, "vin": VEHICLES[vehicle]["vin"], "schedule_id": sid, "start_time": start,
                   "end_time": end, "one_time": call.data["one_time"], "days_of_week": days, "lat": lat, "lon": lon,
                   "validate_only": call.data["validate_only"], "command_sent": False}
            if not res["validate_only"]:
                entity.async_set_context(call.context)
                await _send(entity, lambda: entity.api.add_charge_schedule(
                    days_of_week=days, enabled=True, lat=lat, lon=lon, start_time=start, end_time=end,
                    one_time=call.data["one_time"], id=sid, name=call.data["name"]))
                res["command_sent"] = True
            return res if call.return_response else None

    async def remove_charge_schedule(call: ServiceCall) -> dict | None:
        vehicle = call.data["vehicle"]
        async with locks[vehicle]:
            entity = _resolve(hass, vehicle)
            sid = call.data.get("schedule_id", EVPLAN_IDS[vehicle])
            res = {"vehicle": vehicle, "schedule_id": sid, "validate_only": call.data["validate_only"], "command_sent": False}
            if not res["validate_only"]:
                entity.async_set_context(call.context)
                await _send(entity, lambda: entity.api.remove_charge_schedule(id=sid))
                res["command_sent"] = True
            return res if call.return_response else None

    async def batch_remove_charge_schedules(call: ServiceCall) -> dict | None:
        vehicle = call.data["vehicle"]
        async with locks[vehicle]:
            entity = _resolve(hass, vehicle)
            res = {"vehicle": vehicle, "home": call.data["home"], "work": call.data["work"], "other": call.data["other"],
                   "validate_only": call.data["validate_only"], "command_sent": False}
            if not (res["home"] or res["work"] or res["other"]):
                raise ServiceValidationError("nothing selected to remove")
            if not res["validate_only"]:
                entity.async_set_context(call.context)
                await _send(entity, lambda: entity.api.batch_remove_charge_schedules(
                    home=res["home"], work=res["work"], other=res["other"]))
                res["command_sent"] = True
            return res if call.return_response else None

    for name, fn, schema in (("add_charge_schedule", add_charge_schedule, ADD_SCHEMA),
                             ("remove_charge_schedule", remove_charge_schedule, REMOVE_SCHEMA),
                             ("batch_remove_charge_schedules", batch_remove_charge_schedules, BATCH_SCHEMA)):
        async_register_admin_service(hass, DOMAIN, name, fn, schema=schema, supports_response=SupportsResponse.OPTIONAL)
    return True
