"""Publish reconciled Octopus import cost to Home Assistant Recorder."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


STATISTIC_ID = "octopus_reconciled:import_cost"
LONDON = ZoneInfo("Europe/London")
HALF_HOUR = timedelta(minutes=30)
HOUR = timedelta(hours=1)


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Billing interval timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _day_costs(day_id: str, billing_day: Mapping) -> list[tuple[datetime, Decimal]]:
    local_date = date.fromisoformat(day_id)
    start = datetime.combine(local_date, time.min, LONDON).astimezone(timezone.utc)
    end = datetime.combine(local_date + timedelta(days=1), time.min, LONDON).astimezone(timezone.utc)
    expected = (end - start) // HALF_HOUR
    coverage = billing_day["coverage"]
    if any(coverage[key] != expected for key in ("expected", "metered", "priced")):
        return []
    if _timestamp(billing_day["window_start"]) != start or _timestamp(billing_day["window_end"]) != end:
        raise ValueError(f"Billing coverage window does not match {day_id}")

    costs: dict[datetime, Decimal] = {}
    for row in billing_day["intervals"]:
        if row["pricing_status"] != "priced":
            raise ValueError(f"Fully priced billing day {day_id} contains an unpriced interval")
        tariff = row["tariff_code"]
        if not tariff or not tariff.upper().startswith("E-1R-IOG-SMB-"):
            raise ValueError(f"Missing Intelligent tariff for a priced interval on {day_id}")

        start_at = _timestamp(row["start"])
        end_at = _timestamp(row["end"])
        if (
            start_at in costs
            or not start <= start_at < end
            or (start_at - start) % HALF_HOUR
            or end_at - start_at != HALF_HOUR
        ):
            raise ValueError(f"Duplicate or invalid billing interval on {day_id}")
        amount = Decimal(str(row["energy_pence"]))
        if not amount.is_finite():
            raise ValueError(f"Nonfinite import cost on {day_id}")
        costs[start_at] = amount

    if len(costs) != expected:
        raise ValueError(f"Fully priced billing day {day_id} has missing intervals")

    return [
        (timestamp, costs[timestamp] + costs[timestamp + HALF_HOUR])
        for timestamp in sorted(costs)
        if timestamp.minute == 0
    ]


def build_cost_statistics(cache: Mapping) -> list[dict]:
    """Return cumulative hourly GBP statistics from the persisted billing history."""
    if cache["version"] != 1:
        raise ValueError("Unsupported Octopus billing cache version")

    statistics = []
    total_pence = Decimal(0)
    for day_id, billing_day in sorted(cache["days"].items()):
        for start, pence in _day_costs(day_id, billing_day):
            total_pence += pence
            pounds = float(total_pence / 100)
            statistics.append({"start": start, "state": pounds, "sum": pounds})
    return statistics


async def async_publish_cost_statistics(hass: HomeAssistant, cache: Mapping) -> int:
    """Queue the full cumulative series so revisions propagate to later hours."""
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_add_external_statistics

    statistics = await hass.async_add_executor_job(build_cost_statistics, cache)
    if statistics:
        async_add_external_statistics(
            hass,
            {
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "name": "Octopus reconciled import cost",
                "source": "octopus_reconciled",
                "statistic_id": STATISTIC_ID,
                "unit_class": None,
                "unit_of_measurement": "GBP",
            },
            statistics,
        )
    return len(statistics)
