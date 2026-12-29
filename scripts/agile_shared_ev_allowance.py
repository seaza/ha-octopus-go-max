"""Measure shared smart-charging clock time for the EV dashboard."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import os
import sqlite3


# Allowance calculations used by this sensor.
import os

from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo

IOG_CAR_PAIRS = []

for _pair in os.environ.get(
    "AGILE_IOG_CAR_PAIRS",
    "binary_sensor.octopus_energy_your_octopus_ev1_device_id_intelligent_dispatching=sensor.ev1_charger_power_2+sensor.wall_connector_power:ev1,"
    "binary_sensor.octopus_energy_your_octopus_ev2_device_id_intelligent_dispatching=sensor.charger_power_2+sensor.wall_connector_power_2:ev2",
).split(","):
    if "=" in _pair:
        _disp, _rest = _pair.strip().split("=", 1)
        _power, _, _label = _rest.partition(":")
        _powers = [p.strip() for p in _power.split("+") if p.strip()]
        IOG_CAR_PAIRS.append((_disp.strip(), _powers, (_label or _disp).strip()))

IOG_CAR_DRAWING_KW = float(os.environ.get("AGILE_IOG_CAR_DRAWING_KW", "0.2"))

EV2_PRESENT_ENTITY_ID = "input_boolean.evplan_ev2_present"

def _present_state(states=None):
    if not states:
        return None
    raw = states.get(EV2_PRESENT_ENTITY_ID)
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw.get("state")
    return raw

def is_ev2_present(states=None, present_state=None):
    """Missing helper keeps two-car behaviour so legacy tests stay unchanged."""
    state = present_state if present_state is not None else _present_state(states)
    return state != "off"

def active_iog_car_pairs(states=None, present_state=None):
    if is_ev2_present(states, present_state):
        return list(IOG_CAR_PAIRS)
    return [pair for pair in IOG_CAR_PAIRS if str(pair[2]).lower() != "ev2"]

IOG_ALLOWANCE_RESET_HOUR = 12

def allowance_period_start(ts: float, local_tz: ZoneInfo) -> float:
    local = datetime.fromtimestamp(ts, local_tz)
    noon = local.replace(hour=IOG_ALLOWANCE_RESET_HOUR, minute=0, second=0, microsecond=0)
    if local < noon:
        noon = (noon - timedelta(days=1)).replace(hour=IOG_ALLOWANCE_RESET_HOUR)
    return noon.timestamp()

def _step_value(series: list[tuple[float, str]], ts: float) -> str:
    value = "unknown"
    for t, v in series:
        if t <= ts:
            value = v
        else:
            break
    return value

def managed_seconds_from_history(
    history: dict[str, list[tuple[float, str]]],
    start_ts: float,
    end_ts: float,
    *,
    drawing_intervals: list[tuple[float, float]] | None = None,
    present_state: str | None = None,
    car_pairs: list | None = None,
) -> dict[str, float]:
    """Seconds in [start, end) where a car's Octopus dispatch is on AND that car draws."""
    out: dict[str, float] = {}
    pairs = car_pairs if car_pairs is not None else active_iog_car_pairs(present_state=present_state)
    for disp, powers, label in pairs:
        ids = [disp, *powers]
        points = sorted({start_ts, end_ts, *(t for e in ids for t, _v in history.get(e, []) if start_ts < t < end_ts)})
        total = 0.0
        for a, b in zip(points, points[1:]):
            if _step_value(history.get(disp, []), a) != "on":
                continue
            vals = []
            for pid in powers:
                try:
                    vals.append(float(_step_value(history.get(pid, []), a)))
                except (TypeError, ValueError):
                    pass
            if vals and max(vals) > IOG_CAR_DRAWING_KW:
                total += b - a
                if drawing_intervals is not None:
                    drawing_intervals.append((a, b))
        out[label] = total
    return out

def shared_clock_seconds(drawing_intervals: list[tuple[float, float]]) -> float:
    """Count each instant of shared charging once across the cars."""
    seconds = 0.0
    last_end = float("-inf")
    for start, end in sorted(drawing_intervals):
        seconds += max(0.0, end - max(start, last_end))
        last_end = max(last_end, end)
    return seconds


DB = Path(os.environ.get("AGILE_RECORDER_DB", "/config/home-assistant_v2.db"))


def read_history(db, entity_ids, start, end):
    """Read each series with the last state at the start of the allowance day."""
    history = {}
    for entity_id in entity_ids:
        metadata = db.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (entity_id,)
        ).fetchone()
        if not metadata:
            continue
        entity_key = metadata[0]
        before = db.execute(
            """SELECT last_updated_ts, state FROM states
               WHERE metadata_id = ? AND last_updated_ts <= ?
               ORDER BY last_updated_ts DESC LIMIT 1""",
            (entity_key, start),
        ).fetchone()
        changes = db.execute(
            """SELECT last_updated_ts, state FROM states
               WHERE metadata_id = ? AND last_updated_ts > ? AND last_updated_ts <= ?
               ORDER BY last_updated_ts, state_id""",
            (entity_key, start, end),
        ).fetchall()
        if before or changes:
            history[entity_id] = ([before] if before else []) + changes
    return history


def utc_iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def main():
    now = datetime.now(timezone.utc).timestamp()
    start = allowance_period_start(now, ZoneInfo("Europe/London"))
    result = {"status": "pending", "observed_at": utc_iso(now), "period_start": utc_iso(start)}
    try:
        with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)) as db:
            present_state = None
            meta = db.execute(
                "SELECT metadata_id FROM states_meta WHERE entity_id = ?",
                ("input_boolean.evplan_ev2_present",),
            ).fetchone()
            if meta:
                row = db.execute(
                    "SELECT state FROM states WHERE metadata_id = ? "
                    "ORDER BY last_updated_ts DESC, state_id DESC LIMIT 1",
                    (meta[0],),
                ).fetchone()
                if row:
                    present_state = row[0]
            pairs = active_iog_car_pairs(present_state=present_state)
            ids = {entity_id for dispatch, powers, _ in pairs for entity_id in (dispatch, *powers)}
            history = read_history(db, sorted(ids), start, now)
        if all(dispatch in history and any(power in history for power in powers)
               for dispatch, powers, _ in pairs):
            intervals = []
            managed_seconds_from_history(
                history, start, now, drawing_intervals=intervals, car_pairs=pairs
            )
            result.update(status="ok", used_seconds=round(shared_clock_seconds(intervals), 3))
    except sqlite3.Error:
        result["status"] = "recorder_unavailable"
    print(json.dumps(result))


if __name__ == "__main__":
    main()
