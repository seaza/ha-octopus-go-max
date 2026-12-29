"""Bounded Happy Hours EV comparison using the installed EV/tariff contracts.

This is source-only staging.  It neither contacts Home Assistant nor publishes
or controls devices.  The caller must bind ``states`` to its fresh, verified
generation and supply its unchanged physical 48-hour prefix and base loads.
The seven-day tail is the production EV-only tariff model, not a whole-home
forecast and not a global optimum.
"""
from __future__ import annotations

import copy
import math
from datetime import datetime, timezone

import agile_battery_slot_plan as battery
import agile_ev_joint as ev
import agile_joint_optimizer as joint


def _finite(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(name) from exc
    if not math.isfinite(number):
        raise ValueError(name)
    return number


def _stamp(value, name):
    result = ev._stamp(value)
    if result is None:
        raise ValueError(name)
    return result


def _quoted_states(states, slots, free):
    """Set only candidate-covered tariff rows to min(actual tariff, zero).

    Preserve the source markers: a hypothetical booking must not masquerade as
    a confirmed Happy Hour and thereby invent an optional EV top-up.  Reject a
    partial or contradictory prefix mapping instead of altering a whole row.
    """
    cloned = copy.deepcopy(ev._state_map(states))
    feed = cloned.get(ev.IMPORT_FEED)
    attrs = feed.get("attributes") if isinstance(feed, dict) else None
    rows = attrs.get("results") if isinstance(attrs, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("ev_full_tariff_rows_missing")
    mapped = [False] * len(slots)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("ev_tariff_row_invalid")
        start = _stamp(row.get("valid_from"), "ev_tariff_start_invalid")
        end = _stamp(row.get("valid_to"), "ev_tariff_end_invalid")
        if end <= start:
            raise ValueError("ev_tariff_interval_invalid")
        overlap = []
        for i, slot in enumerate(slots):
            left, right = max(start, slot["start"]), min(end, slot["end"])
            if right <= left + 1e-6:
                continue
            if left > slot["start"] + 1 or right < slot["end"] - 1:
                raise ValueError("ev_tariff_prefix_boundary_mismatch")
            mapped[i] = True
            overlap.append(bool(free[i]))
        if not overlap:
            continue
        if len(set(overlap)) != 1:
            raise ValueError("ev_tariff_mixed_free_interval")
        original = row.get("tariff_value_inc_vat")
        if original is None:
            # A confirmed discounted row cannot reconstruct the no-book case
            # without the original tariff; do not silently treat it as free.
            if row.get("source") == "confirmed_happy_hour" and not overlap[0]:
                raise ValueError("ev_original_tariff_missing_for_counterfactual")
            original = row.get("value_inc_vat")
        tariff = _finite(original, "ev_original_tariff_invalid")
        row["value_inc_vat"] = min(tariff, 0.0) if overlap[0] else tariff
    if not all(mapped):
        raise ValueError("ev_prefix_tariff_coverage_missing")
    return cloned, rows


def allocate_ev_with_tail(p, free, prefix_loads):
    """Allocate/validate full tariff horizon; return EV prefix and tail cost.

    ``p`` keys: frozen ``states``, epoch ``now``, physical ``slots`` with
    numeric start/end/hours, and ``site_kw``.  ``free`` and ``prefix_loads``
    match slots, with loads in meter-side kWh excluding EV.  All site capacity
    checks reserve the full possible shared charger envelope; per-car upper
    profiles must never be added together as if independently achievable.
    Raises on missing coverage, physical infeasibility or unproved demand.
    """
    if not isinstance(p, dict) or not isinstance(p.get("slots"), list):
        raise ValueError("ev_prefix_problem_invalid")
    slots = p["slots"]
    if not slots or len(free) != len(slots) or len(prefix_loads) != len(slots):
        raise ValueError("ev_prefix_length_mismatch")
    now = _finite(p.get("now"), "ev_now_invalid")
    site_kw = _finite(p.get("site_kw"), "ev_site_power_invalid")
    if site_kw <= 0:
        raise ValueError("ev_site_power_invalid")
    for i, slot in enumerate(slots):
        if not isinstance(slot, dict) or type(free[i]) is not bool:
            raise ValueError("ev_prefix_slot_invalid")
        start = _finite(slot.get("start"), "ev_prefix_start_invalid")
        end = _finite(slot.get("end"), "ev_prefix_end_invalid")
        hours = _finite(slot.get("hours"), "ev_prefix_duration_invalid")
        if end <= start or abs(hours - (end - start) / 3600) > 1e-6:
            raise ValueError("ev_prefix_duration_invalid")
        if i and abs(start - slots[i - 1]["end"]) > 1:
            raise ValueError("ev_prefix_coverage_gap")
        if _finite(prefix_loads[i], "ev_prefix_load_invalid") < 0:
            raise ValueError("ev_prefix_load_invalid")
    if abs(slots[0]["start"] - now) > 1:
        raise ValueError("ev_prefix_not_current")
    states, rates = _quoted_states(p.get("states"), slots, free)
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    horizon = ev.price_horizon_end_ts(states, rates, now_dt)
    if horizon is None or horizon < slots[-1]["end"] - 1:
        raise ValueError("ev_tail_tariff_coverage_missing")

    home = ev._attrs(states, ev.HOME_CONTEXT)
    for car, cfg in ev.CAR.items():
        home_value = home.get(car + "_home_charge_context")
        if type(home_value) is not bool:
            raise ValueError("ev_home_context_unknown:" + car)
        needed = ev._number(ev._value(states, cfg["need"]))
        deadline = ev._number(ev._attrs(states, cfg["deadline"]).get("timestamp"))
        if needed is None or needed < 0:
            raise ValueError("ev_demand_invalid:" + car)
        if home_value and needed > 1e-6:
            if deadline is None or deadline <= now or deadline > horizon + 1:
                raise ValueError("ev_deadline_outside_rate_horizon:" + car)

    candidate = ev.allocate(states, rates, now_dt, horizon_end_ts=horizon)
    if candidate.get("status") != "ok":
        raise ValueError("ev_allocation_unavailable:" + str(candidate.get("reason")))
    proof = ev.validate_candidate(states, candidate, now_dt, rates, horizon_end_ts=horizon)
    if proof.get("valid") is not True or proof.get("outside_horizon_shortfall"):
        raise ValueError("ev_candidate_unproved:" + str(proof.get("reason")))
    remaining = candidate.get("summary", {}).get("remaining_kwh", {})
    for car in ev.CAR:
        if home.get(car + "_home_charge_context"):
            pending = remaining.get(car)
            if not isinstance(pending, dict):
                raise ValueError("ev_shortfall_missing:" + car)
            for kind in ("normal", "future"):
                value = ev._number(pending.get(kind))
                if value is None or value > 1e-6:
                    raise ValueError("ev_required_shortfall:" + car + ":" + kind)

    selected = candidate.get("selected_slots")
    if not isinstance(selected, list):
        raise ValueError("ev_selected_slots_invalid")
    site_profile = []
    car_profiles = {car: [] for car in ev.CAR}
    for i, slot in enumerate(slots):
        left, right = slot["start"], slot["end"]
        production_site = _finite(
            battery.overlapping_ev_site_load_kwh(selected, left, right),
            "ev_production_site_load_invalid")
        upper = 0.0
        per_car = {car: 0.0 for car in ev.CAR}
        for row in selected:
            start = _stamp(row.get("start"), "ev_selected_start_invalid")
            end = _stamp(row.get("end"), "ev_selected_end_invalid")
            if end <= start:
                raise ValueError("ev_selected_interval_invalid")
            fraction = max(0.0, min(right, end) - max(left, start)) / (end - start)
            if not fraction:
                continue
            physical = _finite(row.get("physical_site_upper_kwh"), "ev_site_envelope_missing")
            if physical < 0:
                raise ValueError("ev_site_envelope_invalid")
            part = physical * fraction
            upper += part
            for car in ev.CAR:
                if row.get(car + "_selected") is True:
                    per_car[car] += part
        site_energy = max(production_site, upper)
        if prefix_loads[i] + site_energy > site_kw * slot["hours"] + 1e-6:
            raise ValueError("ev_prefix_shared_import_limit")
        site_profile.append(site_energy)
        for car in ev.CAR:
            car_profiles[car].append(per_car[car])

    tail_cost = _finite(joint.modeled_ev_tail_cost_p(
        states, selected, slots[-1]["end"], horizon), "ev_tail_cost_invalid")
    return {
        "prefix_site_kwh": site_profile,
        "prefix_car_upper_kwh": car_profiles,
        "tail_cost_p": tail_cost,
        "tail_end_ts": horizon,
        "candidate": candidate,
        "validation": proof,
        "cost_model": "48h_coupled_prefix_plus_ev_tariff_tail",
        "limitations": [
            "Tail prices EV modeled site load only; no tail battery, household, solar or thermal optimization.",
            "Per-car profiles are separate upper envelopes and must not be added together.",
            "Site-capacity-infeasible EV proposals are rejected rather than silently moved.",
        ],
    }
