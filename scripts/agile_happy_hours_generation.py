"""Bind Happy Hours ranking to an acknowledged immutable planning generation.

Local candidate only. This module performs no Home Assistant or Octopus I/O,
does not execute a planner, and does not publish or operate equipment. Callers
must supply a current HA state snapshot and must revalidate immediately before
any booking or cancellation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from agile_generation_store import GenerationStore, encode
import agile_heating_plan
import agile_heating_value
from agile_ev_immediate import POLICY_ENTITIES


STORE_ROOT = Path('/config/agile_energy_learning/joint-generations')
REQUIRED_CHECKS = frozenset({
    'source_hashes', 'projected_domain_hashes', 'thermal_packet_and_replay',
    'hot_water_physics', 'ev_constraints', 'battery_selected_transition_replay',
    'battery_floor_and_terminal', 'ev_tail_tariff_accounting',
})
BAD_STATES = frozenset({'', 'unknown', 'unavailable', 'none', 'None'})
# Observed live-only entities deliberately absent from the production freeze.
# Stop episodes belong to the executor; the two legacy settings are not read
# by the installed shared EV allocator. Bind their current values across a
# booking transaction, but do not demand nonexistent frozen rows for them.
LIVE_ONLY_EV_INPUTS = frozenset({
    'input_boolean.agile_ev_ev2_stop_episode',
    'input_boolean.agile_ev_ev1_stop_episode',
    'input_number.agile_ev2_charger_power_kw',
    'input_number.agile_ev_max_acceptable_rate_p',
    # Pre-slot wake bookkeeping (added 15 Nov 2026). Executor-owned counters
    # and timestamps, not planning inputs; absent from the production freeze.
    'input_datetime.agile_ev_ev1_wake_last_attempt',
    'input_datetime.agile_ev_ev2_wake_last_attempt',
    'input_number.agile_ev_ev1_wake_unavailable_count',
    'input_number.agile_ev_ev2_wake_unavailable_count',
    'input_number.agile_ev_ev1_wake_confirmed_fail_count',
    'input_number.agile_ev_ev2_wake_confirmed_fail_count',
})

# These outputs are precisely the projected domain overrides used by the joint
# verifier. Rate and solar roles instead remain from the immutable input map.
PROJECTED_ROLES = {
    'household_load_forecast': 'household',
    'hot_water_plan': 'hot_water',
    'ev_plan': 'ev',
}
FROZEN_ROLES = frozenset({'import_rates', 'export_rates', 'solar_forecast'})

# Physical inputs must still be present and readable. Live telemetry that keeps
# moving between the generation capture and the selector run (battery SoC, tank
# temperature, each car's energy needed) is read live by the Happy Hours model,
# so a changed value no longer blocks; the EV slot-commit flags must still equal
# the frozen input.
PHYSICAL_STATES = frozenset({
    'sensor.givtcp_your_inverter_serial_soc',
    'sensor.agile_hot_water_tank_temperature_current',
    'sensor.agile_ev_ev1_energy_needed',
    'sensor.agile_ev_ev2_energy_needed',
    'binary_sensor.agile_ev_ev1_slot_commit_active',
    'binary_sensor.agile_ev_ev2_slot_commit_active',
})
# Live telemetry: validated as present, but not required to equal the capture.
LIVE_TELEMETRY_PHYSICAL_STATES = frozenset({
    'sensor.givtcp_your_inverter_serial_soc',
    'sensor.agile_hot_water_tank_temperature_current',
    'sensor.agile_ev_ev1_energy_needed',
    'sensor.agile_ev_ev2_energy_needed',
})
# Executor bookkeeping written on a timer (car context / persistent SoC refresh
# stamps, notification and retry stamps). Not planning settings.
BOOKKEEPING_EV_INPUTS = frozenset({
    'input_datetime.agile_ev_ev1_context_updated',
    'input_datetime.agile_ev_ev2_context_updated',
    'input_datetime.agile_ev_ev1_persistent_soc_updated',
    'input_datetime.agile_ev_ev2_persistent_soc_updated',
    'input_datetime.agile_ev_schedule_notification_last_sent',
    'input_datetime.agile_ev_charge_start_retry_last_sent',
    'input_datetime.agile_ev_force_data_refresh_last_requested',
    # Last observed car SoC kept by the executor; live telemetry, not a setting.
    'input_number.agile_ev_ev1_persistent_soc',
    'input_number.agile_ev_ev2_persistent_soc',
})
# Valuation guards that roll with live telemetry or are written by battery
# execution after publication. Every other guard still has to match.
LIVE_ROLLING_GUARDS = frozenset({
    'sensor.agile_battery_solar_recovery_time',
    'sensor.agile_hot_water_predicted_electrical_need_before_solar_recovery',
    'switch.givtcp_your_inverter_serial_enable_charge_schedule',
})
CONTEXT_ID = 'binary_sensor.agile_ev_home_charge_context'
CONTEXT_FIELDS = (
    'ev1_home_charge_context', 'ev2_home_charge_context',
    'ev1_wall_connector_plug_context', 'ev2_wall_connector_plug_context',
)


class BookingSnapshotUnavailable(ValueError):
    """A coherent, current, acknowledged booking snapshot was not available."""


def _state(states: Mapping[str, Any], entity_id: str) -> str:
    item = states.get(entity_id)
    if not isinstance(item, Mapping) or item.get('state') is None:
        raise BookingSnapshotUnavailable('missing_state:' + entity_id)
    result = str(item['state'])
    if result in BAD_STATES:
        raise BookingSnapshotUnavailable('unavailable_state:' + entity_id)
    return result


def _raw_state(states: Mapping[str, Any], entity_id: str) -> str:
    """Compare existing helper values without rejecting unused unknown values."""
    item = states.get(entity_id)
    if not isinstance(item, Mapping) or 'state' not in item or item['state'] is None:
        raise BookingSnapshotUnavailable('missing_state:' + entity_id)
    return str(item['state'])


def _policy_ids(frozen: Mapping[str, Any], live: Mapping[str, Any]) -> set[str]:
    # Include every captured EV user/helper input, including current holds.
    # New or missing matching inputs invalidate the contract rather than being
    # silently ignored. HH settings are current and bound separately below.
    prefixes = ('input_boolean.agile_ev', 'input_number.agile_ev',
                'input_datetime.agile_ev')
    captured = {key for key in frozen if key.startswith(prefixes)}
    current = {key for key in live if key.startswith(prefixes)}
    if captured - current or current - captured - LIVE_ONLY_EV_INPUTS:
        raise BookingSnapshotUnavailable('ev_input_set_changed')
    if not set(POLICY_ENTITIES).issubset(frozen):
        raise BookingSnapshotUnavailable('ev_policy_missing_in_capture')
    return captured | set(POLICY_ENTITIES)


def _booking_input_projection(states: Mapping[str, Any], ids: set[str]) -> dict[str, Any]:
    # Include user-editable HH preferences in the binding, so a later policy
    # change cannot reuse a recommendation made with previous job settings.
    hh_prefixes = ('input_boolean.agile_happy_hours_',
                   'input_number.agile_happy_hours_',
                   'input_datetime.agile_happy_hours_')
    selected = ((set(ids) | set(PHYSICAL_STATES) | (set(states) & LIVE_ONLY_EV_INPUTS))
                - LIVE_TELEMETRY_PHYSICAL_STATES - BOOKKEEPING_EV_INPUTS)
    jobs = ('dishwasher', 'washing_machine', 'tumble_dryer')
    job_prefixes = tuple('input_' + kind + '.agile_happy_hours_' + job + '_'
                         for kind in ('boolean', 'number', 'datetime') for job in jobs)
    selected |= {key for key in states if key.startswith(hh_prefixes)
                 and not key.startswith(job_prefixes)}
    for job in jobs:
        ready = 'input_boolean.agile_happy_hours_' + job + '_ready'
        selected.add(ready)
        if _raw_state(states, ready) == 'on':
            selected.update({
                'input_number.agile_happy_hours_' + job + '_kwh',
                'input_number.agile_happy_hours_' + job + '_minutes',
                'input_datetime.agile_happy_hours_' + job + '_deadline',
                'input_datetime.agile_happy_hours_' + job + '_earliest',
            })
            power = {'dishwasher': 'sensor.dishwasher_plug_power',
                     'tumble_dryer': 'sensor.tumble_dryer_plug_power'}.get(job)
            if power:
                selected.add(power)
    values = {key: _raw_state(states, key) for key in sorted(selected)}
    context = states.get(CONTEXT_ID)
    if not isinstance(context, Mapping) or not isinstance(context.get('attributes'), Mapping):
        raise BookingSnapshotUnavailable('ev_context_missing')
    attrs = context['attributes']
    if any(type(attrs.get(key)) is not bool for key in CONTEXT_FIELDS):
        raise BookingSnapshotUnavailable('ev_context_invalid')
    values[CONTEXT_ID] = {key: attrs[key] for key in CONTEXT_FIELDS}
    return values


def load_booking_snapshot(states: Mapping[str, Any], now: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return projected immutable state and a revalidation binding, or fail closed.

    The caller's one HA snapshot supplies acknowledgements, physical telemetry,
    user controls and HH data. No assumption is made about the successor runner
    being idle. Call `revalidate_booking_snapshot` with a *new* HA snapshot just
    before any external side effect, and independently recheck the Octopus event,
    joined bookings, token balance and duplicate-attempt marker.
    """
    if not isinstance(states, Mapping) or not math.isfinite(float(now)):
        raise BookingSnapshotUnavailable('invalid_states_or_time')
    now = float(now)
    store = GenerationStore(STORE_ROOT)
    try:
        manifest, outputs = store.committed()
        generation = manifest['generation']
        frozen = store.inputs(generation, manifest['input_sha256'])['states']
        proof = manifest['proof']
        checks = proof['checks']
        if (proof.get('status') != 'verified' or not isinstance(checks, Mapping)
                or frozenset(checks) != REQUIRED_CHECKS
                or any(value is not True for value in checks.values())):
            raise BookingSnapshotUnavailable('generation_proof_invalid')
        if _state(states, 'input_text.agile_generation_publication_ack') != generation + ':committed':
            raise BookingSnapshotUnavailable('generation_not_acknowledged')

        dispatch = outputs['dispatch_context']
        if not isinstance(dispatch, Mapping):
            raise BookingSnapshotUnavailable('dispatch_missing')
        signature = dispatch.get('context_signature')
        if not isinstance(signature, str) or signature != agile_heating_value.context_signature(dispatch):
            raise BookingSnapshotUnavailable('dispatch_signature_invalid')
        as_of, expiry = float(dispatch['as_of']), float(dispatch['valid_until'])
        if not math.isfinite(as_of) or not math.isfinite(expiry) or as_of > now or expiry <= now or expiry <= as_of:
            raise BookingSnapshotUnavailable('dispatch_expired_or_invalid')
        live_dispatch = states.get('sensor.agile_heating_dispatch_context')
        if not isinstance(live_dispatch, Mapping) or str(live_dispatch.get('state')) != signature:
            raise BookingSnapshotUnavailable('published_dispatch_mismatch')
        live_expiry = float((live_dispatch.get('attributes') or {}).get('valid_until'))
        if not math.isfinite(live_expiry) or live_expiry != expiry:
            raise BookingSnapshotUnavailable('published_dispatch_expiry_mismatch')

        guards = dispatch['guard_states']
        guard_ids = agile_heating_plan.valuation_guard_entity_ids(guards)
        current_guards = agile_heating_value.semantic_guard_states(states, now=now, entity_ids=guard_ids)
        try:
            agile_heating_plan.require_valuation_guard_states(guards, current_guards)
        except agile_heating_plan.ValuationGuardStateChanged as exc:
            changed = set(getattr(exc, 'changed_guard_entity_ids', ()) or ())
            if not changed or not changed <= LIVE_ROLLING_GUARDS:
                raise

        ev_ids = _policy_ids(frozen, states)
        for entity_id in sorted(ev_ids - BOOKKEEPING_EV_INPUTS):
            if _raw_state(frozen, entity_id) != _raw_state(states, entity_id):
                raise BookingSnapshotUnavailable('input_changed:' + entity_id)
        for entity_id in sorted(PHYSICAL_STATES):
            if entity_id in LIVE_TELEMETRY_PHYSICAL_STATES:
                _state(states, entity_id)
                continue
            if _state(frozen, entity_id) != _state(states, entity_id):
                raise BookingSnapshotUnavailable('input_changed:' + entity_id)
        frozen_context = frozen.get(CONTEXT_ID, {}).get('attributes', {})
        live_context = states.get(CONTEXT_ID, {}).get('attributes', {})
        if any(type(frozen_context.get(key)) is not bool or
               type(live_context.get(key)) is not bool or
               frozen_context[key] != live_context[key] for key in CONTEXT_FIELDS):
            raise BookingSnapshotUnavailable('ev_home_or_plug_context_changed')

        # Maintain the live validity timestamp for physical telemetry. The
        # calling planner must still run its normal freshness/coverage checks.
        if _state(states, 'binary_sensor.agile_hot_water_temperature_fresh') != 'on':
            raise BookingSnapshotUnavailable('tank_temperature_stale')
        if not _state(states, 'sensor.givtcp_your_inverter_serial_last_updated_time'):
            raise BookingSnapshotUnavailable('battery_telemetry_missing')

        versions = dispatch['source_versions']
        coherent = copy.deepcopy(dict(states))
        for role in FROZEN_ROLES | set(PROJECTED_ROLES):
            entity_id = versions[role]['entity_id']
            base = copy.deepcopy(frozen[entity_id])
            if role in PROJECTED_ROLES:
                base.update(copy.deepcopy(outputs[PROJECTED_ROLES[role]]))
            base['entity_id'] = entity_id
            coherent[entity_id] = base

        # Check pointer again after all reads: no mixed generation handoff.
        pointer = json.loads((STORE_ROOT / 'current.json').read_bytes())
        if (pointer.get('generation') != generation
                or pointer.get('manifest_sha256') != hashlib.sha256(encode(manifest)).hexdigest()):
            raise BookingSnapshotUnavailable('generation_changed_during_read')
        binding = {
            'generation': generation,
            'manifest_sha256': pointer['manifest_sha256'],
            'dispatch_signature': signature,
            'dispatch_valid_until': expiry,
            'inputs_sha256': manifest['input_sha256'],
            'booking_inputs_sha256': hashlib.sha256(encode(_booking_input_projection(states, ev_ids))).hexdigest(),
        }
        return coherent, binding
    except BookingSnapshotUnavailable:
        raise
    except (KeyError, TypeError, ValueError, OSError, OverflowError) as exc:
        raise BookingSnapshotUnavailable('generation_binding_unavailable:' + type(exc).__name__) from exc


def revalidate_booking_snapshot(states: Mapping[str, Any], now: float, expected: Mapping[str, Any]) -> dict[str, Any]:
    """Reject expired, replaced or changed input bindings before a side effect."""
    if not isinstance(expected, Mapping):
        raise BookingSnapshotUnavailable('booking_binding_missing')
    _coherent, current = load_booking_snapshot(states, now)
    if current != dict(expected):
        raise BookingSnapshotUnavailable('booking_binding_changed')
    return current
