"""Calculate reporting totals from supplier rows and provisional Intelligent Max prices."""

from __future__ import annotations

from bisect import bisect_right
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

BACKFILL = date(2026, 11, 19)
LONDON = ZoneInfo("Europe/London")
IMPORT_METER = "sensor.givtcp_your_inverter_serial_import_energy_total_kwh"
LEGACY_COST = "sensor.agile_import_cost_total"
HALF_HOUR = 1800


def amount(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def slot_timestamp(iso):
    instant = iso if isinstance(iso, datetime) else datetime.fromisoformat(iso)
    return int(instant.timestamp())


def midnight(day):
    return int(datetime.combine(day, time(), LONDON).timestamp())


def is_go_max(tariff):
    return isinstance(tariff, str) and tariff.upper().startswith("E-1R-IOG-SMB-")


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_json(path, payload):
    with NamedTemporaryFile("w", dir=path.parent, prefix=path.name + ".", delete=False) as tmp:
        json.dump(payload, tmp, separators=(",", ":"))
        tmp_path = Path(tmp.name)
    try:
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def meter_history(db, begin, end):
    query = """
        SELECT s.last_updated_ts, s.state FROM states s
        JOIN states_meta m ON m.metadata_id = s.metadata_id
        WHERE m.entity_id = ? AND s.last_updated_ts BETWEEN ? AND ?
        ORDER BY s.last_updated_ts
    """
    first = db.execute("""
        SELECT s.last_updated_ts, s.state FROM states s
        JOIN states_meta m ON m.metadata_id = s.metadata_id
        WHERE m.entity_id = ? AND s.last_updated_ts < ?
        ORDER BY s.last_updated_ts DESC LIMIT 1
    """, (IMPORT_METER, begin)).fetchall()
    samples = first + db.execute(query, (IMPORT_METER, begin, end)).fetchall()
    return [row[0] for row in samples], [amount(row[1]) for row in samples]


def recorded_cost_before_switch(db, period):
    """Carry forward the historic cost before the tariff/backfill boundary."""
    if period >= BACKFILL:
        return Decimal(0)
    rows = db.execute("""
        SELECT s.start_ts, s.sum FROM statistics s
        JOIN statistics_meta m ON m.id = s.metadata_id
        WHERE m.statistic_id = ? AND s.start_ts + 3600 <= ?
        AND s.sum IS NOT NULL ORDER BY s.start_ts
    """, (LEGACY_COST, midnight(BACKFILL))).fetchall()
    if not rows:
        return None
    previous = [row for stamp, row in rows if stamp + 3600 <= midnight(period)]
    end = amount(rows[-1][1])
    start = amount(previous[-1] if previous else 0)
    return end - start if end is not None and start is not None else None


def import_energy(stamps, values, start, end):
    left = bisect_right(stamps, start) - 1
    right = bisect_right(stamps, end) - 1
    if not 0 <= left <= right:
        return None
    before, after = values[left], values[right]
    if before is None or after is None or after < before:
        return None
    return after - before


def octopus_estimates(snapshot):
    """Accept modelled cost rows only when tagged with an Intelligent Max tariff."""
    results = {}
    for source in snapshot["modeled"]:
        if is_go_max(source["tariff"]):
            for row in source["charges"]:
                cost = amount(row.get("raw_cost"))
                if cost is not None and row.get("start"):
                    results[slot_timestamp(row["start"])] = cost * 100
    return results


def published_slots(days):
    result = {}
    for day in days.values():
        for row in day.get("intervals", []):
            cost = amount(row.get("energy_pence"))
            if cost is not None and is_go_max(row.get("tariff_code")):
                result[slot_timestamp(row["start"])] = cost
    return result


def estimate_grid_cost(snapshot, kwh, start):
    if not is_go_max(snapshot["active_tariff"]):
        return None
    local = datetime.fromtimestamp(start, LONDON).time()
    rate = snapshot["night_p"] if local >= time(23, 30) or local < time(5, 30) else snapshot["day_p"]
    if start == snapshot.get("live_rate_start") and snapshot.get("live_rate_p") in (snapshot["night_p"], snapshot["day_p"]):
        rate = snapshot["live_rate_p"]
    return round(kwh * rate, 6) if rate is not None and kwh is not None else None


def reporting_totals(config, supplier_cache, snapshot, now):
    """Combine each published interval once with compatible provisional costs for gaps."""
    today = now.astimezone(LONDON).date()
    ends = int(now.timestamp())
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    year = today.replace(month=1, day=1)
    periods = {"today": today, "week": week, "month": month, "year": year}
    floor = midnight(BACKFILL)
    from_recent = max(floor, midnight(today - timedelta(days=7)))
    estimate_path = config / "octopus_import_cost_estimates.json"
    prior_estimates = load_json(estimate_path)
    persisted_estimates = dict(prior_estimates)
    days = supplier_cache.get("days", {})
    published = published_slots(days)
    modeled = octopus_estimates(snapshot)
    amounts = {name: Decimal(0) for name in periods}
    missing = {name: 0 for name in periods}
    today_counts = {"provider": 0, "estimated": 0, "missing": 0}

    with closing(sqlite3.connect(f"file:{config / 'home-assistant_v2.db'}?mode=ro", uri=True, timeout=5)) as db:
        stamps, values = meter_history(db, from_recent, ends)
        if snapshot["meter_kwh"] is not None:
            stamps.append(ends)
            values.append(snapshot["meter_kwh"])
        beginnings = {name: midnight(day) for name, day in periods.items()}
        for start in range(max(floor, min(beginnings.values())), ends, HALF_HOUR):
            if start in published:
                cost = published[start]
                source = "provider"
                persisted_estimates.pop(str(start), None)
            else:
                end = min(start + HALF_HOUR, ends)
                kwh = import_energy(stamps, values, start, end) if start >= from_recent else None
                cost = modeled.get(start) if end < ends else None
                if cost is None:
                    cost = estimate_grid_cost(snapshot, kwh, start)
                if cost is None:
                    cost = amount(persisted_estimates.get(str(start)))
                elif end < ends:
                    persisted_estimates[str(start)] = str(cost)
                source = "estimated" if cost is not None else "missing"
            for name, begin in beginnings.items():
                if start >= begin:
                    if cost is None:
                        missing[name] += 1
                    else:
                        amounts[name] += cost / 100
            if start >= beginnings["today"]:
                today_counts[source] += 1

        for name, period in periods.items():
            if period < BACKFILL:
                earlier = recorded_cost_before_switch(db, period)
                if earlier is None:
                    missing[name] += 1
                else:
                    amounts[name] += earlier

    if persisted_estimates != prior_estimates:
        save_json(estimate_path, persisted_estimates)

    latest = next((
        day for day in sorted(days.values(), key=lambda d: d["day"], reverse=True)
        if day["coverage"]["priced"] > 0
    ), {})
    totals = latest.get("totals", {})
    latest_cost = amount(totals.get("energy_pence"))
    today_source = (
        "partial" if today_counts["missing"] else
        "Octopus and estimates" if today_counts["provider"] and today_counts["estimated"] else
        "Intelligent Max estimate" if today_counts["estimated"] else
        "Octopus" if today_counts["provider"] else "pending"
    )
    result = {
        **{f"{name}_gbp": None if missing[name] else float(round(value, 4))
           for name, value in amounts.items()},
        "today_date": today.isoformat(),
        "latest_day": latest.get("day"),
        "latest_day_gbp": float(round(latest_cost / 100, 4)) if latest_cost is not None else None,
        "latest_day_import_kwh": totals.get("meter_kwh"),
        "latest_day_priced_intervals": latest.get("coverage", {}).get("priced", 0),
        "latest_day_expected_intervals": latest.get("coverage", {}).get("expected", 0),
        "today_priced_intervals": today_counts["provider"],
        "today_fallback_intervals": today_counts["estimated"],
        "today_missing_intervals": today_counts["missing"],
        "today_source": today_source,
        "period_missing_intervals": missing,
        "latest_checked_at": supplier_cache.get("generated_at"),
        "status": supplier_cache.get("status", "pending"),
        "backfill_start": BACKFILL.isoformat(),
    }
    return result
