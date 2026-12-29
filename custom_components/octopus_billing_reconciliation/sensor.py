"""Expose revised Intelligent Max import costs to Home Assistant."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
from time import monotonic

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.start import async_at_started

from . import provider
from .native_statistics import async_publish_cost_statistics
from .reporting import IMPORT_METER, amount, load_json, reporting_totals, slot_timestamp

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(minutes=5)
PROVIDER_REFRESH_SECONDS = 3600
ACTIVE_RATE = "sensor.octopus_energy_electricity_your_meter_serial_your_import_mpan_current_rate"
COST_PREFIX = ACTIVE_RATE.removesuffix("_current_rate")


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Set up the local reporting sensor."""
    async_add_entities([OctopusReconciledCost(hass)])


class OctopusReconciledCost(SensorEntity):
    """Import totals using provider revisions and Intelligent Max estimates."""

    _attr_name = "Octopus Reconciled Import Cost"
    _attr_unique_id = "project_octopus_reconciled_import_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "GBP"
    _attr_suggested_display_precision = 2

    def __init__(self, hass):
        self._config = Path(hass.config.config_dir)
        self._cache = self._config / "octopus_import_billing_cache.json"
        self._report_lock = asyncio.Lock()
        self._last_request = None
        self._last_published_version = None
        self._refresh_task = None
        self._attr_native_value = None
        self._attr_extra_state_attributes = {"status": "initialising"}

    async def async_added_to_hass(self):
        """Read the initial cache and schedule the first provider request."""
        await super().async_added_to_hass()
        self.async_on_remove(async_at_started(self.hass, self._async_start))

    async def _async_start(self, _hass):
        await self.async_update_ha_state(force_refresh=True)

    def _snapshot(self):
        states = self.hass.states
        rate = states.get(ACTIVE_RATE)
        meter = states.get(IMPORT_METER)
        modeled = []
        for suffix in ("_previous_accumulative_cost", "_current_accumulative_cost"):
            item = states.get(COST_PREFIX + suffix)
            if item:
                modeled.append({
                    "tariff": item.attributes.get("tariff_code"),
                    "charges": [dict(row) for row in item.attributes.get("charges", ())],
                })
        tariff_min = amount(rate.attributes.get("current_day_min_rate")) if rate else None
        tariff_max = amount(rate.attributes.get("current_day_max_rate")) if rate else None
        live_rate = amount(rate.state) if rate else None
        return {
            "active_tariff": rate.attributes.get("tariff") if rate else None,
            "live_rate_p": live_rate * 100 if live_rate is not None else None,
            "live_rate_start": slot_timestamp(rate.attributes["start"]) if rate and rate.attributes.get("start") else None,
            "day_p": tariff_max * 100 if tariff_max is not None else None,
            "night_p": tariff_min * 100 if tariff_min is not None else None,
            "meter_kwh": amount(meter.state) if meter else None,
            "modeled": modeled,
        }

    def _collect_report(self, snapshot):
        cache = load_json(self._cache)
        report = reporting_totals(self._config, cache, snapshot, datetime.now(UTC))
        return cache, report

    async def async_update(self):
        """Refresh the provisional view and rate history independently."""
        async with self._report_lock:
            now = monotonic()
            if (self._last_request is None or now - self._last_request >= PROVIDER_REFRESH_SECONDS) and (
                self._refresh_task is None or self._refresh_task.done()
            ):
                self._last_request = now
                self._refresh_task = self.hass.async_create_background_task(
                    self._async_refresh_provider(), "Octopus billing refresh"
                )
            try:
                cache, report = await self.hass.async_add_executor_job(self._collect_report, self._snapshot())
                version = cache.get("last_change_at")
                if version and version != self._last_published_version:
                    await async_publish_cost_statistics(self.hass, cache)
                    self._last_published_version = version
            except Exception as err:
                _LOGGER.warning("Octopus reporting refresh failed (%s)", type(err).__name__)
                self._attr_extra_state_attributes = {
                    **self._attr_extra_state_attributes, "status": "reporting_error"
                }
                return
            self._attr_native_value = report["today_gbp"]
            self._attr_extra_state_attributes = report

    def _refresh(self):
        provider.refresh_from_disk(self._cache, self._config)

    async def _async_refresh_provider(self):
        try:
            await self.hass.async_add_executor_job(self._refresh)
        except Exception as err:
            _LOGGER.warning("Octopus provider refresh failed (%s)", type(err).__name__)
            return
        await self.async_update_ha_state(force_refresh=True)
